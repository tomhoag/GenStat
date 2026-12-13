"""Tests for the monitoring cleanup items in #6."""

import logging
import os
import stat
from unittest.mock import MagicMock, patch

import pytest

from generator_monitor import StateConfirmer
from host_hygiene import (
    log_to_rotating_file, quiet_http_loggers, warn_about_readable_secrets,
    world_or_group_readable,
)
from interfaces import State, TransferSwitchData
from notifier_apns import APNsNotifier


class TestCriticalDebounce:

    def test_single_critical_reading_is_held_back(self):
        c = StateConfirmer({State.CRITICAL: 2})
        assert c.filter(State.NORMAL, State.CRITICAL) == State.NORMAL

    def test_second_consecutive_critical_reading_confirms(self):
        c = StateConfirmer({State.CRITICAL: 2})
        c.filter(State.NORMAL, State.CRITICAL)
        assert c.filter(State.NORMAL, State.CRITICAL) == State.CRITICAL

    def test_generator_starting_cancels_critical(self):
        """Utility drops, first reading both-low, then the generator picks up."""
        c = StateConfirmer({State.CRITICAL: 2})
        assert c.filter(State.NORMAL, State.CRITICAL) == State.NORMAL
        assert c.filter(State.NORMAL, State.OUTAGE) == State.OUTAGE
        assert c.filter(State.OUTAGE, State.CRITICAL) == State.OUTAGE  # count restarted

    def test_leaving_critical_is_immediate(self):
        c = StateConfirmer({State.CRITICAL: 2})
        assert c.filter(State.CRITICAL, State.NORMAL) == State.NORMAL

    def test_other_states_are_immediate(self):
        c = StateConfirmer({State.CRITICAL: 2})
        assert c.filter(State.NORMAL, State.OUTAGE) == State.OUTAGE
        assert c.filter(State.OUTAGE, State.WEEKLY_TEST) == State.WEEKLY_TEST

    def test_confirm_of_one_disables_debounce(self):
        c = StateConfirmer({State.CRITICAL: 1})
        assert c.filter(State.NORMAL, State.CRITICAL) == State.CRITICAL


class TestLogging:

    def test_http_loggers_quiet(self):
        quiet_http_loggers()
        assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING
        assert logging.getLogger("httpcore").getEffectiveLevel() >= logging.WARNING

    def test_rotating_log_is_owner_only_and_rotates(self, tmp_path):
        root = logging.getLogger()
        saved = (list(root.handlers), root.level)
        path = str(tmp_path / "genstat.log")
        try:
            handler = log_to_rotating_file(path, max_bytes=200, backups=2)
            for i in range(50):
                logging.getLogger("t").info("line %d with some padding text", i)
            handler.flush()
        finally:
            for h in list(root.handlers):
                root.removeHandler(h)
                h.close()
            for h in saved[0]:
                root.addHandler(h)
            root.setLevel(saved[1])
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        assert os.path.exists(path + ".1")
        assert not os.path.exists(path + ".3")
        assert stat.S_IMODE(os.stat(path + ".1").st_mode) == 0o600


class TestSecretPermissions:

    def test_readable_secret_is_reported(self, tmp_path, caplog):
        key = tmp_path / "AuthKey_X.p8"
        key.write_text("k")
        os.chmod(key, 0o644)
        with caplog.at_level(logging.WARNING):
            assert warn_about_readable_secrets([str(key)], logging.getLogger("t")) == [str(key)]
        assert "chmod 600" in caplog.text

    def test_private_and_missing_files_are_fine(self, tmp_path):
        key = tmp_path / "AuthKey_X.p8"
        key.write_text("k")
        os.chmod(key, 0o600)
        missing = str(tmp_path / "nope")
        assert warn_about_readable_secrets([str(key), missing], logging.getLogger("t")) == []
        assert world_or_group_readable(missing) is False


def _resp(status, reason=None):
    r = MagicMock(status_code=status, headers={"apns-id": "x"}, text=f'{{"reason":"{reason}"}}')
    r.json.return_value = {"reason": reason} if reason else {}
    return r


