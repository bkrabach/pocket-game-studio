"""Put the stock Chromium sign-in and touch input on the RG DS lower panel."""

import array
from contextlib import suppress
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import socket
import struct
import subprocess
import threading
import time

WORDS = struct.Struct("=II")
INPUT_EVENT = struct.Struct("@llHHi")
CLICK_BUTTONS = {"R": 272, "L": 273}
EDGE_TOP, EDGE_BOTTOM = 14, 753
CHAR_KEYS = {}
for row, shifted, start in (("1234567890-=", "!@#$%^&*()_+", 2),
                            ("qwertyuiop[]", "QWERTYUIOP{}", 16),
                            ("asdfghjkl;'`", 'ASDFGHJKL:"~', 30),
                            ("zxcvbnm,./", "ZXCVBNM<>?", 44)):
    for offset, (plain, capital) in enumerate(zip(row, shifted)):
        CHAR_KEYS[plain] = (start + offset, False)
        CHAR_KEYS[capital] = (start + offset, True)
CHAR_KEYS.update({"\\": (43, False), "|": (43, True), " ": (57, False)})
SPECIAL_KEYS = {"tab": 15, "enter": 28, "erase": 14}


class FullscreenOutput:
    """Relay browser Wayland traffic, selecting one output for fullscreen."""

    def __init__(self, path, *, lower, native_keyboard=False):
        runtime = Path(os.environ["XDG_RUNTIME_DIR"])
        display = os.environ.get("WAYLAND_DISPLAY", "wayland-0")
        self.upstream = str(runtime / display)
        info = subprocess.check_output(["wayland-info"], text=True, timeout=4)
        outputs = [(int(x), int(name)) for name, x in re.findall(
            r"interface: 'wl_output'[^\n]*name:\s+(\d+)\n\s*x:\s*(-?\d+)", info)]
        if len(outputs) != 2 or outputs[0][0] == outputs[1][0]:
            raise RuntimeError("Couldn’t find both handheld displays.")
        self.output = (max(outputs) if lower else min(outputs))[1]
        self.native_keyboard = native_keyboard
        self.path = str(path)
        self.lock = threading.Lock()
        self.connections = set()
        self.closed = threading.Event()
        self.server = socket.socket(socket.AF_UNIX)
        self.server.bind(self.path)
        self.server.listen()
        self.server.settimeout(.3)
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while not self.closed.is_set():
            try:
                client, _ = self.server.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            server = socket.socket(socket.AF_UNIX)
            try:
                server.connect(self.upstream)
            except OSError:
                client.close()
                server.close()
                continue
            pair = (client, server)
            with self.lock:
                if self.closed.is_set():
                    client.close()
                    server.close()
                    break
                self.connections.add(pair)
            objects = {}
            lock = threading.Lock()
            threading.Thread(target=self.relay, args=(pair, True, objects, lock), daemon=True).start()
            threading.Thread(target=self.relay, args=(pair, False, objects, lock), daemon=True).start()

    def relay(self, pair, outgoing, objects, lock):
        source, target = pair if outgoing else pair[::-1]
        try:
            while not self.closed.is_set():
                descriptors = array.array("i")
                try:
                    header = self.read(source, WORDS.size, descriptors)
                    object_id, code = WORDS.unpack(header)
                    length, opcode = code >> 16, code & 0xffff
                    if length < WORDS.size or length % 4:
                        raise OSError("Invalid Wayland frame")
                    payload = self.read(source, length - WORDS.size, descriptors)
                    with lock:
                        payload = self.route(outgoing, objects, object_id, opcode, payload)
                    if payload is not None:
                        frame = header + payload
                        data = [(socket.SOL_SOCKET, socket.SCM_RIGHTS, descriptors)] if descriptors else []
                        self.send_frame(outgoing, target, frame, data)
                finally:
                    for descriptor in descriptors:
                        os.close(descriptor)
        except (OSError, EOFError, struct.error):
            pass
        finally:
            self.disconnect(pair)

    def send_frame(self, outgoing, target, frame, data):
        """Send outside the protocol-state lock so the reverse direction remains live."""
        size = target.sendmsg([frame], data)
        if size < len(frame):
            target.sendall(frame[size:])

    @staticmethod
    def read(sock, length, descriptors):
        result = bytearray()
        while len(result) < length:
            block, controls, flags, _ = sock.recvmsg(length - len(result), socket.CMSG_SPACE(1024))
            for level, kind, data in controls:
                if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                    descriptors.frombytes(data[:len(data) - len(data) % descriptors.itemsize])
            if flags & socket.MSG_CTRUNC:
                raise OSError("Truncated Wayland descriptors")
            if not block:
                raise EOFError
            result.extend(block)
        return bytes(result)

    def route(self, outgoing, objects, object_id, opcode, payload):
        if object_id == 1:
            if outgoing and opcode == 1:  # wl_display.get_registry
                objects[struct.unpack("=I", payload)[0]] = b"wl_registry"
            if not outgoing and opcode == 1:  # wl_display.delete_id
                objects.pop(struct.unpack("=I", payload)[0], None)
        kind = objects.get(object_id)
        if kind == b"wl_registry" and opcode == 0:
            name, size = WORDS.unpack_from(payload)
            interface = payload[8:8 + size - 1]
            if outgoing:
                created = struct.unpack_from("=I", payload, len(payload) - 4)[0]
                objects[created] = interface
            elif ((interface == b"wl_output" and name != self.output) or
                  (self.native_keyboard and interface.startswith(b"zwp_text_input_manager_"))):
                objects[("hidden", name)] = True
                return None
        if not outgoing and kind == b"wl_registry" and opcode == 1:
            name = struct.unpack("=I", payload)[0]
            if objects.pop(("hidden", name), False):
                return None
        if outgoing and kind == b"xdg_wm_base" and opcode == 2:  # get_xdg_surface
            objects[struct.unpack_from("=I", payload)[0]] = b"xdg_surface"
        if outgoing and kind == b"xdg_surface" and opcode == 1:  # get_toplevel
            objects[struct.unpack("=I", payload)[0]] = b"xdg_toplevel"
        if outgoing and kind == b"xdg_toplevel" and opcode == 11:  # set_fullscreen(wl_output)
            output = next((key for key, value in objects.items() if value == b"wl_output"), None)
            if output:
                return struct.pack("=I", output)
        return payload

    def disconnect(self, pair):
        with self.lock:
            if pair not in self.connections:
                return
            self.connections.remove(pair)
            for endpoint in pair:
                with suppress(OSError):
                    endpoint.shutdown(socket.SHUT_RDWR)
                endpoint.close()

    def close(self):
        self.closed.set()
        self.server.close()
        with self.lock:
            pairs = list(self.connections)
        for pair in pairs:
            self.disconnect(pair)
        Path(self.path).unlink(missing_ok=True)


