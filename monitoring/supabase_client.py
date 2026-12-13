"""
Supabase HTTP client.

Provides a single access layer for all Supabase REST API operations,
with retry logic for transient network failures. Used by both the
persistence backend and any module that needs Supabase data.
"""
from __future__ import annotations

import logging
import time
from typing import Any
from urllib.parse import quote

import httpx

from config_secrets import config, optional_secret, require_secret

log = logging.getLogger(__name__)


# ── Configuration ─────────────────────────────────────────────────────────────

SUPABASE_URL = require_secret("SUPABASE_URL")


def choose_api_key(secret_key: str | None, publishable_key: str) -> tuple[str, bool]:
    """The key the monitor should use, and whether it's the secret key.

    The monitor writes generator_status, generator_events and device_tokens,
    which the anon (publishable) key can't do once anon access is restricted
    (supabase/migrations/20261213_2_restrict_anon.sql). Until a secret key is
    configured, fall back to the publishable key so nothing breaks.
    """
    if secret_key:
        return secret_key, True
    return publishable_key, False


SUPABASE_KEY, USING_SECRET_KEY = choose_api_key(
    optional_secret("SUPABASE_SECRET_KEY"), require_secret("SUPABASE_KEY")
)


def log_key_choice(logger: logging.Logger | None = None) -> None:
    """Log which Supabase key is in use.

    Called from generator_monitor.main() once logging is set up. Logging it
    at import time sent the line to launchd's stderr file instead of the
    monitor's log, before the log handler existed.
    """
    logger = logger or log
    if USING_SECRET_KEY:
        logger.info("Supabase: using the secret key")
    else:
        logger.warning(
            "Supabase: SUPABASE_SECRET_KEY not set in monitoring/monitor_secrets.conf — "
            "using the publishable key. Writes will fail now that anon access is restricted."
        )

SUPABASE_HEADERS = {
    "apikey"        : SUPABASE_KEY,
    "Content-Type"  : "application/json",
    "Prefer"        : "return=minimal",
}

NETWORK_TIMEOUT = config.getint("network", "timeout")
MAX_RETRIES = config.getint("network", "max_retries")
RETRY_DELAY = config.getint("network", "retry_delay")


# ── HTTP with retry ──────────────────────────────────────────────────────────

def request_with_retry(method: str, url: str, **kwargs) -> httpx.Response | None:
    """
    Make an HTTP request with exponential backoff retry on transient failures.
    Returns the response on success. Raises on exhausted retries or HTTP errors.
    """
    kwargs.setdefault("timeout", NETWORK_TIMEOUT)
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = httpx.request(method, url, **kwargs)
            resp.raise_for_status()
            return resp
        except httpx.HTTPStatusError:
            raise  # don't retry client/server errors — let caller handle
        except httpx.RequestError as e:
            if attempt < MAX_RETRIES:
                delay = RETRY_DELAY * (2 ** (attempt - 1))
                log.warning(f"Network error (attempt {attempt}/{MAX_RETRIES}), retrying in {delay}s: {e}")
                time.sleep(delay)
            else:
                raise


# ── Supabase operations ──────────────────────────────────────────────────────

def post(table: str, payload: dict[str, Any]) -> bool:
    """POST a JSON payload to a Supabase table. Returns True on success."""
    url = f"{SUPABASE_URL}/rest/v1/{table}"
    try:
        request_with_retry("POST", url, headers=SUPABASE_HEADERS, json=payload)
        log.info(f"Supabase insert: {table}")
        return True
    except httpx.HTTPStatusError as e:
        log.error(f"Supabase insert {table} failed ({e.response.status_code}): {e.response.text}")
        return False
    except httpx.RequestError as e:
        log.error(f"Supabase insert {table} network error after {MAX_RETRIES} attempts: {e}")
        return False


def upsert(table: str, payload: dict[str, Any]) -> bool:
    """UPSERT a JSON payload to a Supabase table (update or insert by primary key).

    Returns True on success, False on failure.
    """
    url = f"{SUPABASE_URL}/rest/v1/{table}"
    headers = {
        **SUPABASE_HEADERS,
        "Prefer": "resolution=merge-duplicates,return=minimal",
    }
    try:
        request_with_retry("POST", url, headers=headers, json=payload)
        log.info(f"Supabase upsert: {table}")
        return True
    except httpx.HTTPStatusError as e:
        log.error(f"Supabase upsert {table} failed ({e.response.status_code}): {e.response.text}")
        return False
    except httpx.RequestError as e:
        log.error(f"Supabase upsert {table} network error after {MAX_RETRIES} attempts: {e}")
        return False


def get(table: str, params: str = "") -> list[dict[str, Any]] | None:
    """GET rows from a Supabase table. Returns parsed JSON or None on error."""
    url = f"{SUPABASE_URL}/rest/v1/{table}?{params}"
    try:
        resp = request_with_retry("GET", url, headers=SUPABASE_HEADERS)
        return resp.json() if resp else None
    except httpx.HTTPStatusError as e:
        log.error(f"Supabase fetch {table} failed ({e.response.status_code}): {e.response.text}")
        return None
    except httpx.RequestError as e:
        log.error(f"Supabase fetch {table} network error after {MAX_RETRIES} attempts: {e}")
        return None


def patch(table: str, params: str, payload: dict[str, Any]) -> None:
    """PATCH rows in a Supabase table matching the query params."""
    url = f"{SUPABASE_URL}/rest/v1/{table}?{params}"
    try:
        request_with_retry("PATCH", url, headers=SUPABASE_HEADERS, json=payload)
    except httpx.HTTPStatusError as e:
        log.error(f"Supabase patch {table} failed ({e.response.status_code}): {e.response.text}")
    except httpx.RequestError as e:
        log.error(f"Supabase patch {table} network error after {MAX_RETRIES} attempts: {e}")


# ── Device token operations ──────────────────────────────────────────────────

# Alert categories the app lets each device switch on or off, mapped to the
# device_tokens column that holds that device's choice.
ALERT_CATEGORY_COLUMNS = {
    "state_changes": "notify_state_changes",
    "exercise_overdue": "notify_exercise_overdue",
}


def get_device_tokens(category: str | None = None) -> list[str] | None:
    """Fetch active device tokens from the device_tokens table.

    With a category (see ALERT_CATEGORY_COLUMNS), only devices that have
    that alert switched on are returned. If the filtered query fails, for
    example because the database has not been migrated to add the
    notify_* columns yet, every active device is returned instead, so a
    missing migration never silences alerts.

    Returns None if the tokens couldn't be fetched at all, which is not the
    same as "no devices": callers must treat it as a failed delivery.
    """
    if category is not None:
        column = ALERT_CATEGORY_COLUMNS[category]
        rows = get("device_tokens", f"active=eq.true&{column}=eq.true&select=token")
        if rows is not None:
            return [row["token"] for row in rows]
        log.warning(f"Could not filter device tokens by {column} — sending to all active devices")
    rows = get("device_tokens", "active=eq.true&select=token")
    if rows is None:
        return None
    return [row["token"] for row in rows]


def mark_token_inactive(token: str) -> None:
    """Mark a device token as inactive."""
    patch("device_tokens", f"token=eq.{quote(token, safe='')}", {"active": False})
    log.info(f"Marked token ...{token[-8:]} inactive")
