"""Durable project commands with foreground-aware resource scheduling.

A separate worker owns each command and its process group. Restarting the studio
adopts a living worker or reports interruption; it never replays an uncertain
command. Commands remain ordinary project shell commands, not a restricted DSL.
"""

from contextlib import contextmanager, suppress
import fcntl
import json
import math
import os
from pathlib import Path
import re
import resource
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from uuid import UUID, uuid4

from handheld.desktop_ui import handheld_device
from play_session import PlaySession
from render_job import RenderJob, job_environment, readiness as render_readiness, retirement_confirmed

TERMINAL = {"completed", "failed", "cancelled", "interrupted"}
PENDING = {"queued", "waiting_resources", "starting", "running", "cancelling"}
LOG_BYTES = 256 * 1024
PROTECTED_PLAYER_TELEMETRY_SECONDS = 5
SPECIALIST_CPU_MIB = 224
MOTION_STUDY_MIB = 256
SPECIALIST_RESERVE_MIB = 128
SPECIALIST_IDLE_WAIT_SECONDS = 90
HANDHELD_COMMAND_IDLE_WAIT_SECONDS = 180
SPECIALIST_RUNTIME_SECONDS = 300
SPECIALIST_SCRATCH_BYTES = 256 * 1024**2
SCRATCH_RESERVE_BYTES = 64 * 1024**2
HEAVY_EXECUTABLE = re.compile(r"(?:godot(?:[._-]?\d.*|[._-].*)?|blender|ffmpeg|cargo|rustc|"
                              r"(?:[\w]+-)*(?:gcc|g\+\+|clang|clang\+\+)(?:-\d+)?|"
                              r"cmake|ninja|g?make|npm|pnpm|yarn|pip\d*(?:\.\d+)?)", re.I)
LIGHT_EXECUTABLES = {"pwd", "ls", "rg", "grep", "cat", "head", "tail", "stat", "printf", "echo", "cut",
                     "sed", "wc", "readlink", "basename", "dirname", "test", "true", "false", "cd"}
ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=", re.ASCII)


def shell_tokens(command):
    """Enough lexical structure for estimates, without evaluating shell code.

    Keeping operators distinct from quoted words avoids mistaking a filename,
    source string, or printf argument for an executed program. Unknown dynamic
    shell behavior remains a standard estimate; the measured watchdog still
    governs every command. This is not a shell validator or a sandbox.
    """
    tokens, word, active, quote = [], [], False, None
    heredocs, delimiter_next = [], None

    def emit_word():
        nonlocal word, active, delimiter_next
        if active:
            value = "".join(word)
            tokens.append(("word", value))
            if delimiter_next is not None:
                heredocs.append((value, delimiter_next))
                delimiter_next = None
            word, active = [], False

    index = 0
    while index < len(command):
        char = command[index]
        if char == "\\" and quote != "'":
            index += 1
            if index >= len(command):
                raise ValueError("Incomplete escape")
            if command[index] != "\n":
                word.append(command[index]); active = True
        elif quote:
            if char == quote:
                quote = None
            else:
                word.append(char)
        elif char in "'\"":
            quote, active = char, True
        elif char == "#" and not active:
            newline = command.find("\n", index)
            index = len(command) if newline < 0 else newline - 1
        elif char in " \t\r\n;&|()<>":
            emit_word()
            if char not in " \t\r":
                operator = char
                if char in ";&|<>" and index + 1 < len(command) and command[index + 1] == char:
                    operator += char; index += 1
                if operator == "<<" and index + 1 < len(command) and command[index + 1] == "-":
                    operator += "-"; index += 1
                tokens.append(("operator", operator))
                if operator in {"<<", "<<-"}:
                    delimiter_next = operator == "<<-"
                if operator == "\n" and heredocs:
                    # Here-document source is data, not shell syntax. Skip it
                    # before lexing so an apostrophe in text cannot hide a real
                    # engine command following its closing delimiter.
                    for delimiter, strip_tabs in heredocs:
                        start = index + 1
                        while start < len(command):
                            end = command.find("\n", start)
                            end = len(command) if end < 0 else end
                            line = command[start:end].removesuffix("\r")
                            index = end
                            if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                                break
                            start = end + 1
                    heredocs = []
        else:
            word.append(char); active = True
        index += 1
    if quote:
        raise ValueError("Incomplete quote")
    emit_word()
    return tokens


def command_estimate(arguments, depth=0):
    args = list(arguments)
    while args and ASSIGNMENT.match(args[0]):
        args.pop(0)
    if not args:
        return "light"
    name = Path(args.pop(0)).name
    if name == "command" and args[:1] in (["-v"], ["-V"]) and all(
        re.fullmatch(r"[A-Za-z0-9_./+-]+", arg) for arg in args[1:]
    ):
        return "light"  # Shell path lookup never launches the named executable.
    if name in {"env", "command", "exec", "nice", "timeout"}:
        while args:
            option = args[0]
            if ASSIGNMENT.match(option):
                args.pop(0)
            elif option == "--":
                args.pop(0); break
            elif option in {"-u", "--unset", "-C", "--chdir", "-n", "--adjustment", "-k", "--kill-after", "-s", "--signal"}:
                args = args[2:]
            elif option.startswith("-"):
                args.pop(0)
            else:
                break
        if name == "timeout" and args:
            args.pop(0)  # The duration is not an executable.
        return command_estimate(args, depth+1) if depth < 8 else "standard"
    if HEAVY_EXECUTABLE.fullmatch(name):
        return "heavy"
    if name in {"sh", "bash", "dash", "zsh"} and depth < 8:
        for index, arg in enumerate(args):
            if arg.startswith("-") and "c" in arg[1:] and index + 1 < len(args):
                return shell_estimate(args[index+1], depth+1)
        return "standard"
    if re.fullmatch(r"python\d*(?:\.\d+)?", name) and len(args) >= 2 and args[:2] == ["-m", "pip"]:
        return "heavy"
    if name in LIGHT_EXECUTABLES or name == "git" and args and args[0] in {"status", "diff", "log"}:
        return "light"
    # An unresolved executable with real engine flags stays conservative. These
    # flags inside grep/printf/source strings are merely data and never reach here.
    if any(arg in {"--headless", "--import"} for arg in args):
        return "heavy"
    return "standard"


