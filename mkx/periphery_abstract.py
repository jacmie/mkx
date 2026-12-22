import digitalio

from mkx.diode_orientation import DiodeOrientation
from mkx.matrix_scanner import MatrixScanner


class PeripheryAbstract:
    def __init__(
        self,
        device_id,
        col_pins,
        row_pins,
        *,
        diode_orientation=DiodeOrientation.COL2ROW,
        pull=digitalio.Pull.DOWN,
        warmup_cycles=100,
        use_rp_pio=True,
        use_keypad_scan=True,
        recover_callback=None,
        health_check_ms=1000,
    ):
        self.device_id = device_id or "unknown"

        self.matrix_scanner = MatrixScanner(
            cols=col_pins,
            rows=row_pins,
            diode_orientation=diode_orientation,
            pull=pull,
            warmup_cycles=warmup_cycles,
            use_rp_pio=use_rp_pio,
            use_keypad_scan=use_keypad_scan,
            recover_callback=recover_callback,
            health_check_ms=health_check_ms,
        )

    @property
    def needs_scan(self) -> bool:
        """True while the matrix scanner recovers from an I2C error."""
        return self.matrix_scanner.needs_scan

    def get_key_events(self, use_interrupts=False) -> list[tuple[int, int, bool]]:
        """Returns a list of (col, row, pressed) events"""
        return self.matrix_scanner.get_key_events(use_interrupts)

    def receive(self, verbose=False) -> list[dict]:
        """Return list of incoming messages as parsed dicts."""
        raise NotImplementedError(
            "Subclass of the PeripheryAbstract must implement receive()"
        )

    def send(self, msg_type: str, data: dict, verbose=False):
        """Send a structured message to the peripheral."""
        raise NotImplementedError(
            "Subclass of the PeripheryAbstract must implement send()"
        )
