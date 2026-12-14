"""
Supabase persistence backend.

Implements the PersistenceBackend interface using the Supabase REST API
via the shared supabase_client module.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from typing import Any

import supabase_client as db
from interfaces import PersistenceBackend, State, TransferSwitchData

log = logging.getLogger(__name__)

# Hours from runs whose totals couldn't be updated yet (Supabase read or
# write failed). Kept on disk so a restart doesn't lose them.
PENDING_HOURS_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "pending_runtime_hours.json"
)


class SupabasePersistence(PersistenceBackend):
    """Stores state changes, events, and device tokens in Supabase."""

    # Failed generator_events inserts kept for retry; oldest dropped beyond this.
    MAX_PENDING_EVENTS = 100

    def __init__(self, pending_hours_path: str | None = None) -> None:
        self._status_dirty = False
        self._pending_status: dict[str, Any] | None = None
        self._pending_events: list[dict[str, Any]] = []
        self._pending_status_has_hours = False
        self._pending_hours_path = pending_hours_path or PENDING_HOURS_PATH
        self._pending_hours = self._load_pending_hours()

    def publish_state_change(self, old_state: State, new_state: State,
                             data: TransferSwitchData, duration_seconds: int) -> None:
        now = datetime.now(timezone.utc).isoformat()

        # Insert event record. created_at is set here so a retried insert
        # keeps the time of the transition, not the time of the retry.
        event = {
            "created_at": now,
            "previous_state": old_state.value,
            "new_state": new_state.value,
            "utility_voltage": data.normal_voltage,
            "generator_voltage": data.emergency_voltage,
            "duration_seconds": duration_seconds,
        }
        if not db.post("generator_events", event):
            self._queue_event(event)

        # Build status update
        status: dict[str, Any] = {
            "id": 1,
            "updated_at": now,
            "current_state": new_state.value,
            "utility_voltage": data.normal_voltage,
            "generator_voltage": data.emergency_voltage,
        }

        # Track last exercise and outage timestamps
        if new_state == State.WEEKLY_TEST:
            status["last_exercise_at"] = now
        if new_state == State.OUTAGE:
            status["last_outage_at"] = now
        if old_state == State.OUTAGE and new_state != State.WEEKLY_TEST:
            status["last_outage_duration_seconds"] = duration_seconds
            status["exercise_schedule_check_needed"] = True

        # Accumulate runtime hours when leaving any running state (outage or
        # exercise); exercise hours only when leaving weekly_test. The hours
        # go into a pending total first and are only cleared once the new
        # totals are written, so a failed read or write can't lose them or
        # overwrite the stored totals.
        has_hours = False
        if old_state in (State.OUTAGE, State.WEEKLY_TEST):
            self._add_pending_hours(duration_seconds / 3600.0,
                                    exercise=old_state == State.WEEKLY_TEST)
            totals = self._totals_with_pending()
            if totals is not None:
                status.update(totals)
                has_hours = True

        if db.upsert("generator_status", status):
            self._status_dirty = False
            self._pending_status = None
            if has_hours:
                self._clear_pending_hours()
        else:
            log.warning("generator_status upsert failed — marking dirty for retry")
            self._status_dirty = True
            self._pending_status = status
            self._pending_status_has_hours = has_hours

    def _queue_event(self, event: dict[str, Any]) -> None:
        self._pending_events.append(event)
        if len(self._pending_events) > self.MAX_PENDING_EVENTS:
            dropped = self._pending_events.pop(0)
            log.error(f"Event queue full — dropping event from {dropped['created_at']}")
        log.warning(f"generator_events insert failed — {len(self._pending_events)} queued for retry")

    def retry_pending_events(self) -> None:
        """Retry failed generator_events inserts, oldest first; stop at the first failure."""
        while self._pending_events:
            if not db.post("generator_events", self._pending_events[0]):
                log.warning(f"Event retry still failing — {len(self._pending_events)} queued")
                return
            self._pending_events.pop(0)
            log.info("Queued generator_events insert succeeded")

    def retry_pending_status(self) -> None:
        self.retry_pending_events()
        if not self._status_dirty or self._pending_status is None:
            self._flush_pending_hours()
            return
        # Keep the original updated_at: it's when the state changed. The app
        # shows "since …" from it, and startup resumes state_entered_at from it.
        if db.upsert("generator_status", self._pending_status):
            log.info("Dirty generator_status retry succeeded")
            self._status_dirty = False
            self._pending_status = None
            if self._pending_status_has_hours:
                self._clear_pending_hours()
        else:
            log.warning("Dirty generator_status retry still failing")

    def clear_exercise_schedule_check(self) -> bool:
        """Set exercise_schedule_check_needed back to false.

        Only that column is written, so updated_at (the time of the last state
        change) is kept. A failed status write still waiting for retry loses
        its own copy of the flag, so the retry can't turn the banner back on.
        """
        if self._pending_status is not None:
            self._pending_status.pop("exercise_schedule_check_needed", None)
        if db.upsert("generator_status", {"id": 1, "exercise_schedule_check_needed": False}):
            log.info("Exercise run seen — cleared the exercise-schedule check")
            return True
        log.warning("Could not clear the exercise-schedule check — will retry")
        return False

    def get_device_tokens(self, category: str | None = None) -> list[str] | None:
        return db.get_device_tokens(category)

    def get_last_exercise_at(self) -> str | None:
        """Fetch last_exercise_at from generator_status row 1, or None if unset or on failure."""
        rows = db.get("generator_status", "id=eq.1&select=last_exercise_at")
        if rows and len(rows) > 0:
            return rows[0].get("last_exercise_at")
        return None

    def mark_token_inactive(self, token: str) -> None:
        db.mark_token_inactive(token)

    def get_current_state(self) -> tuple[str | None, str | None]:
        """Fetch current state and updated_at from generator_status row 1.

        Returns (current_state, updated_at) or (None, None) on failure.
        """
        rows = db.get("generator_status", "id=eq.1&select=current_state,updated_at")
        if rows and len(rows) > 0:
            return rows[0].get("current_state"), rows[0].get("updated_at")
        return None, None

    def _get_current_runtime_hours(self) -> tuple[float, float] | None:
        """Fetch current runtime and exercise hours from generator_status row 1.

        Returns None if the fetch failed, so callers can't mistake a network
        error for real zero totals. No row (a fresh database) is (0.0, 0.0).
        """
        rows = db.get("generator_status", "id=eq.1&select=generator_runtime_hours,generator_exercise_hours")
        if rows is None:
            return None
        if rows:
            runtime = float(rows[0].get("generator_runtime_hours") or 0.0)
            exercise = float(rows[0].get("generator_exercise_hours") or 0.0)
            return runtime, exercise
        return 0.0, 0.0

    # ── Pending runtime hours ────────────────────────────────────────────────

    def _totals_with_pending(self) -> dict[str, float] | None:
        """New totals (stored + pending), or None if the stored totals can't be read."""
        current = self._get_current_runtime_hours()
        if current is None:
            log.warning(
                f"Could not read runtime totals — keeping "
                f"{self._pending_hours['runtime']:.4f}h to add later"
            )
            return None
        current_runtime, current_exercise = current
        totals = {}
        add_runtime = self._pending_hours["runtime"]
        new_runtime = round(current_runtime + add_runtime, 4)
        totals["generator_runtime_hours"] = new_runtime
        log.info(
            f"Generator runtime: +{add_runtime:.4f}h "
            f"({current_runtime:.4f} → {new_runtime:.4f}h total)"
        )
        add_exercise = self._pending_hours["exercise"]
        if add_exercise > 0:
            new_exercise = round(current_exercise + add_exercise, 4)
            totals["generator_exercise_hours"] = new_exercise
            log.info(
                f"Generator exercise: +{add_exercise:.4f}h "
                f"({current_exercise:.4f} → {new_exercise:.4f}h total)"
            )
        return totals

    def _flush_pending_hours(self) -> None:
        """Write pending hours left over from an earlier failure, if any."""
        if self._pending_hours["runtime"] <= 0:
            return
        totals = self._totals_with_pending()
        if totals is None:
            return
        if db.upsert("generator_status", {"id": 1, **totals}):
            log.info("Pending runtime hours written")
            self._clear_pending_hours()
        else:
            log.warning("Writing pending runtime hours failed — will retry")

    def _add_pending_hours(self, hours: float, exercise: bool) -> None:
        self._pending_hours["runtime"] += hours
        if exercise:
            self._pending_hours["exercise"] += hours
        self._save_pending_hours()

    def _clear_pending_hours(self) -> None:
        self._pending_hours = {"runtime": 0.0, "exercise": 0.0}
        self._pending_status_has_hours = False
        self._save_pending_hours()

    def _load_pending_hours(self) -> dict[str, float]:
        try:
            with open(self._pending_hours_path, "r") as f:
                stored = json.load(f)
            hours = {"runtime": float(stored["runtime"]), "exercise": float(stored["exercise"])}
            if hours["runtime"] > 0:
                log.warning(f"{hours['runtime']:.4f}h of runtime from before restart still to be added")
            return hours
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as e:
            log.error(f"Ignoring unreadable {self._pending_hours_path}: {e}")
        return {"runtime": 0.0, "exercise": 0.0}

    def _save_pending_hours(self) -> None:
        tmp = self._pending_hours_path + ".tmp"
        try:
            if self._pending_hours["runtime"] <= 0:
                if os.path.exists(self._pending_hours_path):
                    os.remove(self._pending_hours_path)
                return
            with open(tmp, "w") as f:
                json.dump(self._pending_hours, f)
            os.replace(tmp, self._pending_hours_path)
        except OSError as e:
            log.error(f"Could not save pending runtime hours to {self._pending_hours_path}: {e}")
