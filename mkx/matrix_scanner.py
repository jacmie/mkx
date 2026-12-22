import digitalio, time
from keypad import Event as KeyEvent

from mkx.diode_orientation import DiodeOrientation
from mkx import matrix_scanner_rp_pio as rp_pio
from mkx import matrix_scanner_keypad as keypad_scan
from mkx.matrix_scanner_expander import ExpanderPorts
from mkx.ansi_colors import Ansi, Ansi256

# COL2ROW:
# [ Column (output) ] → [ + anode ]---|>|---[ - cathode (diode | ) ] → [ Row (input) ]

# ROW2COL:
# [ Row (output) ] → [ + anode ]---|>|---[ - cathode (diode | ) ] → [ Column (input) ]


def _ticks_ms():
    return time.monotonic_ns() // 1_000_000


def ensure_digital_in_out(pin):
    # Check if the object looks like a DigitalInOut (has the right interface)
    if (
        hasattr(pin, "switch_to_input")
        and hasattr(pin, "switch_to_output")
        and hasattr(pin, "value")
    ):
        return pin
    return digitalio.DigitalInOut(pin)


class MatrixScanner:
    """Internal scan-engine used by PeripheryAbstract; not meant for direct user instantiation."""

    def __init__(
        self,
        cols,
        rows,
        diode_orientation,
        pull,
        warmup_cycles,
        use_rp_pio=False,
        use_keypad_scan=False,
        recover_callback=None,
        health_check_ms=1000,
    ):
        """
        recover_callback: called with no arguments after an I2C error, before
            the pins are configured again. Use it to write the registers of the
            port expanders that MKX does not set (IOCON, GPINTEN, INTCON, ...).
        health_check_ms: how often to make sure that the port expanders did not
            reset. Applies only to pins behind an MCP230xx expander.
        """
        self.len_cols = len(cols)
        self.len_rows = len(rows)
        self.diode_orientation = diode_orientation
        self.pull = pull

        # Pin overlap check
        unique_pins = {repr(c) for c in cols} | {repr(r) for r in rows}
        assert (
            len(unique_pins) == self.len_cols + self.len_rows
        ), "Cannot use a pin as both a column and row"

        # Set diode_orientation
        if self.diode_orientation == DiodeOrientation.COL2ROW:
            self.anodes = cols
            self.cathodes = rows
        elif self.diode_orientation == DiodeOrientation.ROW2COL:
            self.anodes = rows
            self.cathodes = cols
        else:
            raise ValueError(f"Invalid Diode Orientation: {self.diode_orientation}")

        # Set pins
        if self.pull == digitalio.Pull.DOWN:
            self.drive_pins = self.anodes
            self.sense_pins = self.cathodes
        elif self.pull == digitalio.Pull.UP:
            self.drive_pins = self.cathodes
            self.sense_pins = self.anodes
        else:
            raise ValueError(f"Invalid Pull: {self.pull}")

        self._accelerated_scanner = None
        self._expander = None

        self.recover_callback = recover_callback
        self.health_check_ms = health_check_ms
        self._bus_error = False
        self._retry_count = 0
        self._retry_at_ms = 0
        self._next_check_ms = 0

        if use_rp_pio and rp_pio.RpPioMatrixScanner.is_eligible(
            self.drive_pins, self.sense_pins
        ):
            self._accelerated_scanner = rp_pio.RpPioMatrixScanner(
                self.drive_pins, self.sense_pins, self.pull
            )
            print(
                f"{Ansi256.MINT}MatrixScanner: using rp2pio for matrix scanning{Ansi.RESET}"
            )
            print()
        elif use_keypad_scan and keypad_scan.KeypadMatrixScanner.is_eligible(
            cols, rows
        ):
            self._accelerated_scanner = keypad_scan.KeypadMatrixScanner(
                cols, rows, self.diode_orientation
            )
            print(
                f"{Ansi256.MINT}MatrixScanner: using keypad for matrix scanning{Ansi.RESET}"
            )
            print()
        else:
            self._init_digitalio_scan()
            if ExpanderPorts.is_eligible(self.drive_pins, self.sense_pins):
                self._expander = ExpanderPorts(self.drive_pins, self.sense_pins)
                print(
                    f"{Ansi256.MINT}MatrixScanner: using batched port expander I/O for matrix scanning{Ansi.RESET}"
                )
            else:
                print(
                    f"{Ansi256.MINT}MatrixScanner: using digitalio for matrix scanning{Ansi.RESET}"
                )
            print()

        initial_val = 1 if pull is digitalio.Pull.UP else 0
        self.state = bytearray([initial_val] * (self.len_cols * self.len_rows))
        self._state_backup = bytearray(self.state)
        self._sense_values = [0] * len(self.sense_pins)
        time.sleep(1)

        # Run safety warmup cycles before hardware pins stabilize
        for _ in range(warmup_cycles):
            _ = self.get_key_events(use_interrupts=False)  # Throw away events
            time.sleep(0.001)

    def _init_digitalio_scan(self):
        # In CircuitPython, to use a GPIO pin, wrap it in a digitalio.DigitalInOut(pin) object.
        self.drive_pins = [ensure_digital_in_out(p) for p in self.drive_pins]
        self.sense_pins = [ensure_digital_in_out(p) for p in self.sense_pins]

        # Start with all drive pins in the resting state, so that the first scan
        # does not see the keys of all rows at the same time.
        resting = self.pull is digitalio.Pull.UP

        # Set drive and sense pin roles
        for pin in self.drive_pins:
            pin.switch_to_output(value=resting)
        for pin in self.sense_pins:
            pin.switch_to_input(pull=self.pull)

    @property
    def needs_scan(self) -> bool:
        """True while the scanner recovers from an I2C error.

        The caller must then call get_key_events() even if no interrupt is active.
        """
        return self._bus_error

    def get_key_events(self, use_interrupts: bool) -> list[tuple[int, int, bool]]:
        if self._accelerated_scanner is not None:
            return self._accelerated_scanner.get_key_events(self)

        now = _ticks_ms()

        if self._bus_error:
            if now < self._retry_at_ms:
                return []
            if not self._recover(now):
                return []

        # Keep a copy of the state. If an I2C error stops a scan, the events found
        # before the error are lost, so the state must go back to this copy.
        self._state_backup[:] = self.state

        try:
            if self._expander is not None and now >= self._next_check_ms:
                self._next_check_ms = now + self.health_check_ms
                if not self._expander.config_ok():
                    events = self._enter_bus_error(
                        now, "port expander lost its configuration (chip reset?)"
                    )
                    self._retry_at_ms = now  # Configure it again on the next call.
                    return events

            return self._scan(use_interrupts)

        except OSError as e:
            self.state[:] = self._state_backup
            return self._enter_bus_error(now, f"I2C error: {e}")

    # --- Bus error recovery ---

    def _enter_bus_error(self, now, reason) -> list[tuple[int, int, bool]]:
        if not self._bus_error:
            self._bus_error = True
            self._retry_count = 0

        print(f"{Ansi256.LIGHT_ORANGE}MatrixScanner: {reason}{Ansi.RESET}")

        # Wait 10, 20, 40 ... ms before the next try. The maximum is 1 s.
        delay = min(10 << min(self._retry_count, 7), 1000)
        self._retry_count += 1
        self._retry_at_ms = now + delay

        # Release all pressed keys, so that no key (for example a modifier)
        # stays pressed on the host while the scanner cannot read the matrix.
        return self._release_all()

    def _recover(self, now) -> bool:
        try:
            # The callback configures the chips again (IOCON, GPINTEN, ...).
            if self.recover_callback is not None:
                self.recover_callback()

            # Set the pin directions and pull-ups again.
            self._init_digitalio_scan()

            if self._expander is not None and not self._expander.config_ok():
                raise OSError("pin directions do not match after re-init")

        except OSError as e:
            self._enter_bus_error(now, f"recovery failed: {e}")
            return False

        self._bus_error = False
        self._next_check_ms = now + self.health_check_ms
        print(
            f"{Ansi256.MINT}MatrixScanner: recovered after "
            f"{self._retry_count} attempt(s){Ansi.RESET}"
        )
        return True

    def _release_all(self) -> list[tuple[int, int, bool]]:
        raw_events = []
        resting_val = 1 if self.pull is digitalio.Pull.UP else 0
        n_sense = len(self.sense_pins)

        for ba_idx in range(len(self.state)):
            if self.state[ba_idx] != resting_val:
                self.state[ba_idx] = resting_val
                self._append_event(
                    ba_idx // n_sense, ba_idx % n_sense, False, raw_events
                )

        return raw_events

    # --- Scan ---

    def _set_drive(self, index, value):
        if self._expander is not None:
            self._expander.write(self._expander.set_drive(index, value))
        else:
            self.drive_pins[index].value = value

    def _set_all_drive(self, value):
        if self._expander is not None:
            self._expander.set_all_drive(value)
            self._expander.write_drive_chips()
        else:
            for pin in self.drive_pins:
                pin.value = value

    def _read_sense(self, out):
        if self._expander is not None:
            self._expander.read_sense(out)
        else:
            for i, pin in enumerate(self.sense_pins):
                out[i] = int(pin.value)

    def _scan(self, use_interrupts):
        raw_events = []
        output_active = (
            self.pull is not digitalio.Pull.UP
        )  # True if pull = digitalio.Pull.DOWN
        input_active_val = (
            0 if self.pull is digitalio.Pull.UP else 1
        )  # What value means "pressed"
        values = self._sense_values
        n_sense = len(self.sense_pins)
        ba_idx = 0  # Index into the flat state byte array

        if self._expander is not None:
            # Read all chips once. This also clears their interrupts.
            self._expander.refresh()
        elif use_interrupts:
            # Read the pins once to clear
            for pin in self.sense_pins:
                _ = pin.value

        if use_interrupts:
            # Isolate rows safely by resetting them to resting states first
            self._set_all_drive(not output_active)

        for out_idx in range(len(self.drive_pins)):
            # Actively drive ONLY the current row line
            self._set_drive(out_idx, output_active)

            self._read_sense(values)
            for in_idx in range(n_sense):
                ba_idx = self._process_value(
                    values[in_idx], ba_idx, input_active_val, out_idx, in_idx, raw_events
                )

            # Drop it back to resting state
            self._set_drive(out_idx, not output_active)

        if use_interrupts:
            # Drive all rows simultaneously so a new key edge can trip the MCU
            self._set_all_drive(output_active)

        return raw_events

    def _process_value(
        self, new_val, ba_idx, input_active_val, out_idx, in_idx, raw_events
    ) -> int:
        old_val = self.state[ba_idx]

        if old_val != new_val:
            self.state[ba_idx] = new_val
            self._append_event(
                out_idx, in_idx, new_val == input_active_val, raw_events
            )

        return ba_idx + 1

    def _append_event(self, out_idx, in_idx, pressed, raw_events):
        if self.diode_orientation == DiodeOrientation.COL2ROW:
            col = out_idx
            row = in_idx
        else:
            row = out_idx
            col = in_idx

        if col < self.len_cols and row < self.len_rows:
            raw_events.append((col, row, pressed))
        else:
            print(f"Ignoring out-of-bounds key event: col={col}, row={row}")
