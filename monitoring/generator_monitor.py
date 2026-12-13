"""
generator_monitor.py

Monitors Kohler RDT transfer switch via RS-232 serial port.
The RDT sends a status block about once a minute; the monitor reads a
block, determines system state, then waits `poll_interval` (monitor.conf,
35 s) before reading again.

States:
  NORMAL          - Utility power present, generator idle
  WEEKLY_TEST     - Utility present, generator running (exercise/test)
  OUTAGE          - Utility down, generator supplying house
  CRITICAL        - Utility down, generator not running

Serial connection:
  Device : `port` in monitor.conf (FTDI USB-to-RS232 adapter):
           /dev/cu.usbserial-XXXX on macOS, /dev/ttyUSB0 on a Raspberry Pi
  Baud   : 19200
  Data   : 8N1
  Flow   : XON/XOFF

Notifications:
  Push notifications are sent directly to iOS devices via APNs HTTP/2
  using httpx + PyJWT. The .p8 signing key must be in the project root.

Staleness watchdog:
  If no successful serial read happens for `stale_threshold_minutes`
  (monitor.conf, default 15), the monitor sends an APNs alert and exits.
  launchd's KeepAlive then restarts it — this catches the "process alive
  but serial silently dead" failure mode that KeepAlive alone misses.

Overdue-exercise reminder:
  When the last weekly exercise (generator_status.last_exercise_at) is more
  than `exercise_reminder_days` whole days old (default 7), one push a day,
  "Generator has not exercised in N days", goes out at or after
  `exercise_reminder_hour` local time (default 10). The day of the last
  reminder is kept in exercise_reminder_state.json, so restarts don't resend.
  The reminders stop as soon as an exercise is seen. See exercise_reminder.py.

Per-device alert switches:
  The GenStat app stores each phone's choices in device_tokens
  (notify_state_changes, notify_exercise_overdue); the notifier only sends
  each kind of alert to devices that have it switched on.

Run (real hardware):
  python3 generator_monitor.py

Run (mock mode):
  python3 generator_monitor.py --mock
  python3 generator_monitor.py --mock --scenario weekly_test
  python3 generator_monitor.py --mock --scenario all_states --block-delay 3

Available scenarios: normal, weekly_test, outage, critical, all_states
"""

import argparse
import logging
import os
import time
from datetime import datetime, timezone

import serial

from interfaces import Notifier, PersistenceBackend, State, STATE_MESSAGES, TransferSwitchData
from config_secrets import config
from transfer_switch import KohlerRDTReader, MockKohlerReader, MOCK_SCENARIOS
from persistence_supabase import SupabasePersistence
from notifier_apns import APNsNotifier
from exercise_reminder import ExerciseReminder, parse_timestamp
from host_hygiene import (log_to_rotating_file, quiet_http_loggers, redirected_into,
                          warn_about_readable_secrets)


# ── Logging ───────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)
quiet_http_loggers()


# ── Configuration ─────────────────────────────────────────────────────────────

POLL_INTERVAL = config.getint("monitor", "poll_interval")

# How long the monitor can go without a successful serial read before it
# alerts and restarts itself. Add `stale_threshold_minutes = 15` under
# [monitor] in monitor.conf to override; defaults to 15 if not set.
STALE_THRESHOLD_MINUTES = config.getint(
    "monitor", "stale_threshold_minutes", fallback=15
)

# Overdue-exercise reminder: alert once the last exercise is more than this
# many whole days old, once a day at or after this local hour (0-23).
EXERCISE_REMINDER_DAYS = config.getint("monitor", "exercise_reminder_days", fallback=7)
EXERCISE_REMINDER_HOUR = config.getint("monitor", "exercise_reminder_hour", fallback=10)
# Rotate the log ourselves when set (path relative to this folder, or
# absolute). Unset: log to stderr as before (launchd/systemd capture it).
LOG_FILE = config.get("monitor", "log_file", fallback="").strip()

# A Critical alert needs this many consecutive Critical readings. The first
# reading after utility loss often shows both voltages down because the
# generator hasn't started yet.
CRITICAL_CONFIRM_READINGS = config.getint("monitor", "critical_confirm_readings", fallback=2)

