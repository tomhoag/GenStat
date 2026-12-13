"""Tests for persistence_supabase.py — Supabase persistence backend."""

from unittest.mock import patch, MagicMock
import pytest

from interfaces import State, TransferSwitchData
from persistence_supabase import SupabasePersistence


def _make_data(normal_v=222.0, emergency_v=0.0, position="normal"):
    data = TransferSwitchData()
    data.normal_voltage = normal_v
    data.emergency_voltage = emergency_v
    data.position = position
    return data


class TestPublishStateChange:

    @patch("persistence_supabase.db")
    def test_inserts_event(self, mock_db):
        mock_db.upsert.return_value = True
        p = SupabasePersistence()
        data = _make_data()

        p.publish_state_change(State.UNKNOWN, State.NORMAL, data, 60)

        mock_db.post.assert_called_once()
        event = mock_db.post.call_args[0][1]
        assert event["previous_state"] == "unknown"
        assert event["new_state"] == "normal"
        assert event["utility_voltage"] == 222.0
        assert event["generator_voltage"] == 0.0
        assert event["duration_seconds"] == 60

    @patch("persistence_supabase.db")
    def test_upserts_status(self, mock_db):
        mock_db.upsert.return_value = True
        p = SupabasePersistence()
        data = _make_data()

        p.publish_state_change(State.UNKNOWN, State.NORMAL, data, 60)

        mock_db.upsert.assert_called_once()
        status = mock_db.upsert.call_args[0][1]
        assert status["id"] == 1
        assert status["current_state"] == "normal"
        assert status["utility_voltage"] == 222.0

    @patch("persistence_supabase.db")
    def test_sets_last_exercise_on_weekly_test(self, mock_db):
        mock_db.upsert.return_value = True
        p = SupabasePersistence()
        data = _make_data(222, 240)

        p.publish_state_change(State.NORMAL, State.WEEKLY_TEST, data, 0)

        status = mock_db.upsert.call_args[0][1]
        assert "last_exercise_at" in status

    @patch("persistence_supabase.db")
    def test_sets_last_outage_on_outage(self, mock_db):
        mock_db.upsert.return_value = True
        p = SupabasePersistence()
        data = _make_data(0, 240, "emergency")

        p.publish_state_change(State.NORMAL, State.OUTAGE, data, 0)

        status = mock_db.upsert.call_args[0][1]
        assert "last_outage_at" in status

    @patch("persistence_supabase.db")
    def test_records_outage_duration_on_recovery(self, mock_db):
        mock_db.upsert.return_value = True
        p = SupabasePersistence()
        data = _make_data()

        p.publish_state_change(State.OUTAGE, State.NORMAL, data, 3600)

        status = mock_db.upsert.call_args[0][1]
        assert status["last_outage_duration_seconds"] == 3600
        assert status["exercise_schedule_check_needed"] is True

    @patch("persistence_supabase.db")
    def test_does_not_record_outage_duration_on_test_transition(self, mock_db):
        """Transitioning from OUTAGE to WEEKLY_TEST should not set outage duration."""
        mock_db.upsert.return_value = True
        mock_db.get.return_value = [{"generator_runtime_hours": 10.0, "generator_exercise_hours": 5.0}]
        p = SupabasePersistence()
        data = _make_data(222, 240)

        p.publish_state_change(State.OUTAGE, State.WEEKLY_TEST, data, 1800)

        status = mock_db.upsert.call_args[0][1]
        assert "last_outage_duration_seconds" not in status

    @patch("persistence_supabase.db")
    def test_accumulates_runtime_hours_from_outage(self, mock_db):
        mock_db.upsert.return_value = True
        mock_db.get.return_value = [
            {"generator_runtime_hours": 10.0, "generator_exercise_hours": 5.0}
        ]
        p = SupabasePersistence()
        data = _make_data()

        p.publish_state_change(State.OUTAGE, State.NORMAL, data, 3600)

        status = mock_db.upsert.call_args[0][1]
        assert status["generator_runtime_hours"] == 11.0
        assert "generator_exercise_hours" not in status

    @patch("persistence_supabase.db")
    def test_accumulates_both_hours_from_weekly_test(self, mock_db):
        mock_db.upsert.return_value = True
        mock_db.get.return_value = [
            {"generator_runtime_hours": 10.0, "generator_exercise_hours": 5.0}
        ]
        p = SupabasePersistence()
        data = _make_data()

        p.publish_state_change(State.WEEKLY_TEST, State.NORMAL, data, 1800)

        status = mock_db.upsert.call_args[0][1]
        assert status["generator_runtime_hours"] == 10.5
        assert status["generator_exercise_hours"] == 5.5

    @patch("persistence_supabase.db")
    def test_does_not_accumulate_hours_from_normal(self, mock_db):
        mock_db.upsert.return_value = True
        p = SupabasePersistence()
        data = _make_data(0, 240, "emergency")

        p.publish_state_change(State.NORMAL, State.OUTAGE, data, 7200)

        status = mock_db.upsert.call_args[0][1]
        assert "generator_runtime_hours" not in status


