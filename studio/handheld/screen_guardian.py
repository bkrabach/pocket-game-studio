#!/usr/bin/env python3
"""Independent display protection and a fixed stock-volume handoff operation.

Physical input is observed without EVIOCGRAB and without recording key content.
Apps which grab physical devices report their original event timestamp over a
local, peer-authorized socket. No HTTP or agent tool can renew the screen lease.
Volume requests only access one fixed sysfs node; they never run display policy.
"""

import argparse
import fcntl
import grp
import json
import math
import os
from pathlib import Path
import re
import selectors
import signal
import socket
import struct
import tempfile
import time

try:
    from screen_hardware import ScreenHardware
    from screen_protection import DisplayProtection
    from event_clock import set_monotonic_clock, event_timestamp
    from stock_volume import StockVolumeState
    from offscreen_render import OffscreenRender
    from visible_test import VisibleTest
    from display_boot_recovery import BootDisplayRecovery
except ImportError:
    from .screen_hardware import ScreenHardware
    from .screen_protection import DisplayProtection
    from .event_clock import set_monotonic_clock, event_timestamp
    from .stock_volume import StockVolumeState
    from .offscreen_render import OffscreenRender
    from .visible_test import VisibleTest
    from .display_boot_recovery import BootDisplayRecovery


INPUT_EVENT = struct.Struct("llHHi")
PHYSICAL_NAMES = frozenset(("ANBERNIC-rk3568-keys", "dierct-keys-polled", "adc-keys", "gt9xx-0"))


class StockEmulatorOwnership:
    """Do not replace stock power policy for applications that may grab evdev."""

    NAMES = frozenset(("drastic_oga", "retroarch", "ppsspp", "ppssppsdl", "ppssppqt"))
    POCKET_SCRIPTS = frozenset(("/mnt/pocket-game-studio/current/studio/handheld/native.py", "/var/lib/pocket-game-studio/app/handheld/native.py",
                               "/var/lib/pocket-game-studio-candidate/app/handheld/native.py"))
    POCKET_RUN_ROOTS = (Path("/mnt/pocket-game-studio/data/studio/native/runs"), Path("/var/lib/pocket-game-studio/studio/native/runs"),
                        Path("/var/lib/pocket-game-studio-candidate/studio/native/runs"),
                        Path("/mnt/sdcard/.pocket-game-studio/studio/native/runs"))

    def __init__(self, sysroot="/sys", procroot="/proc", clock=time.monotonic):
        self.runapp = Path(sysroot) / "class/anbernic_misc/runapp"
        self.procroot, self.clock = Path(procroot), clock
        self.next_scan, self.cached = 0, None

    @classmethod
    def pocket_frontend(cls, process, arguments):
        if not arguments or not re.fullmatch(r"python(?:\d+(?:\.\d+)?)?", Path(arguments[0]).name):
            return False
        for argument in arguments[1:2]:
            if argument in cls.POCKET_SCRIPTS:
                return True
            if Path(argument).name != "handheld.py":
                continue
            candidate = Path(argument) if Path(argument).is_absolute() else process / "cwd" / argument
            candidate = candidate.resolve()
            for root in cls.POCKET_RUN_ROOTS:
                try: relative = candidate.relative_to(root.resolve())
                except ValueError: continue
                if len(relative.parts) == 2 and re.fullmatch(r"[a-f0-9]{32}", relative.parts[0]):
                    return True
        return False

    def __call__(self):
        now = self.clock()
        if now < self.next_scan:
            return self.cached
        self.next_scan, self.cached = now + 1, None
        try:
            if self.runapp.read_text().strip() != "1":
                return None
            processes = []
            for entry in self.procroot.iterdir():
                if not entry.name.isdigit(): continue
                try:
                    arguments = [arg.decode() for arg in (entry / "cmdline").read_bytes().split(b"\0") if arg]
                    if self.pocket_frontend(entry, arguments):
                        return None  # A stray stock process never exempts our active frontend.
                    name = Path(arguments[0]).name if arguments else ""
                    if name.casefold() in self.NAMES:
                        processes.append({"pid": int(entry.name), "name": name})
                except (OSError, UnicodeError):
                    continue
            if processes:
                self.cached = {"kind": "stock_emulator", "processes": processes}
        except OSError:
            pass
        return self.cached


