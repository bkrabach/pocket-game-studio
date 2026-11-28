"""Local controller input for the RG DS Plus fullscreen game player."""

import fcntl
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import secrets
import struct
import threading
import time

from system_volume import SystemVolume
from screen_guardian_client import ScreenActivityPublisher
from event_clock import event_timestamp, set_monotonic_clock


INPUT_EVENT = struct.Struct("@llHHi")
EVIOCGRAB = 0x40044590
ARROW_KEYS = {103: "ArrowUp", 105: "ArrowLeft", 106: "ArrowRight", 108: "ArrowDown",
              544: "ArrowUp", 545: "ArrowDown", 546: "ArrowLeft", 547: "ArrowRight"}
STICK_AXES = (2, 3, 4, 5)
AXES = {2: ("ArrowLeft", "ArrowRight", 1400), 3: ("ArrowUp", "ArrowDown", 1400),
        16: ("ArrowLeft", "ArrowRight", 1), 17: ("ArrowUp", "ArrowDown", 1)}
# Stock gamecontrollerdb labels, matched to the kernel's js0 button map.
PAD_BUTTONS = {304: "A", 305: "B", 306: "Y", 307: "X",
               308: "L", 309: "R", 310: "menu", 311: "start", 312: "select",
               313: "L3", 314: "L2", 315: "R2", 316: "R3", 354: "Button354"}


class GameInputs:
    """Own the handheld controls while Pocket Game Studio is open."""

    def __init__(self):
        self.volume = SystemVolume()
        self.screen_activity = ScreenActivityPublisher()
        # Monotonic human input only; game frames and remote input never renew it.
        self.physical_activity_at = 0.0
        self.activity_axes = {}
        self.monotonic_devices = set()
        self.clock_error = None
        self.devices = {}
        self.values = {}
        self.held = set()
        self.stick = dict.fromkeys(STICK_AXES, 0)
        for name in Path("/sys/class/input").glob("event*/device/name"):
            if "/devices/virtual/" in str(name.resolve()):
                continue
            try:
                label = name.read_text().strip()
            except OSError:
                continue
            if label in ("ANBERNIC-rk3568-keys", "dierct-keys-polled", "adc-keys"):
                try:
                    descriptor = os.open(Path("/dev/input") / name.parents[1].name, os.O_RDONLY | os.O_NONBLOCK)
                    self.devices[descriptor] = label
                    if set_monotonic_clock(descriptor):
                        self.monotonic_devices.add(descriptor)
                    else:
                        self.clock_error = "Controller event clock is unavailable; input cannot wake the screen."
                    fcntl.ioctl(descriptor, EVIOCGRAB, 1)
                except OSError:
                    self.close()
                    raise

    def close(self):
        self.volume.close()
        self.screen_activity.close()
        for descriptor in self.devices:
            os.close(descriptor)
        self.devices.clear()

    def pointer_vector(self):
        pairs = ((self.stick[2], self.stick[3]), (self.stick[4], self.stick[5]))
        x, y = max(pairs, key=lambda pair: abs(pair[0]) + abs(pair[1]))
        return tuple(0 if abs(value) <= 700 else (value - (700 if value > 0 else -700)) / 3396
                     for value in (x, y))

    def read(self, *, stick_pointer=False):
        events = []
        for descriptor, label in self.devices.items():
            # Continuous/noisy input cannot monopolize display/lid polling.
            for _ in range(4):
                try:
                    packet = os.read(descriptor, INPUT_EVENT.size * 48)
                except BlockingIOError:
                    break
                if not packet:
                    break
                for sec, usec, kind, code, value in INPUT_EVENT.iter_unpack(packet):
                    events.append((sec, usec, descriptor, kind, code, value, label))
        for seconds, microseconds, descriptor, kind, code, value, label in sorted(events, key=lambda event: event[:2]):
            before_activity = getattr(self, "physical_activity_at", 0)
            stamp = (event_timestamp(seconds, microseconds)
                     if descriptor in getattr(self, "monotonic_devices", set()) else None)
            if kind == 1 and value == 1:
                if stamp is not None:
                    self.physical_activity_at = max(before_activity, stamp)
            elif kind == 3 and label == "ANBERNIC-rk3568-keys" and code in (*STICK_AXES,16,17):
                # Small resting-stick jitter is not evidence of a person.
                axes = getattr(self, "activity_axes", {})
                previous = axes.get((descriptor, code), 0)
                threshold = 250 if code in STICK_AXES else 1
                if abs(value - previous) >= threshold and (abs(value) > 700 or code in (16, 17)):
                    if stamp is not None:
                        self.physical_activity_at = max(before_activity, stamp)
                    axes[(descriptor, code)] = value
                elif abs(value) <= 700 and code in STICK_AXES:
                    axes[(descriptor, code)] = value
                self.activity_axes = axes
            if getattr(self, "physical_activity_at", 0) > before_activity:
                publisher = getattr(self, "screen_activity", None)
                if publisher is not None:
                    publisher.publish(self.physical_activity_at)
            if kind == 1 and code in (114, 115):
                if value in (1, 2):
                    self.volume.adjust(1 if code == 115 else -1)
                continue
            if kind == 1 and value == 2:
                continue
            source = descriptor, kind, code
            key = None
            gamepad = label == "ANBERNIC-rk3568-keys"
            if kind == 3 and gamepad and code in STICK_AXES:
                self.stick[code] = value
            if kind == 1 and value:
                key = ARROW_KEYS.get(code)
                if gamepad:
                    key = PAD_BUTTONS.get(code, key)
                elif label == "adc-keys" and code == 158:
                    key = "menu"
            elif kind == 3 and gamepad and code in AXES:
                if not stick_pointer or code not in STICK_AXES:
                    negative, positive, threshold = AXES[code]
                    key = positive if value >= threshold else negative if value <= -threshold else None
            elif kind != 1:
                continue
            old = self.values.pop(source, None)
            if key:
                self.values[source] = key
            if old == key:
                continue
            if old and old not in self.values.values():
                self.held.remove(old)
                yield old, False
            if key and key not in self.held:
                self.held.add(key)
                yield key, True


