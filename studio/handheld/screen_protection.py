"""Display-only idle protection. This never requests operating-system suspend.

Only physical user activity extends the ordinary screen lease. Automated input,
animation, model turns and build progress do not. A QA lease has a fixed deadline
and cannot be renewed through activity. The platform adapter owns hardware I/O.
"""

import math
import os
import re
import time


class DisplayProtection:
    MAX_QA_SECONDS = 180

    def __init__(self, backend=None, *, idle_seconds=90, user_launch=False, qa_seconds=0,
                 offscreen_seconds=0, clock=time.monotonic):
        if not all(math.isfinite(float(value)) for value in (idle_seconds, qa_seconds, offscreen_seconds)):
            raise ValueError("Screen protection deadlines must be finite")
        if backend is None:
            try:
                from screen_guardian_client import GuardianHardware
                backend = GuardianHardware.available()
            except ImportError:
                backend = None
            if backend is None:
                from screen_hardware import ScreenHardware
                backend = ScreenHardware()
        self.backend = backend
        self.clock = clock
        self.idle_seconds = max(15, min(float(idle_seconds), 300))
        self.started = clock()
        self.last_user_activity = self.started if user_launch else None
        self.qa_deadline = self.started + min(max(float(qa_seconds), 0), self.MAX_QA_SECONDS)
        self.qa_enabled, self.qa_ended = bool(qa_seconds), False
        self.offscreen_deadline = self.started + min(max(float(offscreen_seconds), 0), self.MAX_QA_SECONDS)
        self.render_lease = None
        try:
            token = os.environ["POCKET_RENDER_LEASE_ID"]
            pid = int(os.environ["POCKET_RENDER_LEASE_PID"])
            birth = os.environ["POCKET_RENDER_LEASE_BIRTH"]
            expires = float(os.environ["POCKET_RENDER_LEASE_EXPIRES"])
            if re.fullmatch(r"[a-f0-9]{32}", token) and pid > 0 and birth and math.isfinite(expires):
                self.render_lease = {"id":token,"pid":pid,"birth":birth,"expires_at":expires}
        except (KeyError, ValueError):
            pass
        self.suspended = self.closed = False
        self.visible = False
        self.owns_blank = False
        self.reason = "Starting screen protection"
        if user_launch:
            self._report_activity(self.started)

    def render_allowed(self, now=None):
        """Bounded GPU QA is separate from visibility or physical input rights.

        This does not change compositor power or extend any physical wake lease.
        A current guardian grant owns compositor mode and the hard deadline.
        A duration or copied environment alone never grants render permission.
        """
        if self.closed:
            return False
        if self.visible:
            return True
        now = self.clock() if now is None else now
        if self.render_lease is None or now >= self.render_lease["expires_at"]:
            return False
        status_reader = getattr(self.backend, "status", None)
        if status_reader is None:
            return False
        status = status_reader()
        current = status.get("render_lease")
        if not isinstance(current, dict) or any(current.get(key) != value for key,value in self.render_lease.items()):
            return False
        return bool(not status.get("unavailable") and not status.get("protection_error")
                    and not status.get("lid_closed", True) and status.get("blank") and status.get("owned")
                    and status.get("dpms") == ["Off", "Off"]
                    and status.get("brightness") == ["0", "0"])

    def tick(self, now=None, *, user_activity=False, automated_activity=False):
        now = self.clock() if now is None else now
        if user_activity:
            self.last_user_activity = now
            self._report_activity(now)
        return self._evaluate(now, restore_allowed=user_activity)

    def _report_activity(self, activity_at):
        report = getattr(self.backend, "physical_activity", None)
        if report is not None:
            report(activity_at)

    def _shared_owned(self):
        owned = getattr(self.backend, "owns_blank", False)
        return bool(owned() if callable(owned) else owned)

    def _reconcile_owned_blank(self):
        reconcile = getattr(self.backend, "reconcile_owned_blank", None)
        if reconcile is not None:
            reconcile()

    def _evaluate(self, now, *, restore_allowed=False):
        if self.closed:
            return False
        if getattr(self.backend, "manages_policy", False):
            # The independent owner has all physical readers' original events.
            # A stale local timer must not blank a newer touch-down lease. The
            # client only returns a visible state after confirmed fresh readback.
            status = self.backend.status()
            if self.qa_enabled and (now >= self.qa_deadline or status.get("lid_closed") and not status.get("unavailable")):
                if not self.qa_ended:
                    self.backend.blank()
                    self.qa_ended = True
                self.visible = False
                self.reason = "Bounded QA screen lease ended"
                return False
            self.last_user_activity = status.get("last_user_activity")
            self.visible = bool(status.get("visible") and not status.get("blank") and not status.get("lid_closed"))
            self.reason = status.get("reason", "Waiting for screen protection")
            return self.visible
        # The root owner also verifies actual backlights while DPMS is Off.
        # This repairs stock brightness drift without creating a wake lease.
        self._reconcile_owned_blank()
        # The lid wins even while this process has handed editor ownership away.
        if self.backend.lid_closed():
            if not self.backend.is_blank():
                self.backend.blank()
                self._reconcile_owned_blank()
                self.owns_blank = True
            self.visible = False
            self.qa_deadline = min(self.qa_deadline, now)
            self.last_user_activity = None
            self.reason = "Lid closed"
            return False
        if self.suspended:
            self.visible = not self.backend.is_blank()
            return self.visible
        human_lease = self.last_user_activity is not None and now - self.last_user_activity < self.idle_seconds
        qa_lease = now < self.qa_deadline
        if not (human_lease or qa_lease):
            if not self.backend.is_blank():
                self.backend.blank()
                self._reconcile_owned_blank()
                self.owns_blank = True
            self.visible = False
            self.reason = "Idle" if not qa_lease else "QA lease ended"
            return False
        if self.owns_blank or self._shared_owned():
            if not self.backend.is_blank():
                self.owns_blank = False
                self.visible = True
                return True
            # An automated lease can permit already-lit tests; it never wakes a
            # dark device. Physical interaction is required to restore our blank.
            if not restore_allowed:
                self.visible = False
                return False
            self.backend.wake_owned_blank()
            self.owns_blank = False
        self.visible = not self.backend.is_blank()
        self.reason = "Physical interaction" if human_lease else "Bounded QA lease"
        return self.visible

    def suspend(self):
        """The editor now owns display/input protection; do not restore lights."""
        self.suspended = True

    def resume(self, now=None, *, user_activity=False, activity_at=None):
        now = self.clock() if now is None else now
        self.suspended = False
        inherited = False
        if activity_at is not None:
            try:
                stamp = float(activity_at)
                if math.isfinite(stamp) and 0 <= stamp <= now:
                    self.last_user_activity = max(self.last_user_activity or 0, stamp)
                    inherited = now - stamp < self.idle_seconds
                    self._report_activity(stamp)
            except (TypeError, ValueError):
                pass
        if user_activity:
            return self.tick(now, user_activity=True)
        # A handoff carries the original event, never a new physical event.
        return self._evaluate(now, restore_allowed=inherited)

    def close(self):
        # Closing must never illuminate a closed lid or a previously blank panel.
        self.closed = True
        self.visible = False
        close = getattr(self.backend, "close", None)
        if close is not None:
            close()