class SignInInput:
    """Use the system seat for browser typing, clicks and scrolling."""

    def __init__(self):
        self.pointer = self.keyboard = None
        self.x, self.y = 512.0, 384.0
        self.positioned = False
        self.edge_scroll = 0
        self.next_scroll = 0
        self.last_update = time.monotonic()
        try:
            self.pointer = self.device("Pocket Game Studio Sign-in Pointer", (272, 273, 274), pointer=True)
            self.keyboard = self.device("Pocket Game Studio Sign-in Keyboard", range(1, 100))
        except OSError:
            self.close()
            raise

    @staticmethod
    def device(name, keys, *, pointer=False):
        fd = os.open("/dev/uinput", os.O_WRONLY)
        try:
            fcntl.ioctl(fd, 0x40045564, 1)  # UI_SET_EVBIT, EV_KEY
            for key in keys:
                fcntl.ioctl(fd, 0x40045565, key)
            limits = ([1023, 767] if pointer else []) + [0] * (62 if pointer else 64)
            if pointer:
                fcntl.ioctl(fd, 0x40045564, 2)  # EV_REL
                fcntl.ioctl(fd, 0x40045566, 8)  # REL_WHEEL
                fcntl.ioctl(fd, 0x40045564, 3)  # EV_ABS
                for axis in (0, 1):
                    fcntl.ioctl(fd, 0x40045567, axis)
            os.write(fd, struct.pack("80sHHHHI256i", name.encode(), 3, 0x1337, 2, 1, 0, *limits, *([0] * 192)))
            fcntl.ioctl(fd, 0x5501)
            return fd
        except OSError:
            os.close(fd)
            raise

    @staticmethod
    def send(fd, *events):
        os.write(fd, b"".join(INPUT_EVENT.pack(0, 0, *event) for event in (*events, (0, 0, 0))))

    def position(self):
        self.send(self.pointer, (3, 0, round(self.x)), (3, 1, round(self.y)))
        self.positioned = True

    def update(self, vector, now):
        dt = min(.06, now - self.last_update)
        self.last_update = now
        x, y = vector
        if any(vector):
            next_x = min(1023, max(0, self.x + x * 720 * dt))
            next_y = min(EDGE_BOTTOM, max(EDGE_TOP, self.y + y * 720 * dt))
            if (next_x, next_y) != (self.x, self.y) or not self.positioned:
                self.x, self.y = next_x, next_y
                self.position()
        direction = 0
        if y < -.35 and self.y == EDGE_TOP:
            direction = 1
        elif y > .35 and self.y == EDGE_BOTTOM:
            direction = -1
        if direction != self.edge_scroll:
            self.edge_scroll = direction
            self.next_scroll = now + .18
        if direction and now >= self.next_scroll:
            self.send(self.pointer, (2, 8, direction))
            self.next_scroll = now + .14

    def type(self, button):
        code, shift = CHAR_KEYS[button] if button in CHAR_KEYS else (SPECIAL_KEYS[button], False)
        self.press(code, shift)

    def press(self, code, shift=False):
        if shift:
            self.send(self.keyboard, (1, 42, 1))
        self.send(self.keyboard, (1, code, 1))
        self.send(self.keyboard, (1, code, 0))
        if shift:
            self.send(self.keyboard, (1, 42, 0))

    def key(self, key, down):
        if key in CLICK_BUTTONS:
            if not self.positioned:
                self.position()
            self.send(self.pointer, (1, CLICK_BUTTONS[key], int(down)))

    def close(self):
        for fd in (self.pointer, self.keyboard):
            if fd is not None:
                with suppress(OSError):
                    fcntl.ioctl(fd, 0x5502)
                os.close(fd)


