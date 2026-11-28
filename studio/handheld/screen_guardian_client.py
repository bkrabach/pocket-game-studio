"""Small local IPC client; no privileged hardware writes or screen capture."""

import json
import math
import os
from pathlib import Path
import socket
import threading
import time


SOCKET_PATH = os.environ.get("POCKET_DISPLAY_STATE", "/var/run/pocket-game-studio-display") + "/guardian.sock"


def request(action, *, path=SOCKET_PATH, timeout=5, **fields):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(timeout)
        connection.connect(str(path))
        connection.sendall((json.dumps({"action": action, **fields}, allow_nan=False) + "\n").encode())
        packet = bytearray()
        while b"\n" not in packet:
            chunk = connection.recv(4096)
            if not chunk or len(packet) + len(chunk) > 16384:
                raise OSError("Invalid display guardian response")
            packet.extend(chunk)
    response = json.loads(packet.split(b"\n", 1)[0])
    if not response.get("ok"):
        raise OSError(response.get("error", "Display guardian operation failed"))
    return response["result"]


class ScreenActivityPublisher:
    """Nonblocking physical-event delivery for existing exclusive input readers.

    At most one IPC request and one latest timestamp exist at a time. Controls
    never wait for the service, and delayed delivery never manufactures a new
    human event. Failed sends wait for the next real input rather than replaying
    stale activity indefinitely while the application is otherwise unattended.
    """

    def __init__(self, path=SOCKET_PATH, *, clock=time.monotonic, sender=request):
        self.path, self.clock, self.sender = str(path), clock, sender
        self.lock, self.wake = threading.Lock(), threading.Event()
        self.pending = None
        self.last_queued = self.last_sent = -1.0
        self.last_error = None
        self.closed = False
        self.thread = threading.Thread(target=self._run, name="physical-screen-activity", daemon=True)
        self.thread.start()

    def publish(self, activity_at):
        if (type(activity_at) not in (int, float) or not math.isfinite(activity_at)
                or not 0 <= activity_at <= self.clock()):
            return False
        with self.lock:
            if self.closed or activity_at <= self.last_queued:
                return False
            self.last_queued = self.pending = activity_at
            self.wake.set()
        return True

    def _run(self):
        while True:
            self.wake.wait()
            with self.lock:
                self.wake.clear()
                if self.closed:
                    return
                stamp, self.pending = self.pending, None
            if stamp is None:
                continue
            try:
                self.sender("activity", path=self.path, activity_at=stamp)
                self.last_sent, self.last_error = stamp, None
            except (OSError, ValueError, TypeError) as error:
                self.last_error = str(error)[:256]

    def close(self):
        with self.lock:
            self.closed = True
            self.pending = None
            self.wake.set()


class GuardianHardware:
    """Cached guardian policy; no rendering/input call waits for local IPC."""

    manages_policy = True
    MAX_STATE_AGE = 1.0

    def __init__(self, path=SOCKET_PATH, clock=time.monotonic, sender=request):
        self.path, self.clock, self.sender = str(path), clock, sender
        self.cached, self.cached_at = None, -1
        self.sent_activity = -1.0
        self.pending_activity = self.pending_power = None
        self.last_error = None
        self.closed = False
        self.lock, self.wake = threading.Lock(), threading.Event()
        self.thread = threading.Thread(target=self._run, name="display-policy-state", daemon=True)
        self.thread.start()

    @classmethod
    def available(cls):
        if Path(SOCKET_PATH).exists():
            return cls()
        if os.geteuid() != 0:
            raise OSError("Screen protection service is not running")
        return None

    def _run(self):
        while True:
            with self.lock:
                self.wake.clear()
                if self.closed: return
                stamp, power = self.pending_activity, self.pending_power
                self.pending_activity = self.pending_power = None
            actions = []
            if stamp is not None: actions.append(("activity", {"activity_at": stamp}))
            if power is not None: actions.append((power, {}))
            if not actions: actions.append(("status", {}))
            for action, fields in actions:
                try:
                    result = self.sender(action, path=self.path, **fields)
                    with self.lock:
                        self.cached, self.cached_at = result, self.clock()
                        self.last_error = None
                except (OSError, ValueError, TypeError) as error:
                    with self.lock:
                        self.last_error = str(error)[:256]
                        self.cached_at = -1
            self.wake.wait(.2)

    def status(self):
        with self.lock:
            if self.cached is not None and self.cached_at >= 0 and self.clock() - self.cached_at <= self.MAX_STATE_AGE:
                return dict(self.cached)
            return {"blank": True, "owned": False, "lid_closed": True, "visible": False,
                    "last_user_activity": None, "protection_error": self.last_error or "Waiting for screen protection",
                    "reason": "Screen protection is unavailable; rendering is paused", "unavailable": True}

    def is_blank(self): return self.status()["blank"]
    def lid_closed(self): return self.status()["lid_closed"]
    def owns_blank(self): return self.status()["owned"]

    def _power(self, action):
        with self.lock:
            if not self.closed:
                self.pending_power = action
                self.wake.set()

    def blank(self):
        self._power("blank")
        return self.is_blank()

    def wake_owned_blank(self):
        self._power("wake")
        return not self.is_blank()

    def physical_activity(self, activity_at):
        if (type(activity_at) not in (int, float) or not math.isfinite(activity_at)
                or not 0 <= activity_at <= self.clock()):
            return
        with self.lock:
            if not self.closed and activity_at > self.sent_activity:
                self.sent_activity = self.pending_activity = activity_at
                self.wake.set()

    def close(self):
        with self.lock:
            self.closed = True
            self.pending_activity = self.pending_power = None
            self.wake.set()
