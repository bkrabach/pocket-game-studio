"""One dark recovery for the observed stock Weston 14.0.2 warm-up mismatch.

This is enabled only by the independent guardian, after ordinary DPMS Off
failed. It is not a general wake/retry path or a substitute for kernel readback.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import uuid


class StockWarmupProbe:
    def __init__(self, procroot="/proc", log="/var/log/weston.log"):
        self.procroot, self.log = Path(procroot), Path(log)

    def snapshot(self):
        boot = str(uuid.UUID((self.procroot / "sys/kernel/random/boot_id").read_text().strip()))
        matches = []
        for process in self.procroot.iterdir():
            if not process.name.isdigit(): continue
            try:
                if os.readlink(process / "exe") != "/usr/bin/weston": continue
                with (process / "cmdline").open("rb") as stream: args = stream.read(16385)
                if args != b"/usr/bin/weston\0--warm-up\0":
                    raise OSError("Unknown stock Weston command line")
                fields = (process / "stat").read_text().rsplit(")", 1)[1].split()
                start = int(fields[19])
                if start <= 0: raise ValueError("Invalid compositor start time")
                matches.append((process, start))
            except FileNotFoundError:
                continue
        if len(matches) != 1: raise OSError("Exactly one stock warm-up compositor is required")
        process, start = matches[0]
        with self.log.open("rb") as stream:
            stat = os.fstat(stream.fileno())
            if stat.st_size > 262144: raise OSError("Startup compositor log is unexpectedly large")
            text = stream.read(262145).decode("utf-8", errors="strict")
        # S49weston uses `weston --warm-up 2>&1 | tee /var/log/weston.log`.
        # Weston therefore owns the pipe, not the log descriptor itself.
        pipe = os.readlink(process / "fd/1")
        if not re.fullmatch(r"pipe:\[\d+\]", pipe) or os.readlink(process / "fd/2") != pipe:
            raise OSError("Unknown stock compositor logging pipeline")
        writers = []
        for entry in self.procroot.iterdir():
            if not entry.name.isdigit(): continue
            try:
                if os.readlink(entry / "exe") != "/usr/bin/coreutils": continue
                with (entry / "cmdline").open("rb") as stream: args = stream.read(16385)
                if args != b"tee\0" + os.fsencode(self.log) + b"\0": continue
                if os.readlink(entry / "fd/0") != pipe: continue
                if not any(self._same_file(fd, stat) for fd in (entry / "fd").iterdir()): continue
                writer_start = int((entry / "stat").read_text().rsplit(")", 1)[1].split()[19])
                if writer_start <= 0: raise ValueError("Invalid log writer start time")
                writers.append([int(entry.name), writer_start, pipe])
            except FileNotFoundError:
                continue
        if len(writers) != 1: raise OSError("Exactly one stock tee log pipeline is required")
        versions = re.findall(r"\] weston ([^\s]+)", text)
        if not versions or versions[-1] != "14.0.2":
            raise OSError("Unknown stock Weston version")
        prefix, separator, tail = text.rpartition("Command line: ")
        if not separator or tail.splitlines()[0] != "/usr/bin/weston --warm-up":
            raise OSError("Compositor startup log does not match its command line")
        if "weston 14.0.2" not in prefix: raise OSError("Missing stock startup header")
        return {"generation": f"{boot}:{process.name}:{start}", "pid": int(process.name),
                "start_ticks": start, "boot_id": boot, "log_inode": [stat.st_dev, stat.st_ino],
                "log_writer": writers[0],
                "log_size": stat.st_size, "holding": "holding display for the first app..." in tail,
                "seen": "seeing the first app" in tail, "version": "14.0.2"}

    @staticmethod
    def _same_file(path, expected):
        try:
            actual = path.stat()
            return (actual.st_dev, actual.st_ino) == (expected.st_dev, expected.st_ino)
        except OSError:
            return False


class KernelCommitProbe:
    """Observed RK3568 stock primary-plane mapping; unknown layouts fail closed."""
    PLANES = {"video_port0": "Smart0-win0", "video_port1": "Smart1-win0"}

    def __init__(self, path="/sys/kernel/debug/dri/0/state"):
        self.path = Path(path)

    def snapshot(self):
        with self.path.open("rb") as stream: raw = stream.read(32769)
        if len(raw) > 32768: raise OSError("DRM state exceeds the known bounded layout")
        return self.parse(raw.decode("utf-8", errors="strict"))

    @classmethod
    def parse(cls, text):
        headers = list(re.finditer(r"(?m)^(plane|crtc|connector)\[\d+\]: ([^\n]+)\n", text))
        blocks = {}
        for index, header in enumerate(headers):
            key = (header.group(1), header.group(2))
            if key in blocks: raise OSError("Ambiguous DRM object name")
            blocks[key] = text[header.start():headers[index+1].start() if index+1<len(headers) else len(text)]
        ports, selected = {}, []
        def field(block, name):
            found = re.findall(r"(?m)^\s+"+re.escape(name)+r"\s*=\s*([^\n]+)$", block)
            if len(found) != 1: raise OSError("Unknown DRM field: " + name)
            return found[0].strip()
        for port, plane in cls.PLANES.items():
            try: primary, crtc = blocks[("plane",plane)], blocks[("crtc",port)]
            except KeyError as error: raise OSError("Unknown stock DRM display mapping") from error
            enabled, active = field(crtc,"enable"), field(crtc,"active")
            if enabled not in ("0","1") or active not in ("0","1"): raise OSError("Unknown DRM power state")
            fb = int(field(primary,"fb"))
            if fb < 0: raise OSError("Invalid framebuffer")
            ports[port] = {"plane":plane,"crtc":field(primary,"crtc"),"fb":fb,
                           "owner":field(primary,"allocated by") if fb else "",
                           "enabled":enabled=="1","active":active=="1"}
            selected.extend([primary,crtc])
        raw = "".join(selected)
        if len(raw) > 8192: raise OSError("Tracked DRM state is unexpectedly large")
        return {"ports":ports,"raw":raw,"raw_scope":"Two primary planes and their CRTC blocks, verbatim"}

    @classmethod
    def committed(cls, before, current):
        return all(current["ports"][port]["enabled"] and current["ports"][port]["active"]
                   and current["ports"][port]["crtc"] == port
                   and current["ports"][port]["owner"] == "weston"
                   and current["ports"][port]["fb"] > 0
                   and (current["ports"][port]["fb"] != before["ports"][port]["fb"]
                        or current["ports"][port]["owner"] != before["ports"][port]["owner"])
                   for port in cls.PLANES)

    @classmethod
    def inactive(cls, current):
        return all(not row["enabled"] and not row["active"] and row["fb"] == 0
                   and row["crtc"] == "(null)" for row in current["ports"].values())


class BootDisplayRecovery:
    def __init__(self, owner_probe, *, probe=None, commit_probe=None):
        self.owner_probe = owner_probe
        self.probe = probe or StockWarmupProbe()
        self.commit_probe = commit_probe or KernelCommitProbe()
        self.last_result = None

    def status(self):
        # Verbatim kernel blocks are retained in the attempt receipt. Repeated
        # IPC status replies retain parsed state without multiplying raw text.
        if self.last_result is None: return None
        return {key: ({k:v for k,v in value.items() if k not in ("raw", "raw_scope")}
                      if key.startswith("kernel_") and isinstance(value, dict) else value)
                for key,value in self.last_result.items()}

    @staticmethod
    def _configuration_safe(hardware):
        lines = hardware.config.read_text().splitlines()
        if sum(len(line) for line in lines) > 65536: raise OSError("Display configuration too large")
        while lines and lines[-1] in ("output:all:on", "output:all:off", "output:all:offscreen"):
            lines.pop()
        for line in lines:
            fields = line.split(":", 2)
            if len(fields) != 3: continue
            kind, key, value = fields
            if ((kind == "compositor" and key == "state") or
                    (kind == "output" and (value in ("on", "off", "freeze", "unfreeze", "offscreen")
                                           or value.startswith("state=")))):
                raise OSError("Unrelated stock power configuration prevents boot recovery")

    def _verify(self, hardware, initial=None):
        if not hardware.owns_blank(): raise OSError("Boot recovery requires owned restore state")
        if hardware.lid_closed(): raise OSError("Boot recovery requires an open lid")
        if self.owner_probe(): raise OSError("A stock application owns display power")
        if any(hardware._read(light / "actual_brightness") != "0" for light in hardware.lights):
            raise OSError("Boot recovery requires both actual backlights at zero")
        current = self.probe.snapshot()
        if initial and (current["generation"] != initial["generation"] or
                        current["log_inode"] != initial["log_inode"] or
                        current.get("log_writer") != initial.get("log_writer") or
                        current["log_size"] < initial["log_size"]):
            raise OSError("Compositor generation or startup log changed")
        self._configuration_safe(hardware)
        return current

    def recover(self, hardware):
        """Called under ScreenHardware's flock, only after normal Off failed."""
        attempted = False
        marker = None
        result = {"success": False, "attempted": False, "timing":{"began_at":hardware.clock()}}
        self.last_result = result
        try:
            initial = self._verify(hardware)
            if hardware.is_blank(): raise OSError("Kernel panels are already Off; startup recovery is inapplicable")
            if not initial["holding"] or initial["seen"]:
                raise OSError("This is not the observed first-app warm-up fault")
            key = hashlib.sha256(initial["generation"].encode()).hexdigest()
            marker = hardware.state_dir / ("boot-recovery-" + key + ".json")
            if marker.exists(): raise OSError("Boot recovery already attempted for this compositor")
            result.update(initial)
            baseline = self.commit_probe.snapshot()
            result["kernel_before"] = baseline
            # Persist before any On command; a crash/restart must never cycle it again.
            hardware._atomic(marker, json.dumps({**result, "attempted": True}) + "\n")
            attempted = result["attempted"] = True
            self._verify(hardware, initial)
            began = hardware.clock()
            result["timing"]["on_requested_at"] = began
            hardware._command("on")
            acknowledged = None
            while True:
                current = self._verify(hardware, initial)
                now = hardware.clock()
                if current["seen"] and acknowledged is None:
                    acknowledged = now
                    result["timing"]["acknowledged_at"] = now
                kernel = self.commit_probe.snapshot()
                result["kernel_last"] = kernel
                now = hardware.clock()
                if now >= began + 3: raise OSError("First-app acknowledgement and fresh display commit did not arrive within 3 seconds")
                if acknowledged is not None and KernelCommitProbe.committed(baseline,kernel):
                    result["timing"]["committed_at"] = now
                    result["kernel_commit"] = kernel
                    break
                hardware.wait(.025)
            result["acknowledgement_seconds"] = acknowledged - began
            result["dark_prime_seconds"] = hardware.clock() - began
        except (OSError, ValueError, UnicodeError, IndexError) as error:
            result["error"] = str(error)[:256]
            raise OSError("Boot display recovery unavailable: " + str(error)) from error
        finally:
            if attempted:
                # Also runs on log/read/write failures, lid closure or an owner
                # takeover. No failure path leaves an On command behind.
                try:
                    result["timing"]["off_requested_at"] = hardware.clock()
                    dark_error = None
                    try: hardware._dark_lights()
                    except OSError as error: dark_error = str(error)[:256]
                    until = hardware.clock()+2
                    next_off = 0
                    read_error = None
                    write_error = None
                    while True:
                        now = hardware.clock()
                        if now >= next_off:
                            # A committed kernel framebuffer can precede
                            # Weston's pageflip bookkeeping. Reassert only Off
                            # if its first request saw the old internal state.
                            try:
                                hardware._command("off")
                                write_error = None
                            except OSError as error:
                                write_error = str(error)[:256]
                                result["off_write_error"] = write_error
                            next_off = now+.1
                        try:
                            kernel = self.commit_probe.snapshot()
                            result["kernel_final"] = kernel
                            read_error = None
                            if hardware.is_blank() and KernelCommitProbe.inactive(kernel): break
                        except (OSError, ValueError, UnicodeError, IndexError) as error:
                            # A broken readback is not success; continue only
                            # protective Off requests for the bounded window.
                            read_error = str(error)[:256]
                            result["kernel_read_error"] = read_error
                        if hardware.clock() >= until:
                            raise OSError("Both displays and kernel CRTCs did not enter Off" +
                                          ("; kernel readback: " + read_error if read_error else ""))
                        hardware.wait(.025)
                    if dark_error: raise OSError("Could not hold both backlights dark: " + dark_error)
                    if write_error: raise OSError("Could not persist final protective Off: " + write_error)
                    if any(hardware._read(light / "actual_brightness") != "0" for light in hardware.lights):
                        raise OSError("Backlights did not remain dark after boot recovery")
                    result["timing"]["verified_off_at"] = hardware.clock()
                    if "error" not in result: result["success"] = True
                except OSError as error:
                    result["protection_error"] = str(error)[:256]
                    raise OSError((result.get("error", "Boot recovery failed") +
                                   "; final protection: " + str(error))[:512]) from error
                finally:
                    result["timing"]["finished_at"] = hardware.clock()
                    if marker:
                        try: hardware._atomic(marker, json.dumps(result) + "\n")
                        except OSError: pass  # The durable attempted marker remains authoritative.