class TestBadTokens:

    def _send(self, responses):
        persistence = MagicMock()
        persistence.get_device_tokens.return_value = [f"{i}" * 64 for i in range(len(responses))]
        notifier = APNsNotifier(persistence)
        with patch("notifier_apns.APNS_ENABLED", True), \
             patch("notifier_apns.httpx.Client") as client_cls, \
             patch.object(notifier, "_get_jwt", return_value="jwt"):
            client_cls.return_value.__enter__.return_value.post.side_effect = responses
            notifier._send("t", "m")
        return persistence

    def test_bad_token_deactivated_when_others_succeed(self):
        p = self._send([_resp(200), _resp(400, "BadDeviceToken")])
        p.mark_token_inactive.assert_called_once_with("1" * 64)

    def test_not_for_topic_deactivated_when_others_succeed(self):
        p = self._send([_resp(400, "DeviceTokenNotForTopic"), _resp(200)])
        p.mark_token_inactive.assert_called_once_with("0" * 64)

    def test_all_rejected_means_config_error_not_deactivated(self):
        p = self._send([_resp(400, "BadDeviceToken"), _resp(400, "BadDeviceToken")])
        p.mark_token_inactive.assert_not_called()

    def test_other_400_reasons_left_alone(self):
        p = self._send([_resp(200), _resp(400, "PayloadTooLarge")])
        p.mark_token_inactive.assert_not_called()

    def test_410_still_deactivated(self):
        p = self._send([_resp(410, "Unregistered")])
        p.mark_token_inactive.assert_called_once()


class TestRetryKeepsUpdatedAt:

    @patch("persistence_supabase.db")
    def test_dirty_retry_keeps_original_updated_at(self, mock_db):
        from persistence_supabase import SupabasePersistence

        data = TransferSwitchData()
        data.normal_voltage, data.emergency_voltage = 0.0, 240.0
        mock_db.upsert.side_effect = [False, True]
        p = SupabasePersistence()
        p.publish_state_change(State.NORMAL, State.OUTAGE, data, 60)
        original = mock_db.upsert.call_args_list[0].args[1]["updated_at"]
        p.retry_pending_status()
        assert mock_db.upsert.call_args_list[1].args[1]["updated_at"] == original


class TestReviewFixes:
    """Fixes from the PR #12 review."""

    def test_launchd_redirect_into_log_file_is_detected(self, tmp_path):
        from host_hygiene import redirected_into
        path = tmp_path / "genstat.log"
        with open(path, "a") as same, open(tmp_path / "other.log", "a") as other:
            assert redirected_into(str(path), streams=[other, same]) is True
            assert redirected_into(str(path), streams=[other]) is False

    def test_missing_log_file_is_not_a_redirect(self, tmp_path):
        from host_hygiene import redirected_into
        assert redirected_into(str(tmp_path / "nope.log")) is False

    def test_monitor_secrets_conf_is_checked(self):
        import inspect
        import generator_monitor
        assert '"monitor_secrets.conf"' in inspect.getsource(generator_monitor.main)

    def test_header_says_once_a_minute(self):
        import generator_monitor
        assert "30 seconds" not in generator_monitor.__doc__
        assert "once a minute" in generator_monitor.__doc__


class TestRejectedTokensAfterMerge:
    """#2 + #6: a rejected token only stops blocking an alert once another
    device has it; if every device rejects it, the alert stays queued."""

    def _send(self, responses, delivered_to):
        from unittest.mock import MagicMock, patch
        notifier = APNsNotifier(MagicMock())
        notifier._persistence.get_device_tokens.return_value = ["a" * 64, "b" * 64][:len(responses)]
        with patch("notifier_apns.APNS_ENABLED", True), \
             patch("notifier_apns.httpx.Client") as client_cls, \
             patch.object(notifier, "_get_jwt", return_value="jwt"):
            client_cls.return_value.__enter__.return_value.post.side_effect = responses
            return notifier, notifier._send("t", "m", delivered_to=delivered_to)

    def test_all_rejected_stays_queued(self):
        notifier, ok = self._send([_resp(400, "BadDeviceToken"), _resp(400, "BadDeviceToken")], set())
        assert ok is False
        notifier._persistence.mark_token_inactive.assert_not_called()

    def test_rejected_after_earlier_delivery_is_done(self):
        # phone a got it on an earlier attempt; b is now rejected as bad.
        from unittest.mock import MagicMock, patch
        notifier = APNsNotifier(MagicMock())
        notifier._persistence.get_device_tokens.return_value = ["a" * 64, "b" * 64]
        with patch("notifier_apns.APNS_ENABLED", True), \
             patch("notifier_apns.httpx.Client") as client_cls, \
             patch.object(notifier, "_get_jwt", return_value="jwt"):
            client_cls.return_value.__enter__.return_value.post.side_effect = [_resp(400, "BadDeviceToken")]
            assert notifier._send("t", "m", delivered_to={"a" * 64}) is True
        notifier._persistence.mark_token_inactive.assert_called_once_with("b" * 64)
