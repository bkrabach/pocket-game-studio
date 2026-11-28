#!/usr/bin/env python3
"""Identity-bound supervision, including adoption after supervisor-only death."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

BASE = Path(__file__).resolve().parent
STATE = Path(os.environ.get("POCKET_DISPLAY_STATE", "/var/run/pocket-game-studio-display"))


def identity(pid, script, procroot=Path("/proc")):
    try:
        pid = int(pid)
        if pid <= 1: return None
        process = procroot / str(pid)
        arguments = process.joinpath("cmdline").read_bytes().split(b"\0")
        if len(arguments) < 2 or arguments[1] != os.fsencode(script): return None
        if Path(script).name == "screen_guardian_service.py" and not ({b"supervise", b"--supervise"} & set(arguments)):
            return None
        if Path(script).name == "screen-guardian-service.sh" and b"--supervise" not in arguments:
            return None
        status = process.joinpath("status").read_text()
        if int(status.split("Uid:", 1)[1].split()[0]) != 0: return None
        fields = process.joinpath("stat").read_text().rsplit(")", 1)[1].split()
        if fields[0] == "Z": return None
        return {"pid": pid, "start": fields[19], "script": str(script)}
    except (OSError, ValueError, IndexError):
        return None


def alive(record, procroot=Path("/proc")):
    return bool(isinstance(record, dict) and {"pid", "script", "start"} <= record.keys()
                and identity(record["pid"], record["script"], procroot) == record)


def saved_process(directory, name, scripts, procroot=Path("/proc")):
    """Adopt a legacy PID only after exact executable/script identity checks."""
    try:
        record = json.loads((directory / (name + ".identity.json")).read_text())
        if isinstance(record, dict) and record.get("script") in [str(script) for script in scripts] and alive(record, procroot): return record
    except (OSError, ValueError, TypeError, KeyError):
        pass
    try:
        pid = int((directory / (name + ".pid")).read_text())
        for script in scripts:
            record = identity(pid, script, procroot)
            if record: return record
    except (OSError, ValueError):
        pass
    return None


def save_identity(directory, name, record):
    if not isinstance(record, dict):
        raise RuntimeError("Could not establish the display service process identity")
    pending = directory / (name + ".identity.pending")
    pending.write_text(json.dumps(record))
    pending.chmod(0o600)
    os.replace(pending, directory / (name + ".identity.json"))
    (directory / (name + ".pid")).write_text(str(record["pid"]))


def stop_process(record, *, procroot=Path("/proc"), kill=os.kill, wait=time.sleep, timeout=5):
    if not alive(record, procroot): return True
    try: kill(record["pid"], signal.SIGTERM)
    except ProcessLookupError: return True
    deadline = time.monotonic() + timeout
    while alive(record, procroot) and time.monotonic() < deadline:
        wait(.1)
    return not alive(record, procroot)


class Supervisor:
    def __init__(self, directory=STATE, base=BASE, *, procroot=Path("/proc"), spawn=None):
        self.directory, self.base, self.procroot = Path(directory), Path(base), Path(procroot)
        self.script = self.base / "screen_guardian.py"
        self.record = self.child = None
        self.spawn = spawn or (lambda: subprocess.Popen(
            [sys.executable, str(self.script), "--state-dir", str(self.directory)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True))

    def step(self):
        if alive(self.record, self.procroot): return "monitoring"
        if self.child is not None:
            self.child.poll()
            self.child = None
        self.record = saved_process(self.directory, "guardian", [self.script], self.procroot)
        if self.record:
            save_identity(self.directory, "guardian", self.record)
            return "adopted"
        self.child = self.spawn()
        self.record = identity(self.child.pid, self.script, self.procroot)
        if self.record: save_identity(self.directory, "guardian", self.record)
        return "started"

    def close(self):
        record = self.record or (identity(self.child.pid, self.script, self.procroot) if self.child else None)
        record = record or saved_process(self.directory, "guardian", [self.script], self.procroot)
        if not stop_process(record, procroot=self.procroot):
            raise RuntimeError("The display guardian did not finish its protective shutdown")
        if self.child is not None: self.child.poll()


@contextmanager
def service_lock():
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "service.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def supervisor_record():
    return saved_process(STATE, "supervisor", [Path(__file__).resolve(), BASE / "screen-guardian-service.sh"])


def start():
    with service_lock():
        if not supervisor_record():
            child = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "supervise"],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     start_new_session=True)
        try:
            from screen_guardian_client import request
        except ImportError:
            from .screen_guardian_client import request
        # Normal Off (2s), one bounded startup recovery (3s), final Off (2s),
        # plus process/IPC startup. This changes readiness, not power timing.
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            try:
                if supervisor_record():
                    remaining = deadline-time.monotonic()
                    if remaining <= 0: break
                    request("status", timeout=min(5, remaining))
                    return
            except (OSError, ValueError):
                pass
            time.sleep(min(.2, max(0, deadline-time.monotonic())))
        raise RuntimeError("The display protection service did not become ready")


def stop():
    with service_lock():
        record = supervisor_record()
        if record and not stop_process(record, timeout=7):
            raise RuntimeError("The display protection supervisor did not stop")
        guardian = saved_process(STATE, "guardian", [BASE / "screen_guardian.py"])
        if not stop_process(guardian): raise RuntimeError("The display guardian did not stop")


def supervise():
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "supervisor.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        save_identity(STATE, "supervisor", identity(os.getpid(), Path(__file__).resolve()))
        service = Supervisor()
        stopping = False
        def end(*_):
            nonlocal stopping
            stopping = True
        signal.signal(signal.SIGTERM, end)
        signal.signal(signal.SIGINT, end)
        try:
            while not stopping:
                try: service.step()
                except (OSError, ValueError) as error:
                    (STATE / "supervisor-error.json").write_text(json.dumps({"error": str(error)[:512]}))
                time.sleep(.5)
        finally:
            service.close()


if __name__ == "__main__":
    if os.geteuid() != 0: raise SystemExit("Display protection service requires root")
    action = sys.argv[1] if len(sys.argv) > 1 else "start"
    if action == "start": start()
    elif action == "stop": stop()
    elif action == "restart": stop(); start()
    elif action in ("supervise", "--supervise"): supervise()
    elif action == "status":
        ready = supervisor_record() and saved_process(STATE, "guardian", [BASE / "screen_guardian.py"])
        raise SystemExit(0 if ready else 1)
    else: raise SystemExit(2)