def shell_estimate(command, depth=0):
    try:
        tokens = shell_tokens(command)
    except ValueError:
        return "standard"
    groups, current, skip_target, delimiter_next = [], [], False, False
    index = 0
    while index < len(tokens):
        kind, token = tokens[index]
        index += 1
        if delimiter_next:
            if kind != "word":
                return "standard"
            delimiter_next = False
            continue
        if skip_target:
            skip_target = False
            continue
        if kind == "operator" and token in {"<<", "<<-"}:
            delimiter_next = True
        elif kind == "operator" and token in {"<", ">", ">>"}:
            if current and current[-1].isdigit():
                current.pop()  # A redirection's file descriptor, not a command.
            skip_target = True
        elif kind == "operator":
            if current:
                groups.append(current); current = []
        else:
            current.append(token)
    if current:
        groups.append(current)
    kinds = [command_estimate(group, depth) for group in groups]
    return "heavy" if "heavy" in kinds else "standard" if "standard" in kinds else "light"


def player_message(record):
    state = record["state"]
    if state == "waiting_resources":
        if record.get("render_seconds"):
            return record.get("reason", "Waiting for protected graphics testing.")
        return ("Your game has priority. Building is waiting for enough room."
                if record.get("resources", {}).get("foreground_active") else "Waiting for other project work to finish.")
    return {"queued": "Project work is queued.", "starting": "Preparing project work.",
            "running": "Working on your project.", "cancelling": "Stopping project work safely.",
            "completed": "Project command finished.", "failed": "A project command needs attention.",
            "cancelled": "Project work stopped. Its output is saved.",
            "interrupted": "Project work was interrupted. Its output is saved for review."}.get(state, state)


def process_identity(pid):
    """Identity includes birth time so a reused PID is never treated as our worker."""
    try:
        if Path("/proc").is_dir():
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            if fields[0] == "Z":
                return None
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            return {"pid": pid, "birth": fields[19], "boot": boot}
        result = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], capture_output=True, text=True, timeout=2)
        return {"pid": pid, "birth": result.stdout.strip(), "boot": ""} if result.returncode == 0 and result.stdout.strip() else None
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def identity_alive(identity):
    return bool(identity and process_identity(identity["pid"]) == identity)


def scratch_directory(directory, job_id):
    if str(UUID(job_id))!=job_id or directory.name!=job_id:
        raise ValueError("The scratch directory needs the matching job receipt.")
    if not handheld_device():
        return directory.resolve()/"scratch"
    root=Path(os.environ.get("POCKET_QA_SCRATCH","/opt/pocket-game-studio-qa"))
    if not root.is_absolute() or root.resolve()!=root or not root.is_dir():
        raise ValueError("The handheld's dedicated work directory is unavailable.")
    mounts=[]
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        left,right=line.split(" - ",1)
        mount=Path(re.sub(r"\\([0-7]{3})",lambda m:chr(int(m[1],8)),left.split()[4]))
        if root.is_relative_to(mount):
            mounts.append((len(mount.parts),right.split()[0]))
    if not mounts or max(mounts)[1] in {"tmpfs","devtmpfs","ramfs"}:
        raise ValueError("The handheld's temporary work area must be disk-backed.")
    return root/("command-"+job_id)


def start_scratch(directory, record):
    path=scratch_directory(directory,record["job_id"])
    if shutil.disk_usage(path.parent).free <= SCRATCH_RESERVE_BYTES:
        raise ValueError("The specialist work disk needs at least 64 MiB of free space.")
    path.mkdir(mode=0o700)
    info=path.lstat()
    token=uuid4().hex
    (path/".studio-owner").write_text(token)
    receipt={"device":info.st_dev,"inode":info.st_ino,"uid":os.getuid(),"token":token,"bytes_limit":SPECIALIST_SCRATCH_BYTES}
    with locked_record(directory) as current:
        current.update(scratch=receipt,scratch_cleanup_pending=True)
    return path


def scratch_bytes(path):
    """Count allocated blocks once per inode, without following project symlinks."""
    total=0
    seen=set()
    for parent,dirs,files in os.walk(path,followlinks=False):
        for name in files:
            try:info=(Path(parent)/name).lstat()
            except FileNotFoundError:continue
            if stat.S_ISREG(info.st_mode) and (info.st_dev,info.st_ino) not in seen:
                seen.add((info.st_dev,info.st_ino))
                total+=info.st_blocks*512
    return total


def scratch_in_use(path,proc=Path("/proc")):
    # The specialist process group has already retired. Also protect a helper
    # which opened a temporary file or cwd after deliberately clearing its env.
    if not proc.is_dir():
        return False
    prefix=str(path)+"/"
    for process in proc.iterdir():
        if not process.name.isdigit() or process.name==str(os.getpid()):
            continue
        try:
            if process.stat().st_uid!=os.getuid():continue
            if b"TMPDIR="+os.fsencode(path) in (process/"environ").read_bytes().split(b"\0"):
                return True
            for item in (process/"cwd", *(process/"fd").iterdir()):
                try:target=os.readlink(item)
                except FileNotFoundError:continue
                if target==str(path) or target.startswith(prefix):
                    return True
        except (PermissionError,ProcessLookupError,FileNotFoundError):
            continue
    return False


def retire_scratch(directory,record):
    if (not record.get("scratch_cleanup_pending") or record["state"] not in TERMINAL
            or identity_alive(record.get("runner_identity")) or identity_alive(record.get("command_identity"))):
        return
    try:
        path=scratch_directory(directory,record["job_id"])
        try:info=path.lstat()
        except FileNotFoundError:info=None
        if info is not None:
            saved=record["scratch"]
            marker=path/".studio-owner"
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.getuid() or info.st_uid!=saved["uid"]
                    or (info.st_dev,info.st_ino)!=(saved["device"],saved["inode"]) or marker.is_symlink()
                    or not marker.is_file() or marker.stat().st_size!=32 or marker.read_text()!=saved["token"] or scratch_in_use(path)):
                return
            shutil.rmtree(path)
    except (KeyError,OSError,ValueError):
        return
    with locked_record(directory) as current:
        current.update(scratch_cleanup_pending=False)


def fixed_ram_temp(command):
    """Recognize ordinary mktemp invocations pointing at the handheld's RAM disk."""
    try:tokens=shell_tokens(command)
    except ValueError:return False
    words=[]
    for kind,value in tokens+[("operator","")]:
        if kind=="word":
            words.append(value)
            continue
        args=list(words);words.clear()
        while args and (ASSIGNMENT.match(args[0]) or args[0] in {"exec","command","then","do"}):
            args.pop(0)
        if args and Path(args[0]).name=="mktemp":
            for arg in args[1:]:
                value=arg.removeprefix("--tmpdir=").removeprefix("-p")
                if value=="/tmp" or value.startswith("/tmp/"):return True
    return False


