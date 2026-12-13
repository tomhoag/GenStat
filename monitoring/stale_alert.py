"""
"GenStat Not Responding" bookkeeping that survives restarts.

The staleness watchdog exits the process so launchd/systemd restart it.
Without saved state, the restarted monitor would alert again after another
`stale_threshold_minutes`, all night. This keeps the outage in
`stale_alert_state.json`:

  - the first alert of an outage is sent once;
  - while the link stays down, a reminder goes out every
    `reminder_hours` (default 6), with the total time down;
  - when a reading succeeds again, one "back online" push is sent and the
    file is removed.

The state is only saved once a push was delivered, so a failed alert is
tried again on the next watchdog trip.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta

log = logging.getLogger(__name__)


class StaleAlertState:

    def __init__(self, path: str, reminder_hours: int = 6) -> None:
        self._path = path
        self._reminder = timedelta(hours=reminder_hours)

    def active(self) -> bool:
        """True while an outage alert has been sent and not yet resolved."""
        return self._load() is not None

    def should_alert(self, now: datetime) -> bool:
        state = self._load()
        if state is None:
            return True
        return now - datetime.fromisoformat(state["alerted_at"]) >= self._reminder

    def down_minutes(self, now: datetime, stale_seconds: float) -> int:
        """Minutes since the last good read, counting from before any restarts."""
        state = self._load()
        if state is not None:
            down_since = datetime.fromisoformat(state["down_since"])
        else:
            down_since = now - timedelta(seconds=stale_seconds)
        return int((now - down_since).total_seconds() // 60)

    def record_alert(self, now: datetime, stale_seconds: float) -> None:
        state = self._load()
        down_since = (state["down_since"] if state
                      else (now - timedelta(seconds=stale_seconds)).isoformat())
        self._save({"down_since": down_since, "alerted_at": now.isoformat()})

    def clear(self) -> None:
        try:
            os.remove(self._path)
        except FileNotFoundError:
            pass
        except OSError as e:
            log.error(f"Could not remove {self._path}: {e}")

    def _load(self) -> dict | None:
        try:
            with open(self._path, "r") as f:
                state = json.load(f)
            datetime.fromisoformat(state["down_since"])
            datetime.fromisoformat(state["alerted_at"])
            return state
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError) as e:
            log.error(f"Ignoring unreadable {self._path}: {e}")
            return None

    def _save(self, state: dict) -> None:
        tmp = self._path + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(state, f)
            os.replace(tmp, self._path)
        except OSError as e:
            log.error(f"Could not save {self._path}: {e}")
