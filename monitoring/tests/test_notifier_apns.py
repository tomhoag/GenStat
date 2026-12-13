"""Tests for notifier_apns.py — APNs notification policy and sending."""

from unittest.mock import patch, MagicMock
import pytest

from interfaces import State, TransferSwitchData
from notifier_apns import APNsNotifier


def _make_data(normal_v=222.0, emergency_v=0.0):
    data = TransferSwitchData()
    data.normal_voltage = normal_v
    data.emergency_voltage = emergency_v
    return data


def _make_notifier():
    mock_persistence = MagicMock()
    mock_persistence.get_device_tokens.return_value = []
    return APNsNotifier(mock_persistence)


class TestNotificationPolicy:
    """Verify which state transitions trigger push notifications."""

    def test_outage_sends_notification(self):
        notifier = _make_notifier()
        with patch.object(notifier, "_send") as mock_send:
            notifier.notify_state_change(State.NORMAL, State.OUTAGE, _make_data(0, 240))
            mock_send.assert_called_once()
            assert "Power Outage" in mock_send.call_args[0][0]
            assert mock_send.call_args[1]["priority"] == "10"

    def test_critical_sends_notification(self):
        notifier = _make_notifier()
        with patch.object(notifier, "_send") as mock_send:
            notifier.notify_state_change(State.NORMAL, State.CRITICAL, _make_data(0, 0))
            mock_send.assert_called_once()
            assert "Critical" in mock_send.call_args[0][0]

    def test_restore_from_outage_sends_notification(self):
        notifier = _make_notifier()
        with patch.object(notifier, "_send") as mock_send:
            notifier.notify_state_change(State.OUTAGE, State.NORMAL, _make_data())
            mock_send.assert_called_once()
            assert "Restored" in mock_send.call_args[0][0]
            assert mock_send.call_args[1]["priority"] == "5"

    def test_restore_from_critical_sends_notification(self):
        notifier = _make_notifier()
        with patch.object(notifier, "_send") as mock_send:
            notifier.notify_state_change(State.CRITICAL, State.NORMAL, _make_data())
            mock_send.assert_called_once()

    def test_weekly_test_does_not_send(self):
        notifier = _make_notifier()
        with patch.object(notifier, "_send") as mock_send:
            notifier.notify_state_change(State.NORMAL, State.WEEKLY_TEST, _make_data(222, 240))
            mock_send.assert_not_called()

    def test_normal_to_normal_does_not_send(self):
        notifier = _make_notifier()
        with patch.object(notifier, "_send") as mock_send:
            notifier.notify_state_change(State.NORMAL, State.NORMAL, _make_data())
            mock_send.assert_not_called()

    def test_weekly_test_to_normal_does_not_send(self):
        """Routine end of exercise cycle — no notification."""
        notifier = _make_notifier()
        with patch.object(notifier, "_send") as mock_send:
            notifier.notify_state_change(State.WEEKLY_TEST, State.NORMAL, _make_data())
            mock_send.assert_not_called()

    def test_unknown_to_normal_does_not_send(self):
        """Initial startup transition — no notification."""
        notifier = _make_notifier()
        with patch.object(notifier, "_send") as mock_send:
            notifier.notify_state_change(State.UNKNOWN, State.NORMAL, _make_data())
            mock_send.assert_not_called()