EXERCISE_REMINDER_STATE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "exercise_reminder_state.json"
)


# ── State change handler ────────────────────────────────────────────────────

def on_state_change(old_state: State, new_state: State, data: TransferSwitchData,
                    duration_seconds: int, persistence: PersistenceBackend,
                    notifiers: list[Notifier]) -> None:
    """Called whenever the system state changes."""
    log.info(f"State change: {old_state.value} → {new_state.value} (was in {old_state.value} for {duration_seconds}s)")

    persistence.publish_state_change(old_state, new_state, data, duration_seconds)

    for notifier in notifiers:
        notifier.notify_state_change(old_state, new_state, data)


# ── Critical debounce ───────────────────────────────────────────────────────

class StateConfirmer:
    """Holds back entering a state until it's been read N times in a row.

    Only CRITICAL is held back by default: one reading with both voltages
    low (e.g. utility just dropped and the generator is still cranking)
    shouldn't page anyone. Leaving CRITICAL, and every other state, takes
    effect immediately.
    """

    def __init__(self, confirm: dict[State, int]) -> None:
        self._confirm = confirm
        self._candidate: State | None = None
        self._count = 0

    def filter(self, current: State, reading: State) -> State:
        needed = self._confirm.get(reading, 1)
        if reading == current or needed <= 1:
            self._candidate, self._count = None, 0
            return reading
        if reading == self._candidate:
            self._count += 1
        else:
            self._candidate, self._count = reading, 1
        if self._count >= needed:
            self._candidate, self._count = None, 0
            return reading
        log.warning(f"{reading.value} reading {self._count}/{needed} — waiting for confirmation")
        return current


# ── Overdue-exercise reminder ───────────────────────────────────────────────

def load_last_exercise(reminder: ExerciseReminder, persistence: PersistenceBackend) -> None:
    """Seed the reminder with generator_status.last_exercise_at from Supabase."""
    when = parse_timestamp(persistence.get_last_exercise_at())
    if when is not None:
        reminder.record_exercise(when)
        log.info(f"Last exercise: {when.isoformat()}")


def check_exercise_reminder(reminder: ExerciseReminder, persistence: PersistenceBackend,
                            notifiers: list[Notifier], now: datetime) -> None:
    """Send today's overdue-exercise push if one is due. `now` is local and aware."""
    if reminder.last_exercise_at is None:
        # Startup lookup failed or no exercise has been recorded yet; try
        # again, but no more than once an hour.
        if reminder.due_for_lookup(now):
            load_last_exercise(reminder, persistence)
        if reminder.last_exercise_at is None:
            return

    days = reminder.due(now)
    if days is None:
        return

    log.warning(f"Generator has not exercised in {days} days — sending reminder")
    if all(notifier.notify_exercise_overdue(days) for notifier in notifiers):
        reminder.mark_sent(now)
    else:
        log.warning("Overdue-exercise reminder not delivered — will retry in an hour")
        reminder.mark_failed(now)


