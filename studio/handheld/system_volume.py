"""Stock 0–10 device volume, applied off the input thread through PulseAudio.

The launcher uses its own SDL gain with Pulse at 100%; stock emulator helpers
instead map the shared level to Pulse. Match the latter while a game owns input.
"""

import json
from concurrent.futures import Future, TimeoutError as FutureTimeout
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import queue
import subprocess
import threading
import time

try:
    from screen_guardian_client import request
    from stock_volume import PULSE_LEVELS, valid_level
except ImportError:
    from .screen_guardian_client import request
    from .stock_volume import PULSE_LEVELS, valid_level


class VolumeClosed(RuntimeError):
    pass


class SystemVolume:
    def __init__(self, runner=subprocess.run, sender=request, *, autostart=True,
                 lock_path=os.environ.get("POCKET_DISPLAY_STATE", "/var/run/pocket-game-studio-display") + "/volume.lock", poll_seconds=1):
        self.runner, self.sender = runner, sender
        self.requests = queue.Queue(maxsize=64)
        self.thread = None
        self.percent = self.level = self.sink = None
        self.changed_at = 0.0
        self.error = self.last_receipt = None
        self.closed = False
        self.ready_event, self.attempt_done = threading.Event(), threading.Event()
        self.lock = threading.Lock()
        self.operation_lock = threading.RLock()
        self.lock_path, self.poll_seconds = lock_path, poll_seconds
        self.confirmation = None
        self.checking = False
        if autostart:
            self.initialize()

    @property
    def ready(self):
        return self.ready_event.is_set() and not self.closed

    def command(self, *arguments):
        self._open()
        result = self.runner(
            ["pactl", *arguments], check=True, capture_output=True, text=True, timeout=1.5,
            env={**os.environ, "PULSE_SERVER": os.environ.get("PULSE_SERVER", "unix:/tmp/pulse-socket")},
        )
        self._open()
        return result.stdout

    def _open(self):
        if self.closed:
            raise VolumeClosed("Volume input ownership ended")

    def _stock(self):
        self._open()
        result = self.sender("volume/get", timeout=1.5)
        self._open()
        return valid_level(result["level"])

    @contextmanager
    def transaction(self):
        with self.operation_lock:
            self._open()
            if self.lock_path is None:  # Injected in-memory test backend only.
                yield
                return
            with Path(self.lock_path).open("r+") as lock:
                while True:
                    self._open()
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        time.sleep(.025)
                try:
                    yield
                finally:
                    fcntl.flock(lock, fcntl.LOCK_UN)

    def _snapshot(self):
        name = self.command("get-default-sink").strip()
        sinks = json.loads(self.command("--format=json", "list", "sinks"))
        sink = next(item for item in sinks if item["name"] == name)
        channels = [int(item["value"]) for item in sink["volume"].values()]
        if not channels or any(value < 0 for value in channels):
            raise ValueError("Output volume readback is invalid")
        return name, channels, bool(sink["mute"])

    def _apply(self, level):
        """Apply/read back the currently routed sink, preserving its mute state."""
        percent = PULSE_LEVELS[valid_level(level)]
        value = round(percent * 65536 / 100)
        for _ in range(3):
            name, channels, muted = self._snapshot()
            if any(abs(channel - value) > 1 for channel in channels):
                self.command("set-sink-volume", name, f"{percent}%")
            current_name, current_values, current_mute = self._snapshot()
            if current_name != name:
                continue  # A headset was connected; do not commit the old route.
            if any(abs(channel - value) > 1 for channel in current_values):
                raise RuntimeError("The output did not confirm the requested volume")
            return {"level": level, "percent": percent, "sink": name, "mute": current_mute}
        raise RuntimeError("The audio route changed before volume was confirmed")

    def synchronize(self):
        """No guessed maximum, shared-level write, unmute or display wake."""
        with self.transaction():
            return self._synchronize()

    def _synchronize(self):
        for _ in range(3):
            level = self._stock()
            result = self._apply(level)
            if self._stock() != level:
                continue
            self._accept(result, changed=False)
            return result
        raise RuntimeError("Device volume changed before initialization completed")

    def _accept(self, result, *, changed):
        self._open()
        self.level, self.percent, self.sink = result["level"], result["percent"], result["sink"]
        self.error, self.last_receipt = None, dict(result)
        self.ready_event.set()
        if changed:
            self.changed_at = time.monotonic()

    def change(self, steps):
        with self.transaction():
            return self._change(steps)

    def _change(self, steps):
        if type(steps) is not int or steps not in (-1, 1):
            raise ValueError("Use one stock volume step per button event")
        try:
            before = self._stock()
            target = max(0, min(10, before + steps))
            result = self._apply(target)
            self._open()
            receipt = self.sender("volume/commit", expected_level=before, level=target, timeout=1.5)
            self._open()
            if not receipt.get("committed") or valid_level(receipt["level"]) != target:
                # A different owner won. Reconcile to its fresh level; never
                # restore an old Pulse snapshot over a newer owner's choice.
                result = self._synchronize()
                result["committed"] = False
            else:
                result["committed"] = True
                if self._stock() != target:
                    result = self._synchronize()
                    result["committed"] = False
                elif steps > 0 and result["mute"]:
                    # Initialization/down preserve mute. A deliberate up press
                    # may unmute after the level is durably accepted.
                    name, _, muted = self._snapshot()
                    if name == result["sink"] and muted:
                        self.command("set-sink-mute", name, "0")
                        name, _, muted = self._snapshot()
                        if name != result["sink"] or muted:
                            raise RuntimeError("The output did not confirm unmuting")
                        result["mute"] = False
            self._accept(result, changed=True)
            return result["percent"]
        except VolumeClosed:
            raise
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, StopIteration, RuntimeError):
            # A rejected commit may follow a successful Pulse write. Only a
            # NEW read of the shared authority can authorize reconciliation.
            # If that is unavailable, do not guess or overwrite another owner.
            try:
                self._synchronize()
            except (OSError, subprocess.SubprocessError, ValueError, KeyError, StopIteration, RuntimeError):
                pass
            raise

    def _start(self):
        with self.lock:
            if self.closed:
                return False
            if self.thread is None:
                self.thread = threading.Thread(target=self._work, name="system-volume", daemon=True)
                self.thread.start()
        return True

    def initialize(self):
        if not self._start():
            return
        with self.lock:
            if self.closed:
                return None
            if self.checking:
                return self.confirmation
            self.checking = True
            confirmation = self.confirmation = Future()
            self.attempt_done.clear()
            self.ready_event.clear()
            try:
                self.requests.put_nowait("initialize")
            except queue.Full:
                self.checking = False
                confirmation.set_result((False, False))
                self.attempt_done.set()
            return confirmation

    def wait_ready(self, timeout=4):
        """Confirm fresh stock and sink state before launch, off the render thread.

        Older game wrappers pass four seconds. A cold pactl process can take
        longer just to start during build extraction. Allow three bounded
        windows for the entire handshake, sharing any in-flight transaction.
        Only initialization can retry. A button press is never replayed.
        """
        deadline = time.monotonic() + 3 * timeout
        for _ in range(3):
            confirmation = self.initialize()
            if confirmation is None or self.closed:
                break
            try:
                ready, transient = confirmation.result(timeout=max(0, deadline-time.monotonic()))
            except FutureTimeout:
                self.error = "Timed out confirming the system volume."
                return False
            if ready or not transient or time.monotonic() >= deadline:
                return ready and self.ready
        return False

    def adjust(self, direction):
        if not self._start():
            return
        try:
            self.requests.put_nowait(1 if direction > 0 else -1)
        except queue.Full:
            pass

    def _work(self):
        while True:
            transient = False
            queued = True
            try:
                operation = self.requests.get(timeout=self.poll_seconds)
            except queue.Empty:
                operation, queued = "route_check", False
            try:
                if operation is None or self.closed:
                    return
                if operation == "initialize":
                    self.synchronize()
                elif operation == "route_check":
                    # Stock helpers monitor output changes too. Poll only on
                    # this worker; unchanged routes cause no mixer writes.
                    with self.transaction():
                        level = self._stock()
                        name = self.command("get-default-sink").strip()
                        if not self.ready or level != self.level or name != self.sink:
                            self._synchronize()
                else:
                    self.change(operation)
            except VolumeClosed:
                return
            except (OSError, subprocess.SubprocessError, ValueError, KeyError, StopIteration, RuntimeError) as error:
                self.ready_event.clear()
                transient = isinstance(error, (subprocess.TimeoutExpired, TimeoutError))
                self.error = f"Device volume unavailable: {type(error).__name__}"
                if operation not in ("initialize", "route_check"):
                    self.changed_at = time.monotonic()
            finally:
                if operation == "initialize":
                    with self.lock:
                        self.checking = False
                        if self.confirmation and not self.confirmation.done():
                            self.confirmation.set_result((self.ready, transient))
                        self.attempt_done.set()
                if queued:
                    self.requests.task_done()

    def close(self):
        # Never reset Pulse on input release: editor handoff can leave a live
        # game paused behind it. Stock Apps initializes its own Pulse100/SDL
        # gain on return and consumes the shared level for continuity.
        with self.lock:
            self.closed = True
            if self.confirmation and not self.confirmation.done():
                self.confirmation.set_result((False, False))
        self.ready_event.clear()
        self.attempt_done.set()
        if self.thread:
            while True:
                try:
                    self.requests.get_nowait()
                    self.requests.task_done()
                except queue.Empty:
                    break
            self.requests.put_nowait(None)
            # Ownership cannot move while an already-started pactl may still
            # write. Individual subprocess/IPC calls time out at 1.5s; _open
            # stops every subsequent command. This wait occurs only on input
            # handoff/exit, never on the ordinary game/input frame path.
            self.thread.join(timeout=2)
            # A late subprocess still holds the cross-process transaction
            # lock. A successor waits on that lock. Closing the reader need
            # not fail or strand its evdev grabs while the command retires.
