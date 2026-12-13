"""Tests for the overdue-exercise reminder and its wiring into the monitor."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from exercise_reminder import ExerciseReminder, parse_timestamp
from generator_monitor import check_exercise_reminder, load_last_exercise

EST = timezone(timedelta(hours=-5))


def _local(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=EST)


@pytest.fixture
def state_path(tmp_path):
    return str(tmp_path / "exercise_reminder_state.json")


def _reminder(state_path, last_exercise=None):
    reminder = ExerciseReminder(state_path, threshold_days=7, send_hour=10)
    if last_exercise is not None:
        reminder.record_exercise(last_exercise)
    return reminder


class TestDue:

    def test_not_due_at_exactly_seven_days(self, state_path):
        reminder = _reminder(state_path, _local(1, 9))
        assert reminder.due(_local(8, 11)) is None

    def test_weekly_exercise_running_late_is_not_overdue(self, state_path):
        # Last week's exercise was seen at 10:00:35; this week's starts at 10:00:50.
        reminder = _reminder(state_path, _local(1, 10).replace(second=35))
        assert reminder.due(_local(8, 10).replace(second=40)) is None

    def test_due_after_eight_whole_days(self, state_path):
        reminder = _reminder(state_path, _local(1, 9))
        assert reminder.due(_local(9, 10)) == 8

    def test_waits_for_send_hour(self, state_path):
        reminder = _reminder(state_path, _local(1, 9))
        assert reminder.due(_local(10, 9, 59)) is None
        assert reminder.due(_local(10, 10)) == 9

    def test_catches_up_later_in_the_day(self, state_path):
        reminder = _reminder(state_path, _local(1, 9))
        assert reminder.due(_local(10, 18)) == 9

    def test_no_reminder_when_never_exercised(self, state_path):
        reminder = _reminder(state_path)
        assert reminder.due(_local(20, 12)) is None

    def test_days_counted_across_timezones(self, state_path):
        reminder = _reminder(state_path, datetime(2026, 12, 1, 14, tzinfo=timezone.utc))
        assert reminder.due(_local(9, 10)) == 8


class TestOncePerDay:

    def test_not_resent_same_day(self, state_path):
        reminder = _reminder(state_path, _local(1, 9))
        reminder.mark_sent(_local(10, 10))
        assert reminder.due(_local(10, 15)) is None

    def test_sent_again_next_day_with_new_count(self, state_path):
        reminder = _reminder(state_path, _local(1, 9))
        reminder.mark_sent(_local(10, 10))
        assert reminder.due(_local(11, 10)) == 10

    def test_restart_does_not_resend(self, state_path):
        _reminder(state_path, _local(1, 9)).mark_sent(_local(10, 10))
        restarted = _reminder(state_path, _local(1, 9))
        assert restarted.due(_local(10, 16)) is None
        assert restarted.due(_local(11, 10)) == 10

    def test_failed_send_retries_after_an_hour(self, state_path):
        reminder = _reminder(state_path, _local(1, 9))
        reminder.mark_failed(_local(10, 10))
        assert reminder.due(_local(10, 10, 30)) is None
        assert reminder.due(_local(10, 11)) == 9

    def test_unreadable_state_file_is_ignored(self, state_path):
        with open(state_path, "w") as f:
            f.write("not json")
        reminder = _reminder(state_path, _local(1, 9))
        assert reminder.due(_local(10, 10)) == 9


class TestStopsAfterExercise:

    def test_new_exercise_stops_reminders_and_clears_state(self, state_path):
        reminder = _reminder(state_path, _local(1, 9))
        reminder.mark_sent(_local(10, 10))
        reminder.record_exercise(_local(10, 12))
        assert reminder.due(_local(11, 10)) is None
        with open(state_path) as f:
            assert json.load(f) == {}

    def test_same_exercise_reloaded_keeps_state(self, state_path):
        _reminder(state_path, _local(1, 9)).mark_sent(_local(10, 10))
        restarted = _reminder(state_path, _local(1, 9))
        with open(state_path) as f:
            assert json.load(f)["last_sent_date"] == "2026-12-10"
        assert restarted.due(_local(10, 11)) is None

    def test_older_exercise_is_ignored(self, state_path):
        reminder = _reminder(state_path, _local(5, 9))
        reminder.record_exercise(_local(1, 9))
        assert reminder.last_exercise_at == _local(5, 9)

    def test_naive_datetime_rejected(self, state_path):
        with pytest.raises(ValueError):
            _reminder(state_path).record_exercise(datetime(2026, 12, 1))


class TestParseTimestamp:

    @pytest.mark.parametrize("text", [
        "2026-12-05T15:00:12+00:00",
        "2026-12-05T15:00:12.34567+00:00",
        "2026-12-05T15:00:12.123456789Z",
        "2026-12-05 15:00:12+00",
    ])
    def test_supabase_formats(self, text):
        dt = parse_timestamp(text)
        assert dt is not None
        assert dt.replace(microsecond=0) == datetime(2026, 12, 5, 15, 0, 12, tzinfo=timezone.utc)

    @pytest.mark.parametrize("text", [None, "", "garbage", "2026-12-05T15:00:12"])
    def test_rejects_missing_bad_or_naive(self, text):
        assert parse_timestamp(text) is None


class TestMonitorWiring:

    def test_load_last_exercise_from_persistence(self, state_path):
        persistence = MagicMock()
        persistence.get_last_exercise_at.return_value = "2026-12-01T14:00:00.5+00:00"
        reminder = _reminder(state_path)
        load_last_exercise(reminder, persistence)
        assert reminder.last_exercise_at == datetime(2026, 12, 1, 14, 0, 0, 500000, tzinfo=timezone.utc)

    def test_sends_and_marks_sent(self, state_path):
        reminder = _reminder(state_path, _local(1, 9))
        notifier = MagicMock()
        notifier.notify_exercise_overdue.return_value = True
        check_exercise_reminder(reminder, MagicMock(), [notifier], _local(10, 10))
        check_exercise_reminder(reminder, MagicMock(), [notifier], _local(10, 10, 1))
        notifier.notify_exercise_overdue.assert_called_once_with(9, delivered_to=set())

    def test_failed_delivery_is_retried_later(self, state_path):
        reminder = _reminder(state_path, _local(1, 9))
        notifier = MagicMock()
        notifier.notify_exercise_overdue.side_effect = [False, True]
        check_exercise_reminder(reminder, MagicMock(), [notifier], _local(10, 10))
        check_exercise_reminder(reminder, MagicMock(), [notifier], _local(10, 10, 30))
        check_exercise_reminder(reminder, MagicMock(), [notifier], _local(10, 11))
        assert notifier.notify_exercise_overdue.call_count == 2

    def test_unknown_last_exercise_is_looked_up_hourly(self, state_path):
        reminder = _reminder(state_path)
        persistence = MagicMock()
        persistence.get_last_exercise_at.return_value = None
        notifier = MagicMock()
        check_exercise_reminder(reminder, persistence, [notifier], _local(10, 10))
        check_exercise_reminder(reminder, persistence, [notifier], _local(10, 10, 30))
        assert persistence.get_last_exercise_at.call_count == 1

        persistence.get_last_exercise_at.return_value = "2026-12-01T14:00:00+00:00"
        notifier.notify_exercise_overdue.return_value = True
        check_exercise_reminder(reminder, persistence, [notifier], _local(10, 11))
        notifier.notify_exercise_overdue.assert_called_once_with(9, delivered_to=set())


class TestReminderPartialDelivery:
    """PR #9 review: an hourly retry goes only to phones still missing it."""

    def test_retry_reuses_todays_delivered_set(self, state_path):
        reminder = _reminder(state_path, _local(1, 9))
        seen = []

        def fake(days, delivered_to):
            seen.append(set(delivered_to))
            if not delivered_to:
                delivered_to.add("phone_a")
                return False
            delivered_to.add("phone_b")
            return True

        notifier = MagicMock()
        notifier.notify_exercise_overdue.side_effect = fake
        check_exercise_reminder(reminder, MagicMock(), [notifier], _local(10, 10))
        check_exercise_reminder(reminder, MagicMock(), [notifier], _local(10, 11, 1))
        assert seen == [set(), {"phone_a"}]

    def test_new_day_starts_fresh(self, state_path):
        reminder = _reminder(state_path, _local(1, 9))
        reminder.delivered_tokens(_local(10, 10)).add("phone_a")
        assert reminder.delivered_tokens(_local(11, 10)) == set()
