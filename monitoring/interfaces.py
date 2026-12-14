"""
Shared types and abstract interfaces for the generator monitoring system.

This module defines the data structures and ABCs that all layers depend on:
- State enum and display messages
- TransferSwitchData container
- TransferSwitchReader, PersistenceBackend, and Notifier ABCs
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from enum import Enum


class State(Enum):
    UNKNOWN = "unknown"
    NORMAL = "normal"
    WEEKLY_TEST = "weekly_test"
    OUTAGE = "outage"
    CRITICAL = "critical"


STATE_MESSAGES = {
    State.NORMAL      : "✅ Normal — utility power, generator idle",
    State.WEEKLY_TEST : "🔄 Weekly test — generator running, utility present",
    State.OUTAGE      : "⚡ Outage — generator supplying house",
    State.CRITICAL    : "🚨 CRITICAL — utility down AND generator not running!",
}


class TransferSwitchData:
    """Parsed data from one status block."""

    def __init__(self):
        self.normal_voltage = None       # float, utility volts
        self.normal_frequency = None     # float, utility Hz
        self.emergency_voltage = None    # float, generator volts
        self.emergency_frequency = None  # float, generator Hz
        self.position = None             # "normal" or "emergency"
        self.exerciser_active = False
        self.test_mode_active = False

    def __repr__(self):
        return (
            f"TransferSwitchData("
            f"utility={self.normal_voltage}V, "
            f"generator={self.emergency_voltage}V, "
            f"position={self.position}, "
            f"exercise={self.exerciser_active}, "
            f"test={self.test_mode_active})"
        )


class TransferSwitchReader(ABC):
    """Interface for reading generator/transfer switch status."""

    @abstractmethod
    def read_status(self) -> "TransferSwitchData | None":
        """Read and return parsed transfer switch data, or None on failure."""
        ...

    @abstractmethod
    def determine_state(self, data: TransferSwitchData, previous: State = State.UNKNOWN) -> State:
        """Map parsed data to a State, given the monitor's current state before this reading."""
        ...

    @abstractmethod
    def close(self) -> None:
        """Release hardware resources."""
        ...


class PersistenceBackend(ABC):
    """Interface for storing state changes, events, and device tokens."""

    @abstractmethod
    def publish_state_change(self, old_state: State, new_state: State,
                             data: TransferSwitchData, duration_seconds: int) -> None:
        """Record a state transition."""
        ...

    def retry_pending_status(self) -> None:
        """Retry a previously failed generator_status upsert, if any."""
        ...

    @abstractmethod
    def get_device_tokens(self, category: str | None = None) -> list[str] | None:
        """Return active device tokens; with a category, only devices that want that alert.

        None means the lookup failed (not "no devices"), so the alert must be retried.
        """
        ...

    def get_last_exercise_at(self) -> str | None:
        """Return the stored time of the last exercise (ISO 8601), or None."""
        return None

    def clear_exercise_schedule_check(self) -> bool:
        """Turn off the app's "exercise schedule may need reprogramming"
        banner. Return False if the write failed, so it can be retried."""
        return True

    @abstractmethod
    def mark_token_inactive(self, token: str) -> None:
        """Mark a device token as no longer valid."""
        ...


class Notifier(ABC):
    """Interface for sending notifications on state changes."""

    @abstractmethod
    def notify_state_change(self, old_state: State, new_state: State,
                            data: TransferSwitchData, occurred_at: "datetime | None" = None,
                            delivered_to: "set[str] | None" = None) -> bool:
        """Send the notification for this transition, if it warrants one.

        Return False if it had to be sent and some device still hasn't got
        it, so the caller can retry; True if it was delivered or none was
        needed. `occurred_at` is set when retrying, so a late alert can say
        when it happened. `delivered_to` is the caller's record of devices
        that already have this alert: they are skipped, and devices reached
        now are added, so a retry only goes to the ones still missing it.
        """
        ...

    @abstractmethod
    def notify_stale(self, minutes_since_last_read: int) -> bool:
        """Send notification that no successful serial read has happened in a while.

        Return False if it couldn't be delivered.
        """
        ...

    def notify_recovered(self, minutes_down: int) -> bool:
        """Send notification that serial reads are working again after an outage."""
        return True

    def notify_exercise_overdue(self, days: int, delivered_to: "set[str] | None" = None) -> bool:
        """Send the daily overdue-exercise reminder. Return False if some device
        still needs it. `delivered_to` works as in notify_state_change."""
        return True
