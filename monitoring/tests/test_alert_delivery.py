"""Tests for reliable state-change alerts (#2): queue, retry, crash safety."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from alert_queue import PendingAlerts, item_data
from generator_monitor import deliver_pending_alerts, on_state_change
from interfaces import State, TransferSwitchData

T0 = datetime(2026, 12, 12, 20, 0, tzinfo=timezone.utc)


def _data(normal_v=0.0, emergency_v=240.0):
    data = TransferSwitchData()
    data.normal_voltage = normal_v
    data.emergency_voltage = emergency_v
    return data


class FakeNotifier:
    """Stands in for APNsNotifier: returns the queued results in order."""

    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def notify_state_change(self, old, new, data, occurred_at=None, delivered_to=None):
        self.calls.append((old, new, data.emergency_voltage, occurred_at))
        result = self.results.pop(0) if self.results else True
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture
def queue_path(tmp_path):
    return str(tmp_path / "pending_alerts.json")


class TestPendingAlerts:

    def test_saved_before_delivery(self, queue_path):
        queue = PendingAlerts(queue_path)
        queue.add("FakeNotifier", State.NORMAL, State.OUTAGE, _data(), T0)
        with open(queue_path) as f:
            assert json.load(f)[0]["new_state"] == "outage"

    def test_survives_restart(self, queue_path):
        PendingAlerts(queue_path).add("FakeNotifier", State.NORMAL, State.OUTAGE, _data(), T0)
        reloaded = PendingAlerts(queue_path)
        assert len(reloaded) == 1
        item = reloaded.due(T0)[0]
        assert item_data(item).emergency_voltage == 240.0

    def test_backoff_doubles_up_to_15_minutes(self, queue_path):
        queue = PendingAlerts(queue_path)
        item = queue.add("FakeNotifier", State.NORMAL, State.OUTAGE, _data(), T0)
        delays = []
        now = T0
        for _ in range(6):
            queue.failed(item, now)
            nxt = datetime.fromisoformat(item["next_attempt_at"])
            delays.append(int((nxt - now).total_seconds() // 60))
            now = nxt
        assert delays == [1, 2, 4, 8, 15, 15]

    def test_not_due_before_next_attempt(self, queue_path):
        queue = PendingAlerts(queue_path)
        item = queue.add("FakeNotifier", State.NORMAL, State.OUTAGE, _data(), T0)
        queue.failed(item, T0)
        assert queue.due(T0 + timedelta(seconds=30)) == []
        assert queue.due(T0 + timedelta(minutes=1)) == [item]

    def test_expired_alert_dropped(self, queue_path):
        queue = PendingAlerts(queue_path, max_age_hours=24)
        queue.add("FakeNotifier", State.NORMAL, State.OUTAGE, _data(), T0)
        assert queue.due(T0 + timedelta(hours=25)) == []
        assert len(PendingAlerts(queue_path)) == 0

    def test_unreadable_file_ignored(self, queue_path):
        with open(queue_path, "w") as f:
            f.write("{nope")
        assert len(PendingAlerts(queue_path)) == 0


class TestOnStateChangeWithQueue:

    def test_delivered_alert_is_removed(self, queue_path):
        queue = PendingAlerts(queue_path)
        notifier = FakeNotifier(True)
        on_state_change(State.NORMAL, State.OUTAGE, _data(), 60, MagicMock(), [notifier], queue)
        assert len(queue) == 0
        assert notifier.calls[0][:2] == (State.NORMAL, State.OUTAGE)

    def test_failed_alert_is_retried_until_delivered(self, queue_path):
        queue = PendingAlerts(queue_path)
        notifier = FakeNotifier(False, False, True)
        on_state_change(State.NORMAL, State.OUTAGE, _data(), 60, MagicMock(), [notifier], queue)
        assert len(queue) == 1

        later = datetime.now(timezone.utc) + timedelta(minutes=1, seconds=1)
        deliver_pending_alerts(queue, [notifier], later)
        assert len(queue) == 1
        deliver_pending_alerts(queue, [notifier], later + timedelta(minutes=2, seconds=1))
        assert len(queue) == 0
        assert len(notifier.calls) == 3
        assert notifier.calls[-1][3] is not None  # retries pass the original time

    def test_notifier_exception_does_not_crash_and_is_retried(self, queue_path):
        queue = PendingAlerts(queue_path)
        notifier = FakeNotifier(OSError("AuthKey missing"))
        persistence = MagicMock()
        on_state_change(State.NORMAL, State.CRITICAL, _data(0, 0), 60, persistence, [notifier], queue)
        persistence.publish_state_change.assert_called_once()
        assert len(queue) == 1

    def test_crash_after_state_saved_alert_sent_after_restart(self, queue_path):
        """State saved, process dies mid-send: the restarted monitor still sends it (#2)."""
        queue = PendingAlerts(queue_path)
        queue.add("FakeNotifier", State.NORMAL, State.OUTAGE, _data(), T0)
        # (process exits here, before delivery)
        restarted = PendingAlerts(queue_path)
        notifier = FakeNotifier(True)
        deliver_pending_alerts(restarted, [notifier], T0 + timedelta(minutes=5))
        assert notifier.calls[0][:2] == (State.NORMAL, State.OUTAGE)
        assert len(PendingAlerts(queue_path)) == 0

    def test_each_notifier_retried_separately(self, queue_path):
        class OtherNotifier(FakeNotifier):
            pass

        queue = PendingAlerts(queue_path)
        ok, failing = FakeNotifier(True), OtherNotifier(False, True)
        on_state_change(State.NORMAL, State.OUTAGE, _data(), 60, MagicMock(), [ok, failing], queue)
        deliver_pending_alerts(queue, [ok, failing], datetime.now(timezone.utc) + timedelta(minutes=2))
        assert len(ok.calls) == 1
        assert len(failing.calls) == 2
        assert len(queue) == 0

    def test_without_queue_exceptions_are_caught(self):
        notifier = FakeNotifier(RuntimeError("boom"))
        on_state_change(State.NORMAL, State.OUTAGE, _data(), 60, MagicMock(), [notifier])
        assert len(notifier.calls) == 1


class TestEventRetry:

    @patch("persistence_supabase.db")
    def test_failed_event_insert_is_retried_with_original_time(self, mock_db):
        from persistence_supabase import SupabasePersistence

        mock_db.post.side_effect = [False, True]
        mock_db.upsert.return_value = True
        mock_db.get.return_value = []
        persistence = SupabasePersistence()
        persistence.publish_state_change(State.NORMAL, State.OUTAGE, _data(), 60)
        first = mock_db.post.call_args_list[0].args[1]

        persistence.retry_pending_status()
        retried = mock_db.post.call_args_list[1].args[1]
        assert retried == first
        assert "created_at" in retried
        persistence.retry_pending_status()
        assert mock_db.post.call_count == 2

    @patch("persistence_supabase.db")
    def test_retries_stop_at_first_failure_and_keep_order(self, mock_db):
        from persistence_supabase import SupabasePersistence

        mock_db.post.return_value = False
        mock_db.upsert.return_value = True
        mock_db.get.return_value = []
        persistence = SupabasePersistence()
        persistence.publish_state_change(State.NORMAL, State.OUTAGE, _data(), 60)
        persistence.publish_state_change(State.OUTAGE, State.NORMAL, _data(222, 0), 60)
        mock_db.post.reset_mock()
        mock_db.post.side_effect = [True, False]
        persistence.retry_pending_status()
        assert mock_db.post.call_args_list[0].args[1]["new_state"] == "outage"
        assert [e["new_state"] for e in persistence._pending_events] == ["normal"]

    @patch("persistence_supabase.db")
    def test_queue_is_bounded(self, mock_db):
        from persistence_supabase import SupabasePersistence

        mock_db.post.return_value = False
        mock_db.upsert.return_value = True
        mock_db.get.return_value = []
        persistence = SupabasePersistence()
        for _ in range(SupabasePersistence.MAX_PENDING_EVENTS + 5):
            persistence.publish_state_change(State.NORMAL, State.OUTAGE, _data(), 60)
        assert len(persistence._pending_events) == SupabasePersistence.MAX_PENDING_EVENTS


class PerPhoneNotifier:
    """Reaches only the phones listed for each attempt, like APNs would."""

    def __init__(self, phones, reachable_per_attempt):
        self.phones = phones
        self.reachable = list(reachable_per_attempt)
        self.sent = []  # (new_state, phone)

    def notify_state_change(self, old, new, data, occurred_at=None, delivered_to=None):
        reachable = self.reachable.pop(0) if self.reachable else set(self.phones)
        for phone in self.phones:
            if phone in delivered_to:
                continue
            if phone in reachable:
                delivered_to.add(phone)
                self.sent.append((new, phone))
        return all(p in delivered_to for p in self.phones)


class TestReviewFixes:
    """Fixes from the PR #9 review."""

    def test_older_alert_goes_first_and_newer_waits_behind_it(self, queue_path):
        queue = PendingAlerts(queue_path)
        notifier = FakeNotifier(False, True, True)
        with patch("generator_monitor.datetime") as dt:
            dt.fromisoformat = datetime.fromisoformat
            dt.now.return_value = T0
            on_state_change(State.NORMAL, State.OUTAGE, _data(), 0, MagicMock(), [notifier], queue)
            # Power comes back 30 s later, while the outage alert is still in backoff.
            dt.now.return_value = T0 + timedelta(seconds=30)
            on_state_change(State.OUTAGE, State.NORMAL, _data(222.0, 0.0), 30, MagicMock(), [notifier], queue)
        sent = [c[1] for c in notifier.calls]
        assert sent == [State.OUTAGE, State.OUTAGE, State.NORMAL]
        assert len(queue) == 0

    def test_newer_alert_not_sent_while_older_one_fails(self, queue_path):
        queue = PendingAlerts(queue_path)
        queue.add("FakeNotifier", State.NORMAL, State.OUTAGE, _data(), T0)
        queue.add("FakeNotifier", State.OUTAGE, State.NORMAL, _data(), T0 + timedelta(seconds=5))
        notifier = FakeNotifier(False)
        deliver_pending_alerts(queue, [notifier], T0 + timedelta(seconds=5))
        assert [c[1] for c in notifier.calls] == [State.OUTAGE]
        # Both now share the older one's backoff.
        assert queue.due(T0 + timedelta(seconds=30)) == []
        assert len(queue.due(T0 + timedelta(minutes=2))) == 2

    def test_partial_delivery_retries_only_missing_phone(self, queue_path):
        queue = PendingAlerts(queue_path)
        notifier = PerPhoneNotifier(["phone_a", "phone_b"], [{"phone_a"}, {"phone_b"}])
        queue.add("PerPhoneNotifier", State.NORMAL, State.OUTAGE, _data(), T0)
        deliver_pending_alerts(queue, [notifier], T0)
        assert len(queue) == 1  # phone_b still missing
        # Survives a restart with the per-phone record intact.
        queue = PendingAlerts(queue_path)
        deliver_pending_alerts(queue, [notifier], T0 + timedelta(minutes=1))
        assert notifier.sent == [(State.OUTAGE, "phone_a"), (State.OUTAGE, "phone_b")]
        assert len(queue) == 0

    def test_old_queue_file_without_delivered_to_still_loads(self, queue_path):
        with open(queue_path, "w") as f:
            json.dump([{
                "notifier": "FakeNotifier", "old_state": "normal", "new_state": "outage",
                "utility_voltage": 0.0, "generator_voltage": 240.0,
                "occurred_at": T0.isoformat(), "attempts": 0, "next_attempt_at": T0.isoformat(),
            }], f)
        queue = PendingAlerts(queue_path)
        deliver_pending_alerts(queue, [FakeNotifier(True)], T0)
        assert len(queue) == 0
