# Batched I/O for matrix pins behind I2C port expanders (MCP23017, MCP23008).
#
# The adafruit_mcp230xx DigitalInOut does one I2C read for each pin read and
# one read plus one write for each pin write. This module reads the GPIO
# register of each chip once and writes it once, so one matrix scan needs
# about 10 times fewer I2C transactions.


def is_expander_pin(pin) -> bool:
    """Return True if the pin is an adafruit_mcp230xx DigitalInOut."""
    # Check the type of _pin. A test mock creates any attribute, but not an int.
    return isinstance(getattr(pin, "_pin", None), int) and hasattr(
        getattr(pin, "_mcp", None), "gpio"
    )


class ExpanderPorts:
    """Keeps a copy of the output latch of each chip and does batched reads and writes."""

    @staticmethod
    def is_eligible(drive_pins, sense_pins) -> bool:
        pins = list(drive_pins) + list(sense_pins)
        return bool(pins) and all(is_expander_pin(p) for p in pins)

    def __init__(self, drive_pins, sense_pins):
        self.chips = []

        def chip_index(mcp):
            for i, chip in enumerate(self.chips):
                if chip is mcp:
                    return i
            self.chips.append(mcp)
            return len(self.chips) - 1

        # (chip index, bit mask) for each pin, in the order of the pin lists.
        self.drive = [(chip_index(p._mcp), 1 << p._pin) for p in drive_pins]
        self.sense = [(chip_index(p._mcp), 1 << p._pin) for p in sense_pins]

        self.drive_chips = sorted({c for c, _ in self.drive})
        self.sense_chips = sorted({c for c, _ in self.sense})

        # Expected IODIR bits: 0 = output (drive), 1 = input (sense).
        self.iodir_mask = [0] * len(self.chips)
        self.iodir_value = [0] * len(self.chips)
        for c, m in self.drive:
            self.iodir_mask[c] |= m
        for c, m in self.sense:
            self.iodir_mask[c] |= m
            self.iodir_value[c] |= m

        self.latch = [0] * len(self.chips)

    def refresh(self):
        """Read the GPIO register of all chips once.

        The read updates the latch copy of the drive chips. Other output pins on
        the same chip (for example LEDs) keep their values. The read also clears
        the interrupt of the chip.
        """
        for i, chip in enumerate(self.chips):
            self.latch[i] = chip.gpio

    def set_drive(self, index, value: bool):
        """Change one drive bit in the latch copy. Returns the chip index."""
        c, m = self.drive[index]
        if value:
            self.latch[c] |= m
        else:
            self.latch[c] &= ~m
        return c

    def set_all_drive(self, value: bool):
        for i in range(len(self.drive)):
            self.set_drive(i, value)

    def write(self, chip):
        self.chips[chip].gpio = self.latch[chip]

    def write_drive_chips(self):
        for c in self.drive_chips:
            self.write(c)

    def read_sense(self, out: list):
        """Read each sense chip once and put the value of each sense pin in out."""
        values = {c: self.chips[c].gpio for c in self.sense_chips}
        for i, (c, m) in enumerate(self.sense):
            out[i] = 1 if values[c] & m else 0

    def config_ok(self) -> bool:
        """Return False if a chip lost its pin directions (for example after a reset).

        After a power-on reset, IODIR is 0xFFFF, so the drive pins are inputs.
        """
        for c, chip in enumerate(self.chips):
            if (chip.iodir & self.iodir_mask[c]) != self.iodir_value[c]:
                return False
        return True
