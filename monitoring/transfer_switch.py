"""
Kohler RDT transfer switch reader.

Reads status data from a Kohler RDT transfer switch via RS-232 serial port,
parses the TP-6346 data format, and determines system state from voltage readings.

Includes a mock reader for testing without hardware.
"""
from __future__ import annotations

import re
import time
import logging

import serial

from interfaces import TransferSwitchReader, TransferSwitchData, State
from config_secrets import config

log = logging.getLogger(__name__)


# ── Configuration ─────────────────────────────────────────────────────────────

SERIAL_PORT = config.get("serial", "port")
BAUD_RATE = config.getint("serial", "baud_rate")
READ_TIMEOUT = config.getint("serial", "read_timeout")
VOLTAGE_PRESENT = config.getint("serial", "voltage_threshold")


# ── Mock serial port ──────────────────────────────────────────────────────────

# Data blocks that mimic real Kohler RDT serial output (Figure 5-9, TP-6346).
# Each scenario is a list of blocks emitted in order, then cycling.

MOCK_SCENARIOS = {

    "normal": [
        (
            "Code Version B1.07\r\n"
            "Normal Voltage      222\r\n"
            "Normal Frequency    60.0\r\n"
            "Emergency Voltage   0\r\n"
            "Emergency Frequency 0.0\r\n"
            "Normal Position\r\n"
        ),
    ],

    "weekly_test": [
        # before test
        (
            "Code Version B1.07\r\n"
            "Normal Voltage      222\r\n"
            "Normal Frequency    60.0\r\n"
            "Emergency Voltage   0\r\n"
            "Emergency Frequency 0.0\r\n"
            "Normal Position\r\n"
        ),
        # test running — generator up, still on utility
        (
            "Code Version B1.07\r\n"
            "Normal Voltage      222\r\n"
            "Normal Frequency    60.0\r\n"
            "Emergency Voltage   240\r\n"
            "Emergency Frequency 60.0\r\n"
            "Normal Position\r\n"
            "Exerciser Active\r\n"
        ),
        # test complete
        (
            "Code Version B1.07\r\n"
            "Normal Voltage      222\r\n"
            "Normal Frequency    60.0\r\n"
            "Emergency Voltage   0\r\n"
            "Emergency Frequency 0.0\r\n"
            "Normal Position\r\n"
        ),
    ],

    "outage": [
        # normal
        (
            "Code Version B1.07\r\n"
            "Normal Voltage      222\r\n"
            "Normal Frequency    60.0\r\n"
            "Emergency Voltage   0\r\n"
            "Emergency Frequency 0.0\r\n"
            "Normal Position\r\n"
        ),
        # utility fails, generator takes over
        (
            "Code Version B1.07\r\n"
            "Normal Voltage      0\r\n"
            "Normal Frequency    0.0\r\n"
            "Emergency Voltage   240\r\n"
            "Emergency Frequency 60.0\r\n"
            "Emergency Position\r\n"
        ),
        # utility restored
        (
            "Code Version B1.07\r\n"
            "Normal Voltage      222\r\n"
            "Normal Frequency    60.0\r\n"
            "Emergency Voltage   0\r\n"
            "Emergency Frequency 0.0\r\n"
            "Normal Position\r\n"
        ),
    ],

    "outage_retransfer": [
        # normal
        (
            "Code Version B1.07\r\n"
            "Normal Voltage      222\r\n"
            "Normal Frequency    60.0\r\n"
            "Emergency Voltage   0\r\n"
            "Emergency Frequency 0.0\r\n"
            "Normal Position\r\n"
        ),
        # utility fails, generator takes over
        (
            "Code Version B1.07\r\n"
            "Normal Voltage      0\r\n"
            "Normal Frequency    0.0\r\n"
            "Emergency Voltage   240\r\n"
            "Emergency Frequency 60.0\r\n"
            "Emergency Position\r\n"
        ),
        # utility back, retransfer delay: house still on generator
        (
            "Code Version B1.07\r\n"
            "Normal Voltage      222\r\n"
            "Normal Frequency    60.0\r\n"
            "Emergency Voltage   240\r\n"
            "Emergency Frequency 60.0\r\n"
            "Emergency Position\r\n"
        ),
        # retransferred to utility, generator cooling down unloaded
        (
            "Code Version B1.07\r\n"
            "Normal Voltage      222\r\n"
            "Normal Frequency    60.0\r\n"
            "Emergency Voltage   240\r\n"
            "Emergency Frequency 60.0\r\n"
            "Normal Position\r\n"
        ),
        # generator stopped
        (
            "Code Version B1.07\r\n"
            "Normal Voltage      222\r\n"
            "Normal Frequency    60.0\r\n"
            "Emergency Voltage   0\r\n"
            "Emergency Frequency 0.0\r\n"
            "Normal Position\r\n"
        ),
    ],

    "critical": [
        # normal
        (
            "Code Version B1.07\r\n"
            "Normal Voltage      222\r\n"
            "Normal Frequency    60.0\r\n"
            "Emergency Voltage   0\r\n"
            "Emergency Frequency 0.0\r\n"
            "Normal Position\r\n"
        ),
        # utility fails AND generator fails to start
        (
            "Code Version B1.07\r\n"
            "Normal Voltage      0\r\n"
            "Normal Frequency    0.0\r\n"
            "Emergency Voltage   0\r\n"
            "Emergency Frequency 0.0\r\n"
            "Normal Position\r\n"
        ),
    ],

    "all_states": [
        # 1 — NORMAL: utility present, generator idle
        (
            "Code Version B1.07\r\n"
            "Normal Voltage      222\r\n"
            "Normal Frequency    60.0\r\n"
            "Emergency Voltage   0\r\n"
            "Emergency Frequency 0.0\r\n"
            "Normal Position\r\n"
        ),
        # 2 — WEEKLY_TEST: both voltages present, house on utility
        (
            "Code Version B1.07\r\n"
            "Normal Voltage      222\r\n"
            "Normal Frequency    60.0\r\n"
            "Emergency Voltage   240\r\n"
            "Emergency Frequency 60.0\r\n"
            "Normal Position\r\n"
            "Exerciser Active\r\n"
        ),
        # 3 — NORMAL: back to normal after test
        (
            "Code Version B1.07\r\n"
            "Normal Voltage      222\r\n"
            "Normal Frequency    60.0\r\n"
            "Emergency Voltage   0\r\n"
            "Emergency Frequency 0.0\r\n"
            "Normal Position\r\n"
        ),
        # 4 — OUTAGE: utility absent, generator supplying house
        (
            "Code Version B1.07\r\n"
            "Normal Voltage      0\r\n"
            "Normal Frequency    0.0\r\n"
            "Emergency Voltage   240\r\n"
            "Emergency Frequency 60.0\r\n"
            "Emergency Position\r\n"
        ),
        # 5 — CRITICAL: utility absent, generator also absent
        (
            "Code Version B1.07\r\n"
            "Normal Voltage      0\r\n"
            "Normal Frequency    0.0\r\n"
            "Emergency Voltage   0\r\n"
            "Emergency Frequency 0.0\r\n"
            "Emergency Position\r\n"
        ),
        # 6 — NORMAL: everything restored
        (
            "Code Version B1.07\r\n"
            "Normal Voltage      222\r\n"
            "Normal Frequency    60.0\r\n"
            "Emergency Voltage   0\r\n"
            "Emergency Frequency 0.0\r\n"
            "Normal Position\r\n"
        ),
    ],
}


