"""Stock RG DS Plus volume handoff; no mixer commands or display operations."""

from pathlib import Path
import threading

# Verified in the installed stock NDS and ports helpers. These are Pulse
# percentages, not linear PCM gain or hardware amplifier register values.
PULSE_LEVELS = (0, 22, 36, 44, 50, 56, 62, 70, 80, 90, 100)
LEVEL_PATH = "/sys/class/anbernic_misc/openbor_volume"


def valid_level(value):
    if type(value) is not int or not 0 <= value < len(PULSE_LEVELS):
        raise ValueError("Stock volume must be a level from 0 to 10")
    return value


class StockVolumeState:
    """Only the guardian owns this fixed write; clients cannot supply a path.

    Compare/commit is serialized between guardian clients. Stock programs write
    the kernel node directly, so readback also detects an outside writer; there
    is no claim of a kernel compare-and-swap primitive.
    """

    def __init__(self, path=LEVEL_PATH):
        self.path = Path(path)
        self.lock = threading.Lock()

    def read(self):
        return valid_level(int(self.path.read_text().strip()))

    def dispatch(self, message):
        action = message.get("action")
        if action == "volume/get" and set(message) == {"action"}:
            with self.lock:
                return {"level": self.read(), "maximum": 10}
        if action != "volume/commit" or set(message) != {"action", "expected_level", "level"}:
            raise ValueError("Unknown stock-volume operation")
        expected, target = valid_level(message["expected_level"]), valid_level(message["level"])
        with self.lock:
            current = self.read()
            if current != expected:
                return {"committed": False, "level": current, "maximum": 10}
            if target != current:
                self.path.write_text(str(target) + "\n")
            observed = self.read()
            return {"committed": observed == target, "level": observed, "maximum": 10}
