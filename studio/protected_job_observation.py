"""Small snapshots attached to existing protected campaign job receipts."""

import os
from pathlib import Path
import re
import time


def enabled(record, setting=None):
    setting = os.environ.get("POCKET_QA_STARTUP_OBSERVATION", "1") if setting is None else setting
    return bool(
        record.get("installed_private_player")
        and record.get("render_seconds")
        and not record.get("motion_study")
        and record.get("device_qa_id")
        and record["device_qa_id"] == record.get("job_id")
        and setting in ("1", record["job_id"])
    )


def read(root, name, limit):
    try:
        with (root / name).open("rb") as stream:
            return stream.read(limit).decode("ascii", "replace")
    except OSError:
        return ""


def integers(values):
    try:
        numbers = [int(value) for value in values]
    except ValueError:
        return None
    return numbers if all(n >= 0 for n in numbers) else None


def remember_process(groups, bucket, pid, name, fields, page_size):
    """Called during the existing watchdog process scan, only on receipt ticks."""
    groups[bucket + "_count"] = groups.get(bucket + "_count", 0) + 1
    kept = groups.setdefault(bucket, [])
    if len(kept) >= 8:
        return
    try:
        birth, rss_pages = int(fields[19]), int(fields[21])
    except (IndexError, ValueError):
        return
    label = name if name in {"game", "godot", "python3", "python", "sh", "bash"} else "other"
    if name == "codex" or name.startswith("codex-"):
        label = "codex"
    kept.append(
        {
            "pid": int(pid),
            "birth_ticks": birth,
            "comm_class": label,
            "state": fields[0][:1],
            "rss_kib": max(0, rss_pages) * page_size // 1024,
        }
    )


class StartupObservation:
    def __init__(self, record, runner, procroot=Path("/proc"), clock=time.monotonic):
        self.root, self.clock = procroot, clock
        self.data = {
            "schema": 1,
            "boot_id": read(procroot, "sys/kernel/random/boot_id", 128).strip() or None,
            "recent": [],
            "worker": runner,
        }
        self.data["admitted"] = self.sample()
        prior = record.get("resources") or {}
        self.data["admitted"]["scheduler_available_mib"] = prior.get("available_mib")

    def sample(self):
        row = {"monotonic_s": round(self.clock(), 4)}
        memory = {}
        for line in read(self.root, "meminfo", 8192).splitlines():
            fields = line.split()
            if len(fields) != 3 or fields[2] != "kB":
                continue
            key = fields[0].rstrip(":")
            if key in {"MemAvailable", "CmaFree", "Dirty", "Writeback"} and fields[1].isdigit():
                memory[key] = int(fields[1])
        row["memory_kib"] = memory
        pressure = {"some": {}, "full": {}}
        for name in ("memory", "io", "cpu"):
            for line in read(self.root, "pressure/" + name, 512).splitlines():
                scope = line.partition(" ")[0]
                if scope not in pressure or (name == "cpu" and scope == "full"):
                    continue
                total = re.search(r"(?:^| )total=(\d+)(?: |$)", line)
                if total:
                    pressure[scope][name] = int(total[1])
        row["psi_some_us_total"] = pressure["some"]
        row["psi_full_us_total"] = pressure["full"]
        cards = {}
        for line in read(self.root, "diskstats", 65536).splitlines():
            fields = line.split()
            if len(fields) >= 13 and re.fullmatch(r"mmcblk[0-9]+", fields[2]) and len(cards) < 4:
                counters = integers([fields[i] for i in (5, 9, 11, 12)])
                if counters is not None:
                    cards[fields[2]] = dict(
                        zip(("sectors_read", "sectors_written", "in_flight", "io_ms"), counters)
                    )
        row["mmc"] = cards
        return row

    def checkpoint(self, command, groups, measured, output_bytes):
        row = self.sample()
        row["output_bytes"] = output_bytes
        if command:
            row["command"] = command
        if groups is not None:
            row["process_samples"] = groups
        if measured is not None:
            row["job_rss_mib"] = measured.get("aggregate_mib")
            row["job_process_count"] = measured.get("process_count")
        recent = self.data["recent"]
        recent.append(row)
        del recent[:-4]