class MockSerial:
    """
    Mimics serial.Serial readline() using pre-defined scenario blocks.
    When a block is exhausted it pauses briefly then loads the next,
    cycling through the scenario list indefinitely.
    """

    def __init__(self, scenario: str = "all_states", block_delay: float = 2) -> None:
        if scenario not in MOCK_SCENARIOS:
            raise ValueError(
                f"Unknown scenario '{scenario}'. "
                f"Choose from: {list(MOCK_SCENARIOS.keys())}"
            )
        self.blocks = MOCK_SCENARIOS[scenario]
        self.block_delay = block_delay
        self._block_idx = 0
        self._lines = iter([])
        self._load_next_block()
        log.info(
            f"MockSerial: scenario='{scenario}', "
            f"{len(self.blocks)} block(s), "
            f"{block_delay}s between blocks"
        )

    def _load_next_block(self) -> None:
        block = self.blocks[self._block_idx % len(self.blocks)]
        log.info(f"MockSerial: loading block {self._block_idx % len(self.blocks) + 1}/{len(self.blocks)}")
        self._block_idx += 1
        self._lines = iter(block.splitlines(keepends=True))

    def readline(self) -> bytes:
        try:
            return next(self._lines).encode("ascii")
        except StopIteration:
            log.debug(f"MockSerial: block done, pausing {self.block_delay}s...")
            time.sleep(self.block_delay)
            self._load_next_block()
            # Return an empty line as a block boundary signal
            return b"\r\n"

    def close(self) -> None:
        log.debug("MockSerial: closed")


