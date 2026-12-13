"""Tests for serial port recovery and stale-alert bookkeeping (#5)."""

import os
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
import serial

from generator_monitor import handle_recovered, handle_stale
from stale_alert import StaleAlertState
from transfer_switch import KohlerRDTReader

T0 = datetime(2026, 12, 12, 22, 0, tzinfo=timezone.utc)
BLOCK = ["Code Version B1.07", "Normal Voltage      222", "Emergency Voltage   0", "Normal Position"]


def _port(lines, then_fail=False):
    """A fake serial port: the lines, a quiet gap, then (optionally) an error."""
    port = MagicMock()
    reads = [l.encode() + b"\r\n" for l in lines] + [b""]
    def readline():
        if reads:
            return reads.pop(0)
        if then_fail:
            raise serial.SerialException("device reports readiness to read but returned no data")
        return b""
    port.readline.side_effect = readline
    return port


def _failing_port():
    port = MagicMock()
    port.readline.side_effect = serial.SerialException("device disconnected")
    return port


class TestKohlerRDTReaderRecovery:

    @patch("transfer_switch.serial.Serial", side_effect=serial.SerialException("no such file"))
    def test_missing_port_at_startup_does_not_raise(self, mock_serial):
        reader = KohlerRDTReader(port="/dev/missing")
        assert reader.read_status() is None
        assert mock_serial.call_count == 2  # once at startup, once on the read

    @patch("transfer_switch.serial.Serial")
    def test_port_appearing_later_is_used(self, mock_serial):
        mock_serial.side_effect = [serial.SerialException("not yet"), _port(BLOCK)]
        reader = KohlerRDTReader(port="/dev/cu.usbserial-X")
        data = reader.read_status()
        assert data is not None and data.normal_voltage == 222

    @patch("transfer_switch.serial.Serial")
    def test_failed_read_closes_and_reopens(self, mock_serial):
        first, second = _failing_port(), _port(BLOCK)
        mock_serial.side_effect = [first, second]
        reader = KohlerRDTReader(port="/dev/cu.usbserial-X")

        assert reader.read_status() is None
        first.close.assert_called_once()
        data = reader.read_status()
        assert data is not None
        assert mock_serial.call_count == 2
        second.readline.assert_called()

    @patch("transfer_switch.serial.Serial")
    def test_reopen_gets_a_fresh_block_reader(self, mock_serial):
        """Merge of #8 and #11: after a reopen, reads go to the new port and a
        header line held over from the old port is not glued onto new data."""
        # The old port delivers a block, then the next block's header, then fails.
        old = _port(BLOCK + ["Code Version OLD"], then_fail=True)
        new = _port(["Code Version B1.07", "Normal Voltage      0",
                     "Emergency Voltage   240", "Emergency Position"])
        mock_serial.side_effect = [old, new]
        reader = KohlerRDTReader(port="/dev/cu.usbserial-X")

        assert reader.read_status().normal_voltage == 222
        assert reader.read_status() is None          # old port fails, gets closed
        data = reader.read_status()                  # reopened
        assert data.emergency_voltage == 240 and data.position == "emergency"
        assert reader._blocks._ser is new
        assert reader._blocks._pending is None

    @patch("transfer_switch.serial.Serial")
    def test_close_error_is_ignored(self, mock_serial):
        port = MagicMock()
        port.close.side_effect = OSError("gone")
        mock_serial.return_value = port
        KohlerRDTReader(port="/dev/x").close()

    @patch("transfer_switch.serial.Serial", side_effect=OSError("permission denied"))
    def test_close_when_never_opened(self, _serial):
        KohlerRDTReader(port="/dev/x").close()


@pytest.fixture
def stale(tmp_path):
    return StaleAlertState(str(tmp_path / "stale_alert_state.json"), reminder_hours=6)


def _notifier(stale_result=True):
    n = MagicMock()
    n.notify_stale.return_value = stale_result
    n.notify_recovered.return_value = True
    return n


class TestStaleAlertOncePerOutage:

    def test_first_trip_alerts(self, stale):
        n = _notifier()
        handle_stale(stale, [n], 15 * 60, T0)
        n.notify_stale.assert_called_once_with(15)
        assert stale.active()

    def test_restart_does_not_repeat_within_reminder_window(self, stale, tmp_path):
        handle_stale(stale, [_notifier()], 15 * 60, T0)
        restarted = StaleAlertState(str(tmp_path / "stale_alert_state.json"), reminder_hours=6)
        n = _notifier()
        handle_stale(restarted, [n], 15 * 60, T0 + timedelta(minutes=16))
        handle_stale(restarted, [n], 15 * 60, T0 + timedelta(hours=5))
        n.notify_stale.assert_not_called()

    def test_reminder_after_window_counts_total_time_down(self, stale):
        handle_stale(stale, [_notifier()], 15 * 60, T0)
        n = _notifier()
        handle_stale(stale, [n], 15 * 60, T0 + timedelta(hours=6))
        n.notify_stale.assert_called_once_with(6 * 60 + 15)

    def test_failed_delivery_is_not_recorded(self, stale):
        handle_stale(stale, [_notifier(stale_result=False)], 15 * 60, T0)
        assert not stale.active()
        n = _notifier()
        handle_stale(stale, [n], 15 * 60, T0 + timedelta(minutes=16))
        n.notify_stale.assert_called_once()

    def test_notifier_exception_is_caught(self, stale):
        n = MagicMock()
        n.notify_stale.side_effect = RuntimeError("boom")
        handle_stale(stale, [n], 15 * 60, T0)
        assert not stale.active()


class TestRecovered:

    def test_back_online_sent_once_and_state_cleared(self, stale):
        handle_stale(stale, [_notifier()], 15 * 60, T0)
        n = _notifier()
        handle_recovered(stale, [n], T0 + timedelta(minutes=45))
        n.notify_recovered.assert_called_once_with(60)
        assert not stale.active()
        handle_recovered(stale, [n], T0 + timedelta(minutes=46))
        assert n.notify_recovered.call_count == 1

    def test_no_alert_no_back_online(self, stale):
        n = _notifier()
        handle_recovered(stale, [n], T0)
        n.notify_recovered.assert_not_called()

    def test_unreadable_state_file_ignored(self, tmp_path):
        path = tmp_path / "stale_alert_state.json"
        path.write_text("junk")
        assert not StaleAlertState(str(path)).active()


class TestStaleAlertWhenSupabaseIsDown:
    """Review fix: a failed token lookup must not count as "alert sent"."""

    def test_notify_stale_fails_when_tokens_unavailable(self):
        from unittest.mock import MagicMock, patch
        from notifier_apns import APNsNotifier
        persistence = MagicMock()
        persistence.get_device_tokens.return_value = None
        with patch("notifier_apns.APNS_ENABLED", True), \
             patch("notifier_apns.httpx.Client") as client_cls:
            assert APNsNotifier(persistence).notify_stale(20) is False
            client_cls.assert_not_called()

    def test_stale_alert_not_recorded_so_next_trip_retries(self, tmp_path):
        from unittest.mock import MagicMock
        from datetime import datetime, timezone
        from generator_monitor import handle_stale
        from stale_alert import StaleAlertState
        stale = StaleAlertState(str(tmp_path / "stale.json"))
        notifier = MagicMock()
        notifier.notify_stale.return_value = False
        now = datetime(2026, 12, 12, 20, 0, tzinfo=timezone.utc)
        handle_stale(stale, [notifier], 20 * 60, now)
        assert not stale.active()
        assert stale.should_alert(now)
