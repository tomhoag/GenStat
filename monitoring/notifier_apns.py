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

    def _build_headers(self, priority: str = "10") -> dict[str, str]:
        """Build APNs request headers with current JWT."""
        return {
            "authorization": f"bearer {self._get_jwt()}",
            "apns-topic": APNS_BUNDLE_ID,
            "apns-push-type": "alert",
            "apns-priority": priority,
            "apns-expiration": str(int(time.time()) + 3600),
        }

    def _send(self, title: str, message: str, priority: str = "10",
              category: str | None = None) -> bool:
        """Send a push to registered devices via APNs HTTP/2.

        `category` names the app switch that governs this alert ("state_changes"
        or "exercise_overdue"); devices that turned it off are skipped. None
        means the alert always goes to every active device.

        Returns False only if there were devices to send to and none accepted
        the push, so callers can retry later.
        """
        if not APNS_ENABLED:
            log.info(f"[apns disabled] {title}: {message}")
            return True

        tokens = self._persistence.get_device_tokens(category)
        if not tokens:
            if category:
                log.info(f"No device tokens want '{category}' alerts — skipping push")
            else:
                log.info("No device tokens registered — skipping push")
            return True

        apns_host = self._get_apns_host()
        headers = self._build_headers(priority)
        payload = {
            "aps": {
                "alert": {"title": title, "body": message},
                "sound": "default",
                "interruption-level": "time-sensitive",
            }
        }

        delivered = 0
        rejected: list[str] = []
        try:
            with httpx.Client(http2=True) as client:
                for token in tokens:
                    url = f"https://{apns_host}/3/device/{token}"
                    resp = client.post(url, headers=headers, json=payload)
                    if resp.status_code == 200:
                        delivered += 1
                        apns_id = resp.headers.get("apns-id", "unknown")
                        log.info(f"APNs push sent to ...{token[-8:]} (apns-id: {apns_id})")
                    elif resp.status_code == 410:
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
        # device accepted the same push.
        if rejected and delivered:
            for token in rejected:
                log.warning(f"Marking token ...{token[-8:]} inactive")
                self._persistence.mark_token_inactive(token)
        elif rejected:
            log.error(
                "APNs rejected every device token — check use_sandbox, bundle_id "
                "and team_id in monitor.conf; not deactivating any tokens"
            )
        return delivered > 0

    def notify_state_change(self, old_state: State, new_state: State,
                            data: TransferSwitchData) -> None:
        """Send push notification for actionable state transitions."""
        if new_state == State.OUTAGE:
            self._send(
                "Power Outage",
                f"Utility power lost. Generator is supplying the house.\n"
                f"Generator voltage: {data.emergency_voltage}V",
                priority="10",
                category="state_changes",
            )
        elif new_state == State.CRITICAL:
            self._send(
                "Generator Critical",
                "Utility power is DOWN and generator is NOT running!\n"
                "Immediate attention required.",
                priority="10",
                category="state_changes",
            )
        elif new_state == State.NORMAL and old_state in (State.OUTAGE, State.CRITICAL):
            self._send(
                "Power Restored",
                "Utility power is back. Generator has shut down.\n"
                "Check your weekly exercise schedule — the RDT may have cleared it.",
                priority="5",
                category="state_changes",
            )

    def notify_stale(self, minutes_since_last_read: int) -> None:
        """Send push notification when no serial data has been received in a while."""
        self._send(
            "GenStat Not Responding",
            f"No data received from the generator transfer switch in "
            f"{minutes_since_last_read} minutes. The monitor is restarting itself — "
            f"check the serial/USB connection if this keeps happening.",
            priority="10",
        )

    def notify_exercise_overdue(self, days: int) -> bool:
        """Send the daily reminder that the weekly exercise has not run."""
        return self._send(
            "Generator Exercise Overdue",
            f"Generator has not exercised in {days} days",
            priority="5",
            category="exercise_overdue",
        )

    def test_push(self) -> None:
        """Send a test push notification with verbose logging."""
        log.info("=== APNs Test Push ===")
        tokens = self._persistence.get_device_tokens()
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
