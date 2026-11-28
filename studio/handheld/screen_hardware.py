"""RG DS Plus display power through the stock Rockchip Weston interface.

DPMS, rather than brightness alone, is the protection boundary. Sleep never
suspends the CPU, changes lid behaviour, or restarts the compositor. A shared
boot-local ownership record keeps the original brightness across app handoffs.
"""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import tempfile
import time


class ScreenHardware:
    def __init__(self, *, sysroot="/sys", state_dir="/var/run/pocket-game-studio-display",
                 config="/tmp/.weston_drm.conf", wait=time.sleep, clock=time.monotonic,
                 boot_recovery=None):
        self.sysroot, self.state_dir, self.config = Path(sysroot), Path(state_dir), Path(config)
        self.wait, self.clock = wait, clock
        self.restore_state_error = None
        self.boot_recovery = boot_recovery  # Only the independent guardian opts in.
        self.state_file = self.state_dir / "blank.json"
        self.panels = [self.sysroot / "class/drm" / name / "dpms"
                       for name in ("card0-DSI-1", "card0-DSI-2")]
        self.lights = [self.sysroot / "class/backlight" / name for name in ("backlight", "backlight1")]

    @staticmethod
    def _read(path):
        return path.read_text().strip()

    def lid_closed(self):
        try:
            # Verified on this stock firmware: 3 is open. Unknown fails dark.
            return self._read(self.sysroot / "class/anbernic_misc/hallkey") != "3"
        except OSError:
            return True

    def is_blank(self):
        try:
            return all(self._read(panel) == "Off" for panel in self.panels)
        except OSError:
            return False  # Never report protection without both readbacks.

    def reconcile_owned_blank(self):
        """Repair backlight drift while our panels remain Off; never acquire/wake.

        Stock menu startup can rewrite brightness without changing DPMS. Keep
        its new value out of the original restore record. This is deliberately
        separate from compositor boot recovery and offscreen render commands.
        """
        if not self.is_blank() or not self.owns_blank():
            return False
        with self._lock():
            if self._state() is None or not self.is_blank():
                return False
            if all(self._read(light / "actual_brightness") == "0" for light in self.lights):
                return False
            self._dark_lights()
            until = self.clock() + 2
            while True:
                if not self.is_blank():
                    raise OSError("Panel power changed during owned backlight correction")
                if all(self._read(light / "actual_brightness") == "0" for light in self.lights):
                    return True
                if self.clock() >= until:
                    raise OSError("Owned backlights did not return to zero")
                self.wait(.05)

    def status(self):
        def read(path):
            try: return self._read(path)
            except OSError: return None
        return {"blank": self.is_blank(), "owned": self.owns_blank(), "lid_closed": self.lid_closed(),
                "dpms": [read(panel) for panel in self.panels],
                "brightness": [read(light / "actual_brightness") for light in self.lights],
                "restore_state_error": self.restore_state_error,
                "boot_recovery": self.boot_recovery.status() if self.boot_recovery else None}

    def _state(self):
        try:
            record = json.loads(self.state_file.read_text())
            levels = record["brightness"]
            if (record.get("version") == 1 and len(levels) == 2
                    and all(type(value) is int and 0 <= value <= 255 for value in levels)):
                return record
        except (OSError, ValueError, TypeError, KeyError):
            pass
        return None

    def owns_blank(self):
        return self._state() is not None

    @contextmanager
    def _lock(self):
        self.state_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
        with (self.state_dir / "hardware.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    @staticmethod
    def _atomic(path, text):
        descriptor, name = tempfile.mkstemp(prefix=".display-", dir=path.parent)
        try:
            with os.fdopen(descriptor, "w") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(name, 0o644)
            os.replace(name, path)
        finally:
            if os.path.exists(name): os.unlink(name)

    def _command(self, mode):
        try: previous = self.config.read_text()
        except FileNotFoundError: previous = ""
        if len(previous) > 65536:
            raise OSError("Display configuration exceeds the expected size")
        # Keep all unrelated stock calibration/layout commands. Replace only our
        # trailing all-output power command; no growing command journal.
        lines = previous.splitlines()
        while lines and lines[-1] in ("output:all:off", "output:all:on", "output:all:offscreen"):
            lines.pop()
        lines.append("output:all:" + mode)
        payload = "\n".join(lines) + "\n"
        try:
            self._atomic(self.config, payload)
        except OSError:
            if mode != "off" or not self.config.is_file():
                raise
            # If /run cannot allocate a temporary inode, the existing small
            # control file may still accept an in-place protective command.
            # Preserve unrelated commands; this fallback never powers on.
            self.config.write_text(payload)

    def _await_power(self, expected):
        until = self.clock() + 2
        while True:
            if all(self._read(panel) == expected for panel in self.panels): return
            if self.clock() >= until: raise OSError("Both displays did not enter " + expected)
            self.wait(.05)

    def _dark_lights(self):
        failures = []
        for light in self.lights:
            try:
                (light / "brightness").write_text("0")
            except OSError as error:
                failures.append(error)
        if failures: raise failures[0]

    def _protect_outputs(self):
        failures = []
        try: self._dark_lights()
        except OSError as error: failures.append(error)
        try:
            self._command("off")
            self._await_power("Off")
        except OSError as error: failures.append(error)
        if failures: raise failures[0]

    def blank(self):
        attempted_power = False
        try:
            with self._lock():
                record = self._state()
                if record is None:
                    if self.is_blank(): return False  # Respect someone else's blank.
                    record = {"version": 1, "brightness": [int(self._read(p / "brightness")) for p in self.lights]}
                    self._atomic(self.state_file, json.dumps(record) + "\n")
                self.restore_state_error = None
                attempted_power = True
                try:
                    self._protect_outputs()
                except OSError:
                    if self.boot_recovery is None: raise
                    self.boot_recovery.recover(self)
                return True
        except OSError as error:
            if not attempted_power:
                # Losing restore bookkeeping must never prevent panel shutdown.
                # Without an owned record we fail dark, rather than inventing a
                # brightness or claiming that automatic restoration is available.
                self.restore_state_error = str(error)[:256]
                try: self._protect_outputs()
                except OSError as power_error:
                    raise OSError(f"Display protection failed: {power_error}; restore state: {error}") from error
            raise

    def begin_offscreen(self):
        """Unfreeze the compositor only while the already-owned panels stay off."""
        with self._lock():
            status = self.status()
            if (not status['blank'] or not status['owned'] or status['lid_closed']
                    or status['brightness'] != ['0', '0']):
                raise OSError('Both displays must already be protected before rendering')
            try:
                lines = self.config.read_text().splitlines()
                if sum(len(line) for line in lines) > 65536:
                    raise OSError('Display configuration exceeds the expected size')
                while lines and lines[-1] in ('output:all:off', 'output:all:on', 'output:all:offscreen'):
                    lines.pop()
                # The stock parser processes both commands in one transaction.
                # Both backlights stay zero and final DPMS stays Off.
                self._atomic(self.config, '\n'.join(lines + ['output:all:on', 'output:all:offscreen']) + '\n')
                self.wait(.5)
                self._await_power('Off')
                if self.lid_closed() or any(self._read(light / 'actual_brightness') != '0' for light in self.lights):
                    raise OSError('Display state changed during render preparation')
            except OSError:
                self._protect_outputs()
                raise

    def adopt_existing_blank(self, brightness):
        """Explicit installation handoff of a known manual protective blank."""
        with self._lock():
            if not self.is_blank(): raise OSError("Cannot adopt an illuminated display")
            if not (len(brightness) == 2 and all(type(v) is int and 0 <= v <= 255 for v in brightness)):
                raise ValueError("Invalid preserved brightness")
            if self._state() is None:
                self._atomic(self.state_file, json.dumps({"version": 1, "brightness": brightness}) + "\n")

    def wake_owned_blank(self):
        with self._lock():
            record = self._state()
            if record is None or self.lid_closed(): return False
            self._dark_lights()
            try:
                self._command("on")
                self._await_power("On")
                if self.lid_closed():
                    self._command("off")
                    self._await_power("Off")
                    return False
                for light, level in zip(self.lights, record["brightness"]):
                    (light / "brightness").write_text(str(level))
                self.state_file.unlink()
                return True
            except OSError:
                self._dark_lights()
                self._command("off")
                raise
