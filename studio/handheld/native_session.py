"""Nonblocking native-player handoff; keeps the studio visible until ready."""

import time

# Scene loading and bounded first-frame preparation share one absolute budget.
STARTUP_TIMEOUT_SECONDS = 60.0


class NativeHandoff:
    def __init__(self, pool, request, release, hide, restore, show_editor=None, hide_editor=None):
        self.pool, self.request = pool, request
        self.release, self.hide, self.restore = release, hide, restore
        self.phase = "idle"
        self.task = None
        self.session_id = self.launch_id = self.version = None
        self.next_poll = self.deadline = 0
        self.released = False
        self.last_error = ""
        self.show_editor = show_editor or (lambda status: None)
        self.hide_editor = hide_editor or (lambda: None)
        self.editor_open = self.editor_closing = False
        self.editor_show_pending = False
        self.editor_task = None
        self.last_status = {}

    def attach(self, status):
        if not status.get("editor_open") or status.get("input_owner") != "editor":
            raise ValueError("The game has not handed input to the editor.")
        self.phase = "playing"
        self.last_status = status
        self.version, self.session_id = status["build_id"], status["session_id"]
        self.released = True
        self.editor_open = True
        self.show_editor(status)

    def observe_editor(self, status):
        if status.get("editor_open") and status.get("input_owner") == "editor":
            if not self.editor_open and not self.editor_closing:
                try:
                    self.show_editor(status)
                except (OSError, RuntimeError, ValueError) as error:
                    # The supervisor still owns a healthy, paused game. A
                    # frontend allocation failure is not an engine exit.
                    self.editor_show_pending = True
                    self.last_error = "The maker screen is recovering. Your game is paused. " + str(error)
                    return
                self.editor_open = True
                self.editor_show_pending = False
                self.last_error = ""
        else:
            self.editor_show_pending = False
            if self.editor_open:
                self.editor_open = False
                self.hide_editor()

    def close_editor(self, screen_activity_at=None):
        if not self.editor_open or self.editor_closing:
            return
        self.release()
        # Discard a status request sent before close; its late response must not
        # reclaim inputs after the supervisor has already resumed the game.
        self.task = None
        self.editor_closing = True
        arguments = {"screen_activity_at": screen_activity_at} if screen_activity_at is not None else {}
        self.editor_task = self.pool.submit(self.request, {"action": "editor/close", "session_id": self.session_id, "arguments": arguments})

    @property
    def active(self):
        return self.phase != "idle"

    @property
    def playing(self):
        return self.phase == "playing"

    def start(self, version, screen_activity_at=None):
        if self.active:
            return
        self.version = version
        self.last_error = ""
        self.phase = "preparing"
        self.deadline = time.monotonic() + 120
        import os
        self.task = self.pool.submit(self.request, {"action": "prepare", "version": version, "parent_studio": True,
                                                   "parent_studio_pid": os.getpid(), "screen_activity_at": screen_activity_at})

    def update(self, now):
        if not self.active:
            return
        # Expiry wins over a late ready response and over repeated not-ready
        # heartbeats. Polls and connection errors never extend this budget.
        if self.phase in {"preparing", "starting", "waiting"} and now >= self.deadline:
            self.cancel("The game did not become ready. Your studio and saved build are intact.")
            return
        if self.editor_task and self.editor_task.done():
            task, self.editor_task = self.editor_task, None
            try:
                status = task.result()
                if status.get("session_id") != self.session_id:
                    raise RuntimeError("The game session changed while closing the editor.")
                self.observe_editor(status)
            except (OSError, RuntimeError, ValueError):
                self.editor_open = False
                self.last_error = "Checking who owns the game controls…"
            self.editor_closing = False
            self.next_poll = now
        if self.task and self.task.done():
            task, self.task = self.task, None
            try:
                result = task.result()
                if self.phase == "preparing":
                    self.launch_id = result["launch_id"]
                    self.release()
                    self.released = True
                    self.phase = "starting"
                    self.task = self.pool.submit(self.request, {"action": "start", "version": self.version,
                                                                "launch_id": self.launch_id})
                    self.deadline = now + STARTUP_TIMEOUT_SECONDS
                elif self.phase == "cancelling_prepare":
                    # The preparation may have committed after cancellation.
                    # Keep its future so its exact reservation can be retired.
                    self.launch_id = result["launch_id"]
                    self.cancel(self.last_error)
                elif self.phase == "starting":
                    if result.get("launch_id") != self.launch_id:
                        raise RuntimeError("The game launch receipt changed.")
                    self.phase = "waiting"
                    self.next_poll = now
                elif self.phase in {"waiting", "playing"}:
                    if str(result.get("build_id")) != str(self.version) or not result.get("session_id"):
                        raise RuntimeError("A different game session appeared during launch.")
                    if not result.get("running", True):
                        raise RuntimeError("The native game stopped before becoming ready.")
                    self.last_status = result
                    if self.phase == "waiting":
                        if self.session_id and result["session_id"] != self.session_id:
                            raise RuntimeError("The game session changed while opening.")
                        self.session_id = result["session_id"]
                        ready = result["ready"] if "ready" in result else bool(result.get("state_captured_at"))
                        if not ready:
                            self.next_poll = now + .3
                            return
                        self.session_id = result["session_id"]
                        self.phase = "playing"
                        self.hide()
                    elif result["session_id"] != self.session_id:
                        raise RuntimeError("The game session changed.")
                    self.observe_editor(result)
                    self.next_poll = now + .75
                elif self.phase == "cancelling":
                    if result.get("launch_id") != self.launch_id or result.get("stopped") is not True:
                        raise RuntimeError("The native launch has not confirmed it stopped.")
                    self.finish(self.last_error)
            except (OSError, RuntimeError, ValueError, KeyError) as exc:
                if self.phase == "waiting" and now < self.deadline:
                    self.next_poll = now + .3
                elif self.phase == "playing":
                    self.cancel("The game closed. Back in the studio.")
                elif self.phase == "cancelling_prepare":
                    self.finish(self.last_error)
                elif self.phase == "cancelling":
                    # Do not reclaim controls while an unacknowledged launch may own them.
                    self.last_error = "Waiting for the native launch to close."
                    self.next_poll = now + 1
                else:
                    self.cancel(str(exc))
        if self.phase in {"waiting", "preparing", "starting"} and now >= self.deadline:
            self.cancel("The game did not become ready. Your studio and saved build are intact.")
        if self.phase in {"waiting", "playing"} and not self.task and not self.editor_closing and now >= self.next_poll:
            self.task = self.pool.submit(self.request, None)
        elif self.phase == "cancelling" and not self.task and now >= self.next_poll:
            self.task = self.pool.submit(self.request, {"action": "cancel_launch", "launch_id": self.launch_id})

    def cancel(self, message="Back in the studio."):
        self.last_error = message
        if not self.launch_id:
            if self.phase in {"preparing", "cancelling_prepare"} and self.task is not None:
                self.phase = "cancelling_prepare"
            else:
                self.finish(message)
            return
        self.phase = "cancelling"
        self.task = self.pool.submit(self.request, {"action": "cancel_launch", "launch_id": self.launch_id})

    def finish(self, message):
        self.restore(message)
        self.phase = "idle"
        self.task = None
        self.released = False
        self.session_id = self.launch_id = self.version = None
        self.last_error = message
        self.editor_open = self.editor_closing = False
        self.editor_show_pending = False