class TestSend:

    @patch("notifier_apns.APNS_ENABLED", False)
    def test_disabled_skips_send(self):
        notifier = _make_notifier()
        # Should not raise or try to connect
        notifier._send("Test", "test message")

    @patch("notifier_apns.APNS_ENABLED", True)
    def test_no_tokens_skips_send(self):
        notifier = _make_notifier()
        notifier._persistence.get_device_tokens.return_value = []
        # Should log and return without error
        notifier._send("Test", "test message")

    @patch("notifier_apns.APNS_ENABLED", True)
    @patch("notifier_apns.httpx.Client")
    def test_sends_to_all_tokens(self, mock_client_cls):
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.headers = {"apns-id": "test-id"}
        mock_client.post.return_value = mock_resp
        mock_client_cls.return_value.__enter__ = MagicMock(return_value=mock_client)
        mock_client_cls.return_value.__exit__ = MagicMock(return_value=False)

        notifier = _make_notifier()
        notifier._persistence.get_device_tokens.return_value = ["token_a", "token_b"]
        notifier._get_jwt = MagicMock(return_value="fake.jwt.token")

        notifier._send("Title", "Body")
        assert mock_client.post.call_count == 2

    @patch("notifier_apns.APNS_ENABLED", True)
    @patch("notifier_apns.httpx.Client")
    def test_marks_expired_token_inactive(self, mock_client_cls):
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status_code = 410
        mock_client.post.return_value = mock_resp
        mock_client_cls.return_value.__enter__ = MagicMock(return_value=mock_client)
        mock_client_cls.return_value.__exit__ = MagicMock(return_value=False)

        notifier = _make_notifier()
        notifier._persistence.get_device_tokens.return_value = ["expired_token"]
        notifier._get_jwt = MagicMock(return_value="fake.jwt.token")

        notifier._send("Title", "Body")
        notifier._persistence.mark_token_inactive.assert_called_once_with("expired_token")


class TestJWTCaching:

    def test_jwt_is_cached(self):
        notifier = _make_notifier()
        notifier._jwt_token = "cached_token"
        notifier._jwt_token_time = __import__("time").time()

        result = notifier._get_jwt()
        assert result == "cached_token"

    def test_jwt_refreshes_when_expired(self):
        notifier = _make_notifier()
        notifier._jwt_token = "old_token"
        notifier._jwt_token_time = 0  # epoch — definitely expired

        with patch("notifier_apns.open", create=True) as mock_open, \
             patch("notifier_apns.jwt.encode", return_value="new_token"):
            mock_open.return_value.__enter__ = MagicMock(
                return_value=MagicMock(read=MagicMock(return_value="fake_key"))
            )
            mock_open.return_value.__exit__ = MagicMock(return_value=False)
            result = notifier._get_jwt()

        assert result == "new_token"


class TestAlertCategories:
    """Each alert asks persistence only for devices that want that kind of alert."""

    @pytest.mark.parametrize("old,new", [
        (State.NORMAL, State.OUTAGE),
        (State.NORMAL, State.CRITICAL),
        (State.OUTAGE, State.NORMAL),
    ])
    def test_state_changes_use_state_changes_category(self, old, new):
        notifier = _make_notifier()
        with patch.object(notifier, "_send") as mock_send:
            notifier.notify_state_change(old, new, _make_data())
            assert mock_send.call_args[1]["category"] == "state_changes"

    def test_exercise_overdue_message_and_category(self):
        notifier = _make_notifier()
        with patch.object(notifier, "_send", return_value=True) as mock_send:
            assert notifier.notify_exercise_overdue(9) is True
            assert mock_send.call_args[0][1] == (
                "Generator has not exercised in 9 days. "
                "Press and hold to set a 12:30 reminder.")
            assert mock_send.call_args[1]["category"] == "exercise_overdue"

    def test_stale_alert_goes_to_every_device(self):
        notifier = _make_notifier()
        with patch.object(notifier, "_send") as mock_send:
            notifier.notify_stale(20)
            assert mock_send.call_args[1].get("category") is None

    @patch("notifier_apns.APNS_ENABLED", True)
    def test_send_filters_tokens_by_category(self):
        notifier = _make_notifier()
        assert notifier._send("t", "m", category="exercise_overdue") is True
        notifier._persistence.get_device_tokens.assert_called_once_with("exercise_overdue")

    @patch("notifier_apns.APNS_ENABLED", True)
    @patch("notifier_apns.httpx.Client")
    def test_send_reports_failure_when_no_device_accepts(self, mock_client_cls):
        notifier = _make_notifier()
        notifier._persistence.get_device_tokens.return_value = ["a" * 64]
        client = mock_client_cls.return_value.__enter__.return_value
        client.post.return_value = MagicMock(status_code=500, text="error")
        with patch.object(notifier, "_get_jwt", return_value="jwt"):
            assert notifier._send("t", "m", category="exercise_overdue") is False

    @patch("notifier_apns.APNS_ENABLED", True)
    @patch("notifier_apns.httpx.Client")
    def test_send_reports_success_when_a_device_accepts(self, mock_client_cls):
        notifier = _make_notifier()
        notifier._persistence.get_device_tokens.return_value = ["a" * 64]
        client = mock_client_cls.return_value.__enter__.return_value
        client.post.return_value = MagicMock(status_code=200, headers={})
        with patch.object(notifier, "_get_jwt", return_value="jwt"):
            assert notifier._send("t", "m") is True