# ── Main loop ─────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(description="Kohler RDT generator monitor")
    parser.add_argument(
        "--mock", action="store_true",
        help="Use mock serial port instead of real hardware"
    )
    parser.add_argument(
        "--scenario", default="all_states",
        choices=list(MOCK_SCENARIOS.keys()),
        help="Mock scenario to run (default: all_states)"
    )
    parser.add_argument(
        "--block-delay", type=float, default=2.0,
        help="Seconds between mock data blocks (default: 2)"
    )
    parser.add_argument(
        "--test-push", action="store_true",
        help="Send a test push notification with verbose logging, then exit"
    )
    args = parser.parse_args()

    if LOG_FILE:
        path = LOG_FILE if os.path.isabs(LOG_FILE) else os.path.join(
            os.path.dirname(os.path.abspath(__file__)), LOG_FILE)
        log_to_rotating_file(path)
        if redirected_into(path):
            log.warning(
                f"launchd is also writing stdout/stderr to {path}. Point StandardOutPath and "
                f"StandardErrorPath in the plist at genstat-stderr.log, or lines are duplicated "
                f"and rotation breaks (see README: Log file and permissions)"
            )

    repo_dir = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    warn_about_readable_secrets(
        [os.path.join(repo_dir, "Secrets.xcconfig"),
         os.path.join(repo_dir, f"AuthKey_{config.get('apns', 'key_id')}.p8"),
         os.path.join(repo_dir, "monitoring", "monitor_secrets.conf")],
        log,
    )

    # Wire up components
    persistence = SupabasePersistence()

    if args.test_push:
        APNsNotifier(persistence).test_push()
        return

    log.info("Generator monitor starting...")

    notifiers = [APNsNotifier(persistence)]

    if args.mock:
        reader = MockKohlerReader(scenario=args.scenario, block_delay=args.block_delay)
    else:
        try:
            reader = KohlerRDTReader()
        except serial.SerialException as e:
            log.error(f"Could not open serial port: {e}")
            return

    # Seed state from Supabase so a restart doesn't trigger a spurious
    # UNKNOWN → NORMAL transition that overwrites the real updated_at.
    current_state = State.UNKNOWN
    state_entered_at = time.time()

    saved_state, saved_at = persistence.get_current_state()
    if saved_state:
        try:
            current_state = State(saved_state)
            if saved_at:
                dt = datetime.fromisoformat(saved_at)
                state_entered_at = dt.timestamp()
            log.info(f"Resumed state from Supabase: {current_state.value}")
        except ValueError:
            log.warning(f"Unknown state in Supabase: {saved_state}, starting as UNKNOWN")

    # Overdue-exercise reminder. Not used in mock mode, where the simulated
    # states would record fake exercises.
    reminder = None
    if not args.mock:
        reminder = ExerciseReminder(
            EXERCISE_REMINDER_STATE_PATH,
            threshold_days=EXERCISE_REMINDER_DAYS,
            send_hour=EXERCISE_REMINDER_HOUR,
        )
        load_last_exercise(reminder, persistence)

    # Staleness watchdog: tracks the last time we successfully parsed a
    # status block. Reset to "now" at startup so a monitor that comes up
    # with hardware already broken still gets a bounded grace period
    # before it alerts, rather than alerting instantly on every restart.
    last_successful_read = time.time()
    stale_alert_sent = False
    confirmer = StateConfirmer({State.CRITICAL: CRITICAL_CONFIRM_READINGS})

    try:
        while True:
            log.info("Waiting for status block...")
            data = reader.read_status()

            if data is None:
                log.warning("No data received — check serial connection")

                stale_for = time.time() - last_successful_read
                if stale_for >= STALE_THRESHOLD_MINUTES * 60 and not stale_alert_sent:
                    stale_minutes = int(stale_for // 60)
                    log.error(
                        f"No successful serial read in {stale_minutes} minutes — "
                        f"alerting and restarting"
                    )
                    for notifier in notifiers:
                        notifier.notify_stale(stale_minutes)
                    stale_alert_sent = True
                    break  # fall through to finally; launchd's KeepAlive restarts us

                if not args.mock:
                    time.sleep(POLL_INTERVAL)
                continue

            log.info(f"Parsed: {data}")
            last_successful_read = time.time()
            stale_alert_sent = False

            new_state = confirmer.filter(current_state, reader.determine_state(data))
            log.info(f"State: {new_state.value} — {STATE_MESSAGES.get(new_state, '')}")

            if new_state != current_state:
                duration = int(time.time() - state_entered_at)
                on_state_change(current_state, new_state, data, duration, persistence, notifiers)
                if new_state == State.WEEKLY_TEST and reminder is not None:
                    reminder.record_exercise(datetime.now(timezone.utc))
                current_state = new_state
                state_entered_at = time.time()
            else:
                persistence.retry_pending_status()

            # Only checked after a good read: with the serial link down the
            # monitor can't know whether the generator exercised, and the
            # staleness watchdog covers that case.
            if reminder is not None:
                check_exercise_reminder(reminder, persistence, notifiers,
                                        datetime.now().astimezone())

            if not args.mock:
                time.sleep(POLL_INTERVAL)

    except KeyboardInterrupt:
        log.info("Stopped by user")
    finally:
        reader.close()
        log.info("Connection closed")


if __name__ == "__main__":
    main()
