"""
Logging setup and file-permission checks for the monitoring host.

- Optional self-rotating log file (`log_file` under [monitor]): the daemon
  writes and rotates it itself, created owner-only (0600). launchd's
  StandardOutPath redirect can't be rotated safely while the process holds
  it open, which is how genstat.log grew without bound.
- httpx/httpcore INFO logging is turned off: it prints every APNs request
  URL, which ends in the full device token.
- At startup, warns about secret files that other users can read.
"""
from __future__ import annotations

import logging
import logging.handlers
import os
import sys
import stat

LOG_FORMAT = "%(asctime)s  %(levelname)-8s  %(message)s"
LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"
LOG_MAX_BYTES = 10 * 1024 * 1024
LOG_BACKUPS = 5


def quiet_http_loggers() -> None:
    """httpx logs full request URLs (including APNs device tokens) at INFO."""
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


class _PrivateRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """RotatingFileHandler whose files are created owner-only (0600)."""

    def _open(self):
        old = os.umask(0o077)
        try:
            stream = super()._open()
        finally:
            os.umask(old)
        try:
            os.chmod(self.baseFilename, 0o600)
        except OSError:
            pass
        return stream


def log_to_rotating_file(path: str, max_bytes: int = LOG_MAX_BYTES,
                         backups: int = LOG_BACKUPS) -> logging.Handler:
    """Send all logging to a rotating, owner-only file instead of stderr."""
    handler = _PrivateRotatingFileHandler(path, maxBytes=max_bytes, backupCount=backups)
    handler.setFormatter(logging.Formatter(LOG_FORMAT, LOG_DATEFMT))
    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    return handler


def redirected_into(path: str, streams=None) -> bool:
    """True if stdout or stderr already writes to `path`.

    That is the case when launchd's StandardOutPath/StandardErrorPath still
    point at the file the monitor was told to log to: both would write the
    same file, every line could appear twice, and after a rotation launchd
    keeps writing into the renamed genstat.log.1.
    """
    try:
        target = os.stat(path)
    except OSError:
        return False
    for stream in streams if streams is not None else (sys.stdout, sys.stderr):
        try:
            st = os.fstat(stream.fileno())
        except (OSError, ValueError, AttributeError):
            continue
        if (st.st_dev, st.st_ino) == (target.st_dev, target.st_ino):
            return True
    return False


def world_or_group_readable(path: str) -> bool:
    try:
        mode = os.stat(path).st_mode
    except OSError:
        return False
    return bool(mode & (stat.S_IRWXG | stat.S_IRWXO))


def warn_about_readable_secrets(paths: list[str], log: logging.Logger) -> list[str]:
    """Log a warning for each existing file that group/other can access. Returns them."""
    exposed = [p for p in paths if world_or_group_readable(p)]
    for path in exposed:
        log.warning(
            f"{path} is readable by other users — run: chmod 600 '{path}'"
        )
    return exposed