class BrowserPanel:
    def __init__(self, address, directory):
        profile = Path(directory) / "Default"
        profile.mkdir(exist_ok=True)
        preferences = profile / "Preferences"
        config = json.loads(preferences.read_text()) if preferences.is_file() else {}
        # Chromium's default partition has an empty relative path ("x").
        # Zoom level 2 is 1.2 ** 2 page zoom without changing touch coordinates.
        config.setdefault("partition", {}).setdefault("default_zoom_level", {})["x"] = 2.0
        staged = preferences.with_suffix(".new")
        staged.write_text(json.dumps(config))
        staged.replace(preferences)
        self.output = FullscreenOutput(Path(directory) / "wayland-signin", lower=False, native_keyboard=True)
        self.input = self.process = None
        try:
            self.input = SignInInput()
            environment = {**os.environ, "WAYLAND_DISPLAY": self.output.path}
            self.process = subprocess.Popen(
                ["chromium", "--no-first-run", "--disable-sync", "--disable-extensions",
                 "--user-data-dir=" + directory, "--kiosk", "--app=" + address],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=environment, start_new_session=True)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            self.close()
            raise

    def close(self):
        if self.process:
            with suppress(ProcessLookupError):
                os.killpg(self.process.pid, signal.SIGTERM)
        self.output.close()
        if self.input:
            self.input.close()
        if self.process:
            try:
                self.process.wait(timeout=.4)
            except subprocess.TimeoutExpired:
                with suppress(ProcessLookupError):
                    os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait(timeout=1)