# ── Serial data parser ────────────────────────────────────────────────────────

def parse_block(lines: list[str]) -> TransferSwitchData:
    """
    Parse a list of text lines into a TransferSwitchData.
    Field names match Figure 5-9 of Kohler RDT manual TP-6346.
    Adjust regexes here if your firmware uses different text.
    """
    data = TransferSwitchData()

    for line in lines:
        line = line.strip()

        m = re.match(r"Normal Voltage\s+([\d.]+)", line, re.IGNORECASE)
        if m:
            data.normal_voltage = float(m.group(1))
            continue

        m = re.match(r"Normal Frequency\s+([\d.]+)", line, re.IGNORECASE)
        if m:
            data.normal_frequency = float(m.group(1))
            continue

        m = re.match(r"Emergency Voltage\s+([\d.]+)", line, re.IGNORECASE)
        if m:
            data.emergency_voltage = float(m.group(1))
            continue

        m = re.match(r"Emergency Frequency\s+([\d.]+)", line, re.IGNORECASE)
        if m:
            data.emergency_frequency = float(m.group(1))
            continue

        if re.match(r"Normal Position", line, re.IGNORECASE):
            data.position = "normal"
            continue

        if re.match(r"Emergency Position", line, re.IGNORECASE):
            data.position = "emergency"
            continue

        if re.match(r"Exerciser Active", line, re.IGNORECASE):
            data.exerciser_active = True
            continue

        if re.match(r"Test Mode Active", line, re.IGNORECASE):
            data.test_mode_active = True
            continue

    return data


def determine_state(data: TransferSwitchData, previous: State = State.UNKNOWN) -> State:
    """
    Determine system state from parsed transfer switch data.

      utility present  + generator idle    = NORMAL
      utility present  + generator running = WEEKLY_TEST, except as below
      utility absent   + generator running = OUTAGE
      utility absent   + generator idle    = CRITICAL

    Both voltages are also up at the end of every outage: during the
    retransfer delay the house stays on the generator (position =
    emergency), and after retransfer the engine runs its cool-down
    (position = normal) before stopping. Neither is an exercise, so when
    both voltages are up:

      - Exerciser Active / Test Mode Active  -> WEEKLY_TEST (a loaded
        exercise or test can transfer to emergency)
      - position = emergency                 -> OUTAGE (house still on
        the generator)
      - previous state OUTAGE or CRITICAL    -> OUTAGE (outage tail runs
        until the generator stops)
      - otherwise                            -> WEEKLY_TEST

    `previous` is the monitor's current state before this reading.
    """
    if data.normal_voltage is None or data.emergency_voltage is None:
        log.warning("Incomplete data — cannot determine state")
        return State.UNKNOWN

    utility_up = data.normal_voltage >= VOLTAGE_PRESENT
    generator_up = data.emergency_voltage >= VOLTAGE_PRESENT

    if utility_up and not generator_up:
        return State.NORMAL
    if utility_up and generator_up:
        if data.exerciser_active or data.test_mode_active:
            return State.WEEKLY_TEST
        if data.position == "emergency":
            return State.OUTAGE
        if previous in (State.OUTAGE, State.CRITICAL):
            return State.OUTAGE
        return State.WEEKLY_TEST
    if not utility_up and generator_up:
        return State.OUTAGE
    if not utility_up and not generator_up:
        return State.CRITICAL

    return State.UNKNOWN


