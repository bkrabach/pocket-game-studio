"""One guardian-owned offscreen grant for one durable project command."""

import math
import os
from pathlib import Path
import time
from uuid import UUID

from handheld.screen_guardian_client import request


def protected(status):
    return (status.get("blank") is True and status.get("owned") is True
            and status.get("lid_closed") is False and not status.get("unavailable")
            and not status.get("protection_error")
            and status.get("dpms") == ["Off", "Off"] and status.get("brightness") == ["0", "0"])


def readiness(sender=request):
    try:
        status = sender("status", timeout=1)
    except (OSError, ValueError, TypeError) as error:
        return False, "Waiting for the display guardian: " + str(error)[:200]
    if status.get("render_lease") or status.get("render_cleanup_pending", True):
        return False, "Waiting for the current graphics test to finish."
    if status.get("external_owner") or not protected(status):
        return False, "Waiting for both displays to be off under Pocket Game Studio protection before graphics testing."
    return True, "Displays are protected for a bounded graphics test."


def retirement_confirmed(sender=request):
    try:
        status = sender("status", timeout=1)
        return (not status.get("unavailable") and not status.get("protection_error")
                and status.get("render_lease") is None and status.get("render_cleanup_pending") is False)
    except (OSError, ValueError, TypeError):
        return False


def job_environment(record, directory):
    """Private defaults for every test command, including headless CPU tests.

    Commands remain ordinary shells and may explicitly override their environment.
    These defaults keep incidental engine saves away from player profiles.
    """
    directory = Path(directory).absolute()
    for name in ("saves", "captures", "config", "cache"):
        path = directory / name
        if path.is_symlink():
            raise OSError("A project job profile must not be a symbolic link")
        path.mkdir(exist_ok=True)
    return {"POCKET_PLAY_SOCKET":str(directory / "play.sock"),
            "POCKET_SAVE_HOME":str(directory / "saves"),
            "XDG_DATA_HOME":str(directory / "saves"),
            "XDG_CONFIG_HOME":str(directory / "config"),
            "XDG_CACHE_HOME":str(directory / "cache"),
            "POCKET_SAVE_ID":"qa-" + record["job_id"],
            "POCKET_CAPTURE_ROOT":str(directory / "captures"),
            "POCKET_PROJECT_ID":record["project_id"],
            "POCKET_BUILD_ID":"workspace-" + record["job_id"],
            "POCKET_PARENT_STUDIO":"0"}


class RenderJob:
    def __init__(self, record, identity, directory, *, sender=request, clock=time.monotonic):
        self.record, self.identity, self.directory = record, identity, Path(directory)
        self.sender, self.clock = sender, clock
        self.token = UUID(record["job_id"]).hex
        self.lease = None
        self.attempted = False
        self.stop_code = None

    def begin(self):
        self.attempted = True
        lease = self.sender("render/begin", id=self.token, seconds=self.record["render_seconds"], timeout=5)
        if (lease.get("id") != self.token or lease.get("pid") != self.identity["pid"]
                or lease.get("birth") != self.identity["birth"]
                or type(lease.get("expires_at")) not in (int, float)
                or not math.isfinite(lease["expires_at"]) or lease["expires_at"] <= self.clock()):
            raise OSError("The guardian returned an invalid graphics-test grant")
        self.lease = lease
        return dict(lease)

    def environment(self):
        if self.lease is None:
            raise OSError("No graphics-test grant was confirmed")
        return {**job_environment(self.record, self.directory),
                "POCKET_RENDER_LEASE_ID":self.lease["id"],
                "POCKET_RENDER_LEASE_PID":str(self.lease["pid"]),
                "POCKET_RENDER_LEASE_BIRTH":self.lease["birth"],
                "POCKET_RENDER_LEASE_EXPIRES":str(self.lease["expires_at"])}

    def check(self):
        if self.lease is None or self.clock() >= self.lease["expires_at"]:
            self.stop_code = "deadline"
            return "The bounded graphics-test time ended. The command was stopped; it was not replayed."
        try:
            status = self.sender("status", timeout=1)
        except (OSError, ValueError, TypeError) as error:
            self.stop_code = "guardian_unavailable"
            return "Graphics-test protection became unavailable: " + str(error)[:200]
        lease = status.get("render_lease")
        if (not protected(status) or not isinstance(lease, dict)
                or any(lease.get(name) != self.lease[name] for name in ("id", "pid", "birth", "expires_at"))):
            self.stop_code = "grant_revoked"
            ended = status.get("last_render_end")
            detail = ""
            if (isinstance(ended, dict) and all(ended.get(k) == self.lease[k] for k in ("id", "pid", "birth"))
                    and isinstance(ended.get("reason"), str)):
                detail = " (" + ended["reason"][:48] + ")"
            return "The guardian ended this graphics test or its protection changed" + detail + ". The command was not replayed."
        return None

    def close(self):
        if self.attempted:
            self.sender("render/end", id=self.token, timeout=5)
            self.attempted = False
