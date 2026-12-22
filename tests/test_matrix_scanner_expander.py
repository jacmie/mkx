"""
Tests for batched port expander I/O and I2C error recovery in MatrixScanner.
A fake MCP23017 simulates a key matrix with pull-ups (Pull.UP, COL2ROW).
"""

import pytest
import digitalio

from mkx.diode_orientation import DiodeOrientation


class FakeMCP:
    """Simulates the GPIO, IODIR and GPPU registers of one MCP23017."""

    def __init__(self):
        self.iodir = 0xFFFF
        self.gppu = 0x0000
        self.olat = 0x0000
        self.pressed = set()  # (drive bit, sense bit)
        self.fail = 0  # number of next transactions that raise OSError
        self.reads = 0
        self.writes = 0

    def _check(self):
        if self.fail:
            self.fail -= 1
            raise OSError(19)

    @property
    def gpio(self):
        self._check()
        self.reads += 1
        val = 0
        for bit in range(16):
            mask = 1 << bit
            if not self.iodir & mask:
                val |= self.olat & mask  # output
            else:
                level = 1 if self.gppu & mask else 0
                for d, s in self.pressed:
                    if s == bit and not self.iodir & (1 << d) and not self.olat & (1 << d):
                        level = 0  # key connects the sense pin to a low drive pin
                val |= level << bit
        return val

    @gpio.setter
    def gpio(self, val):
        self._check()
        self.writes += 1
        self.olat = val

    def reset(self):
        self.iodir, self.gppu, self.olat = 0xFFFF, 0, 0


class FakePin:
    """Same interface as adafruit_mcp230xx DigitalInOut."""

    def __init__(self, mcp, pin):
        self._mcp = mcp
        self._pin = pin

    def switch_to_output(self, value=False, **kwargs):
        self._mcp._check()
        self._mcp.iodir &= ~(1 << self._pin)
        self.value = value

    def switch_to_input(self, pull=None, **kwargs):
        self._mcp._check()
        self._mcp.iodir |= 1 << self._pin
        if pull is digitalio.Pull.UP:
            self._mcp.gppu |= 1 << self._pin

    @property
    def value(self):
        return bool(self._mcp.gpio & (1 << self._pin))

    @value.setter
    def value(self, val):
        g = self._mcp.gpio
        self._mcp.gpio = g | (1 << self._pin) if val else g & ~(1 << self._pin)

    def __repr__(self):
        return f"FakePin({id(self._mcp)}, {self._pin})"


@pytest.fixture
def scanner_setup(monkeypatch):
    import mkx.matrix_scanner as ms

    monkeypatch.setattr(ms.time, "sleep", lambda s: None)
    clock = {"ms": 0}
    monkeypatch.setattr(ms, "_ticks_ms", lambda: clock["ms"])

    mcp = FakeMCP()
    cols = [FakePin(mcp, 8 + i) for i in range(3)]  # sense (anodes)
    rows = [FakePin(mcp, i) for i in range(3)]  # drive (cathodes)
    callback_calls = []

    scanner = ms.MatrixScanner(
        cols=cols,
        rows=rows,
        diode_orientation=DiodeOrientation.COL2ROW,
        pull=digitalio.Pull.UP,
        warmup_cycles=0,
        recover_callback=lambda: callback_calls.append(1),
    )
    return scanner, mcp, clock, callback_calls


def test_uses_batched_expander_io(scanner_setup):
    scanner, mcp, _, _ = scanner_setup
    assert scanner._expander is not None

    mcp.reads = mcp.writes = 0
    scanner.get_key_events(use_interrupts=True)
    # 1 refresh + 3 rows * 1 read = 4 reads; 1 + 3 * 2 + 1 = 8 writes.
    assert mcp.reads == 4
    assert mcp.writes == 8


def test_press_and_release(scanner_setup):
    scanner, mcp, _, _ = scanner_setup

    mcp.pressed.add((1, 10))  # drive row 1, sense col 2
    assert scanner.get_key_events(use_interrupts=True) == [(1, 2, True)]
    assert scanner.get_key_events(use_interrupts=True) == []

    mcp.pressed.clear()
    assert scanner.get_key_events(use_interrupts=False) == [(1, 2, False)]


def test_i2c_error_releases_keys_and_recovers(scanner_setup):
    scanner, mcp, clock, callback_calls = scanner_setup

    mcp.pressed.add((0, 8))
    assert scanner.get_key_events(use_interrupts=True) == [(0, 0, True)]

    # The bus fails in the middle of a scan.
    mcp.fail = 1
    assert scanner.get_key_events(use_interrupts=True) == [(0, 0, False)]
    assert scanner.needs_scan

    # Before the retry time, nothing happens.
    assert scanner.get_key_events(use_interrupts=True) == []

    # The chip resets while the bus is down.
    mcp.reset()
    clock["ms"] += 1000
    events = scanner.get_key_events(use_interrupts=True)

    assert not scanner.needs_scan
    assert callback_calls
    assert scanner._expander.config_ok()
    assert events == [(0, 0, True)]  # The held key is found again.


def test_health_check_finds_chip_reset(scanner_setup):
    scanner, mcp, clock, callback_calls = scanner_setup

    mcp.pressed.add((0, 8))
    assert scanner.get_key_events(use_interrupts=True) == [(0, 0, True)]

    mcp.reset()  # Silent reset: no I2C error.
    clock["ms"] += 1000
    assert scanner.get_key_events(use_interrupts=True) == [(0, 0, False)]

    assert scanner.get_key_events(use_interrupts=True) == [(0, 0, True)]
    assert callback_calls and not scanner.needs_scan


def test_recovery_retries_until_bus_works(scanner_setup):
    scanner, mcp, clock, _ = scanner_setup

    mcp.fail = 5  # The first recovery attempts also fail.
    scanner.get_key_events(use_interrupts=True)

    for _ in range(10):
        clock["ms"] += 1000
        scanner.get_key_events(use_interrupts=True)
        if not scanner.needs_scan:
            break

    assert not scanner.needs_scan
    assert scanner._retry_count > 1