class StatusBlockReader:
    """
    Reads complete status blocks from a serial port (or MockSerial).

    A block has both voltages and a position line, and may also have
    "Exerciser Active" / "Test Mode Active" lines, which can come after the
    position line. So a block is only returned once it has ended: at the
    quiet gap after it (an empty read or blank line; the RDT sends a block
    about once a minute) or when the next "Code Version" header
    arrives. That header is kept for the next read, so no data is lost
    when blocks arrive back to back.
    """

    def __init__(self, ser) -> None:
        self._ser = ser
        self._pending: str | None = None

    def read(self) -> list[str] | None:
        """Return the next complete block's lines, or None on timeout or read error."""
        lines: list[str] = []
        if self._pending is not None:
            lines.append(self._pending)
            self._pending = None
        deadline = time.time() + READ_TIMEOUT

        while time.time() < deadline:
            try:
                raw = self._ser.readline()
            except (OSError, serial.SerialException) as e:
                log.error(f"Serial read error: {e}")
                return None

            line = raw.decode("ascii", errors="replace").strip() if raw else ""
            if not line:
                # Quiet gap: the block (if complete) has ended.
                if _is_complete(lines):
                    return lines
                continue

            if "Code Version" in line and lines:
                if _is_complete(lines):
                    self._pending = line
                    return lines
                log.debug("  new block detected, discarding incomplete block")
                lines = []

            lines.append(line)
            log.debug(f"  rx: {line}")

        if _is_complete(lines):
            return lines
        log.warning("Timed out waiting for status block")
        return None


def _is_complete(lines: list[str]) -> bool:
    """True once a block has both voltages and a position line."""
    return (
        any("Normal Voltage" in l for l in lines)
        and any("Emergency Voltage" in l for l in lines)
        and any("Position" in l for l in lines)
    )


def read_status_block(ser) -> list[str] | None:
    """Read one complete status block. See StatusBlockReader."""
    return StatusBlockReader(ser).read()


# ── Concrete readers ─────────────────────────────────────────────────────────

class KohlerRDTReader(TransferSwitchReader):
    """Reads from a real Kohler RDT transfer switch via RS-232.

    The port is opened on demand: if it's missing (adapter unplugged or not
    yet enumerated after boot), read_status() returns None and tries again
    on the next call instead of the monitor exiting. After a failed read the
    port is closed and reopened on the next call, which recovers from a USB
    reset without waiting for the staleness watchdog to restart the process.
    """

    def __init__(self, port: str = SERIAL_PORT, baud: int = BAUD_RATE) -> None:
        log.info(f"Serial port: {port} @ {baud} baud")
        self._port = port
        self._baud = baud
        self._ser = None
        self._blocks: StatusBlockReader | None = None
        self._open()

    def _open(self) -> bool:
        try:
            self._ser = serial.Serial(
                port=self._port,
                baudrate=self._baud,
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
                xonxoff=True,
                timeout=5,
            )
        except (serial.SerialException, OSError) as e:
            log.error(f"Could not open serial port {self._port}: {e}")
            self._ser = None
            self._blocks = None
            return False
        # A fresh reader for the new port: the old one holds the closed port
        # and may hold a header line from before the failure.
        self._blocks = StatusBlockReader(self._ser)
        log.info("Serial port opened successfully")
        return True

    def _drop(self) -> None:
        """Close the port so the next read reopens it."""
        if self._ser is None:
            return
        try:
            self._ser.close()
        except (serial.SerialException, OSError) as e:
            log.warning(f"Error closing serial port: {e}")
        self._ser = None
        self._blocks = None

    def read_status(self) -> TransferSwitchData | None:
        if self._ser is None and not self._open():
            return None
        lines = self._blocks.read()
        if lines is None:
            log.warning("Read failed — reopening serial port on next attempt")
            self._drop()
            return None
        return parse_block(lines)

    def determine_state(self, data: TransferSwitchData, previous: State = State.UNKNOWN) -> State:
        return determine_state(data, previous)

    def close(self) -> None:
        self._drop()
        log.info("Serial port closed")


class MockKohlerReader(TransferSwitchReader):
    """Reads from a mock serial port for testing without hardware."""

    def __init__(self, scenario: str = "all_states", block_delay: float = 2.0) -> None:
        log.info(f"MOCK MODE — scenario: {scenario}")
        self._mock = MockSerial(scenario=scenario, block_delay=block_delay)
        self._blocks = StatusBlockReader(self._mock)

    def read_status(self) -> TransferSwitchData | None:
        lines = self._blocks.read()
        if lines is None:
            return None
        return parse_block(lines)

    def determine_state(self, data: TransferSwitchData, previous: State = State.UNKNOWN) -> State:
        return determine_state(data, previous)

    def close(self) -> None:
        self._mock.close()
