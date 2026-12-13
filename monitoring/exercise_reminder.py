"""
Overdue-exercise reminder.

Decides when to send the "Generator has not exercised in N days" push.

How the monitor knows the last exercise time:
  generator_status.last_exercise_at in Supabase is written by
  SupabasePersistence.publish_state_change() each time the monitor sees a
  transition into WEEKLY_TEST. At startup the monitor seeds this module from
  that column; after that, every live WEEKLY_TEST transition updates it in
  memory as well, so a failed Supabase write can't cause a false reminder.

Policy:
  - A reminder is due once the last exercise is at least `threshold_days + 1`
    whole days old (i.e. more than a week for the default of 7). The message
    therefore never reads "7 days", and a weekly exercise that starts a few
    seconds later than last week's cannot trip a false alarm.
  - At most one reminder per local calendar day, sent on the first check at
    or after `send_hour` local time (catch-up if the monitor was down then).
  - The date of the last reminder is stored in a small JSON file, so a daemon
    restart does not resend on the same day.
  - Once a newer exercise is seen, reminders stop and the stored state is
    cleared.
  - If no exercise has ever been recorded, no reminder is sent: the monitor
    cannot tell "never exercised" from "exercised before monitoring began".
"""
from __future__ import annotations

import json
import logging
import os
import re
from datetime import date, datetime, timedelta

log = logging.getLogger(__name__)


class ExerciseReminder:

    def __init__(self, state_path: str, threshold_days: int = 7, send_hour: int = 10) -> None:
        self._state_path = state_path
        self._threshold_days = threshold_days
        self._send_hour = send_hour
        self._last_exercise_at: datetime | None = None
        self._retry_after: datetime | None = None
        self._next_lookup: datetime | None = None
        self._state = self._load_state()

    # ── Last exercise time ───────────────────────────────────────────────────

    @property
    def last_exercise_at(self) -> datetime | None:
        return self._last_exercise_at

    def record_exercise(self, when: datetime) -> None:
        """Note an exercise at `when` (timezone-aware). Older values are ignored."""
        if when.tzinfo is None:
            raise ValueError("record_exercise needs a timezone-aware datetime")
        if self._last_exercise_at is None or when > self._last_exercise_at:
            self._last_exercise_at = when
        if self._state.get("last_sent_date"):
            sent_for = parse_timestamp(self._state.get("exercise_at"))
            if sent_for is None or self._last_exercise_at > sent_for:
                log.info("Generator exercised — clearing overdue-exercise reminder state")
                self._state = {}
                self._save_state()

    def due_for_lookup(self, now: datetime) -> bool:
        """True at most once an hour, to re-read the last exercise time while it is unknown."""
        if self._next_lookup is not None and now < self._next_lookup:
            return False
        self._next_lookup = now + timedelta(hours=1)
        return True

    # ── Daily check ──────────────────────────────────────────────────────────

    def days_overdue(self, now: datetime) -> int | None:
        """Whole days since the last exercise if that is past the threshold, else None."""
        if self._last_exercise_at is None:
            return None
        days = (now - self._last_exercise_at) // timedelta(days=1)
        return days if days > self._threshold_days else None

    def due(self, now: datetime) -> int | None:
        """Return N if a reminder should be sent now, else None. `now` is local and aware."""
        days = self.days_overdue(now)
        if days is None:
            return None
        if now.hour < self._send_hour:
            return None
        if self._state.get("last_sent_date") == now.date().isoformat():
            return None
        if self._retry_after is not None and now < self._retry_after:
            return None
        return days

    def delivered_tokens(self, now: datetime) -> set[str]:
        """Devices that already have today's reminder, so an hourly retry
        after a partial delivery only goes to the ones that don't. Kept in
        memory; a new day starts a new set."""
        today = now.date().isoformat()
        if getattr(self, "_delivered_day", None) != today:
            self._delivered_day = today
            self._delivered_tokens: set[str] = set()
        return self._delivered_tokens

    def mark_failed(self, now: datetime) -> None:
        """The push did not reach any device: try again in an hour, not every poll."""
        self._retry_after = now + timedelta(hours=1)

    def mark_sent(self, now: datetime) -> None:
        """Record that today's reminder went out."""
        self._retry_after = None
        self._state = {
            "last_sent_date": now.date().isoformat(),
            "exercise_at": self._last_exercise_at.isoformat() if self._last_exercise_at else None,
        }
        self._save_state()

    # ── State file ───────────────────────────────────────────────────────────

    def _load_state(self) -> dict:
        try:
            with open(self._state_path, "r") as f:
                state = json.load(f)
            if not isinstance(state, dict):
                raise ValueError("state is not an object")
            date.fromisoformat(state.get("last_sent_date") or "1970-01-01")
            return state
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            log.warning(f"Ignoring unreadable reminder state {self._state_path}: {e}")
            return {}

    def _save_state(self) -> None:
        tmp = self._state_path + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(self._state, f)
            os.replace(tmp, self._state_path)
        except OSError as e:
            log.error(f"Could not save reminder state to {self._state_path}: {e}")


def parse_timestamp(value: str | None) -> datetime | None:
    """Parse a Supabase/Postgres timestamptz string into an aware datetime.

    Handles a trailing "Z" and fractional seconds of any length, which
    datetime.fromisoformat() only accepts from Python 3.11.
    """
    if not value:
        return None
    text = value.strip().replace(" ", "T", 1)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    match = re.match(r"^(.*T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(.*)$", text)
    if match:
        base, frac, tz = match.groups()
        if re.fullmatch(r"[+-]\d{2}", tz or ""):
            tz += ":00"
        text = base + (f".{frac[:6].ljust(6, '0')}" if frac else "") + tz
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else None