class InputStream:
    """Exchange controls and bounded display state with the local player."""

    def __init__(self, origin, progress_path=None):
        self.token = secrets.token_hex(16)
        self.listeners = set()
        self.held = set()
        self.lock = threading.Lock()
        self.closed = threading.Event()
        self.map_state = None
        self.map_received = 0
        owner = self

        class StreamHandler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                if (self.headers.get("Origin") not in {None, origin}
                        or not hmac.compare_digest(self.path, "/" + owner.token)):
                    self.send_error(404)
                    return
                listener = queue.Queue(maxsize=32)
                with owner.lock:
                    owner.listeners.add(listener)
                    for key in sorted(owner.held):
                        listener.put_nowait({"key": key, "down": True})
                try:
                    self.connection.settimeout(2)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Access-Control-Allow-Origin", origin)
                    self.end_headers()
                    while not owner.closed.is_set():
                        try:
                            data = "data: " + json.dumps(listener.get(timeout=1)) + "\n\n"
                        except queue.Empty:
                            data = ": still here\n\n"
                        self.wfile.write(data.encode())
                        self.wfile.flush()
                except OSError:
                    pass
                finally:
                    with owner.lock:
                        owner.listeners.discard(listener)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), StreamHandler)
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .05}, daemon=True).start()

    def send(self, key, down):
        with self.lock:
            (self.held.add if down else self.held.discard)(key)
            for listener in self.listeners:
                if not listener.full():
                    listener.put_nowait({"key": key, "down": down})

    def release_keys(self):
        with self.lock:
            held = tuple(self.held)
        for key in held:
            self.send(key, False)

    def close(self):
        with self.lock:
            self.closed.set()
        self.server.shutdown()
        self.server.server_close()
