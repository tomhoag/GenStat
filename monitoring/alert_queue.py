"""
Queue of state-change alerts that still have to be delivered.

An alert is written to `pending_alerts.json` *before* the push is
attempted and removed only once the notifier reports success. So a push
that fails, raises, or is interrupted by a crash or restart is retried
instead of lost. Retries back off from 1 minute to at most 15 minutes,
and an alert older than `max_age_hours` (default 24) is dropped.

Each entry is tied to one notifier (by class name), so a notifier that
already delivered isn't asked again when another one failed. Each entry
also records which devices already have it (`delivered_to`), so a retry
goes only to the phones still missing it.

A notifier's alerts are delivered in the order they happened. If an older
one is still failing, newer ones wait behind it (and share its backoff),
so "Power Restored" can never arrive before the "Power Outage" it follows.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta

from interfaces import State, TransferSwitchData

log = logging.getLogger(__name__)

_FIRST_RETRY = timedelta(minutes=1)
_MAX_RETRY = timedelta(minutes=15)


class PendingAlerts:

    def __init__(self, path: str, max_age_hours: int = 24) -> None:
        self._path = path
        self._max_age = timedelta(hours=max_age_hours)
        self._items: list[dict] = self._load()

    def __len__(self) -> int:
        return len(self._items)

    def add(self, notifier_name: str, old_state: State, new_state: State,
            data: TransferSwitchData, now: datetime) -> dict:
        """Record an alert to deliver and save the queue. Returns the entry."""
        item = {
            "notifier": notifier_name,
            "old_state": old_state.value,
            "new_state": new_state.value,
            "utility_voltage": data.normal_voltage,
            "generator_voltage": data.emergency_voltage,
            "occurred_at": now.isoformat(),
            "attempts": 0,
            "next_attempt_at": now.isoformat(),
            "delivered_to": [],
        }
        self._items.append(item)
        self._save()
        return item

    def due(self, now: datetime) -> list[dict]:
        """Entries whose next attempt is due, oldest first. Drops expired entries."""
        self._drop_expired(now)
        return [i for i in self._items if datetime.fromisoformat(i["next_attempt_at"]) <= now]

    def due_by_notifier(self, now: datetime) -> dict[str, list[dict]]:
        """For each notifier with anything due, all of its entries, oldest first.

        A newer alert that comes due brings the older ones queued ahead of it
        along, so they're tried first and in order.
        """
        self._drop_expired(now)
        groups: dict[str, list[dict]] = {}
        for item in sorted(self._items, key=lambda i: i["occurred_at"]):
            groups.setdefault(item["notifier"], []).append(item)
        return {
            name: items for name, items in groups.items()
            if any(datetime.fromisoformat(i["next_attempt_at"]) <= now for i in items)
        }

    def record_devices(self, item: dict, delivered_to: set[str]) -> None:
        """Save which devices already have this alert."""
        if set(item.get("delivered_to", [])) != delivered_to:
            item["delivered_to"] = sorted(delivered_to)
            self._save()

    def hold_behind(self, items: list[dict], blocker: dict) -> None:
        """Make newer alerts wait for an older one that just failed."""
        for item in items:
            item["next_attempt_at"] = blocker["next_attempt_at"]
        if items:
            self._save()

    def _drop_expired(self, now: datetime) -> None:
        kept = []
        for item in self._items:
            occurred = datetime.fromisoformat(item["occurred_at"])
            if now - occurred > self._max_age:
                log.error(
                    f"Giving up on {item['old_state']} → {item['new_state']} alert "
                    f"from {item['occurred_at']} after {item['attempts']} attempts"
                )
                continue
            kept.append(item)
        if len(kept) != len(self._items):
            self._items = kept
            self._save()

    def delivered(self, item: dict) -> None:
        self._items = [i for i in self._items if i is not item]
        self._save()

    def failed(self, item: dict, now: datetime) -> None:
        item["attempts"] += 1
        delay = min(_FIRST_RETRY * (2 ** (item["attempts"] - 1)), _MAX_RETRY)
        item["next_attempt_at"] = (now + delay).isoformat()
        self._save()

    # ── File ─────────────────────────────────────────────────────────────────

    def _load(self) -> list[dict]:
        try:
            with open(self._path, "r") as f:
                items = json.load(f)
            if not isinstance(items, list):
                raise ValueError("queue is not a list")
            for item in items:
                State(item["old_state"]), State(item["new_state"])
                datetime.fromisoformat(item["occurred_at"])
                datetime.fromisoformat(item["next_attempt_at"])
            if items:
                log.warning(f"{len(items)} undelivered alert(s) from before restart — retrying")
            return items
        except FileNotFoundError:
            return []
        except (OSError, ValueError, KeyError, TypeError) as e:
            log.error(f"Ignoring unreadable alert queue {self._path}: {e}")
            return []

    def _save(self) -> None:
        tmp = self._path + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(self._items, f)
            os.replace(tmp, self._path)
        except OSError as e:
            log.error(f"Could not save alert queue to {self._path}: {e}")


def item_data(item: dict) -> TransferSwitchData:
    """Rebuild the voltages a notifier needs from a queue entry."""
    data = TransferSwitchData()
    data.normal_voltage = item.get("utility_voltage")
    data.emergency_voltage = item.get("generator_voltage")
    return data
