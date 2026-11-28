"""Original evdev timestamps for screen activity; never substitute poll time."""

import fcntl
import math
import struct
import time


EVIOCSCLOCKID = 0x400445A0


def set_monotonic_clock(descriptor):
    """Select the same clock used by display leases on this evdev descriptor.

    Input can still work when the kernel refuses this ioctl, but its timestamps
    then cannot authorize a screen wake. Callers expose that degraded state.
    """
    try:
        fcntl.ioctl(descriptor, EVIOCSCLOCKID, struct.pack("i", time.CLOCK_MONOTONIC))
    except OSError:
        return False
    return True


def event_timestamp(seconds, microseconds, now=None):
    """Return a validated original timestamp from a configured descriptor.

    Keep delayed events' original age. The guardian applies its idle deadline
    and lid-close epoch; replacing an old timestamp with now would defeat both.
    """
    if type(seconds) is not int or type(microseconds) is not int:
        return None
    if seconds < 0 or not 0 <= microseconds < 1_000_000:
        return None
    now = time.monotonic() if now is None else now
    if type(now) not in (int, float) or not math.isfinite(now):
        return None
    stamp = seconds + microseconds / 1_000_000
    return stamp if math.isfinite(stamp) and 0 <= stamp <= now else None