class PhysicalObserver:
    def __init__(self, sysroot="/sys", devroot="/dev/input", clock=time.monotonic):
        self.sysroot, self.devroot, self.clock = Path(sysroot), Path(devroot), clock
        self.devices, self.axes, self.contacts = {}, {}, set()
        self.next_scan = 0
        self.clock_errors = set()

    @staticmethod
    def eligible(path, name):
        return name in PHYSICAL_NAMES and "/devices/virtual/" not in str(path.resolve())

    def scan(self, now):
        if now < self.next_scan:
            return
        self.next_scan = now + 5
        for event in (self.sysroot / "class/input").glob("event*"):
            try:
                device = event / "device"
                name = (device / "name").read_text().strip()
                node = self.devroot / event.name
                if str(node) not in self.devices and self.eligible(device, name):
                    descriptor = os.open(node, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
                    trusted = set_monotonic_clock(descriptor)
                    if not trusted: self.clock_errors.add(name)
                    self.devices[str(node)] = (descriptor, name, trusted)
            except OSError:
                continue

    def event_is_activity(self, descriptor, name, kind, code, value):
        if kind == 1:
            if code == 330:
                if value == 1: self.contacts.add(descriptor)
                elif value == 0: self.contacts.discard(descriptor)
            return value == 1  # Held-key autorepeat alone never keeps a panel lit.
        if kind != 3:
            return False
        if name == "gt9xx-0":
            if code == 57:
                if value >= 0: self.contacts.add(descriptor)
                else: self.contacts.discard(descriptor)
                return value >= 0
            return descriptor in self.contacts and code in (0, 1, 53, 54)
        if name != "ANBERNIC-rk3568-keys":
            return False
        previous = self.axes.get((descriptor, code), 0)
        self.axes[(descriptor, code)] = value
        if code in (16, 17):
            return value != previous and value != 0
        return code in (0, 1, 2, 3, 4, 5) and abs(value) > 700 and abs(value - previous) >= 250

    def poll(self, now):
        self.scan(now)
        activity = None
        for path, (descriptor, name, trusted) in list(self.devices.items()):
            try:
                # Bounded draining prevents a noisy input device starving lid checks.
                for _ in range(4):
                    packet = os.read(descriptor, INPUT_EVENT.size * 64)
                    if not packet:
                        raise OSError("Input device closed")
                    for seconds, micros, kind, code, value in INPUT_EVENT.iter_unpack(packet):
                        actual = self.event_is_activity(descriptor, name, kind, code, value)
                        stamp = event_timestamp(seconds, micros, self.clock()) if trusted and actual else None
                        if stamp is not None: activity = max(activity or 0, stamp)
            except BlockingIOError:
                pass
            except (OSError, struct.error):
                os.close(descriptor)
                self.devices.pop(path, None)
                self.contacts.discard(descriptor)
        return activity

    def close(self):
        for descriptor, _, _ in self.devices.values():
            os.close(descriptor)
        self.devices.clear()


class Guardian:
    def __init__(self, hardware, *, state_dir="/var/run/pocket-game-studio-display", clock=time.monotonic,
                 idle_seconds=90, boot_id=None, external_owner=None, boot_clock=None, volume_state=None):
        self.hardware, self.clock, self.directory = hardware, clock, Path(state_dir)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.state_path = self.directory / "guardian.json"
        self.health_path = self.directory / "guardian-health.json"
        self.error = self.last_error = None
        self.display_policy_failed = False
        self.owner_probe = external_owner or (lambda: None)
        self.external_owner = None
        self.input_clock_errors = []
        self.volume_state = volume_state or StockVolumeState()
        self.boot_id = boot_id or self._boot_id()
        self.boot_clock = boot_clock or ((lambda: time.clock_gettime(time.CLOCK_BOOTTIME))
                                        if hasattr(time, "CLOCK_BOOTTIME") else clock)
        _, self.suspend_offset = self._suspend_sample()
        self.guard = DisplayProtection(hardware, idle_seconds=idle_seconds, clock=clock)
        self.last_accepted = -1.0
        self.invalid_before = -1.0
        self.was_closed = False
        self.render = OffscreenRender(hardware, clock=clock, state_path=self.directory / 'render-owners.json',
                                      boot_id=self.boot_id)
        self.inspection = VisibleTest(hardware, clock=clock, state_path=self.directory / "inspection-owners.json", boot_id=self.boot_id)
        self._load()

    @staticmethod
    def _boot_id():
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()

    def _suspend_sample(self):
        # BOOTTIME includes sleep. A descheduled reader also sees a larger
        # difference if it subtracts a MONOTONIC timestamp sampled too early.
        # Retry a wide bracket once. With no close pair, policy fails dark.
        for _ in range(2):
            before = self.clock()
            boot = self.boot_clock()
            after = self.clock()
            if after - before <= .01:
                return after, boot - before
        return after, None

    def _load(self):
        try:
            data = json.loads(self.state_path.read_text())
            if data.get("boot_id") != self.boot_id:
                return
            now = self.clock()
            offset = data.get("suspend_offset")
            if type(offset) in (int, float) and math.isfinite(offset):
                self.suspend_offset = offset
            for key in ("last_accepted", "invalid_before"):
                value = float(data[key])
                if math.isfinite(value) and -1 <= value <= now:
                    setattr(self, key, value)
            if self.last_accepted > self.invalid_before:
                self.guard.last_user_activity = self.last_accepted
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def persist(self):
        record = {"version": 1, "boot_id": self.boot_id, "last_accepted": self.last_accepted,
                  "invalid_before": self.invalid_before, "suspend_offset": self.suspend_offset}
        fd, name = tempfile.mkstemp(prefix=".guardian-", dir=self.directory)
        try:
            with os.fdopen(fd, "w") as output:
                json.dump(record, output, allow_nan=False)
                output.flush()
            os.chmod(name, 0o600)
            os.replace(name, self.state_path)
        finally:
            if os.path.exists(name): os.unlink(name)

    def tick(self):
        self.display_policy_failed = False
        try:
            now, offset = self._suspend_sample()
            self.suspend_clock_uncertain = offset is None
            if offset is None or (self.suspend_offset is not None and offset - self.suspend_offset > .5):
                # CLOCK_MONOTONIC excludes OS suspend. This detects a missed
                # lid-close sample without converting old queued input to now.
                self.invalid_before = now
                self.guard.last_user_activity = None
                self.inspection.end(relinquish=bool(self.owner_probe()), reason="system_suspend")
                self.render.end(relinquish=bool(self.owner_probe()),
                                reason="clock_uncertain" if offset is None else "system_suspend")
                if offset is not None:
                    self.suspend_offset = offset
                self.persist()
            else:
                self.suspend_offset = offset
            closed = self.hardware.lid_closed()
            if closed and not self.was_closed:
                self.invalid_before = now
                self.guard.last_user_activity = None
                self.persist()
            self.was_closed = closed
            self.external_owner = self.owner_probe()
            self.render.tick(self.guard.last_user_activity, self.external_owner)
            self.inspection.tick(self.guard.last_user_activity, self.external_owner)
            if self.external_owner:
                # A separate emulator may own an exclusive input grab. Missing
                # observer events is not evidence that its player is idle.
                visible = not self.hardware.is_blank()
                self.guard.visible = visible
                self.guard.reason = "Stock emulator owns screen power; idle protection resumes after exit"
            elif self.inspection.status():
                visible = self.guard.visible = not self.hardware.is_blank()
                self.guard.reason = "Bounded remote display inspection"
            else:
                try:
                    visible = self.guard.tick(now)
                except OSError:
                    self.display_policy_failed = True
                    raise
        except OSError as error:
            self.record_error(error)
            raise
        if self.error is not None:
            self.error = None
            self._write_health()
        return visible

    def _write_health(self):
        # One bounded record in /run; no ever-growing error log on flash.
        record = {"error": self.error, "last_error": self.last_error, "checked_at": self.clock()}
        fd, name = tempfile.mkstemp(prefix=".guardian-health-", dir=self.directory)
        try:
            with os.fdopen(fd, "w") as output:
                json.dump(record, output, allow_nan=False)
            os.chmod(name, 0o644)
            os.replace(name, self.health_path)
        finally:
            if os.path.exists(name): os.unlink(name)

    def record_error(self, error):
        message = str(error)[:512]
        if message != self.error:
            self.error = self.last_error = message
            self._write_health()

    def activity(self, stamp):
        now = self.clock()
        if type(stamp) not in (int, float) or not math.isfinite(stamp) or not 0 <= stamp <= now:
            raise ValueError("Physical activity needs its original monotonic timestamp")
        try:
            self.tick()
        except OSError:
            # A failed protective Off must not trap a person behind our owned
            # zero-brightness state. Only this fresh physical event can recover;
            # status, generic wake and old handoff timestamps never take it.
            if self.display_policy_failed and self.recover_physical_wake(stamp):
                return
            raise
        if self.hardware.lid_closed() or stamp <= max(self.last_accepted, self.invalid_before):
            return
        self.last_accepted = stamp
        if self.external_owner:
            self.guard.last_user_activity = stamp
        else:
            self.guard.resume(now, activity_at=stamp)
        self.persist()

    def recover_physical_wake(self, stamp):
        now = self.clock()
        if stamp <= max(self.last_accepted,self.invalid_before) or now-stamp >= self.guard.idle_seconds:
            return False
        status = self.hardware.status()
        if (status.get("lid_closed",True) or not status.get("owned")
                or status.get("brightness") != ["0","0"]
                or self.render.status() is not None or self.render.cleanup_pending):
            return False
        # Repeat the stock-owner check without its normal one-second cache.
        # Unknown ownership cannot authorize a recovery write.
        if hasattr(self.owner_probe,"runapp"):
            if self.owner_probe.runapp.read_text().strip() not in ("0","1"):
                raise OSError("Unknown stock application ownership state")
            self.owner_probe.next_scan = 0
        self.external_owner = self.owner_probe()
        if self.external_owner or self.hardware.lid_closed() or not self.hardware.owns_blank():
            return False
        self.last_accepted = stamp
        # Consume before hardware writes so a restart/retried request cannot
        # replay this event if the ordinary owned restore fails halfway through.
        previous_invalid = self.invalid_before
        self.invalid_before = max(self.invalid_before,stamp)
        self.persist()
        try:
            if self.hardware.wake_owned_blank() is not True:
                raise OSError("The owned display restore did not complete")
        except OSError as error:
            self.guard.last_user_activity = None
            self.guard.visible = False
            self.invalid_before = max(self.invalid_before,stamp)
            self.persist()
            self.record_error(error)
            raise
        self.guard.last_user_activity = stamp
        self.invalid_before = previous_invalid
        self.persist()
        self.guard.owns_blank = False
        self.guard.visible = not self.hardware.is_blank()
        self.guard.reason = "Physical interaction restored the owned display"
        self.display_policy_failed = False
        self.error = None
        self._write_health()
        return True

    def dispatch(self, message, *, peer_pid=None):
        if not isinstance(message, dict):
            raise ValueError("Expected a display request")
        action = message.get("action")
        if action in ("volume/get", "volume/commit"):
            # Fixed sysfs I/O only. Volume never renews a physical activity
            # deadline, wakes a screen, or runs Pulse on this policy thread.
            return self.volume_state.dispatch(message)
        if action in ('inspection/begin', 'inspection/end'):
            if type(peer_pid) is not int or peer_pid <= 0:
                raise ValueError('Inspection requires a local process identity')
            self.tick()
            if action == 'inspection/begin':
                if self.suspend_clock_uncertain or self.render.status():
                    raise ValueError('Another render operation or uncertain clock prevents inspection')
                return self.inspection.begin(message.get('id'), message.get('seconds'), peer_pid,
                                             self.guard.last_user_activity, self.external_owner)
            return {'ended': self.inspection.end(message.get('id'), peer_pid)}
        if action in ('render/begin', 'render/end'):
            if type(peer_pid) is not int or peer_pid <= 0:
                raise ValueError('Render testing requires a local process identity')
            self.tick()
            if action == 'render/begin':
                if self.suspend_clock_uncertain:
                    raise ValueError('Unable to verify the suspend clock for a graphics test')
                return self.render.begin(message.get('id'), message.get('seconds'), peer_pid,
                                         self.guard.last_user_activity, self.external_owner)
            return {'ended': self.render.end(message.get('id'), peer_pid)}
        if action == "activity":
            self.activity(message.get("activity_at"))
        elif action == "blank":
            self.tick()
            if self.external_owner:
                raise ValueError("Stock emulator currently owns screen power")
            self.invalid_before = self.clock()
            self.guard.last_user_activity = None
            self.inspection.end(reason="explicit_blank")
            self.hardware.blank()
            self.persist()
        elif action == "wake":
            self.tick()
            if not self.external_owner and self.last_accepted > self.invalid_before:
                self.guard.resume(activity_at=self.last_accepted)
        elif action != "status":
            raise ValueError("Unknown display operation")
        self.tick()
        return {**self.hardware.status(), "visible": self.guard.visible, "reason": self.guard.reason,
                "last_user_activity": self.guard.last_user_activity,
                "protection_error": self.error, "last_error": self.last_error,
                "inspection_lease": self.inspection.status(),
                "render_lease": self.render.status(),
                "last_render_end": self.render.last_end,
                "render_cleanup_pending": self.render.cleanup_pending,
                "external_owner": self.external_owner, "input_clock_errors": self.input_clock_errors}

    def shutdown(self):
        # Preserve the same ownership boundary on graceful stop/restart.
        if not self.owner_probe():
            self.hardware.blank()
        self.persist()


def peer_allowed(connection, allowed_gid, procroot=Path("/proc")):
    try:
        pid, uid, gid = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid == 0 or gid == allowed_gid:
            return True
        # SO_PEERCRED does not expose supplemental groups; /proc is kernel owned.
        for line in (procroot / str(pid) / "status").read_text().splitlines():
            if line.startswith("Groups:"):
                return allowed_gid in [int(value) for value in line.split()[1:]]
    except (OSError, ValueError):
        pass
    return False


def prepare_directory(directory, allowed_gid):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o750)
    # Launchers use umask 077. mkdir(mode=...) alone would leave clients unable
    # to traverse the parent even though the socket itself is group writable.
    os.chown(directory, 0, allowed_gid)
    os.chmod(directory, 0o750)
    return directory