class TestReliableDelivery:
    """#2: report failures instead of dropping or crashing."""

    @pytest.mark.parametrize("old,new", [
        (State.NORMAL, State.OUTAGE),
        (State.NORMAL, State.CRITICAL),
        (State.OUTAGE, State.NORMAL),
    ])
    def test_state_change_returns_send_result(self, old, new):
        notifier = _make_notifier()
        with patch.object(notifier, "_send", return_value=False):
            assert notifier.notify_state_change(old, new, _make_data()) is False

    def test_no_alert_needed_returns_true(self):
        notifier = _make_notifier()
        with patch.object(notifier, "_send") as mock_send:
            assert notifier.notify_state_change(State.NORMAL, State.WEEKLY_TEST, _make_data()) is True
            mock_send.assert_not_called()

    @patch("notifier_apns.APNS_ENABLED", True)
    def test_signing_error_returns_false_instead_of_raising(self):
        notifier = _make_notifier()
        notifier._persistence.get_device_tokens.return_value = ["a" * 64]
        with patch.object(notifier, "_get_jwt", side_effect=FileNotFoundError("AuthKey_X.p8")):
            assert notifier._send("t", "m") is False

    def test_expiration_is_24_hours(self):
        notifier = _make_notifier()
        with patch.object(notifier, "_get_jwt", return_value="jwt"), \
             patch("notifier_apns.time.time", return_value=1_000_000):
            headers = notifier._build_headers()
        assert headers["apns-expiration"] == str(1_000_000 + 24 * 3600)

    def test_late_alert_says_when_it_happened(self):
        from datetime import datetime, timedelta, timezone
        notifier = _make_notifier()
        with patch.object(notifier, "_send", return_value=True) as mock_send:
            notifier.notify_state_change(
                State.NORMAL, State.OUTAGE, _make_data(0, 240),
                occurred_at=datetime.now(timezone.utc) - timedelta(minutes=30),
            )
        assert "(This happened at" in mock_send.call_args[0][1]

    def test_prompt_retry_has_no_late_note(self):
        from datetime import datetime, timezone
        notifier = _make_notifier()
        with patch.object(notifier, "_send", return_value=True) as mock_send:
            notifier.notify_state_change(
                State.NORMAL, State.OUTAGE, _make_data(0, 240),
                occurred_at=datetime.now(timezone.utc),
            )
        assert "happened" not in mock_send.call_args[0][1]


def _client_returning(mock_client_cls, *responses):
    client = mock_client_cls.return_value.__enter__.return_value
    client.post.side_effect = list(responses)
    return client


def _resp(status, reason=None):
    resp = MagicMock(status_code=status, headers={}, text=reason or "")
    resp.json.return_value = {"reason": reason} if reason else {}
    return resp