class TestDirtyRetry:

    @patch("persistence_supabase.db")
    def test_marks_dirty_on_upsert_failure(self, mock_db):
        mock_db.upsert.return_value = False
        p = SupabasePersistence()
        data = _make_data()

        p.publish_state_change(State.UNKNOWN, State.NORMAL, data, 0)

        assert p._status_dirty is True
        assert p._pending_status is not None

    @patch("persistence_supabase.db")
    def test_retry_succeeds_clears_dirty(self, mock_db):
        mock_db.upsert.side_effect = [False, True]
        p = SupabasePersistence()
        data = _make_data()

        p.publish_state_change(State.UNKNOWN, State.NORMAL, data, 0)
        assert p._status_dirty is True

        p.retry_pending_status()
        assert p._status_dirty is False
        assert p._pending_status is None

    @patch("persistence_supabase.db")
    def test_retry_noop_when_not_dirty(self, mock_db):
        p = SupabasePersistence()
        p.retry_pending_status()
        mock_db.upsert.assert_not_called()

    @patch("persistence_supabase.db")
    def test_retry_still_dirty_on_repeated_failure(self, mock_db):
        mock_db.upsert.return_value = False
        p = SupabasePersistence()
        data = _make_data()

        p.publish_state_change(State.UNKNOWN, State.NORMAL, data, 0)
        p.retry_pending_status()

        assert p._status_dirty is True


class TestGetCurrentState:

    @patch("persistence_supabase.db")
    def test_returns_state_and_timestamp(self, mock_db):
        mock_db.get.return_value = [
            {"current_state": "normal", "updated_at": "2026-03-28T12:00:00+00:00"}
        ]
        p = SupabasePersistence()
        state, updated_at = p.get_current_state()
        assert state == "normal"
        assert updated_at == "2026-03-28T12:00:00+00:00"

    @patch("persistence_supabase.db")
    def test_returns_none_when_no_rows(self, mock_db):
        mock_db.get.return_value = None
        p = SupabasePersistence()
        state, updated_at = p.get_current_state()
        assert state is None
        assert updated_at is None

    @patch("persistence_supabase.db")
    def test_returns_none_when_empty_list(self, mock_db):
        mock_db.get.return_value = []
        p = SupabasePersistence()
        state, updated_at = p.get_current_state()
        assert state is None
        assert updated_at is None


class TestGetCurrentRuntimeHours:

    @patch("persistence_supabase.db")
    def test_returns_values_from_db(self, mock_db):
        mock_db.get.return_value = [
            {"generator_runtime_hours": 42.5, "generator_exercise_hours": 10.25}
        ]
        p = SupabasePersistence()
        runtime, exercise = p._get_current_runtime_hours()
        assert runtime == 42.5
        assert exercise == 10.25

    @patch("persistence_supabase.db")
    def test_returns_none_when_fetch_fails(self, mock_db):
        """A failed fetch must not look like real zero totals (#4)."""
        mock_db.get.return_value = None
        p = SupabasePersistence()
        assert p._get_current_runtime_hours() is None

    @patch("persistence_supabase.db")
    def test_returns_zeros_when_no_rows(self, mock_db):
        mock_db.get.return_value = []
        p = SupabasePersistence()
        runtime, exercise = p._get_current_runtime_hours()
        assert runtime == 0.0
        assert exercise == 0.0

    @patch("persistence_supabase.db")
    def test_returns_zeros_when_null_values(self, mock_db):
        mock_db.get.return_value = [
            {"generator_runtime_hours": None, "generator_exercise_hours": None}
        ]
        p = SupabasePersistence()
        runtime, exercise = p._get_current_runtime_hours()
        assert runtime == 0.0
        assert exercise == 0.0


