"""Physical lower digitizer access shared by the game and studio.

Input ownership is transferred explicitly before enabling an exclusive grab.
"""

import fcntl
import os
from pathlib import Path
import struct
import time

try:
    from screen_guardian_client import ScreenActivityPublisher
    from event_clock import set_monotonic_clock, event_timestamp
except ImportError:
    from .screen_guardian_client import ScreenActivityPublisher
    from .event_clock import set_monotonic_clock, event_timestamp


class WakeTouchGate:
    """Consume the whole contact that woke the display, including a later up."""

    def __init__(self):
        self.owner = None
        self.blocked_through = 0

    def filter(self, panel, samples, *, was_visible):
        if panel is not self.owner:
            self.owner, self.blocked_through = panel, 0
        if not was_visible:
            self.blocked_through = max(self.blocked_through, panel.contact_serial)
        return [point for serial, point in samples if serial > self.blocked_through]


class PanelTouch:
    """Read the physical lower digitizer when Weston routes touch to the top."""

    event = struct.Struct("@llHHi")

    def __init__(self):
        self.fd = None
        self.exclusive = False
        self.x = self.y = 0
        self.pressed = self.released = False
        self.dropped = False
        self.slot = 0
        self.primary = None
        self.next_probe = 0
        self.activity_publisher = None
        self.physical_activity_at = 0.0
        self.clock_configured = False
        self.clock_error = None
        self.contact_serial = self.tap_serial = 0
        self.last_contact_at = None
        self.open()

    def open(self):
        self.next_probe = time.monotonic() + 1
        for name in Path("/sys/class/input").glob("event*/device/name"):
            try:
                if name.read_text().strip() != "gt9xx-0":
                    continue
                if "/devices/virtual/" in str(name.parent.resolve()):
                    continue
                self.fd = os.open(Path("/dev/input") / name.parents[1].name, os.O_RDONLY | os.O_NONBLOCK)
                self.clock_configured = set_monotonic_clock(self.fd)
                self.clock_error = None if self.clock_configured else "Touch input clock is not trusted for screen activity"
                # evdev omits axis events when a value has not changed since the previous tap.
                absolute_axis = 0x80184540  # EVIOCGABS(ABS_X), followed by ABS_Y
                self.x, self.y = (
                    struct.unpack("=6i", fcntl.ioctl(self.fd, absolute_axis + axis, bytes(24)))[0]
                    for axis in (0, 1)
                )
                if self.exclusive:
                    fcntl.ioctl(self.fd, 0x40044590, 1)  # EVIOCGRAB
            except OSError:
                self.close()
                continue
            self.slot, self.primary = 0, None
            self.pressed = self.released = self.dropped = False
            if self.activity_publisher is None:
                self.activity_publisher = ScreenActivityPublisher()
            return

    def _physical_activity(self, stamp):
        if stamp is None:
            return
        self.physical_activity_at = max(self.physical_activity_at, stamp)
        if self.activity_publisher is not None:
            self.activity_publisher.publish(stamp)

    def taps(self):
        if self.fd is None:
            if time.monotonic() >= self.next_probe:
                self.open()
            if self.fd is None:
                return
        while True:
            try:
                data = os.read(self.fd, self.event.size * 32)
            except BlockingIOError:
                return
            except OSError:
                self.close()
                return
            if not data:
                return
            for seconds, micros, kind, code, value in self.event.iter_unpack(data):
                stamp = event_timestamp(seconds, micros) if self.clock_configured else None
                if kind == 0 and code == 3:  # SYN_DROPPED
                    self.primary = None
                    self.pressed = self.released = False
                    self.dropped = True
                elif self.dropped:
                    if kind == 0 and code == 0:
                        self.dropped = False
                elif kind == 3 and code == 47:
                    self.slot = value
                elif kind == 3 and code == 57:
                    if value >= 0 and self.primary is None and not self.released:
                        if not self.pressed:
                            self.contact_serial += 1
                            self.last_contact_at = stamp
                        self.primary = self.slot
                        self._physical_activity(stamp)
                    elif value < 0 and self.primary == self.slot:
                        self.primary = None
                        self.released = True
                        self._physical_activity(stamp)
                elif kind == 3 and (code == 0 or (code == 53 and self.primary == self.slot)):
                    self.x = value
                elif kind == 3 and (code == 1 or (code == 54 and self.primary == self.slot)):
                    self.y = value
                elif kind == 1 and code == 330:
                    if value and not self.pressed and self.primary is None:
                        self.contact_serial += 1
                        self.last_contact_at = stamp
                    if bool(value) != self.pressed:
                        self._physical_activity(stamp)
                    self.released |= self.pressed and not value
                    self.pressed = bool(value)
                elif kind == 0 and code == 0 and self.released:
                    self.released = False
                    self.tap_serial = self.contact_serial
                    yield self.x, self.y

    def set_exclusive(self, enabled):
        if enabled == self.exclusive:
            return
        if enabled and self.fd is None:
            self.open()
            if self.fd is None:
                raise RuntimeError("The touch screen couldn’t connect. Try sign-in again.")
        if self.fd is not None:
            try:
                fcntl.ioctl(self.fd, 0x40044590, int(enabled))  # EVIOCGRAB
            except OSError as error:
                if enabled:
                    raise RuntimeError("The touch screen is busy. Try sign-in again.") from error
                self.close()
        self.exclusive = enabled

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        if self.activity_publisher is not None:
            self.activity_publisher.close()
            self.activity_publisher = None