class TestReviewFixes:
    """Fixes from the PR #9 review."""

    @patch("notifier_apns.APNS_ENABLED", True)
    def test_token_fetch_failure_is_a_failed_delivery(self):
        notifier = _make_notifier()
        notifier._persistence.get_device_tokens.return_value = None
        assert notifier._send("t", "m", category="state_changes") is False

    @patch("notifier_apns.APNS_ENABLED", True)
    def test_state_change_kept_for_retry_when_tokens_unavailable(self):
        notifier = _make_notifier()
        notifier._persistence.get_device_tokens.return_value = None
        assert notifier.notify_state_change(State.NORMAL, State.OUTAGE, _make_data(0, 240)) is False

    @patch("notifier_apns.APNS_ENABLED", True)
    def test_exercise_reminder_fails_when_tokens_unavailable(self):
        notifier = _make_notifier()
        notifier._persistence.get_device_tokens.return_value = None
        assert notifier.notify_exercise_overdue(9) is False

    @patch("notifier_apns.APNS_ENABLED", True)
    def test_stale_alert_does_not_send_when_tokens_unavailable(self):
        notifier = _make_notifier()
        notifier._persistence.get_device_tokens.return_value = None
        with patch("notifier_apns.httpx.Client") as client_cls:
            notifier.notify_stale(20)
            client_cls.assert_not_called()

    @patch("notifier_apns.APNS_ENABLED", True)
    def test_no_devices_is_still_success(self):
        notifier = _make_notifier()
        notifier._persistence.get_device_tokens.return_value = []
        assert notifier._send("t", "m", delivered_to=set()) is True

    @patch("notifier_apns.APNS_ENABLED", True)
    @patch("notifier_apns.httpx.Client")
    def test_partial_delivery_is_not_success_when_tracking(self, mock_client_cls):
        notifier = _make_notifier()
        notifier._persistence.get_device_tokens.return_value = ["a" * 64, "b" * 64]
        _client_returning(mock_client_cls, _resp(200), _resp(503))
        delivered = set()
        with patch.object(notifier, "_get_jwt", return_value="jwt"):
            assert notifier._send("t", "m", delivered_to=delivered) is False
        assert delivered == {"a" * 64}

    @patch("notifier_apns.APNS_ENABLED", True)
    @patch("notifier_apns.httpx.Client")
    def test_retry_skips_phones_that_already_have_it(self, mock_client_cls):
        notifier = _make_notifier()
        notifier._persistence.get_device_tokens.return_value = ["a" * 64, "b" * 64]
        client = _client_returning(mock_client_cls, _resp(200))
        delivered = {"a" * 64}
        with patch.object(notifier, "_get_jwt", return_value="jwt"):
            assert notifier._send("t", "m", delivered_to=delivered) is True
        assert client.post.call_count == 1
        assert client.post.call_args[0][0].endswith("b" * 64)

    @patch("notifier_apns.APNS_ENABLED", True)
    @patch("notifier_apns.httpx.Client")
    def test_everyone_already_has_it(self, mock_client_cls):
        notifier = _make_notifier()
        notifier._persistence.get_device_tokens.return_value = ["a" * 64]
        assert notifier._send("t", "m", delivered_to={"a" * 64}) is True
        mock_client_cls.assert_not_called()

    @patch("notifier_apns.APNS_ENABLED", True)
    @patch("notifier_apns.httpx.Client")
    def test_bad_token_does_not_block_delivery(self, mock_client_cls):
        notifier = _make_notifier()
        notifier._persistence.get_device_tokens.return_value = ["a" * 64, "b" * 64]
        _client_returning(mock_client_cls, _resp(200), _resp(400, "BadDeviceToken"))
        with patch.object(notifier, "_get_jwt", return_value="jwt"):
            assert notifier._send("t", "m", delivered_to=set()) is True

    @patch("notifier_apns.APNS_ENABLED", True)
    @patch("notifier_apns.httpx.Client")
    def test_auth_error_is_retried(self, mock_client_cls):
        notifier = _make_notifier()
        notifier._persistence.get_device_tokens.return_value = ["a" * 64]
        _client_returning(mock_client_cls, _resp(403, "InvalidProviderToken"))
        with patch.object(notifier, "_get_jwt", return_value="jwt"):
            assert notifier._send("t", "m", delivered_to=set()) is False

    @patch("notifier_apns.APNS_ENABLED", True)
    @patch("notifier_apns.httpx.Client")
    def test_untracked_send_succeeds_once_any_phone_has_it(self, mock_client_cls):
        # Without per-phone tracking a retry would repeat it to everyone.
        notifier = _make_notifier()
        notifier._persistence.get_device_tokens.return_value = ["a" * 64, "b" * 64]
        _client_returning(mock_client_cls, _resp(200), _resp(503))
        with patch.object(notifier, "_get_jwt", return_value="jwt"):
            assert notifier._send("t", "m") is True

    def test_state_change_passes_tracking_through(self):
        notifier = _make_notifier()
        delivered = set()
        with patch.object(notifier, "_send", return_value=True) as send:
            notifier.notify_state_change(State.NORMAL, State.OUTAGE, _make_data(0, 240), delivered_to=delivered)
        assert send.call_args.kwargs["delivered_to"] is delivered


