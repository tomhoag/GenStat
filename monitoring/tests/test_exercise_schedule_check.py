"""The exercise-schedule banner is cleared by the first exercise run the
monitor sees (switch exerciser flag), never by a test run (test flag)."""
from unittest.mock import MagicMock, patch

from interfaces import PersistenceBackend, State, TransferSwitchData
from generator_monitor import clear_schedule_check_on_exercise
from persistence_supabase import SupabasePersistence


def _reading(exercise=False, test=False, generator_v=239.0):
    data = TransferSwitchData()
    data.normal_voltage = 240.0
    data.emergency_voltage = generator_v
    data.position = "normal"
    data.exerciser_active = exercise
    data.test_mode_active = test
    return data


def _persistence(ok=True):
    p = MagicMock(spec=PersistenceBackend)
    p.clear_exercise_schedule_check.return_value = ok
    return p


class TestClearScheduleCheckOnExercise:

    def test_exercise_flag_clears_the_check(self):
        p = _persistence()
        assert clear_schedule_check_on_exercise(_reading(exercise=True), p, False) is True
        p.clear_exercise_schedule_check.assert_called_once()

    def test_test_flag_does_not_clear(self):
        p = _persistence()
        assert clear_schedule_check_on_exercise(_reading(test=True), p, False) is False
        p.clear_exercise_schedule_check.assert_not_called()

    def test_both_flags_do_not_clear(self):
        p = _persistence()
        assert clear_schedule_check_on_exercise(_reading(exercise=True, test=True), p, False) is False
        p.clear_exercise_schedule_check.assert_not_called()

    def test_generator_running_without_flag_does_not_clear(self):
        p = _persistence()
        assert clear_schedule_check_on_exercise(_reading(), p, False) is False
        p.clear_exercise_schedule_check.assert_not_called()

    def test_normal_reading_does_not_clear(self):
        p = _persistence()
        assert clear_schedule_check_on_exercise(_reading(generator_v=2.0), p, False) is False
        p.clear_exercise_schedule_check.assert_not_called()

    def test_writes_once_per_run(self):
        p = _persistence()
        cleared = False
        for _ in range(20):
            cleared = clear_schedule_check_on_exercise(_reading(exercise=True), p, cleared)
        assert cleared is True
        p.clear_exercise_schedule_check.assert_called_once()

    def test_failed_write_is_retried_on_next_reading(self):
        p = _persistence()
        p.clear_exercise_schedule_check.side_effect = [False, True]
        cleared = clear_schedule_check_on_exercise(_reading(exercise=True), p, False)
        assert cleared is False
        cleared = clear_schedule_check_on_exercise(_reading(exercise=True), p, cleared)
        assert cleared is True
        assert p.clear_exercise_schedule_check.call_count == 2

    def test_next_run_clears_again(self):
        p = _persistence()
        cleared = clear_schedule_check_on_exercise(_reading(exercise=True), p, False)
        cleared = clear_schedule_check_on_exercise(_reading(generator_v=2.0), p, cleared)
        assert cleared is False
        clear_schedule_check_on_exercise(_reading(exercise=True), p, cleared)
        assert p.clear_exercise_schedule_check.call_count == 2

    def test_default_backend_reports_success(self):
        class Minimal(PersistenceBackend):
            def publish_state_change(self, *a): pass
            def get_device_tokens(self, category=None): return []
            def mark_token_inactive(self, token): pass
        assert Minimal().clear_exercise_schedule_check() is True


class TestSupabaseClearScheduleCheck:

    @patch("persistence_supabase.db")
    def test_writes_only_the_flag(self, mock_db):
        mock_db.upsert.return_value = True
        assert SupabasePersistence().clear_exercise_schedule_check() is True
        mock_db.upsert.assert_called_once_with(
            "generator_status", {"id": 1, "exercise_schedule_check_needed": False})

    @patch("persistence_supabase.db")
    def test_reports_failure(self, mock_db):
        mock_db.upsert.return_value = False
        assert SupabasePersistence().clear_exercise_schedule_check() is False

    @patch("persistence_supabase.db")
    def test_pending_status_retry_cannot_turn_the_banner_back_on(self, mock_db):
        # Outage ends, but the status write fails and waits for retry with
        # the flag set; then an exercise run clears the banner.
        mock_db.upsert.side_effect = [False, True, True]
        mock_db.get.return_value = None
        p = SupabasePersistence()
        p.publish_state_change(State.OUTAGE, State.NORMAL, _reading(generator_v=2.0), 60)
        assert p._pending_status["exercise_schedule_check_needed"] is True

        p.clear_exercise_schedule_check()
        p.retry_pending_status()

        retried = mock_db.upsert.call_args_list[2][0][1]
        assert "exercise_schedule_check_needed" not in retried