def prepare_volume_lock(directory, allowed_gid):
    # Only coordinating audio workers open this file; project code cannot
    # replace it because the parent is root-owned. No volume or power writes.
    path = Path(directory) / "volume.lock"
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o660)
    try:
        os.fchown(descriptor, 0, allowed_gid)
        os.fchmod(descriptor, 0o660)
    finally:
        os.close(descriptor)


def retire_startup_render(hardware, owner_probe):
    """Discard lost grants while preserving an actual stock-app takeover."""
    if not owner_probe() and hardware.owns_blank() and hardware.is_blank():
        hardware.blank()


def serve(directory, *, idle_seconds=90, group=os.environ.get("PGS_SERVICE_GROUP", "pgstudio")):
    if os.geteuid() != 0:
        raise RuntimeError("The independent display guardian must run as root")
    allowed_gid = grp.getgrnam(group).gr_gid
    directory = prepare_directory(directory, allowed_gid)
    prepare_volume_lock(directory, allowed_gid)
    lock = (directory / "guardian.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    owner_probe = StockEmulatorOwnership()
    def recovery_owner():
        # Boot recovery must not rely on the ordinary one-second owner cache.
        if owner_probe.runapp.read_text().strip() not in ("0", "1"):
            raise OSError("Unknown stock application ownership state")
        owner_probe.next_scan = 0
        return owner_probe()
    hardware = ScreenHardware(state_dir=directory, boot_recovery=BootDisplayRecovery(recovery_owner))
    retire_startup_render(hardware, owner_probe)
    guardian = Guardian(hardware, state_dir=directory, idle_seconds=idle_seconds,
                        external_owner=owner_probe)
    observer = PhysicalObserver()
    path = directory / "guardian.sock"
    path.unlink(missing_ok=True)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    os.chown(path, 0, allowed_gid)
    os.chmod(path, 0o660)
    listener.listen(8)
    listener.setblocking(False)
    selector = selectors.DefaultSelector()
    selector.register(listener, selectors.EVENT_READ)
    running = True

    def stop(*_):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    (directory / "guardian.pid").write_text(str(os.getpid()))
    try:
        while running:
            try:
                now = time.monotonic()
                stamp = observer.poll(now)
                guardian.input_clock_errors = sorted(observer.clock_errors)
                if stamp is not None: guardian.activity(stamp)
                guardian.tick()
            except OSError as error:
                # A failed readback must never be represented as successful off.
                guardian.record_error(error)
            for key, _ in selector.select(.2):
                connection, _ = key.fileobj.accept()
                with connection:
                    connection.settimeout(.25)
                    message = {}
                    try:
                        if not peer_allowed(connection, allowed_gid):
                            raise ValueError("Display access is limited to the local studio")
                        payload = bytearray()
                        while b"\n" not in payload:
                            chunk = connection.recv(4096)
                            if not chunk or len(payload) + len(chunk) > 4096:
                                raise ValueError("Invalid display request")
                            payload.extend(chunk)
                        message = json.loads(payload.split(b"\n", 1)[0])
                        peer_pid = struct.unpack('3i', connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[0]
                        result = guardian.dispatch(message, peer_pid=peer_pid)
                        response = {"ok": True, "result": result}
                    except (OSError, ValueError, TypeError) as error:
                        volume_request = isinstance(message, dict) and str(message.get("action", "")).startswith("volume/")
                        if isinstance(error, OSError) and not volume_request:
                            guardian.record_error(error)
                        response = {"ok": False, "error": str(error)}
                    try:
                        connection.sendall((json.dumps(response, allow_nan=False) + "\n").encode())
                    except OSError:
                        pass
    finally:
        # Service shutdown must leave panels protected, even when Apps is visible.
        try: guardian.shutdown()
        finally:
            observer.close()
            selector.close()
            listener.close()
            path.unlink(missing_ok=True)
            (directory / "guardian.pid").unlink(missing_ok=True)
            lock.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", default="/var/run/pocket-game-studio-display")
    parser.add_argument("--idle-seconds", type=float, default=90)
    parser.add_argument("--group", default=os.environ.get("PGS_SERVICE_GROUP", "pgstudio"))
    args = parser.parse_args()
    serve(args.state_dir, idle_seconds=args.idle_seconds, group=args.group)