class TestRuntimeHoursNotReset:
    """A failed read or write must not overwrite or lose the totals (#4)."""

    TOTALS = [{"generator_runtime_hours": 100.0, "generator_exercise_hours": 20.0}]

    @patch("persistence_supabase.db")
    def test_failed_read_does_not_overwrite_totals(self, mock_db):
        mock_db.get.return_value = None
        mock_db.upsert.return_value = True
        p = SupabasePersistence()
        p.publish_state_change(State.OUTAGE, State.NORMAL, _make_data(), 1800)
        status = mock_db.upsert.call_args[0][1]
        assert "generator_runtime_hours" not in status
        assert "generator_exercise_hours" not in status
        assert status["current_state"] == "normal"

    @patch("persistence_supabase.db")
    def test_pending_hours_added_on_next_poll(self, mock_db):
        mock_db.get.return_value = None
        mock_db.upsert.return_value = True
        p = SupabasePersistence()
        p.publish_state_change(State.WEEKLY_TEST, State.NORMAL, _make_data(), 1800)

        mock_db.get.return_value = self.TOTALS
        p.retry_pending_status()
        written = mock_db.upsert.call_args[0][1]
        assert written == {"id": 1, "generator_runtime_hours": 100.5, "generator_exercise_hours": 20.5}

        mock_db.upsert.reset_mock()
        p.retry_pending_status()
        mock_db.upsert.assert_not_called()

    @patch("persistence_supabase.db")
    def test_pending_hours_join_next_run(self, mock_db):
        mock_db.get.return_value = None
        mock_db.upsert.return_value = True
        p = SupabasePersistence()
        p.publish_state_change(State.OUTAGE, State.NORMAL, _make_data(), 3600)

        mock_db.get.return_value = self.TOTALS
        p.publish_state_change(State.WEEKLY_TEST, State.NORMAL, _make_data(), 1800)
        status = mock_db.upsert.call_args[0][1]
        assert status["generator_runtime_hours"] == 101.5
        assert status["generator_exercise_hours"] == 20.5

    @patch("persistence_supabase.db")
    def test_pending_hours_survive_restart(self, mock_db, tmp_path):
        path = str(tmp_path / "hours.json")
        mock_db.get.return_value = None
        mock_db.upsert.return_value = True
        SupabasePersistence(path).publish_state_change(State.OUTAGE, State.NORMAL, _make_data(), 3600)

        restarted = SupabasePersistence(path)
        mock_db.get.return_value = self.TOTALS
        restarted.retry_pending_status()
        assert mock_db.upsert.call_args[0][1]["generator_runtime_hours"] == 101.0

    @patch("persistence_supabase.db")
    def test_failed_write_keeps_hours_without_double_counting(self, mock_db):
        mock_db.get.return_value = self.TOTALS
        mock_db.upsert.return_value = False
        p = SupabasePersistence()
        p.publish_state_change(State.OUTAGE, State.NORMAL, _make_data(), 3600)
        assert p._pending_hours["runtime"] == 1.0

        mock_db.upsert.return_value = True
        p.retry_pending_status()   # dirty status (with 101.0) written, pending cleared
        assert mock_db.upsert.call_args[0][1]["generator_runtime_hours"] == 101.0
        mock_db.upsert.reset_mock()
        p.retry_pending_status()
        mock_db.upsert.assert_not_called()

    @patch("persistence_supabase.db")
    def test_pending_file_removed_once_written(self, mock_db, tmp_path):
        import os
        path = str(tmp_path / "hours.json")
        mock_db.get.return_value = None
        mock_db.upsert.return_value = True
        p = SupabasePersistence(path)
        p.publish_state_change(State.OUTAGE, State.NORMAL, _make_data(), 3600)
        assert os.path.exists(path)
        mock_db.get.return_value = self.TOTALS
        p.retry_pending_status()
        assert not os.path.exists(path)