def worker_private_mib(record, own_identity):
    """Credit only this claimed worker's already-resident private allocation."""
    if (not own_identity or own_identity.get("pid") != os.getpid()
            or record.get("runner_identity") != own_identity
            or process_identity(os.getpid()) != own_identity):
        return 0.0
    try:
        values = {}
        for line in Path("/proc/self/smaps_rollup").read_text().splitlines():
            name, _, raw = line.partition(":")
            if name in {"Private_Clean", "Private_Dirty", "Private_Hugetlb"}:
                amount, unit = raw.split()
                if unit != "kB" or int(amount) < 0:
                    return 0.0
                values[name] = int(amount)
        if not {"Private_Clean", "Private_Dirty"}.issubset(values):
            return 0.0
        return sum(values.values()) / 1024
    except (OSError, ValueError):
        return 0.0


def render_memory(record, procroot=Path("/proc"), *, observed_groups=None):
    """Live RSS of the exact command group and inherited job-marked children.

    This includes children which start another process group or outlive their
    immediate shell. It is a measured aggregate, distinct from ru_maxrss.
    """
    if not procroot.is_dir():
        return None
    if observed_groups is not None:
        from protected_job_observation import remember_process
    marker = b"POCKET_JOB_ID=" + record["job_id"].encode()
    command = record.get("command_identity")
    group = command["pid"] if identity_alive(command) else None
    total, count = 0, 0
    try:
        page_size = os.sysconf("SC_PAGE_SIZE")
        for entry in procroot.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                header, state = (entry / "stat").read_text().rsplit(")", 1)
                fields = state.split()
                if observed_groups is not None:
                    name = header.partition("(")[2]
                    if name == "codex" or name.startswith("codex-"):
                        remember_process(observed_groups, "codex_named", entry.name, name, fields, page_size)
                grouped = group is not None and int(fields[2]) == group
                owned = grouped or marker in (entry / "environ").read_bytes().split(b"\0")
                if owned:
                    if observed_groups is not None:
                        remember_process(observed_groups, "job_members", entry.name, name, fields, page_size)
                    total += max(0, int(fields[21])) * page_size
                    count += 1
            except (OSError, ValueError, IndexError):
                # Vanished processes contribute no current RSS. A live command
                # whose own reading failed makes the sample unavailable.
                if command and entry.name == str(command["pid"]) and identity_alive(command):
                    return None
        return {"aggregate_mib":total / (1024*1024), "process_count":count}
    except (OSError, ValueError):
        return None


def terminate_interrupted_command(record):
    """Stop only processes whose stored birth identity or job marker proves ownership."""
    identity = record.get("command_identity")
    if identity_alive(identity):
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(identity["pid"], signal.SIGTERM)
    marked = []
    if Path("/proc").is_dir():
        marker = b"POCKET_JOB_ID=" + record["job_id"].encode()
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                if marker in (entry / "environ").read_bytes().split(b"\0"):
                    found = process_identity(int(entry.name))
                    if found:
                        marked.append(found)
            except (OSError, ValueError):
                continue
        for owned in marked:
            if identity_alive(owned):
                with suppress(ProcessLookupError, PermissionError):
                    os.kill(owned["pid"], signal.SIGTERM)
    owned = marked + ([identity] if identity else [])
    deadline = time.monotonic() + 1
    while time.monotonic() < deadline and any(identity_alive(item) for item in owned):
        time.sleep(.05)
    if identity_alive(identity):
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(identity["pid"], signal.SIGKILL)
    for item in marked:
        if identity_alive(item):
            with suppress(ProcessLookupError, PermissionError):
                os.kill(item["pid"], signal.SIGKILL)
    return owned


