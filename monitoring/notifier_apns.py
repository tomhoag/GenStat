"""
APNs push notification notifier.

Sends push notifications to iOS devices via Apple Push Notification service
using HTTP/2 and JWT authentication. Device tokens are retrieved via the
PersistenceBackend interface.
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone

import httpx
import jwt

from interfaces import Notifier, PersistenceBackend, State, TransferSwitchData
from config_secrets import config

log = logging.getLogger(__name__)

_script_dir = os.path.dirname(os.path.abspath(__file__))

# ── Configuration ─────────────────────────────────────────────────────────────

APNS_ENABLED = config.getboolean("apns", "enabled")
APNS_KEY_PATH = os.path.join(_script_dir, "..", f"AuthKey_{config.get('apns', 'key_id')}.p8")
APNS_KEY_ID = config.get("apns", "key_id")
APNS_TEAM_ID = config.get("apns", "team_id")
APNS_BUNDLE_ID = config.get("apns", "bundle_id")
APNS_USE_SANDBOX = config.getboolean("apns", "use_sandbox")

# APNs 400 reasons that mean the token itself is no good for this app.
_BAD_TOKEN_REASONS = ("BadDeviceToken", "DeviceTokenNotForTopic")

# JWT refresh interval — tokens are refreshed before APNs' 60-minute expiry
_JWT_REFRESH_SECONDS = 2700  # 45 minutes

# How long APNs keeps trying to reach a phone that's off or out of signal.
# One hour was too short for a long outage.
_APNS_EXPIRATION_SECONDS = 24 * 3600

# A retried alert older than this gets "(This happened at …)" appended.
_LATE_AFTER = timedelta(minutes=2)

# Notification category the app registers for the overdue-exercise push; it
# adds the "Remind me to reset at 12:30" button. Must match
# ExerciseReminderAction.categoryIdentifier in the app.
EXERCISE_OVERDUE_APNS_CATEGORY = "EXERCISE_OVERDUE"
# Second sentence of the overdue-exercise push: points at the long-press
# action above. Kept short so it shows on the lock screen.
EXERCISE_OVERDUE_HINT = "Press and hold to set a 12:30 reminder."


# ── Concrete implementation ──────────────────────────────────────────────────

class APNsNotifier(Notifier):
    """Sends push notifications for actionable state transitions."""

    def __init__(self, persistence: PersistenceBackend) -> None:
        self._persistence = persistence
        self._jwt_token: str | None = None
        self._jwt_token_time: float = 0

    def _get_jwt(self) -> str:
        """Return a cached APNs JWT, refreshing if older than 45 minutes."""
        if self._jwt_token and (time.time() - self._jwt_token_time) < _JWT_REFRESH_SECONDS:
            return self._jwt_token
        with open(APNS_KEY_PATH, "r") as f:
            key = f.read()
        self._jwt_token = jwt.encode(
            {"iss": APNS_TEAM_ID, "iat": int(time.time())},
            key,
            algorithm="ES256",
            headers={"kid": APNS_KEY_ID},
        )
        self._jwt_token_time = time.time()
        log.info("APNs JWT refreshed")
        return self._jwt_token

    def _get_apns_host(self) -> str:
        """Return the APNs hostname for the configured environment."""
        return (
            "api.development.push.apple.com" if APNS_USE_SANDBOX
            else "api.push.apple.com"
        )

    def _build_headers(self, priority: str = "10",
                       expiration_seconds: int = _APNS_EXPIRATION_SECONDS) -> dict[str, str]:
        """Build APNs request headers with current JWT."""
        return {
            "authorization": f"bearer {self._get_jwt()}",
            "apns-topic": APNS_BUNDLE_ID,
            "apns-push-type": "alert",
            "apns-priority": priority,
            "apns-expiration": str(int(time.time()) + expiration_seconds),
        }

    def _send(self, title: str, message: str, priority: str = "10",
              category: str | None = None, delivered_to: set[str] | None = None,
              aps_category: str | None = None) -> bool:
        """Send a push to registered devices via APNs HTTP/2.

        `category` names the app switch that governs this alert ("state_changes"
        or "exercise_overdue"); devices that turned it off are skipped. None
        means the alert always goes to every active device.

        Returns False, so the caller retries, if the device tokens couldn't be
        fetched, or if a device that should get the push hasn't. An expired
        token (410) doesn't count as undelivered: retrying can't reach it. Nor
        does a token rejected as bad for this app (400 BadDeviceToken /
        DeviceTokenNotForTopic), as long as some other device accepted the
        push; if every device rejects it, that's a config error and the push
        stays undelivered.

        With `delivered_to` the caller keeps track per device: tokens in it
        are skipped and tokens reached now are added, so a retry goes only to
        the devices still missing the push. Without it nothing is tracked, so
        a retry would repeat the push to every device; to avoid duplicates
        the result is then True as soon as any device has it.

        `aps_category` sets the push's notification category (aps.category),
        which decides which action buttons the app shows on it.
        """
        if not APNS_ENABLED:
            log.info(f"[apns disabled] {title}: {message}")
            return True

        tokens = self._persistence.get_device_tokens(category)
        if tokens is None:
            log.error(f"Could not fetch device tokens — '{title}' not sent, will retry")
            return False
        if delivered_to is not None:
            remaining = [t for t in tokens if t not in delivered_to]
            if tokens and not remaining:
                return True
            tokens = remaining
        if not tokens:
            if category:
                log.info(f"No device tokens want '{category}' alerts — skipping push")
            else:
                log.info("No device tokens registered — skipping push")
            return True

        apns_host = self._get_apns_host()
        try:
            headers = self._build_headers(priority)
        except Exception:
            # Missing/unreadable .p8 or a JWT signing error: report a failed
            # delivery so the alert is retried, instead of crashing the loop.
            log.exception("Could not build APNs request (signing key or JWT error)")
            return False
        payload = {
            "aps": {
                "alert": {"title": title, "body": message},
                "sound": "default",
                "interruption-level": "time-sensitive",
            }
        }
        if aps_category:
            payload["aps"]["category"] = aps_category

        delivered = 0
        rejected: list[str] = []
        unreached = len(tokens)  # tokens that may still be reachable by a retry
        try:
            with httpx.Client(http2=True) as client:
                for token in tokens:
                    url = f"https://{apns_host}/3/device/{token}"
                    resp = client.post(url, headers=headers, json=payload)
                    if resp.status_code == 200:
                        delivered += 1
                        unreached -= 1
                        if delivered_to is not None:
                            delivered_to.add(token)
                        apns_id = resp.headers.get("apns-id", "unknown")
                        log.info(f"APNs push sent to ...{token[-8:]} (apns-id: {apns_id})")
                    elif resp.status_code == 410:
                        unreached -= 1
                        log.warning(f"Token expired: ...{token[-8:]}, marking inactive")
                        self._persistence.mark_token_inactive(token)
                    elif resp.status_code == 400 and _apns_reason(resp) in _BAD_TOKEN_REASONS:
                        log.warning(f"APNs rejected token ...{token[-8:]}: {_apns_reason(resp)}")
                        rejected.append(token)
                    else:
                        log.error(f"APNs error {resp.status_code} for ...{token[-8:]}: {resp.text}")
        except httpx.RequestError as e:
            log.error(f"Failed to send APNs push: {e}")

        # A wrong use_sandbox or bundle_id makes APNs reject *every* token
        # with these reasons, so only deactivate rejected tokens when another
        # device accepted the same push (now, or on an earlier attempt). Then
        # they no longer hold the alert up. If nobody accepted it, keep the
        # alert pending so it goes out once the config is fixed.
        accepted_somewhere = delivered > 0 or bool(delivered_to)
        if rejected and accepted_somewhere:
            for token in rejected:
                log.warning(f"Marking token ...{token[-8:]} inactive")
                self._persistence.mark_token_inactive(token)
            unreached -= len(rejected)
        elif rejected:
            log.error(
                "APNs rejected every device token — check use_sandbox, bundle_id "
                "and team_id in monitor.conf; not deactivating any tokens"
            )
        if delivered_to is None:
            return delivered > 0 or unreached == 0
        return unreached == 0

    def notify_state_change(self, old_state: State, new_state: State,
                            data: TransferSwitchData, occurred_at: datetime | None = None,
                            delivered_to: set[str] | None = None) -> bool:
        """Send push notification for actionable state transitions.

        Returns False if the push wasn't delivered (so it can be retried),
        True if it was or the transition doesn't warrant one.
        """
        late = _late_suffix(occurred_at)
        if new_state == State.OUTAGE:
            return self._send(
                "Power Outage",
                f"Utility power lost. Generator is supplying the house.\n"
                f"Generator voltage: {data.emergency_voltage}V{late}",
                priority="10",
                category="state_changes",
                delivered_to=delivered_to,
            )
        if new_state == State.CRITICAL:
            return self._send(
                "Generator Critical",
                "Utility power is DOWN and generator is NOT running!\n"
                f"Immediate attention required.{late}",
                priority="10",
                category="state_changes",
                delivered_to=delivered_to,
            )
        if new_state == State.NORMAL and old_state in (State.OUTAGE, State.CRITICAL):
            return self._send(
                "Power Restored",
                "Utility power is back. Generator has shut down.\n"
                f"Check your weekly exercise schedule — the RDT may have cleared it.{late}",
                priority="5",
                category="state_changes",
                delivered_to=delivered_to,
            )
        return True

    def notify_stale(self, minutes_since_last_read: int) -> bool:
        """Send push notification when no serial data has been received in a while."""
        return self._send(
            "GenStat Not Responding",
            f"No data received from the generator transfer switch in "
            f"{minutes_since_last_read} minutes. The monitor is restarting itself — "
            f"check the serial/USB connection if this keeps happening.",
            priority="10",
        )

    def notify_recovered(self, minutes_down: int) -> bool:
        """Send push notification when serial data is received again after an outage."""
        return self._send(
            "GenStat Back Online",
            f"Data from the generator transfer switch is coming in again after "
            f"{_format_minutes(minutes_down)}.",
            priority="5",
        )

    def notify_exercise_overdue(self, days: int, delivered_to: set[str] | None = None) -> bool:
        """Send the daily reminder that the weekly exercise has not run."""
        return self._send(
            "Generator Exercise Overdue",
            f"Generator has not exercised in {days} days. {EXERCISE_OVERDUE_HINT}",
            priority="5",
            category="exercise_overdue",
            delivered_to=delivered_to,
            aps_category=EXERCISE_OVERDUE_APNS_CATEGORY,
        )

    def test_push(self) -> None:
        """Send a test push notification with verbose logging."""
        log.info("=== APNs Test Push ===")
        tokens = self._persistence.get_device_tokens()
        if tokens is None:
            log.error("Could not fetch device tokens from Supabase — cannot test push")
            return
        log.info(f"Device tokens: {len(tokens)} active")
        if not tokens:
            log.error("No active device tokens found — cannot test push")
            return
        for token in tokens:
            log.info(f"  ...{token[-8:]}")

        apns_host = self._get_apns_host()
        log.info(f"APNs host: {apns_host}")
        log.info(f"Bundle ID: {APNS_BUNDLE_ID}")
        log.info(f"Key ID: {APNS_KEY_ID}, Team ID: {APNS_TEAM_ID}")

        headers = self._build_headers("10")
        log.info(f"JWT generated (first 50 chars): {headers['authorization'][7:57]}...")

        payload = {
            "aps": {
                "alert": {"title": "GenStat Test", "body": "Push notification test — if you see this, it works!"},
                "sound": "default",
                "interruption-level": "time-sensitive",
            }
        }
        log.info(f"Payload: {json.dumps(payload)}")

        with httpx.Client(http2=True) as client:
            for token in tokens:
                url = f"https://{apns_host}/3/device/{token}"
                log.info(f"POST {url}")
                resp = client.post(url, headers=headers, json=payload)
                log.info(f"Status: {resp.status_code}")
                log.info(f"Response headers: {dict(resp.headers)}")
                if resp.text:
                    log.info(f"Response body: {resp.text}")


def _apns_reason(resp) -> str | None:
    """The "reason" field of an APNs error response, if any."""
    try:
        return resp.json().get("reason")
    except (ValueError, AttributeError):
        return None


def _late_suffix(occurred_at: datetime | None) -> str:
    """For a retried alert, say when it actually happened."""
    if occurred_at is None:
        return ""
    if datetime.now(timezone.utc) - occurred_at < _LATE_AFTER:
        return ""
    local = occurred_at.astimezone()
    return f"\n(This happened at {local.strftime('%-I:%M %p on %b %-d')}.)"


def _format_minutes(minutes: int) -> str:
    if minutes < 60:
        return f"{minutes} minute{'s' if minutes != 1 else ''}"
    hours, mins = divmod(minutes, 60)
    text = f"{hours} hour{'s' if hours != 1 else ''}"
    return f"{text} {mins} min" if mins else text