class TestStaleAndRecovered:

    def test_notify_stale_returns_send_result(self):
        notifier = _make_notifier()
        with patch.object(notifier, "_send", return_value=False):
            assert notifier.notify_stale(20) is False

    @pytest.mark.parametrize("minutes,text", [
        (1, "1 minute"), (45, "45 minutes"), (60, "1 hour"), (135, "2 hours 15 min"),
    ])
    def test_back_online_message(self, minutes, text):
        notifier = _make_notifier()
        with patch.object(notifier, "_send", return_value=True) as mock_send:
            assert notifier.notify_recovered(minutes) is True
        title, body = mock_send.call_args[0][:2]
        assert title == "GenStat Back Online"
        assert body.endswith(f"after {text}.")
        assert mock_send.call_args[1].get("category") is None


class TestExerciseReminderAction:
    """The overdue-exercise push carries the category that adds the app's
    "Remind me to reset at 12:30" button; no other push does."""

    def _payloads(self, mock_client_cls, send):
        client = mock_client_cls.return_value.__enter__.return_value
        client.post.return_value = MagicMock(status_code=200, headers={})
        notifier = _make_notifier()
        notifier._persistence.get_device_tokens.return_value = ["a" * 64]
        with patch.object(notifier, "_get_jwt", return_value="jwt"):
            send(notifier)
        return [c.kwargs["json"] for c in client.post.call_args_list]

    @patch("notifier_apns.APNS_ENABLED", True)
    @patch("notifier_apns.httpx.Client")
    def test_exercise_push_has_category(self, mock_client_cls):
        payloads = self._payloads(mock_client_cls, lambda n: n.notify_exercise_overdue(9))
        assert payloads[0]["aps"]["category"] == "EXERCISE_OVERDUE"

    @patch("notifier_apns.APNS_ENABLED", True)
    @patch("notifier_apns.httpx.Client")
    @pytest.mark.parametrize("send", [
        lambda n: n.notify_state_change(State.NORMAL, State.OUTAGE, _make_data(0, 240)),
        lambda n: n.notify_state_change(State.NORMAL, State.CRITICAL, _make_data(0, 0)),
        lambda n: n.notify_state_change(State.OUTAGE, State.NORMAL, _make_data()),
        lambda n: n.notify_stale(20),
        lambda n: n.notify_recovered(30),
    ])
    def test_other_pushes_have_no_category(self, mock_client_cls, send):
        payloads = self._payloads(mock_client_cls, send)
        assert payloads and all("category" not in p["aps"] for p in payloads)

    def test_category_matches_the_app(self):
        import os
        from notifier_apns import EXERCISE_OVERDUE_APNS_CATEGORY
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        with open(os.path.join(root, "GenStat", "Services", "ExerciseReminderAction.swift")) as f:
            swift = f.read()
        assert f'static let categoryIdentifier = "{EXERCISE_OVERDUE_APNS_CATEGORY}"' in swift


    def test_exercise_push_keeps_per_phone_tracking(self):
        notifier = _make_notifier()
        delivered = set()
        with patch.object(notifier, "_send", return_value=True) as send:
            notifier.notify_exercise_overdue(9, delivered_to=delivered)
        assert send.call_args.kwargs["delivered_to"] is delivered
        assert send.call_args.kwargs["aps_category"] == "EXERCISE_OVERDUE"