@contextmanager
def locked_record(directory):
    with (directory / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = directory / "record.json"
        record = json.loads(path.read_text()) if path.exists() else {}
        before = json.dumps(record, sort_keys=True)
        yield record
        if json.dumps(record, sort_keys=True) == before:
            return
        temporary = directory / ("record.pending-" + uuid4().hex)
        with temporary.open("w") as stream:
            json.dump(record, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)


def read_record(directory):
    try:
        return json.loads((directory / "record.json").read_text())
    except (OSError, ValueError):
        return None


def request_cancel(directory, project_id, identity, *, only_unstarted=False):
    """Cancel a specific owned receipt. A recovery tool can exclude every started job atomically."""
    with locked_record(directory / str(UUID(identity))) as current:
        if current.get("project_id") != project_id or current.get("job_id") != identity:
            raise ValueError("This command receipt does not belong to the selected project.")
        queued = current["state"] in {"queued", "waiting_resources"}
        if current["state"] in TERMINAL or only_unstarted and (
                not queued or current.get("started") or current.get("command_identity") or current.get("runner_identity")):
            return False
        current.update(cancel_requested=True, reason="Cancellation requested")
        if queued:
            current.update(state="cancelled", finished=time.time())
        return True


class ResourceMonitor:
    def __init__(self, session=None):
        self.session = session or PlaySession(timeout=.4)

    def sample(self):
        available = total = None
        try:
            values = {parts[0].rstrip(":"): int(parts[1]) for line in Path("/proc/meminfo").read_text().splitlines()
                      if len(parts := line.split()) >= 2 and parts[1].isdigit()}
            available, total = values.get("MemAvailable", 0) / 1024, values.get("MemTotal", 0) / 1024
        except OSError:
            pass
        foreground = unknown = False
        session_id = None
        if self.session.path.exists():
            try:
                status = self.session.request("status")
                foreground = bool(status.get("running", True))
                session_id = status.get("session_id")
            except RuntimeError:
                foreground = unknown = True
        return {"available_mib": round(available, 1) if available is not None else None,
                "total_mib": round(total, 1) if total is not None else None,
                "foreground_active": foreground, "foreground_unknown": unknown, "session_id": session_id,
                "sampled_at": time.time()}

    @staticmethod
    def requirement(command):
        kind = shell_estimate(command)
        return kind, {"heavy": 384, "light": 16, "standard": 128}[kind]

    @staticmethod
    def admission(record, sample, allocated_worker_mib=0.0):
        kind = record["resource_class"]
        reserve = (64 if kind == "light" else int(os.environ.get(
            "POCKET_FOREGROUND_RESERVE_MIB" if sample["foreground_active"] else "POCKET_BUILD_RESERVE_MIB",
            "256" if sample["foreground_active"] else "160")))
        # The parent budgets the entire job before spawning this worker. At
        # worker admission its verified private pages are already absent from
        # MemAvailable; requiring them twice can cause endless spawn/requeue.
        if record.get("installed_private_player") and not sample["foreground_active"]:
            reserve = 96
        if record.get("motion_study") and record.get("render_seconds"):
            reserve = SPECIALIST_RESERVE_MIB
        if record.get("specialist_cpu"):
            reserve = SPECIALIST_RESERVE_MIB
        allocated = min(max(0.0, allocated_worker_mib), record["estimated_mib"])
        remaining = record["estimated_mib"] - allocated
        required = remaining + reserve
        available = sample["available_mib"]
        observation = {**sample, "estimated_mib": record["estimated_mib"], "reserve_mib": reserve,
                       "allocated_worker_mib": allocated, "remaining_estimated_mib": remaining,
                       "required_available_mib": required}
        if record.get("specialist_cpu") and (sample["foreground_active"] or available is None):
            return False, "Waiting for idle play and a verified memory reading for specialist work.", observation
        if record.get("render_seconds", 0) and sample["foreground_active"]:
            return False, "Waiting for the foreground game to close before graphics testing.", observation
        if available is None and (kind == "heavy" or sample["foreground_active"] and kind != "light"):
            return False, "Waiting for a memory reading before starting this build.", observation
        if available is not None and available < required:
            foreground = " while the game is running" if sample["foreground_active"] else ""
            return False, f"Waiting for memory{foreground}: {available:.0f} MiB available; {required} MiB needed including reserve.", observation
        return True, "Resources available", observation


class ProjectJobs:
    def __init__(self, directory, monitor=None, autostart=True, *, before_close=None):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.monitor = monitor or ResourceMonitor()
        self.handheld = handheld_device()
        self.stop_event = threading.Event()
        self.before_close = before_close
        self.mutex = threading.RLock()
        self.children = {}
        self.settled_receipts = {}
        self.scheduler_lock = (self.directory / "scheduler.lock").open("a")
        fcntl.flock(self.scheduler_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.thread = None
        self.reconcile()
        if autostart:
            self.thread = threading.Thread(target=self._schedule, name="native-project-jobs", daemon=True)
            self.thread.start()

    def records(self):
        records = [record for path in self.directory.iterdir() if path.is_dir() and (record := read_record(path))]
        return sorted(records, key=lambda item: item["created"])

    def _work_records(self):
        """Skip settled history during scheduling, retaining only its file identities."""
        def signature(info):
            return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

        remaining = []
        settled = {}
        with os.scandir(self.directory) as entries:
            for entry in entries:
                if not entry.is_dir():
                    continue
                path = os.path.join(entry.path, "record.json")
                previous = self.settled_receipts.get(entry.name)
                try:
                    if previous is not None and signature(os.stat(path)) == previous:
                        settled[entry.name] = previous
                        continue
                    with open(path) as stream:
                        # Bind the decoded state to the opened inode. An atomic
                        # receipt replacement during this read invalidates the cache.
                        stamp = signature(os.fstat(stream.fileno()))
                        record = json.load(stream)
                except (OSError, ValueError):
                    continue
                if not record:
                    continue
                if record["state"] in TERMINAL and not (
                        record.get("scratch_cleanup_pending") or record.get("render_cleanup_pending")):
                    settled[entry.name] = stamp
                else:
                    remaining.append(record)
        self.settled_receipts = settled
        return sorted(remaining, key=lambda record: record["created"])

    def bound_specialist_pending(self, goals):
        """Transfer only never-started CPU work owned by the supplied specialist goals."""
        if not goals:
            return
        with self.mutex:
            for record in self.records():
                if record["project_id"] not in goals or record.get("render_seconds") or record.get("specialist_cpu"):
                    continue
                with locked_record(self.directory / record["job_id"]) as current:
                    if (current["state"] in {"queued", "waiting_resources"} and current.get("started") is None
                            and not current.get("runner_identity") and not current.get("command_identity")):
                        current.update(specialist_cpu=True, estimated_mib=SPECIALIST_CPU_MIB,
                                       resource_class="specialist", reason="Waiting for bounded specialist work")

    def enqueue(self, project_id, command, cwd, render_seconds=0, *, installed_private_player=False, specialist_cpu=False, specialist_runtime_seconds=SPECIALIST_RUNTIME_SECONDS, device_qa_id=None, motion_study=False, stage_volumes=None):
        if stage_volumes is not None and (not device_qa_id or not specialist_cpu or render_seconds or motion_study
                or set(stage_volumes) != {"qa_scratch", "game_data", "installed_players"}):
            raise ValueError("Staging observations require the registered private CPU packaging job.")
        if motion_study and not (device_qa_id and (specialist_cpu or render_seconds)):
            raise ValueError("A motion study requires a scheduled device check.")
        if specialist_cpu and (type(specialist_runtime_seconds) is not int or not 1 <= specialist_runtime_seconds <= 1800):
            raise ValueError("Choose a specialist command time budget between 1 and 1800 seconds.")
        if specialist_cpu and (render_seconds or installed_private_player):
            raise ValueError("A bounded specialist CPU job cannot request a graphics lease.")
        if type(render_seconds) not in (int, float) or not math.isfinite(render_seconds) or not 0 <= render_seconds <= 120:
            raise ValueError("render_seconds must be zero or a bounded graphics test of at most 120 seconds.")
        identity = str(UUID(device_qa_id)) if device_qa_id else str(uuid4())
        directory = self.directory / identity
        if device_qa_id:
            prior = read_record(directory)
            if prior:
                if prior.get("device_qa_id") != identity or prior["project_id"] != project_id or prior["command"] != command:
                    raise ValueError("This device check ID already belongs to different work.")
                return self.get(project_id,identity)
            if directory.exists() and (directory.is_symlink() or any(x.name!="lock" for x in directory.iterdir())):
                raise ValueError("An incomplete device job receipt requires inspection.")
        directory.mkdir(exist_ok=bool(device_qa_id))
        kind, estimate = self.monitor.requirement(command)
        if render_seconds:
            kind, estimate = "heavy", max(384, estimate)
            if motion_study:
                # The source study reuses one character sheet and draws a single game viewport.
                estimate = MOTION_STUDY_MIB + 8
        if installed_private_player:
            # Trusted Studio call only. The installed two-screen player cost
            # about 245 MiB of available memory in an ordinary play/close pair.
            if not render_seconds:
                raise ValueError("A private player requires a guardian lease.")
            estimate = 250
        # Reuse observed peak memory from this exact command when it needs more
        # than our initial estimate; never infer that a different command is cheap.
        if not installed_private_player and not specialist_cpu:
            for prior in self.records():
                if prior["project_id"] == project_id and prior["command"] == command:
                    estimate = max(estimate, int(prior.get("peak_mib", 0) * 1.25))
        if specialist_cpu:
            kind, estimate = "specialist", MOTION_STUDY_MIB if motion_study else SPECIALIST_CPU_MIB
        with locked_record(directory) as record:
            if device_qa_id:
                record["device_qa_id"] = identity
            if stage_volumes is not None:
                record["stage_volumes"] = stage_volumes
            if specialist_cpu:
                record["specialist_runtime_seconds"] = specialist_runtime_seconds
            record.update(job_id=identity, project_id=project_id, command=command, cwd=str(cwd),
                          state="queued", reason="Waiting for the project worker", created=time.time(),
                          resource_class=kind, estimated_mib=estimate, installed_private_player=installed_private_player, specialist_cpu=specialist_cpu, motion_study=motion_study, cancel_requested=False,
                          render_seconds=render_seconds, render_lease=None, render_cleanup_error=None, render_cleanup_pending=False,
                          started=None, finished=None, exit_code=None, runner_identity=None,
                          command_identity=None, output_bytes=0, output_truncated=False)
        self.tick()
        return self.get(project_id, identity)

    def get(self, project_id, identity, stop=False):
        identity = str(UUID(identity))
        directory = self.directory / identity
        record = read_record(directory)
        if not record or record["project_id"] != project_id:
            raise ValueError("This command receipt does not belong to the selected project.")
        if stop and record["state"] not in TERMINAL:
            request_cancel(self.directory, project_id, identity)
        self.reconcile()
        record = read_record(directory)
        return {**record, "running": record["state"] in {"starting", "running", "cancelling"},
                "pending": record["state"] in PENDING, "message": player_message(record),
                "output": self.output(directory)}

    @staticmethod
    def output(directory, limit=32000):
        chunks = []
        for name in ("output.previous.log", "output.log"):
            with suppress(OSError):
                path = directory / name
                with path.open("rb") as stream:
                    stream.seek(max(0,path.stat().st_size-limit))
                    chunks.append(stream.read(limit))
        return b"".join(chunks)[-limit:].decode(errors="replace")

    def recent_results(self, project_id):
        """Small handoff, including effects finished while the model was retired."""
        recent = [r for r in self.records() if r["project_id"] == project_id][-6:]
        return [{**{k:r.get(k) for k in ("job_id","state","exit_code","stop_code","reason")},
                 "command":r["command"][:220],
                 "output_tail":self.output(self.directory / r["job_id"],1200)} for r in recent]

    def enqueue_specialist(self, owner, command, cwd, timeout_seconds=SPECIALIST_RUNTIME_SECONDS):
        if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 1800:
            raise ValueError("Choose a specialist command time budget between 1 and 1800 seconds.")
        if self.handheld and fixed_ram_temp(command):
            raise ValueError('Use mktemp -d "$TMPDIR/project-work.XXXXXX" for temporary work. /tmp uses handheld memory.')
        with self.mutex:
            for row in self.records():
                if (row["project_id"] == owner and row["state"] in PENDING and row.get("specialist_cpu")
                        and row["command"] == command and row["cwd"] == str(cwd)
                        and row.get("specialist_runtime_seconds",SPECIALIST_RUNTIME_SECONDS)==timeout_seconds):
                    return {**self.get(owner,row["job_id"]),"already_queued":True}
            return self.enqueue(owner, command, cwd, specialist_cpu=True, specialist_runtime_seconds=timeout_seconds)

    def summary(self, project_id=None):
        keys = ("job_id", "project_id", "state", "reason", "resource_class", "created", "started", "finished",
                "exit_code", "resources", "peak_mib", "output_truncated", "render_seconds", "render_lease", "render_cleanup_error",
                "stop_code", "specialist_cpu", "specialist_peak_aggregate_mib", "render_peak_aggregate_mib", "render_cleanup_pending")
        return [{**{key: record.get(key) for key in keys}, "message": player_message(record)} for record in self.records()
                if project_id is None or record["project_id"] == project_id][-40:]

    def pending(self, project_id):
        return any(record["project_id"] == project_id and record["state"] in PENDING for record in self.records())

    def reserve_foreground(self, estimated_mib=384):
        # The reservation and scheduler launch decision share one ordering.
        # A worker already selected by tick must be visible here and retired.
        with self.mutex:
            return self._reserve_foreground(estimated_mib)

    def _reserve_foreground(self, estimated_mib):
        """A requested game launch has priority over background work."""
        reservation = self.directory / "foreground.json"
        pending = self.directory / ("foreground.pending-" + uuid4().hex)
        pending.write_text(json.dumps({"until": time.time() + 45}))
        os.replace(pending, reservation)
        self._await_render_retirement()
        sample = self.monitor.sample()
        memory_ready = sample["available_mib"] is not None and sample["available_mib"] >= estimated_mib + 160
        if memory_ready and not any((row.get("render_seconds") or row.get("specialist_cpu")) and row["state"] in {"starting", "running", "cancelling"} for row in self.records()):
            return
        stopping = []
        for record in self.records():
            if record["state"] in {"starting", "running", "cancelling"} and (record.get("render_seconds") or record.get("specialist_cpu") or not memory_ready and record["resource_class"] != "light"):
                with locked_record(self.directory / record["job_id"]) as current:
                    current.update(cancel_requested=True, cancel_reason="Stopped background work to make room for foreground play. The command was not replayed.")
                stopping.append(record["job_id"])
        deadline = time.monotonic() + 5
        while stopping and time.monotonic() < deadline:
            self.reconcile()
            stopping = [identity for identity in stopping if read_record(self.directory / identity)["state"] in PENDING]
            if stopping:
                time.sleep(.1)
        if stopping:
            raise RuntimeError("Background work is still releasing resources. Try Play again in a moment.")
        self._await_render_retirement()

    def _await_render_retirement(self):
        cleanup_deadline = time.monotonic() + 5
        while any(row.get("render_cleanup_pending") for row in self.records()):
            self.reconcile()
            if not any(row.get("render_cleanup_pending") for row in self.records()):
                break
            if time.monotonic() >= cleanup_deadline:
                raise RuntimeError("The display guardian has not confirmed the previous graphics test finished. Foreground launch is waiting safely.")
            time.sleep(.1)

    def reconcile(self):
        with self.mutex:
            for identity, child in list(self.children.items()):
                if child.poll() is not None:
                    del self.children[identity]
            remaining = self._work_records()
            for record in remaining:
                if record.get("scratch_cleanup_pending") and record["state"] in TERMINAL:
                    retire_scratch(self.directory/record["job_id"],record)
                if record.get("render_cleanup_pending") and retirement_confirmed():
                    with locked_record(self.directory / record["job_id"]) as current:
                        current.update(render_cleanup_pending=False, render_ended_at=time.time(), render_retirement_confirmed=True)
                if record["state"] not in {"starting", "running", "cancelling"}:
                    continue
                if identity_alive(record.get("runner_identity")):
                    continue
                # The just-spawned worker gets time to durably claim its receipt.
                if record["state"] == "starting" and not record.get("runner_identity") and time.time() - record.get("launch_requested", 0) < 3:
                    continue
                terminate_interrupted_command(record)
                with locked_record(self.directory / record["job_id"]) as current:
                    if current["state"] in TERMINAL or identity_alive(current.get("runner_identity")):
                        continue
                    current.update(state="interrupted", reason="The command worker stopped. Its output is preserved; the command was not replayed.",
                                   finished=time.time())
                    if current.get("render_seconds") and not current.get("render_ended_at"):
                        current["render_cleanup_pending"] = True
            return remaining

    def tick(self):
        with self.mutex:
            # Cleanup or a worker may have changed a live receipt during
            # reconciliation. Refresh those rows before deciding admission.
            remaining = self.reconcile()
            records = [current for row in remaining
                       if (current := read_record(self.directory / row["job_id"]))]
            if not any(row["state"] in {"queued", "waiting_resources"} for row in records):
                return
            active = any(record["state"] in {"starting", "running", "cancelling"} for record in records)
            sample = self.monitor.sample()
            try:
                reservation = json.loads((self.directory / "foreground.json").read_text())
                opening_game = reservation["until"] > time.time() and not sample["foreground_active"]
            except (OSError, ValueError, KeyError):
                opening_game = False
            reserved = {r["job_id"] for r in records if r.get("device_qa_id") and r["state"] in PENDING}
            for record in records:
                if record["state"] not in {"queued", "waiting_resources"}:
                    continue
                if reserved and record["job_id"] not in reserved:
                    if "idle_memory_wait_since" in record:
                        with locked_record(self.directory / record["job_id"]) as current:
                            current.pop("idle_memory_wait_since", None)
                    continue
                admitted, reason, resources = self.monitor.admission(record, sample)
                if active:
                    admitted, reason = False, "Waiting for the current project command to finish."
                elif opening_game and record["resource_class"] != "light":
                    admitted, reason = False, "Waiting while the foreground game opens."
                elif admitted and record.get("render_seconds"):
                    admitted, reason = render_readiness()
                directory = self.directory / record["job_id"]
                with locked_record(directory) as current:
                    if current["state"] not in {"queued", "waiting_resources"}:
                        continue
                    if current["cancel_requested"]:
                        current.update(state="cancelled", finished=time.time(), reason="Cancelled before execution")
                        continue
                    if not admitted:
                        specialist = current.get("specialist_cpu") or current.get("device_qa_id")
                        if specialist or self.handheld:
                            if active or opening_game or sample["foreground_active"]:
                                current.pop("idle_memory_wait_since", None)
                            else:
                                elapsed = time.time() - current.setdefault("idle_memory_wait_since", time.time())
                                deadline = SPECIALIST_IDLE_WAIT_SECONDS if specialist else HANDHELD_COMMAND_IDLE_WAIT_SECONDS
                                if elapsed >= deadline:
                                    label = "Device QA" if current.get("device_qa_id") else "Specialist command" if specialist else "Project command"
                                    current.update(state="failed", stop_code="memory_wait_timeout", finished=time.time(),
                                                   resources=resources, reason=(f"{label} waited {deadline} seconds for resources while idle and never started. "
                                                                                f"{reason} Use a smaller check or split the work."))
                                    continue
                        # Resource waits are visible without fsyncing unchanged
                        # queue entries several times each second on the SD card.
                        if current["state"] == "waiting_resources" and current.get("reason") == reason and time.time() - current.get("resources", {}).get("sampled_at", 0) < 5:
                            continue
                        current.update(resources=resources, reason=reason)
                        current["state"] = "waiting_resources"
                        continue
                    current.update(resources=resources, state="starting", launch_requested=time.time(), reason="Starting project command")
                environment = {key: value for key, value in os.environ.items()
                               if key in {"PATH", "HOME", "USER", "LANG", "LD_LIBRARY_PATH", "DISPLAY", "XDG_RUNTIME_DIR",
                                          "POCKET_PLAY_SOCKET", "POCKET_FOREGROUND_RESERVE_MIB", "POCKET_BUILD_RESERVE_MIB",
                                          "POCKET_QA_STARTUP_OBSERVATION"}}
                for key in ("POCKET_AGENT_HOME", "POCKET_NATIVE_SDK_ROOT", "POCKET_HANDHELD_MODULES", "POCKET_CAPTURE_SOCKET", "POCKET_STUDIO_URL",
                            "WAYLAND_DISPLAY", "SDL_VIDEODRIVER", "SDL_AUDIODRIVER", "PULSE_SERVER","POCKET_QA_SCRATCH"):
                    if key in os.environ:
                        environment[key] = os.environ[key]
                try:
                    child = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--run", str(directory.resolve())],
                                             env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                             stderr=subprocess.DEVNULL, start_new_session=True)
                    self.children[record["job_id"]] = child
                except OSError as exc:
                    with locked_record(directory) as current:
                        current.update(state="failed", reason=f"Could not start the command worker: {exc}", finished=time.time())
                active = True

    def _schedule(self):
        while not self.stop_event.wait(.4):
            if not self.directory.exists():
                return
            try:
                self.tick()
            except (OSError, ValueError):
                # A transient unavailable resource cannot authorize a launch.
                continue

    def close(self, cancel=False):
        if self.scheduler_lock.closed:
            return
        self.stop_event.set()
        if self.before_close is not None:
            self.before_close()
        if self.thread:
            self.thread.join(timeout=3)
        if cancel:
            for record in self.records():
                if record["state"] in PENDING:
                    self.get(record["project_id"], record["job_id"], stop=True)
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                live = [child for child in self.children.values() if child.poll() is None]
                # Adopted workers survived the previous studio process and are
                # deliberately not in this manager's Popen dictionary.
                adopted = [record for record in self.records()
                           if record["state"] in PENDING and identity_alive(record.get("runner_identity"))]
                if not live and not adopted:
                    break
                time.sleep(.05)
        else:
            # In-process restarts and tests still need to reap detached workers;
            # a real service exit naturally reparents them to the system.
            for child in self.children.values():
                threading.Thread(target=child.wait, daemon=True).start()
        self.scheduler_lock.close()


def run_worker(directory):
    directory = Path(directory)
    own_identity = process_identity(os.getpid())
    startup = None
    with locked_record(directory) as record:
        if record.get("state") != "starting" or record.get("cancel_requested"):
            return
        if identity_alive(record.get("runner_identity")):
            return
        record.update(runner_identity=own_identity, reason="Preparing command execution")
        if record.get("installed_private_player"):
            from protected_job_observation import StartupObservation, enabled
            if enabled(record):
                startup = StartupObservation(record, own_identity)
                record["startup_observation"] = startup.data
        command, cwd, job_id = record["command"], record["cwd"], record["job_id"]
    monitor = ResourceMonitor()
    allocated = worker_private_mib(record, own_identity)
    admitted, reason, observation = monitor.admission(record, monitor.sample(), allocated)
    if not admitted:
        with locked_record(directory) as current:
            current.update(state="waiting_resources", reason=reason, resources=observation, runner_identity=None)
        return
    stage = None
    if record.get("stage_volumes"):
        raise ValueError("A game-specific staging adapter is required for this command.")
    # A sealed player under a protected display lease measures what a player
    # experiences. Its game and both screen renderers inherit this priority.
    if not (record.get("installed_private_player") and record.get("render_seconds")):
        with suppress(OSError):
            os.nice(10)
    environment = {key: value for key, value in os.environ.items()
                   if key in {"PATH", "HOME", "USER", "LANG", "LD_LIBRARY_PATH", "DISPLAY", "XDG_RUNTIME_DIR",
                              "POCKET_AGENT_HOME", "POCKET_NATIVE_SDK_ROOT", "POCKET_HANDHELD_MODULES", "POCKET_CAPTURE_SOCKET", "POCKET_STUDIO_URL",
                              "WAYLAND_DISPLAY", "SDL_VIDEODRIVER", "SDL_AUDIODRIVER", "PULSE_SERVER"}}
    environment.update(POCKET_JOB_ID=job_id, CARGO_BUILD_JOBS="1", MAKEFLAGS="-j1", OMP_NUM_THREADS="1")
    process = None
    cancellation = None
    term_at = None
    log = None
    output_bytes = 0
    truncated = False
    termination_requested = False
    render = RenderJob(record, own_identity, directory) if record.get("render_seconds") else None
    protected_player = bool(render and record.get("installed_private_player"))
    next_telemetry = 0
    last_check = 0
    measured_render = None
    render_floor = 180
    if record.get("installed_private_player"):
        render_floor = 96
    if record.get("motion_study"):
        render_floor = SPECIALIST_RESERVE_MIB
    outcome = None
    stop_code = None
    render_peak = 0.0
    scratch=None
    next_disk_check=0
    def request_stop(*_):
        nonlocal termination_requested
        termination_requested = True
    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    try:
        environment.update(job_environment(record, directory))
        if record.get("specialist_cpu") and not record.get("device_qa_id"):
            if handheld_device() and fixed_ram_temp(command):
                outcome={"state":"failed","stop_code":"scratch_setup","reason":'Use mktemp -d "$TMPDIR/work.XXXXXX" for disk-backed scratch.'}
                return
            try:
                scratch=start_scratch(directory,record)
            except (ValueError,OSError) as exc:
                outcome={"state":"failed","stop_code":"scratch_setup","reason":"Temporary disk setup failed before launch: "+str(exc)[:240]}
                return
            environment.update(TMPDIR=str(scratch),TMP=str(scratch),TEMP=str(scratch))
        if record.get("specialist_cpu"):
            for key in ("DISPLAY", "WAYLAND_DISPLAY", "PULSE_SERVER", "XDG_RUNTIME_DIR"):
                environment.pop(key, None)
            environment.update(SDL_VIDEODRIVER="dummy", SDL_AUDIODRIVER="dummy",
                               HOME=environment["POCKET_SAVE_HOME"], GAME_SAVE_ROOT=environment["POCKET_SAVE_HOME"])
        if render:
            lease = render.begin()
            environment.update(render.environment())
            with locked_record(directory) as current:
                current["render_lease"] = lease
        with locked_record(directory) as current:
            if current.get("cancel_requested") or termination_requested:
                outcome = {"state":"cancelled", "finished":time.time(), "reason":"Cancelled before execution"}
                return
            if render or record.get("specialist_cpu"):
                try:
                    reservation = json.loads((directory.parent / "foreground.json").read_text())
                    opening_foreground = reservation["until"] > time.time()
                except (OSError, ValueError, KeyError):
                    opening_foreground = False
                if opening_foreground:
                    outcome = {"state":"cancelled", "stop_code":"foreground_takeover", "finished":time.time(),
                               "reason":"Foreground play was reserved before execution. The command was not started."}
                    return
            if render:
                reason = render.check()
                if reason:
                    outcome = {"state":"cancelled", "stop_code":render.stop_code, "finished":time.time(), "reason":reason + " The command was not started."}
                    return
            # The launch marker precedes the side effect. Recovery never changes
            # starting/running into queued, even if command creation is interrupted.
            current.update(state="running", started=time.time(), reason="Running project command", resources=observation)
            if stage is not None:
                current["stage_observation"] = stage.data
        process = subprocess.Popen(["/bin/sh", "-lc", command], cwd=cwd, env=environment,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   start_new_session=True)
        with locked_record(directory) as current:
            current["command_identity"] = process_identity(process.pid)
        log = (directory / "output.log").open("ab")
        selector = selectors.DefaultSelector()
        selector.register(process.stdout, selectors.EVENT_READ)
        specialist_deadline = time.monotonic() + record.get("specialist_runtime_seconds",SPECIALIST_RUNTIME_SECONDS)
        while process.poll() is None or selector.get_map():
            for key, _ in selector.select(.15):
                chunk = os.read(key.fileobj.fileno(), 16384)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                output_bytes += len(chunk)
                if stage is not None:
                    stage.output(chunk)
                if log.tell() + len(chunk) > LOG_BYTES:
                    log.close()
                    os.replace(directory / "output.log", directory / "output.previous.log")
                    log = (directory / "output.log").open("wb")
                    truncated = True
                log.write(chunk)
                log.flush()
            now = time.monotonic()
            if now - last_check < .3:
                continue
            last_check = now
            current = read_record(directory)
            sample = monitor.sample()
            available = sample["available_mib"]
            bounded_cpu = current.get("specialist_cpu", False)
            observed_groups = {} if startup is not None and now >= next_telemetry else None
            if observed_groups is not None:
                measured_render = render_memory(current, observed_groups=observed_groups)
            else:
                measured_render = render_memory(current) if render or bounded_cpu else None
            if measured_render:
                render_peak = max(render_peak, measured_render["aggregate_mib"])
            disk_full=False
            if scratch and not cancellation and now>=next_disk_check:
                next_disk_check=now+1
                disk_full=(shutil.disk_usage(scratch).free<=SCRATCH_RESERVE_BYTES
                           or scratch_bytes(scratch)>SPECIALIST_SCRATCH_BYTES)
            if cancellation:
                pass
            elif current.get("cancel_requested") or termination_requested:
                cancellation = current.get("cancel_reason", "Cancelled by request")
                stop_code = stop_code or "cancellation"
            elif bounded_cpu and now >= specialist_deadline:
                cancellation, stop_code = "Specialist command exceeded its time budget. Output was retained; it was not replayed.", "command_timeout"
            elif disk_full:
                cancellation, stop_code = "Temporary work exceeded its disk budget or reached the 64 MiB free-space reserve.", "scratch_budget"
            elif bounded_cpu and (available is None or measured_render is None):
                cancellation, stop_code = "Specialist CPU memory observation became unavailable.", "memory_unavailable"
            elif bounded_cpu and sample["foreground_active"]:
                cancellation, stop_code = "Stopped specialist work for foreground play. It was not replayed.", "foreground_takeover"
            elif bounded_cpu and measured_render["aggregate_mib"] + allocated > record["estimated_mib"]:
                cancellation, stop_code = f"Stopped specialist work at the measured {record['estimated_mib']} MiB budget.", "memory_peak"
            elif bounded_cpu and available < SPECIALIST_RESERVE_MIB:
                cancellation, stop_code = "Stopped specialist work to retain 128 MiB of system memory.", "memory_floor"
            elif render and (available is None or measured_render is None):
                cancellation, stop_code = "Graphics testing stopped because its memory measurement became unavailable.", "memory_unavailable"
            elif render and measured_render["aggregate_mib"] > 420:
                cancellation, stop_code = "Graphics testing stopped at its measured 420 MiB process-tree limit.", "memory_peak"
            elif available is not None and available < (render_floor if render else 160 if sample["foreground_active"] and current["resource_class"] != "light" else 64):
                cancellation = "Stopped this command to preserve memory for the foreground game and system. It was not replayed."
                stop_code = "memory_floor"
            elif render and sample["foreground_active"]:
                cancellation = "Stopped graphics testing for the foreground game. The command was not replayed."
                stop_code = "foreground_takeover"
            elif render and not cancellation:
                cancellation = render.check()
                stop_code = render.stop_code
            starting_stop = bool(cancellation and term_at is None)
            if starting_stop:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGTERM)
                term_at = now
            elif term_at is not None and now - term_at > 2:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                terminate_interrupted_command(current)
            # Keep sampling and enforcing every limit above. During actual
            # player timing, fsync ordinary observations only periodically.
            if protected_player:
                if not starting_stop and now < next_telemetry:
                    continue
                next_telemetry = now + PROTECTED_PLAYER_TELEMETRY_SECONDS
            if startup is not None:
                startup.checkpoint(current.get("command_identity"), observed_groups, measured_render, output_bytes)
            updates = dict(output_bytes=output_bytes, output_truncated=truncated, stop_code=stop_code)
            if bounded_cpu:
                updates["specialist_peak_aggregate_mib"] = round(render_peak + allocated, 1)
            if stage is not None and (starting_stop or any(current.get(k) != v for k, v in updates.items())):
                # Sample outside the receipt lock at existing write opportunities.
                stage.observe(now, current.get("command_identity"), measured_render, output_bytes,
                              event="stop_requested" if starting_stop else "watchdog")
            with locked_record(directory) as current:
                before = current.copy() if startup is not None or stage is not None else None
                if starting_stop:
                    current.update(state="cancelling", reason=cancellation, resources=sample)
                current.update(updates)
                if render:
                    current.update(render_memory=measured_render,
                                   render_peak_aggregate_mib=render_peak if protected_player else round(render_peak, 1))
                # An unchanged watchdog receipt ordinarily elides the write.
                # Keep its optional observations in memory until the next real commit.
                if before is not None and current != before:
                    if startup is not None:
                        current["startup_observation"] = startup.data
                    if stage is not None:
                        current["stage_observation"] = stage.data
        returncode = process.wait()
        child_peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / (1024 * 1024 if sys.platform == "darwin" else 1024)
        own_private = max(allocated, worker_private_mib(read_record(directory), own_identity))
        peak = child_peak + own_private
        outcome = dict(state="cancelled" if cancellation else "completed" if returncode == 0 else "failed",
                       reason=cancellation or ("Command completed" if returncode == 0 else f"Command exited with status {returncode}"),
                       exit_code=returncode, finished=time.time(), peak_mib=round(peak, 1),
                       child_peak_mib=round(child_peak, 1), worker_private_mib=round(own_private, 1),
                       output_bytes=output_bytes, output_truncated=truncated, stop_code=stop_code)
    except BaseException as exc:
        if process and process.poll() is None:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)
        outcome = {"state":"failed" if render and process is None else "interrupted", "finished":time.time(),
                   "reason":("Graphics-test preparation failed; the command was not started: " + str(exc)[:300]
                             if render and process is None else f"Command worker interrupted: {type(exc).__name__}. The command was not replayed.")}
    finally:
        if record.get("specialist_cpu") and process:
            # A shell may have detached children after its own successful exit.
            terminate_interrupted_command(read_record(directory))
        if render:
            # A graphics script may create a separate process group. Retire
            # only our birth-checked/job-marked children before ending its grant.
            terminate_interrupted_command(read_record(directory))
            try:
                render.close()
            except (OSError, ValueError, TypeError) as error:
                with locked_record(directory) as current:
                    current["render_cleanup_error"] = str(error)[:500]
                    current["render_cleanup_pending"] = True
                outcome = {**(outcome or {}), "state":"interrupted", "stop_code":"cleanup_unconfirmed",
                           "reason":"The command stopped, but the guardian has not confirmed graphics-test cleanup: " + str(error)[:300]}
            else:
                with locked_record(directory) as current:
                    current.update(render_ended_at=time.time(), render_cleanup_pending=False)
        if log:
            log.close()
        if process and process.stdout:
            process.stdout.close()
        if outcome:
            outcome["finished"] = time.time()
            if stage is not None:
                stage.observe(time.monotonic(), None, None, output_bytes, event="worker_exit")
            with locked_record(directory) as current:
                if protected_player and last_check:
                    current.update(render_memory=measured_render, render_peak_aggregate_mib=render_peak,
                                   output_bytes=output_bytes, output_truncated=truncated)
                current.update(outcome)
                if startup is not None:
                    current["startup_observation"] = startup.data
                if stage is not None:
                    current["stage_observation"] = stage.data


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "--run":
        raise SystemExit("Use --run with a prepared job directory.")
    run_worker(Path(sys.argv[2]))
