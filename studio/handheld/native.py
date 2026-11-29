"""Dual-screen Pocket Game Studio preview using stock RG DS Plus libraries."""

import argparse
from ctypes import string_at as c_clipboard_bytes
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
import fcntl
import io
import json
import math
import os
from pathlib import Path
import random
import signal
import shutil
import struct
import subprocess
import tempfile
import threading
import time
from urllib.request import Request, urlopen
from uuid import uuid4
import wave

import sdl
from browser_panel import FullscreenOutput
from browser_storage import browser_scratch_root
from controls import GameInputs, InputStream
from native_session import NativeHandoff
from input_ownership import InputOwnership
from maker_panel import editor_return_label, failed_note_message
from native_feedback import related_jobs, work_message, newer_build, note_context, read_draft, session_label, write_draft, failure_details
from desktop_ui import handheld_device, open_surfaces, DesktopDisplay, DesktopInputs, DesktopTouch, DesktopPointer
from panel_touch import PanelTouch, WakeTouchGate
from screen_protection import DisplayProtection
from launch_context import from_apps_menu
import provider_settings as providers
from team_board import TeamBoard

BG = (20, 20, 33)
PANEL = (42, 48, 76)
FOG = (193, 203, 224)
PINK = (255, 187, 153)
LIME = (172, 251, 218)
IVORY = (255, 247, 227)
INK = (29, 34, 55)
HOME_LAYOUT = {
    "games": (34, 114, 458, 223), "build": (532, 114, 458, 223),
    "play": (34, 378, 956, 121), "conversation": (34, 547, 302, 93),
    "talk": (361, 547, 302, 93), "feedback": (688, 547, 302, 93),
    "activity": (751, 28, 239, 56),
}
PALETTES = {
    "space": (23, 27, 53), "forest": (20, 49, 41), "ocean": (19, 41, 62),
    "candy": (67, 35, 65), "desert": (64, 39, 28),
}
ACTIONS = {
    "games": (34, 78, 244, 72),
    "play": (598, 78, 392, 72), "record": (34, 506, 100, 88),
    "build": (34, 506, 306, 88), "talk": (354, 506, 316, 88),
    "feedback": (684, 506, 306, 88), "restart": (34, 607, 466, 65),
    "close_mode": (824, 15, 166, 50),
    "conversation": (290, 78, 296, 72), "type": (148, 506, 190, 88),
    "back": (824, 15, 166, 52), "read_back": (34, 675, 250, 63),
    "read_next": (740, 675, 250, 63),
    "resume": (34, 174, 956, 94), "builder": (34, 287, 956, 94),
    "stop_game": (34, 400, 956, 94), "exit": (34, 546, 956, 94),
    "show_builder": (670, 660, 320, 74),
    "activity": (755, 183, 210, 48),
}
ARROWS = {79: (1, 0), 80: (-1, 0), 81: (0, 1), 82: (0, -1)}
STUDIO_CONTROLS = ("play", "build", "talk", "feedback", "games")
GAME_KEYS = {"A": "Enter", "B": "Escape", "R": "r"}
PAD_DIRECTIONS = {"ArrowRight": (1, 0), "ArrowLeft": (-1, 0),
                  "ArrowDown": (0, 1), "ArrowUp": (0, -1)}
MODES = {
    "build": ("MAKE A GAME", "Say or type what you want to play."),
    "talk": ("TALK & BUILD", "Say or type what you want to make or change."),
    "feedback": ("CHANGE THIS GAME", "Say or type what you’d like to change."),
    "edit": ("EDIT THIS GAME", "Say or type what you’d like to change."),
}
LETTER_ROWS = ("qwertyuiop", "asdfghjkl", "zxcvbnm")
SYMBOL_ROWS = ("1234567890", '@#$%&*()-_', '!?\'":;,./+')
SIGNIN_SYMBOL_ROWS = ("!@#$%^&*()", "-_=+[]{}\\|", ";:'\",.<>/?")
SIGNIN_ACTIONS = (("symbols", 120), ("shift", 108), ("at", 75), ("space", 207),
                  ("dot", 70), ("erase", 126), ("tab", 96), ("enter", 98))
DRAFT_LIMIT = 1200
READ_LINES = 14


class Game:
    def __init__(self, spec):
        self.spec = spec
        self.x, self.y = 510, 380
        self.time = self.score = 0
        self.hearts = 3
        self.protect_until = self.power_until = 0
        self.result = ""
        self.prizes = [self.spot() for _ in range(min(5, spec["goal"]))]
        self.powerup = self.spot() if spec["power"] != "none" else None
        self.enemies = []
        for _ in range(spec["hazards"]):
            pos = self.spot()
            while self.near(*pos, 155):
                pos = self.spot()
            self.enemies.append([*pos, random.random() * math.tau])

    @staticmethod
    def spot():
        return random.randint(64, 960), random.randint(173, 661)

    def near(self, x, y, radius):
        return math.hypot(self.x - x, self.y - y) < radius

    def advance(self, elapsed, dx, dy):
        self.time += elapsed
        pace = 305 * elapsed / max(1, math.hypot(dx, dy))
        self.x = min(980, max(44, self.x + dx * pace))
        self.y = min(689, max(146, self.y + dy * pace))
        for index, pos in enumerate(self.prizes):
            if self.near(*pos, 34):
                self.score += 1
                self.prizes[index] = self.spot()
        if self.powerup and self.near(*self.powerup, 34):
            self.powerup = None
            self.power_until = self.time + 6
        powered = self.time < self.power_until
        speed = (42 + 25 * self.spec["speed"]) * elapsed
        if powered and self.spec["power"] == "slow":
            speed *= .38
        for enemy in self.enemies:
            x, y, angle = enemy
            if self.spec["motion"] == "chase":
                angle = math.atan2(self.y - y, self.x - x)
            elif self.spec["motion"] == "wander":
                angle += random.uniform(-1, 1) * elapsed * 3
            x += math.cos(angle) * speed
            y += math.sin(angle) * speed
            if not 43 <= x <= 980:
                angle = math.pi - angle
            if not 145 <= y <= 690:
                angle = -angle
            enemy[:] = min(980, max(43, x)), min(690, max(145, y)), angle
            if (self.near(x, y, 32) and self.time >= self.protect_until
                    and not (powered and self.spec["power"] == "shield")):
                self.hearts -= 1
                self.protect_until = self.time + 1.4
        if self.score >= self.spec["goal"]:
            self.result = "You did it!"
        elif self.hearts <= 0 or self.time >= self.spec["seconds"]:
            self.result = f"You collected {self.score}."


def api(base, route, body=None, mime="application/json"):
    timeout = 90 if route == "play-session" else 28 if route == "voice" else 4
    if isinstance(body, dict):
        body = json.dumps(body).encode()
    request = Request(base + "/api/" + route, data=body, headers={"Origin": base, "Content-Type": mime})
    with urlopen(request, timeout=timeout) as response:
        return json.load(response)


def finish_audio(process, base, discard):
    samples, _ = process.communicate()
    if discard.is_set():
        return ""
    if len(samples) < 3200:
        raise RuntimeError("Record a little longer before stopping.")
    with io.BytesIO() as stream:
        with wave.open(stream, "wb") as writer:
            writer.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            writer.writeframes(samples)
        return api(base, "voice", stream.getvalue(), "audio/wav")["text"].strip()


class Arcade:
    def __init__(self, base, draft_path, attach_status=None, initial_evidence=None, qa_screen_seconds=0):
        self.base = base
        self.desktop = not handheld_device()
        self.single_display = self.desktop or sdl.GetNumVideoDisplays() < 2
        self.maker_only = attach_status is not None
        self.desktop_pointer = DesktopPointer()
        self.voice_available = shutil.which("parec") is not None and (Path(os.environ.get("POCKET_AGENT_HOME", ".")) / "secrets/pocket-model").is_file()
        self.screen_guard = DesktopDisplay() if self.desktop else DisplayProtection(
            user_launch=not attach_status and not qa_screen_seconds and from_apps_menu("Pocket Game Studio.sh"),
            qa_seconds=qa_screen_seconds,
            offscreen_seconds=float(os.environ.get("POCKET_QA_OFFSCREEN_SECONDS", "0") or 0))
        self.screen_input = False
        self.screen_visible = self.screen_guard.tick()
        self.screen_browser_paused = False
        self.last_raw_activity = 0
        self.last_touch_activity = 0
        self.touch_wake_gate = WakeTouchGate()
        self.top = self.bottom = self.panel_touch = self.game_inputs = None
        try:
            self.top, self.bottom = open_surfaces(sdl, desktop=self.desktop,
                single_display=self.single_display, attached=self.maker_only)
            self.panel_touch = self.new_touch()
            self.game_inputs = self.new_inputs()
        except BaseException:
            for resource in (self.game_inputs,self.panel_touch,self.bottom):
                if resource: resource.close()
            if self.top and self.top is not self.bottom: self.top.close()
            self.screen_guard.close()
            raise
        self.pool = ThreadPoolExecutor(max_workers=3)
        self.audio_launch = None
        self.native_inputs_released = False
        self.native_input_restore = None
        self.native_attached = attach_status is not None
        self.native_evidence = initial_evidence
        self.native_capture_task = None
        self.native_editor_loading = False
        self.native_bound_project = None
        self.native_editor_intent = None
        self.native_return_label = "Continue playing"
        self.native_finish_task = self.native_finish_context = None
        self.native_review_version = None
        self.native_review_origin = "maker"
        self.native_review_project = None
        self.native_review_page = 0
        self.native_review_section = "changes"
        self.activity_page = 0
        self.activity_details = False
        self.team_board = None
        self.native_record_prefix = ""
        self.native_handoff = NativeHandoff(self.pool, lambda body: api(self.base, "play-session", body),
                                             self.release_native_inputs, self.hide_for_native, self.restore_from_native,
                                             self.enter_native_editor, self.leave_native_editor)
        self.fetch = self.pending = self.capture = self.game = None
        self.player = self.input_stream = self.player_output = None
        self.map_state = None
        self.browser_profile = tempfile.TemporaryDirectory(prefix="pocket-game-studio-player-",
                                                           ignore_cleanup_errors=True, dir=browser_scratch_root())
        self.delivery = self.seen_latest = self.ready_version = None
        self.discard_audio = threading.Event()
        self.last_fetch = self.captured_at = 0
        self.last_touch = None
        self.state = {}
        self.buttons = set()
        self.keys = set()
        self.version = None
        self.studio_focus = "games"
        self.menu_focus = None
        self.mode = None
        self.editing_since = 0
        self.feedback_version = None
        self.heard = ""
        self.retry = False
        self.draft_path = draft_path
        self.transcript, self.native_draft_context = read_draft(draft_path)
        self.transcript = self.transcript[:DRAFT_LIMIT]
        if self.transcript:
            self.mode = "edit" if self.native_draft_context else "talk"
        self.view = None
        self.menu_return = None
        self.builder_hidden = False
        self.shift = self.symbols = False
        self.draft_page = None
        self.reader_index = self.reader_page = 0
        self.game_page = 0
        self.library_version = None
        self.library_archive = False
        self.name_draft = ""
        self.project_request = None
        self.history_request = None
        self.project_history = None
        self.cover_request = None
        self.cover_cache = {}
        self.project_status = ""
        self.provider_profile = {}
        self.provider_choice = None
        self.provider_models = []
        self.provider_model_error = False
        self.provider_page = 0
        self.provider_task = None
        self.provider_status = ""
        self.provider_poll = 0
        self.token_draft = ""
        self.activity_id = None
        self.sent_draft = None
        self.status = "Connecting to the studio…"
        self.running = self.dirty = True
        self.stars = [(random.randrange(27, 998), random.randrange(139, 722)) for _ in range(75)]
        if attach_status:
            self.native_handoff.attach(attach_status)
            if self.top is not self.bottom: sdl.HideWindow(self.top.window)

    def new_inputs(self):
        return DesktopInputs(sdl) if self.desktop else GameInputs()

    def new_touch(self):
        return DesktopTouch() if self.desktop else PanelTouch()

    def show_native_editor_window(self):
        sdl.ShowWindow(self.bottom.window)
        if self.desktop:
            sdl.RaiseWindow(self.bottom.window)

    @property
    def builds(self):
        return self.state.get("builds", [])

    @property
    def selected(self):
        return next((build for build in self.builds if build["version"] == self.version), None)

    @property
    def projects(self):
        by_lineage = {}
        for build in self.builds:
            by_lineage.setdefault(build["lineage"], []).append(build)
        return by_lineage

    def project_info(self, lineage):
        return self.state.get("projects", {}).get(str(lineage), {})

    def project_title(self, build):
        return self.project_info(build["lineage"]).get("name") or build["game"]["title"]

    @property
    def library_lineages(self):
        return [lineage for lineage in self.projects
                if self.project_info(lineage).get("archived", False) == self.library_archive]

    def project_change(self, action):
        build = self.library_build
        if not build or self.project_request:
            return
        body = {"lineage": build["lineage"], "action": action}
        if action == "rename":
            body["name"] = self.name_draft
        if action == "restore_build":
            body.update(id=str(uuid4()), version=build["version"], expected_latest=self.projects[build["lineage"]][0]["version"])
        self.project_status = "Saving…"
        self.project_request = (action, self.pool.submit(api, self.base, "project", body))

    @property
    def keyboard_text(self):
        if self.view == "team_goal":
            return self.team_board.goal
        if self.view == "rename":
            return self.name_draft
        if self.view == "provider_token":
            return self.token_draft
        return self.transcript

    def change_keyboard_text(self, text):
        if self.view == "team_goal":
            self.team_board.goal = text[:6000]
        elif self.view == "rename":
            self.name_draft = text[:48]
        elif self.view == "provider_token":
            self.token_draft = text[:384]
        else:
            self.edit_draft(text)

    def provider_start(self, operation, function, *args):
        if self.provider_task:
            return
        self.provider_task = (operation, self.pool.submit(function, *args))
        self.dirty = True

    def provider_action(self, action):
        if action == "back":
            if self.view == "provider_login":
                self.pool.submit(providers.cancel_chatgpt)
            self.token_draft = ""
            parent = {"settings": None, "provider": "settings", "models": "settings",
                      "provider_login": "provider"}[self.view]
            self.provider_status = ""
            self.open_view(parent)
        elif action.startswith("provider:"):
            self.provider_choice = action.split(":")[1]
            self.provider_status = ""
            self.provider_model_error = False
            self.open_view("provider")
            if self.provider_choice == "api" or self.provider_profile.get(self.provider_choice):
                self.provider_action("choose_model")
        elif action == "chatgpt_login":
            self.provider_status = "Getting your Codex sign-in code…"
            self.provider_start("login", providers.start_chatgpt)
        elif action == "copilot_token":
            self.token_draft = ""
            self.provider_status = ""
            self.draft_page = None
            self.open_view("provider_token")
        elif action == "choose_model":
            self.provider_models = []
            self.provider_model_error = False
            self.provider_status = f"Loading {providers.LABELS[self.provider_choice]} models…"
            self.provider_start("models", providers.models, self.provider_choice)
        elif action in ("model_older", "model_newer"):
            self.provider_page += 1 if action == "model_older" else -1
        elif action.startswith("model:"):
            index = int(action.split(":")[1])
            model, _, requires_model_opt_in = self.provider_models[index]
            self.provider_status = "Applying provider…"
            self.provider_start("apply", providers.activate, self.provider_choice, model, requires_model_opt_in)


    def update_provider(self, now):
        if self.provider_task and self.provider_task[1].done():
            operation, future = self.provider_task
            self.provider_task = None
            try:
                result = future.result()
                if operation in ("profile", "apply", "token", "after_login"):
                    self.provider_profile = result
                    self.provider_status = ("Provider selected for your next request." if operation == "apply"
                                            else "Copilot token saved. Check available models." if operation == "token" else "")
                    if operation in ("apply", "token"):
                        self.open_view("settings" if operation == "apply" else "provider")
                        if operation == "token":
                            self.provider_action("choose_model")
                    elif operation == "after_login" and self.view == "provider" and result["chatgpt"]:
                        self.provider_action("choose_model")
                elif operation == "models" and self.view == "provider":
                    self.provider_models = result
                    self.provider_page = 0
                    self.provider_status = ""
                    self.open_view("models")
                elif operation == "login":
                    if self.view != "provider" or self.provider_choice != "chatgpt":
                        self.pool.submit(providers.cancel_chatgpt)
                        return
                    self.open_view("provider_login")
                    self.provider_status = "Open auth.openai.com/codex/device on your phone. Enter " + result["user_code"]
                elif operation == "poll" and self.view == "provider_login" and result["state"] not in ("starting", "pending"):
                    self.open_view("provider")
                    if result["state"] == "connected":
                        self.provider_profile["chatgpt"] = True
                        self.provider_action("choose_model")
                    else:
                        self.provider_status = "Sign-in stopped. You can try again."
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                self.provider_status = str(error) if isinstance(error, RuntimeError) else "Agent setup couldn’t finish."
                if operation == "models" and self.view == "provider":
                    self.provider_model_error = True
                    self.studio_focus = self.default_focus()
            self.dirty = True
        if self.view == "provider_login" and now >= self.provider_poll:
            self.provider_poll = now + 2
            self.provider_start("poll", providers.login_status)




    @property
    def library_build(self):
        return next((build for build in self.builds if build["version"] == self.library_version), None)

    @property
    def activity_job(self):
        jobs = self.state.get("turns", []) + self.state.get("feedback", [])
        if self.mode == "edit" and self.selected:
            versions = {build["version"] for build in self.projects[self.selected["lineage"]]}
            project = self.selected["game"].get("project_id")
            jobs = [job for job in jobs if job.get("native_project_id") == project and project
                    or job.get("target_version", job.get("version")) in versions
                    or job.get("build_version", job.get("released")) in versions]
        identity = self.activity_id if self.view == "activity" else self.delivery[1] if self.delivery else None
        if identity:
            origin = getattr(self, "activity_origin", None)
            if self.view == "activity" and origin and origin["scope"] != self.conversation_scope():
                return None
            matched = next((job for job in jobs if job["id"] == identity), None)
            if matched:
                return matched
            # Conversation may include older, project-bound history outside
            # the recent state window. Never substitute another turn's error.
            return next((entry["turn"] for entry in self.conversation_entries()
                         if entry.get("turn") and entry["turn"]["id"] == identity), None)
        working = next((job for job in jobs if job["status"] == "working"), None)
        working = working or next((job for job in jobs if job["status"] == "waiting"), None)
        return working or max((job for job in jobs if job.get("activity") or job.get("status") == "failed"),
                              key=lambda job: job["created"], default=None)

    def start_game(self, play_only=False, *, audio_verified=False):
        volume = self.game_inputs.volume
        if not audio_verified or not volume.ready:
            if self.audio_launch is None or self.audio_launch[0] != self.version or self.audio_launch[2] is not volume:
                self.audio_launch = (self.version, play_only, volume, self.pool.submit(volume.wait_ready, 4))
            self.status = "Checking device volume before play…"
            self.dirty = True
            return
        self.audio_launch = None
        self.game = None
        if self.selected["game"].get("format") == "native":
            self.native_handoff.start(self.version, self.screen_guard.last_user_activity)
            self.status = "Preparing your game…"
            self.dirty = True
            return
        elif self.selected["game"].get("format") == "canvas":
            self.open_player()
        else:
            self.game = Game(self.selected["game"])
        if self.player or self.game:
            self.studio_focus = None
            if play_only:
                self.builder_hidden = True
        print("Playtest started", self.version, flush=True)

    def restore_native_inputs(self):
        if not self.native_inputs_released:
            return
        owner = self.native_input_restore
        if owner is None:
            owner = self.native_input_restore = InputOwnership(self.new_inputs,self.new_touch,exclusive_touch=False)
        # Failed retirement keeps its handles in this owner. No subsequent
        # factory call can replace them until release completes successfully.
        owner.acquire()
        self.game_inputs, self.panel_touch = owner.inputs, owner.touch
        owner.inputs = owner.touch = None
        self.native_input_restore = None
        self.native_inputs_released = False

    def release_native_inputs(self):
        # Preparation has succeeded, but the native child has not launched.
        # Commit Loading before retiring renderer memory; keep both windows
        # until the child reports its actual first frame.
        self.status = "Opening your game…"
        preparing = self.native_handoff.phase == "preparing"
        if preparing and self.screen_guard.render_allowed():
            for screen in dict.fromkeys((self.top,self.bottom)):
                screen.restore_resources()
                self.draw_backdrop(screen)
                screen.text("Opening your game",74,260,46,IVORY,bold=True)
                screen.text("Your game and progress are safe.",74,340,26,FOG)
                screen.present()
        if self.input_stream:
            self.input_stream.release_keys()
        self.game_inputs.close()
        self.panel_touch.close()
        self.native_inputs_released = True
        self.keys.clear()
        if preparing:
            for screen in dict.fromkeys((self.top,self.bottom)):
                screen.release_resources()
        elif self.native_handoff.editor_open:
            # Retire maker allocation before the wrapper rebuilds its lower
            # renderer. A failed close will re-enter and restore this surface.
            self.bottom.release_resources()
        self.dirty = True

    def hide_for_native(self):
        self.screen_guard.suspend()
        for screen in dict.fromkeys((self.top,self.bottom)):
            screen.release_resources()
        sdl.HideWindow(self.top.window)
        sdl.HideWindow(self.bottom.window)
        if self.desktop:
            # Retire Loading before the game requests ordinary window focus.
            self.pool.submit(api, self.base, "play-session", {"action":"window/activate",
                "session_id":self.native_handoff.session_id})

    def restore_from_native(self, message):
        if self.native_attached:
            self.running = False
            return
        self.screen_guard.resume(activity_at=self.native_handoff.last_status.get("screen_user_activity_at"))
        for screen in dict.fromkeys((self.top,self.bottom)):
            screen.restore_resources()
        self.restore_native_inputs()
        sdl.ShowWindow(self.top.window)
        sdl.ShowWindow(self.bottom.window)
        finish = getattr(self, "native_finish_context", None)
        if self.selected:
            self.library_version = self.version
        if finish and finish["session_id"] == self.native_handoff.session_id:
            target = next((build for build in self.builds if build["version"] == finish.get("review_version")
                           and build["game"].get("project_id") == finish["project_id"]), None)
            if target:
                self.library_version = target["version"]
            message = "Playtest ended. Your saved checkpoint and notes are kept."
            if target:
                message += " Review this build, then choose Play when ready."
            self.native_finish_context = self.native_finish_task = None
        self.native_evidence = None
        self.open_view("game" if self.selected else "games")
        self.status = message
        self.project_status = message if finish else ""
        self.dirty = True

    def physical_activity(self, activity_at):
        """Wake on genuine input and consume the first touch/press on a dark UI."""
        was_visible = self.screen_visible
        self.screen_visible = self.screen_guard.resume(activity_at=activity_at)
        if self.screen_visible != was_visible:
            self.dirty = True
        return was_visible and self.screen_visible

    def sync_touch_activity(self):
        panel = self.panel_touch
        if panel.physical_activity_at > self.last_touch_activity:
            self.last_touch_activity = panel.physical_activity_at
            self.physical_activity(panel.physical_activity_at)

    def enter_native_editor(self, status):
        self.bottom.restore_resources()
        self.screen_guard.resume(activity_at=status.get("screen_user_activity_at"))
        self.restore_native_inputs()
        sdl.HideWindow(self.top.window)
        self.keys.clear()
        self.mode = "edit"
        self.native_bound_project = status.get("project_id")
        self.native_editor_intent = status.get("editor_intent", "edit")
        self.native_return_label = editor_return_label(status)
        self.view = None
        self.builder_hidden = False
        try:
            self.version = int(status["build_id"])
        except (TypeError, ValueError):
            self.version = None
        self.studio_focus = "native_resume"
        self.status = "Your game is paused. Tell me what you'd like to change."
        if not self.native_evidence or self.native_evidence.get("session_id") != status["session_id"]:
            self.native_evidence = None
            self.native_editor_loading = True
            self.capture_native_evidence()
        else:
            self.show_native_editor_window()
        self.last_fetch = 0
        self.dirty = True

    def leave_native_editor(self):
        self.screen_guard.suspend()
        if not self.native_inputs_released:
            self.release_native_inputs()
        sdl.HideWindow(self.bottom.window)
        self.native_evidence = None
        if getattr(self, "desktop", False): self.desktop_pointer.reset()
        self.native_editor_intent = None
        if self.native_capture_task:
            self.native_capture_task.cancel()
            self.native_capture_task = None
        self.native_editor_loading = False
        if self.native_attached:
            self.running = False

    def capture_native_evidence(self):
        if self.native_capture_task:
            return
        if self.version is None:
            self.native_editor_loading = False
            self.status = "This build hasn't been added to My games yet."
            self.show_native_editor_window()
            return
        self.status = "Saving the game screens and state…"
        self.native_capture_task = self.pool.submit(api, self.base, "play-session",
            {"action": "capture", "session_id": self.native_handoff.session_id,
             "version": self.version, "arguments": {}, "id": str(uuid4())})

    def update_native_editor(self):
        task = getattr(self, "native_finish_task", None)
        if task and task.done():
            self.native_finish_task = None
            context = self.native_finish_context
            try:
                result = task.result()
                if not context or result.get("session_id") != context["session_id"]:
                    raise ValueError("The play session changed.")
                self.status = "Close requested. Waiting for this playtest to finish…"
            except (OSError, RuntimeError, ValueError, KeyError):
                if context:
                    context["failed"] = True
                self.status = "Ending play was not confirmed. Return to your game or choose Finish playtest to retry."
            self.dirty = True
        if self.native_capture_task and self.native_capture_task.done():
            task, self.native_capture_task = self.native_capture_task, None
            try:
                evidence = task.result()
                if evidence["session_id"] != self.native_handoff.session_id or evidence["version"] != self.version:
                    raise ValueError("The capture belongs to another play session.")
                self.native_evidence = evidence
                self.status = ("Paused game views saved. Say or type what you'd like to change." if evidence.get("reused_capture")
                               else "Game views and state saved. Say or type what you'd like to change.")
                if not getattr(self,"voice_available",True):
                    self.status = self.status.replace("Say or type", "Type")
            except (OSError, RuntimeError, ValueError, KeyError):
                self.status = "The screenshot couldn't be saved. You can still describe what happened."
            self.native_editor_loading = False
            if self.native_handoff.editor_open and not self.native_handoff.editor_closing:
                self.show_native_editor_window()
            self.dirty = True
        if (self.native_handoff.editor_open and not self.native_handoff.editor_closing
                and not self.native_editor_loading and self.native_editor_intent
                and self.selected and self.selected["game"].get("project_id") == self.native_bound_project):
            intent, self.native_editor_intent = self.native_editor_intent, None
            if intent == "type" and not self.pending:
                self.action("type")
            else:
                self.studio_focus = "record" if intent == "speak" and "record" in self.action_layout() else "type"
                if self.studio_focus not in self.action_layout(): self.studio_focus = "native_resume"
                if intent == "speak":
                    self.status = ("Mic ready. Tap the mic or press A to speak; Stop sends your note."
                                   if getattr(self,"voice_available",True) else "Type your note here. Microphone capture is not configured on this desktop.")
            self.dirty = True

    def native_project_jobs(self):
        project = self.native_bound_project if self.native_handoff.editor_open else (
            self.selected["game"].get("project_id") if self.selected else None)
        return related_jobs(self.state, project)

    def native_update_build(self):
        if self.native_attached:
            return None
        return newer_build(self.builds, self.native_bound_project, self.version)

    def native_review_build(self):
        project = getattr(self, "native_review_project", None) or self.native_bound_project
        return next((build for build in self.builds if build["version"] == self.native_review_version
                     and build["game"].get("format") == "native"
                     and build["game"].get("project_id") == project), None)

    def native_review_lines(self):
        build = self.native_review_build()
        if not build:
            return (["This build is no longer available. Go back to My games and try again."]
                    if getattr(self, "native_review_origin", "maker") == "library" else
                    ["This update is no longer available. Keep the current game and check again."])
        if self.native_review_section == "checks":
            reported = build["game"].get("validation") or "unverified"
            sections = [f"Builder’s reported status: {reported}.",
                        build.get("reported_checks") or "Detailed checks are not available from this Studio version."]
        else:
            sections = [build.get("note") or "No change note was supplied."]
        return [line for section in sections for line in self.bottom.wrap(section, 25, 900)]

    def native_activity_lines(self):
        job = self.activity_job or {}
        from_conversation = bool(getattr(self, "activity_origin", None))
        jobs = self.native_project_jobs() if not from_conversation and self.mode == "edit" and self.selected else []
        title = self.project_title(self.selected) if self.selected else "Your project"
        current = work_message(jobs, title, self.native_handoff.session_id)
        steps = [current] if current else []
        if from_conversation:
            if not job:
                return self.bottom.wrap("These details are no longer in the current conversation history. Go back to the message.", 25, 900)
            if job.get("text"):
                steps.append("Your note: " + job["text"])
        waiting = any(entry.get("state") == "waiting_resources" for entry in jobs)
        if self.activity_details:
            steps += ["Reported reason: " + str(entry.get("reason") or entry.get("message") or entry["state"])
                      for entry in jobs]
            steps += failure_details(job) if job.get("status") == "failed" else list(job.get("activity") or ([job.get("reply")] if job.get("reply") else []))
        elif job.get("status") == "failed":
            steps.append(failed_note_message(job))
        elif waiting:
            steps.append("You can keep playing. Choose Finish playtest when you’re ready; your note stays here.")
        else:
            steps += list(job.get("activity") or ([job.get("reply")] if job.get("reply") else ["No active work for this game."]))
        return [line for step in steps if step for line in self.bottom.wrap(step, 25, 900)]

    def request_native_finish(self):
        handoff = self.native_handoff
        if (self.view != "native_finish" or not handoff.editor_open or handoff.editor_closing or self.capture
                or self.pending and self.pending[0] == "recording" or self.native_finish_task):
            self.status = "Finish recording or sending speech before ending play."
            self.dirty = True
            return
        context = getattr(self, "native_confirm_context", None)
        if (not context or context["session_id"] != handoff.session_id
                or context["project_id"] != self.native_bound_project or context["version"] != self.version):
            self.status = "The play session changed. Review the current game before ending play."
            self.open_view(None)
            return
        if context.get("review_version") and not self.native_review_build():
            self.status = "That update is no longer available. Your current game is still paused."
            self.open_view(None)
            return
        self.native_finish_context = dict(context)
        self.native_finish_task = self.pool.submit(api, self.base, "play-session",
            {"action": "stop", "session_id": context["session_id"], "id": context["request_id"], "arguments": {}})
        self.status = "Ending this playtest… Waiting for the game to close."
        self.open_view(None)

    def library_action(self, action):
        if action == "back":
            self.open_view("games" if self.view == "game" else None)
        elif action in ("games_older", "games_newer"):
            self.game_page += 1 if action == "games_older" else -1
        elif action.startswith("game:"):
            self.project_status = ""
            lineage = int(action.split(":")[1])
            self.library_version = self.projects[lineage][0]["version"]
            self.open_view("game")
        elif action in ("older_build", "newer_build"):
            versions = self.projects[self.library_build["lineage"]]
            index = versions.index(self.library_build) + (1 if action == "older_build" else -1)
            self.library_version = versions[index]["version"]
        elif action == "review_build":
            build = self.library_build
            if build and build["game"].get("format") == "native":
                self.native_review_origin = "library"
                self.native_review_project = build["game"]["project_id"]
                self.native_review_version = build["version"]
                self.native_review_page = 0
                self.native_review_section = "changes"
                self.open_view("native_update")
        elif action in ("play_only", "edit_game"):
            if self.player:
                self.close_player()
            self.game = None
            self.ready_version = None
            self.version = self.library_version
            self.open_view(None)
            if action == "play_only":
                self.start_game(play_only=True)
            else:
                self.action("edit")

    def action(self, action):
        if action in ("build", "talk", "edit", "feedback") and not self.state.get("capabilities", {}).get("maker_configured", True):
            self.open_view("settings")
            self.status = "Connect your maker, then choose a model to start creating."
            return
        if action == "native_resume":
            if getattr(self, "native_finish_context", None) and not self.native_finish_context.get("failed"):
                self.status = "Waiting for this playtest to close. It has not finished yet."
            elif self.capture or self.pending:
                self.status = "Finish sending your note before resuming."
            else:
                if getattr(self, "native_finish_context", None) and self.native_finish_context.get("failed"):
                    self.native_finish_context = None
                self.native_handoff.close_editor(self.screen_guard.last_user_activity)
                self.status = "Returning to your game…"
            self.dirty = True
            return
        elif action == "native_finish_confirm":
            self.request_native_finish()
            return
        elif action in ("native_finish", "native_update_finish"):
            if action == "native_update_finish" and getattr(self, "native_review_origin", "maker") == "library":
                return
            if not self.native_handoff.editor_open or self.native_handoff.editor_closing:
                return
            if self.capture or self.pending and self.pending[0] == "recording":
                self.status = "Stop and send your voice note before ending play."
                self.dirty = True
                return
            self.native_confirm_context = {"session_id": self.native_handoff.session_id,
                "project_id": self.native_bound_project, "version": self.version,
                "review_version": self.native_review_version if action == "native_update_finish" else None,
                "request_id": str(uuid4())}
            self.open_view("native_finish")
            return
        elif action == "native_update":
            build = self.native_update_build()
            if build:
                self.native_review_origin = "maker"
                self.native_review_project = self.native_bound_project
                self.native_review_version = build["version"]
                self.native_review_page = 0
                self.native_review_section = "changes"
                self.open_view("native_update")
            return
        elif self.view in ("native_finish", "native_update"):
            if action == "back":
                if self.view == "native_update" and getattr(self, "native_review_origin", "maker") == "library":
                    self.open_view("game")
                    self.studio_focus = "review_build" if "review_build" in self.action_layout() else self.default_focus()
                else:
                    self.open_view(None)
                    self.studio_focus = "native_update" if self.native_update_build() else "native_finish"
            elif action == "native_review_section":
                self.native_review_section = "checks" if self.native_review_section == "changes" else "changes"
                self.native_review_page = 0
                self.dirty = True
            elif action in ("native_review_next", "native_review_back"):
                self.native_review_page = max(0, self.native_review_page + (1 if action.endswith("next") else -1))
                self.dirty = True
            return
        elif action == "native_capture":
            if self.native_evidence and self.native_evidence.get("reused_capture"):
                self.status = "This is the saved view from before the freeze. Continue playing to capture a new moment."
            else:
                self.capture_native_evidence()
            self.dirty = True
            return
        elif self.view == "menu":
            self.menu_action(action)
        elif action == "show_builder":
            self.toggle_builder()
        elif self.view in ("keyboard", "rename", "provider_token", "team_goal"):
            self.keyboard_action(action)
        elif self.view in ("settings", "provider", "models", "provider_login"):
            self.provider_action(action)
        elif self.view == "game_tests":
            board = self.team_board
            if action == "back":
                self.open_view("team")
                self.studio_focus = "game_tests"
            elif action == "tests_refresh":
                board.open_tests()
            elif action in ("tests_prev", "tests_next"):
                board.test_page = max(0,min((len(board.tests)-1)//5,board.test_page+(1 if action=="tests_next" else -1)))
                self.studio_focus = self.default_focus()
            elif action.startswith("test:"):
                board.open_test(action.removeprefix("test:"))
                self.open_view("game_test_report")
        elif self.view == "game_test_report":
            board = self.team_board
            if action == "back":
                self.open_view("game_tests")
                selected = "test:"+board.test_id if board.test_id else None
                self.studio_focus = selected if selected in self.action_layout() else self.default_focus()
            elif action == "tests_refresh":
                board.open_test(board.test_id,refresh=True)
            elif action in ("report_prev","report_next"):
                board.test_report_page = max(0,board.test_report_page+(1 if action=="report_next" else -1))
            if self.studio_focus not in self.action_layout():
                self.studio_focus = self.default_focus()
        elif self.view == "team_report":
            if action == "back":
                self.open_view("team")
            elif action == "report_next":
                self.team_board.report_page += 1
            elif action == "report_prev":
                self.team_board.report_page = max(0, self.team_board.report_page - 1)
        elif self.view == "team":
            board = self.team_board
            if action == "back":
                self.open_view("manage")
            elif action == "new_goal":
                self.shift = self.symbols = False
                self.draft_page = None
                self.open_view("team_goal")
            elif action == "game_tests":
                board.open_tests()
                self.open_view("game_tests")
            elif action == "team_report":
                board.open_report()
                self.open_view("team_report")
            elif action == "team_role":
                board.cycle_role()
            elif action in ("team_prev", "team_next"):
                board.navigate(1 if action == "team_next" else -1)
            elif action == "team_stop":
                board.cancel()
        elif self.view == "manage":
            if action == "development_team":
                version = self.library_build["version"]
                if self.team_board is None or self.team_board.version != version:
                    self.team_board = TeamBoard(version, lambda path, body: self.pool.submit(api, self.base, path, body))
                self.open_view("team")
            elif action == "back":
                self.open_view("game")
            elif action == "rename_game":
                self.name_draft = self.project_title(self.library_build)[:48]
                self.shift = self.symbols = False
                self.draft_page = None
                self.open_view("rename")
            elif action == "archive_game":
                self.open_view("archive_confirm")
            elif action == "restore_game":
                self.project_change("restore")
            elif action == "restore_build":
                self.open_view("rollback_confirm")
        elif self.view == "rollback_confirm":
            if action == "back":
                self.open_view("manage")
            elif action == "restore_build":
                self.project_change("restore_build")
        elif self.view == "archive_confirm":
            if action == "back":
                self.open_view("manage")
            elif action == "archive_game":
                self.project_change("archive")
        elif self.view == "conversation":
            self.reader_action(action)
        elif self.view in ("games", "game"):
            self.library_action(action)
        elif self.view == "activity":
            if action == "back":
                origin = getattr(self, "activity_origin", None)
                self.activity_id = None
                self.activity_origin = None
                if origin and origin["scope"] == self.conversation_scope():
                    entries = self.conversation_entries()
                    index = next((index for index, entry in enumerate(entries)
                                  if entry.get("failure") and entry["turn"]["id"] == origin["turn_id"]), None)
                    if index is not None:
                        self.reader_index = index
                        self.reader_page = origin["page"]
                        self.open_view("conversation")
                        self.studio_focus = "read_details" if "read_details" in self.action_layout() else self.default_focus()
                    else:
                        self.open_view("conversation")
                else:
                    self.open_view(None)
            elif action == "activity_details":
                self.activity_details = not self.activity_details
                self.activity_page = 0
                self.dirty = True
            elif action in ("activity_next", "activity_back"):
                self.activity_page = max(0, self.activity_page + (1 if action.endswith("next") else -1))
                self.dirty = True
        elif action == "games":
            self.library_archive = False
            self.project_status = ""
            self.game_page = 0
            self.open_view("games")
        elif action == "activity" and (self.activity_job or self.native_handoff.editor_open):
            self.activity_origin = None
            self.activity_id = self.activity_job["id"] if self.activity_job else None
            self.activity_details = False
            self.activity_page = 0
            self.open_view("activity")
        elif action == "conversation":
            if self.mode == "edit" and self.selected:
                lineage = self.selected["lineage"]
                self.history_request = (lineage, self.pool.submit(api, self.base, f"project/{lineage}/conversation"))
            messages = self.conversation()
            self.reader_index = max(0, len(messages) - 1)
            self.reader_page = 0
            self.open_view("conversation")
        elif action == "type" and self.mode and not self.pending:
            self.draft_page = None
            self.open_view("keyboard")
        elif action == "exit":
            self.running = False
        elif action == "play" and self.selected:
            if self.player or self.game:
                self.menu_action("stop_game")
                return
            if self.ready_version:
                self.version = self.ready_version
            self.ready_version = None
            self.start_game()
        elif action == "record" and self.mode:
            if not self.voice_available:
                self.status = "Use Type to send your idea. Microphone capture is not configured here yet."
                self.dirty = True
                return
            if self.capture:
                self.stop_recording()
            elif not self.pending:
                self.discard_audio.clear()
                self.native_record_prefix = self.transcript if self.native_handoff.editor_open else ""
                self.capture = subprocess.Popen(
                    ["parec", "--raw", "--format=s16le", "--rate=16000", "--channels=1"],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                )
                # Drain the capture pipe throughout the recording.
                self.captured_at = time.monotonic()
                self.status = "Listening… Tap the stop square when you’re done."
                self.pending = ("recording", self.pool.submit(finish_audio, self.capture, self.base, self.discard_audio))
        elif action == "restart" and self.input_stream:
            self.input_stream.send("r", True)
            self.input_stream.send("r", False)
        elif action == "close_mode" and not self.pending:
            self.mode = None
            self.studio_focus = None
            self.retry = False
            if not self.delivery:
                self.status = "Choose what you want to do."
        elif action in MODES and not self.pending:
            if action == "feedback" and not self.selected:
                return
            if self.retry and action == self.mode:
                self.submit_words()
            else:
                self.mode = action
                if action == "edit":
                    self.editing_since = time.time()
                self.feedback_version = self.version if action == "feedback" else None
                self.status = MODES[action][1]
                self.retry = False
                self.studio_focus = "record"
        self.dirty = True

    def open_view(self, view):
        if self.desktop: self.desktop_pointer.reset()
        if view and self.input_stream:
            self.input_stream.release_keys()
        if self.view in ("keyboard", "rename", "provider_token", "team_goal"):
            sdl.StopTextInput()
        self.view = view
        if view in ("keyboard", "rename", "provider_token", "team_goal"):
            sdl.StartTextInput()
        self.studio_focus = self.default_focus()
        self.dirty = True

    def toggle_menu(self):
        if self.view == "menu":
            self.open_view(self.menu_return)
            if self.menu_focus in self.action_layout():
                self.studio_focus = self.menu_focus
            self.menu_return = None
            self.menu_focus = None
        else:
            self.menu_return = self.view
            self.menu_focus = self.studio_focus
            self.open_view("menu")
        if self.input_stream:
            self.input_stream.release_keys()

    def toggle_builder(self):
        if not (self.player or self.game):
            self.toggle_menu()
            return
        self.builder_hidden = not self.builder_hidden
        if self.builder_hidden:
            self.open_view(None)
            self.studio_focus = None
        else:
            self.studio_focus = self.default_focus()
        self.dirty = True

    def menu_action(self, action):
        if action in ("back", "resume"):
            self.toggle_menu()
        elif action == "builder":
            self.toggle_menu()
            self.toggle_builder()
        elif action == "stop_game":
            if self.player:
                self.close_player()
            self.game = None
            self.builder_hidden = False
            self.menu_return = None
            self.open_view(None)
        elif action == "agent_settings":
            self.provider_status = "Checking the current provider…"
            self.open_view("settings")
            self.provider_start("profile", providers.profile)
        elif action == "manage_game":
            self.project_status = ""
            self.open_view("manage")
        elif action == "archive_shelf":
            self.project_status = ""
            self.library_archive = True
            self.game_page = 0
            self.open_view("games")
        elif action == "exit":
            self.running = False

    def edit_draft(self, text):
        text = text[:DRAFT_LIMIT]
        if text != self.transcript:
            self.save_draft(text)
            self.draft_page = None
            self.dirty = True

    def draft_pages(self):
        displayed = "•" * len(self.keyboard_text) if self.view == "provider_token" else self.keyboard_text
        lines = self.bottom.wrap(displayed, 27, 900)
        pages = [lines[start:start + 4] for start in range(0, len(lines), 4)]
        index = len(pages) - 1 if self.draft_page is None else min(self.draft_page, len(pages) - 1)
        return pages, index

    def keyboard_action(self, action):
        if action == "back":
            parent = {"rename": "manage", "provider_token": "provider", "team_goal": "team"}.get(self.view)
            self.token_draft = ""
            self.open_view(parent)
        elif action == "send" and self.keyboard_text.strip():
            if self.view == "team_goal":
                self.team_board.assign()
                self.open_view("team")
            elif self.view == "provider_token":
                self.provider_status = "Saving privately…"
                self.provider_start("token", providers.save_copilot_token, self.token_draft)
                self.token_draft = ""
            elif self.view == "rename":
                self.project_change("rename")
            else:
                self.open_view(None)
                self.submit_words()
        elif action == "shift":
            self.shift = not self.shift
        elif action == "symbols":
            self.symbols = not self.symbols
        elif action == "erase":
            self.change_keyboard_text(self.keyboard_text[:-1])
        elif action == "clear_name" and self.view == "rename":
            self.change_keyboard_text("")
        elif action in ("draft_back", "draft_next"):
            pages, index = self.draft_pages()
            self.draft_page = max(0, min(len(pages) - 1, index + (1 if action == "draft_next" else -1)))
        elif action.startswith("char:"):
            char = action.removeprefix("char:")
            self.change_keyboard_text(self.keyboard_text + char)
            self.shift = False

    @property
    def conversation_turns(self):
        turns = self.state.get("turns", [])
        if self.mode != "edit" or not self.selected:
            return turns
        versions = {build["version"] for build in self.projects[self.selected["lineage"]]}
        project = self.selected["game"].get("project_id")
        return [turn for turn in turns if turn.get("target_version") in versions or turn.get("build_version") in versions
                or project and turn.get("native_project_id") == project]

    def conversation_scope(self):
        return (self.mode, self.selected["lineage"], self.selected["game"].get("project_id")) if self.mode == "edit" and self.selected else (self.mode, None, None)

    def conversation_entries(self):
        """One mapping for both displayed messages and exact diagnostic binding."""
        messages = []
        turns = self.conversation_turns
        if self.mode == "edit" and self.selected and self.project_history and self.project_history[0] == self.selected["lineage"]:
            history = {turn["id"]: turn for turn in self.project_history[1]}
            history.update((turn["id"], turn) for turn in turns)
            turns = sorted(history.values(), key=lambda turn: turn["created"])
        for item in turns:
            messages.append({"speaker": "You", "text": item["text"], "turn": item})
            if item.get("status") == "failed":
                messages.append({"speaker": "Pocket Game Studio", "text": failed_note_message(item), "turn": item, "failure": True})
            elif item["reply"]:
                messages.append({"speaker": "Game partner", "text": item["reply"], "turn": item})
        welcome = "What should we change in this game?" if self.mode == "edit" else self.state.get("welcome")
        return messages or [{"speaker": "Game partner", "text": welcome or "What should we make today?"}]

    def conversation(self):
        return [(entry["speaker"], entry["text"]) for entry in self.conversation_entries()]

    def reader(self):
        messages = self.conversation()
        index = min(self.reader_index, len(messages) - 1)
        speaker, text = messages[index]
        lines = self.bottom.wrap(text, 29, 900)
        pages = [lines[start:start + READ_LINES] for start in range(0, len(lines), READ_LINES)]
        return messages, index, speaker, pages

    def reader_action(self, action):
        if action == "back":
            self.open_view(None)
            return
        messages, index, _, pages = self.reader()
        if action == "read_details":
            entry = self.conversation_entries()[index]
            if entry.get("failure"):
                self.activity_origin = {"turn_id": entry["turn"]["id"], "page": self.reader_page,
                                        "scope": self.conversation_scope()}
                self.activity_id = entry["turn"]["id"]
                self.activity_details = True
                self.activity_page = 0
                self.open_view("activity")
            return
        if action == "read_next":
            if self.reader_page < len(pages) - 1:
                self.reader_page += 1
            elif index < len(messages) - 1:
                self.reader_index, self.reader_page = index + 1, 0
        elif action == "read_back":
            if self.reader_page:
                self.reader_page -= 1
            elif index:
                self.reader_index = index - 1
                self.reader_page = len(self.reader()[3]) - 1

    def submit_words(self):
        action = self.mode
        version = self.feedback_version if action == "feedback" else self.version if action in ("talk", "edit") else None
        context = getattr(self, "native_draft_context", None) if action == "edit" else None
        if context:
            if context.get("unavailable") or not any(build["version"] == context.get("version")
                    and build["game"].get("project_id") == context.get("project_id") for build in self.builds):
                self.status = "This saved note’s original build could not be verified. Your words are kept; reconnect before sending."
                return
            version = context["version"]
        evidence_id = context.get("evidence_id") if context else (
            self.native_evidence["id"] if self.native_handoff.editor_open and self.native_evidence else None)
        identity_key = action, version, self.transcript, evidence_id
        if self.sent_draft is None or self.sent_draft[0] != identity_key:
            self.sent_draft = (identity_key, str(uuid4()))
        body = {"id": self.sent_draft[1], "text": self.transcript}
        if action == "feedback":
            body["version"] = self.feedback_version
            route = "feedback"
        else:
            body["intent"] = action
            if version is not None:
                body["version"] = version
            route = "turn"
        if evidence_id:
            if not context and self.native_evidence["version"] != version:
                self.status = "The play session changed. Capture the current game before sending feedback."
                return
            body["evidence_id"] = evidence_id
        self.heard = self.transcript
        self.delivery = (action, body["id"])
        self.status = "Sending your words…"
        self.pending = ("sending", self.pool.submit(api, self.base, route, body))
        self.retry = False

    def open_player(self):
        try:
            self.input_stream = InputStream(self.base)
            controls = f"input={self.input_stream.port}&ticket={self.input_stream.token}"
            self.player_output = FullscreenOutput(Path(self.browser_profile.name) / "wayland-top", lower=False)
            self.player = subprocess.Popen(
                ["chromium", "--kiosk", "--no-first-run", "--disable-background-networking", "--disable-sync",
                 "--no-default-browser-check", "--user-data-dir=" + self.browser_profile.name,
                 *(["--mute-audio"] if os.environ.get("PGS_MUTED")=="1" else []),
                 "--app=" + f"{self.base}/play/{self.version}?{controls}"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True, env={**os.environ, "WAYLAND_DISPLAY": self.player_output.path},
            )
            sdl.HideWindow(self.top.window)
            self.studio_focus = None
            self.status = "D-pad moves  ·  A chooses  ·  Start opens menu"
        except (OSError, RuntimeError, subprocess.SubprocessError):
            self.close_player()
            self.status = "The game player couldn’t open. Try Play again."

    def close_player(self):
        if self.player:
            with suppress(ProcessLookupError):
                os.killpg(self.player.pid, signal.SIGTERM)
            try:
                self.player.wait(timeout=1)
            except subprocess.TimeoutExpired:
                with suppress(ProcessLookupError):
                    os.killpg(self.player.pid, signal.SIGKILL)
                self.player.wait()
        self.player = None
        self.screen_browser_paused = False
        if self.player_output:
            self.player_output.close()
            self.player_output = None
        if self.input_stream:
            self.input_stream.close()
            self.input_stream = None
        self.map_state = None
        sdl.ShowWindow(self.top.window)
        sdl.SetWindowFullscreen(self.top.window, 0x1001)
        self.builder_hidden = False
        self.status = "Back in the studio."
        self.dirty = True

    def send_controls(self):
        if self.native_handoff.active and (not self.native_handoff.editor_open or self.native_inputs_released):
            if not self.native_inputs_released:
                for key, down in self.game_inputs.read():
                    if not self.physical_activity(self.game_inputs.physical_activity_at):
                        continue
                    if down and key in ("start", "menu"):
                        self.native_handoff.cancel()
            return
        if self.player and self.player.poll() is not None:
            self.close_player()
            self.status = "The game closed. Tap Play to try again."
        for key, down in self.game_inputs.read(stick_pointer=False):
            if not self.physical_activity(self.game_inputs.physical_activity_at):
                continue
            if key in ("start", "menu", "select"):
                if down:
                    if self.native_handoff.editor_open:
                        self.action("native_resume")
                    else:
                        self.toggle_menu() if key != "select" or self.view == "menu" else self.toggle_builder()
                continue
            if self.input_stream and not self.view and not self.studio_focus:
                if key == "L" and down and not self.builder_hidden:
                    self.input_stream.release_keys()
                    self.studio_focus = self.default_focus()
                    self.dirty = True
                    continue
                mapped = GAME_KEYS.get(key, key)
                if mapped in PAD_DIRECTIONS or mapped in GAME_KEYS.values():
                    self.input_stream.send(mapped, down)
                continue
            if not down or self.builder_hidden and not self.view:
                continue
            if key == "A":
                self.activate_studio_control()
            elif key == "B" and self.view:
                self.action("back")
            elif key == "B" and self.studio_focus and not self.native_handoff.editor_open:
                self.studio_focus = None
                self.dirty = True
            elif key in PAD_DIRECTIONS and (self.view or not self.game or self.studio_focus):
                self.move_studio_focus(direction=PAD_DIRECTIONS[key])
            elif key in ("L", "R"):
                self.move_studio_focus(step=1 if key == "R" else -1)

        raw_activity = getattr(self.game_inputs, "physical_activity_at", 0)
        if raw_activity > self.last_raw_activity:
            self.last_raw_activity = raw_activity
            self.physical_activity(raw_activity)

    def update_studio_receipt(self):
        if not self.delivery or self.pending or self.transcript:
            return
        action, identity = self.delivery
        group = "feedback" if action == "feedback" else "turns"
        job = next((item for item in self.state.get(group, []) if item["id"] == identity), None)
        if not job:
            return
        if job["status"] == "queued":
            self.status = "Feedback saved for the next build." if action == "feedback" else "Idea sent · Up next"
        elif job["status"] == "waiting":
            jobs = self.native_project_jobs() if self.mode == "edit" and self.selected else []
            title = self.project_title(self.selected) if self.selected else "This project"
            self.status = work_message(jobs, title, self.native_handoff.session_id) or "Continuing from your saved project…"
        elif job["status"] == "working":
            building = action in ("build", "feedback") or job.get("execution") == "build"
            self.status = (job.get("activity") or ["Building your game…" if building else "Reading your request…"])[-1]
        elif job.get("build_version") or job.get("released"):
            released = job.get("build_version") or job["released"]
            build = next((entry for entry in self.builds if entry["version"] == released), None)
            if build and not self.project_info(build["lineage"]).get("archived"):
                self.ready_version = released
            self.status = ("New native build saved · check the validation notes." if build and build["game"].get("format") == "native"
                           else "Your new build is ready!")
            self.delivery = None
        elif job["status"] == "done":
            self.status = "I replied above. You can speak or type back."
            self.delivery = None
        elif job["status"] in ("failed", "needs detail"):
            self.status = failed_note_message(job) if job["status"] == "failed" else "Your feedback needs a little more detail."
            self.delivery = None

    def save_draft(self, text):
        self.transcript = text
        self.sent_draft = None
        if text and not getattr(self, "native_draft_context", None) and self.native_handoff.editor_open:
            self.native_draft_context = note_context(self.native_handoff.last_status, self.version, self.native_evidence)
        elif not text:
            self.native_draft_context = None
        write_draft(self.draft_path, text, getattr(self, "native_draft_context", None))

    def stop_recording(self):
        self.capture.terminate()
        self.capture = None
        self.status = "Turning your voice into text…"
        self.dirty = True

    def fetch_cover(self, lineage, version):
        with urlopen(f"{self.base}/api/project/{lineage}/cover/{version}", timeout=4) as response:
            return response.read(150001)

    def update_covers(self):
        if self.cover_request and self.cover_request[1].done():
            key, request = self.cover_request
            self.cover_request = None
            try:
                self.cover_cache[key] = request.result()
            except OSError:
                self.cover_cache[key] = b""
            if len(self.cover_cache) > 24:
                self.cover_cache.pop(next(iter(self.cover_cache)))
            self.dirty = True
        if not self.cover_request:
            lineages = (self.library_lineages[self.game_page * 6:self.game_page * 6 + 6] if self.view == "games"
                        else [self.selected["lineage"]] if self.selected and not self.mode and not self.view else [])
            for lineage in lineages:
                version = self.state.get("covers", {}).get(str(lineage))
                key = lineage, version
                if version and key not in self.cover_cache:
                    self.cover_request = key, self.pool.submit(self.fetch_cover, *key)
                    break

    def update_audio_launch(self):
        if self.audio_launch and self.audio_launch[3].done():
            version, play_only, volume, ready = self.audio_launch
            self.audio_launch = None
            if version == self.version and volume is self.game_inputs.volume:
                if ready.result() and volume.ready:
                    self.start_game(play_only, audio_verified=True)
                else:
                    self.status = volume.error or "Device volume is unavailable. Try Play again."
                self.dirty = True

    def update(self, now):
        self.update_audio_launch()
        self.native_handoff.update(now)
        self.update_native_editor()
        if self.input_stream:
            state = self.input_stream.map_state
            if state != self.map_state:
                self.map_state = state
                if self.builder_hidden and not self.view:
                    self.dirty = True
        self.update_provider(now)
        self.update_covers()
        if getattr(self, "team_board", None):
            if self.team_board.update(now, self.view == "team"):
                self.dirty = True
            if self.view in ("game_tests","game_test_report"):
                first_list = self.view=="game_tests" and not self.team_board.tests
                first_report = self.view=="game_test_report" and self.team_board.test_report is None
                if self.team_board.update_tests():
                    if ((first_list and self.studio_focus=="tests_refresh") or (first_report and self.studio_focus=="back")
                            or self.studio_focus not in self.action_layout()):
                        self.studio_focus = self.default_focus()
                    self.dirty = True
        if self.history_request and self.history_request[1].done():
            lineage, request = self.history_request
            self.history_request = None
            try:
                previous_size = len(self.conversation())
                self.project_history = (lineage, request.result()["turns"])
                self.reader_index += len(self.conversation()) - previous_size
                self.dirty = True
            except (OSError, ValueError, KeyError):
                pass
        if self.project_request and self.project_request[1].done():
            action, request = self.project_request
            self.project_request = None
            try:
                result = request.result()
                if action == "restore_build":
                    self.library_version = result["version"]
                self.project_status = {"restore_build": "Earlier build restored.", "rename": "Name saved.", "archive": "Game archived.",
                                       "restore": "Game restored to My games."}[action]
                self.open_view("game" if action in ("rename", "restore_build") else "games")
                self.last_fetch = 0
            except (OSError, ValueError):
                self.project_status = "Couldn’t save. Try again."
            self.dirty = True
        if self.capture and now - self.captured_at >= 20:
            self.stop_recording()
        if self.fetch and self.fetch.done():
            try:
                state = self.fetch.result()
                if state != self.state:
                    self.state = state
                    self.dirty = True
                    shelf = [build for build in self.builds if not self.project_info(build["lineage"]).get("archived")]
                    current = self.selected
                    if current and self.project_info(current["lineage"]).get("archived") and not (self.player or self.game or self.native_handoff.active):
                        self.version = None
                    if self.version is None and shelf and not self.native_handoff.editor_open:
                        self.version = shelf[0]["version"]
                        self.status = MODES[self.mode][1] if self.mode else "Choose what you want to do."
                    if not self.delivery and not self.pending:
                        turns = self.conversation_turns if self.mode == "edit" and self.selected else self.state.get("turns", [])
                        if turns and turns[-1]["status"] in ("queued", "working", "waiting"):
                            self.delivery = (turns[-1]["intent"], turns[-1]["id"])
                    if self.ready_version and not any(build["version"] == self.ready_version for build in shelf):
                        self.ready_version = None
                    if shelf:
                        latest = shelf[0]["version"]
                        if self.seen_latest is not None and latest > self.seen_latest:
                            self.ready_version = latest
                        self.seen_latest = latest
                    self.update_studio_receipt()
            except (OSError, ValueError):
                if self.status != "Studio link unavailable. Retrying…":
                    self.status = "Studio link unavailable. Retrying…"
                    self.dirty = True
            self.fetch = None
        if self.pending and self.pending[1].done():
            phase, request = self.pending
            self.capture = self.pending = None
            try:
                result = request.result()
                if phase == "recording":
                    prefix = getattr(self, "native_record_prefix", "")
                    self.native_record_prefix = ""
                    print("Voice capture completed", flush=True)
                    if result.strip():
                        self.save_draft(((prefix + "\n" if prefix else "") + result)[:DRAFT_LIMIT])
                        self.submit_words()
                    else:
                        self.status = "I didn’t hear words. Your existing note is kept. Tap the mic to try again."
                else:
                    self.save_draft("")
                    if result.get("id") and result.get("kind"):
                        self.delivery = (result["kind"], result["id"])
                    self.status = "Build queued" if self.delivery[0] == "build" else "Idea sent"
            except (OSError, RuntimeError, ValueError):
                self.status = "That didn’t go through. Try again."
                self.retry = phase == "sending"
            self.dirty = True
            self.update_studio_receipt()
        if self.fetch is None and now - self.last_fetch >= 1.6:
            self.fetch = self.pool.submit(api, self.base, "state")
            self.last_fetch = now
        self.send_controls()

    def movement(self):
        directions = [ARROWS[key] for key in self.keys]
        directions += [PAD_DIRECTIONS[key] for key in self.game_inputs.held if key in PAD_DIRECTIONS]
        dx = max(-1, min(1, sum(x for x, _ in directions)))
        dy = max(-1, min(1, sum(y for _, y in directions)))
        return dx, dy

    def handle(self, event):
        kind = event[0]
        if self.desktop:
            if kind == 0x200 and event[2] == self.bottom.id:
                window_event = event[3] & 255
                if window_event in (2,5,6,7,9,12,13):
                    self.desktop_pointer.reset()
                    self.dirty = True
                if window_event in (2,7): self.screen_guard.minimized = True
                elif window_event in (1,9): self.screen_guard.minimized = False
                if window_event in (12,13):
                    self.game_inputs.reset()
                    self.keys.clear()
            if kind in (0x650,0x651,0x652,0x653,0x654):
                if not self.native_inputs_released and sdl.GetKeyboardFocus() == self.bottom.window:
                    self.game_inputs.feed(event)
                return
            if kind in (0x300,0x301,0x303,0x401,0x402,0x700,0x701):
                if self.native_inputs_released or sdl.GetKeyboardFocus() != self.bottom.window:
                    self.desktop_pointer.reset()
                    return
                if kind in (0x401,0x402,0x700,0x701):
                    layout = (self.view,self.version,self.native_handoff.editor_open,tuple(self.action_layout()))
                    point = self.desktop_pointer.event(event,self.bottom.id,layout)
                    if point is not None: self.touch(*point)
                    return
        if kind == 0x100 or (kind == 0x200 and event[3] & 255 == 14):
            self.running = False
        elif kind == 0x303 and self.view in ("keyboard", "rename", "provider_token", "team_goal"):
            text = struct.pack("=8I", *event[3:11]).split(b"\0", 1)[0].decode("utf-8", errors="replace")
            self.change_keyboard_text(self.keyboard_text + text)
        elif kind in (0x300, 0x301):
            key = event[4]
            modifiers = event[6] & 0xffff
            down = kind == 0x300
            if not self.view and self.game and not self.studio_focus and key in ARROWS:
                (self.keys.add if down else self.keys.discard)(key)
            elif down and not (event[3] & 0xff00):
                if key == 41:
                    if self.native_handoff.editor_open and not self.view:
                        self.action("native_resume")
                    else:
                        self.action("back") if self.view else self.toggle_menu()
                elif self.view in ("keyboard", "rename", "provider_token", "team_goal") and key == 25 and modifiers & 0x0cc0:
                    pointer = sdl.GetClipboardText()
                    if pointer:
                        try:
                            self.change_keyboard_text(self.keyboard_text + c_clipboard_bytes(pointer).decode("utf-8", errors="replace"))
                        finally:
                            sdl.free(pointer)
                    self.dirty = True
                elif self.view in ("keyboard", "rename", "provider_token", "team_goal") and key == 42:
                    self.action("erase")
                elif self.view in ("keyboard", "rename", "provider_token", "team_goal") and key == 40:
                    self.action("send")
                elif key in (40, 44):
                    self.activate_studio_control()
                elif key == 43:
                    self.move_studio_focus(step=-1 if modifiers & 3 else 1)
                elif key in ARROWS:
                    self.move_studio_focus(direction=ARROWS[key])
        elif self.panel_touch.fd is None and kind == 0x402 and event[2] == self.bottom.id:
            self.touch(event[5], event[6])
        elif self.panel_touch.fd is None and kind == 0x701 and event[11] == self.bottom.id:
            x, y = struct.unpack("=ff", struct.pack("=II", event[6], event[7]))
            self.touch(x * 1024, y * 768)

    def default_focus(self):
        layout = self.action_layout()
        preferred = {
            "menu": "resume", "activity": "back", "conversation": "back",
            "native_finish": "back", "native_update": "back",
            "game": "play_only", "manage": "back", "archive_confirm": "back", "rollback_confirm":"back",
            "settings": next((key for key in layout if key == f"provider:{self.provider_profile.get('active')}"),
                             next((key for key in layout if key.startswith("provider:")), "back")),
            "provider": next((key for key in ("choose_model", "chatgpt_login", "copilot_token") if key in layout), "back"),
            "models": next((key for key in layout if key.startswith("model:")), "back"),
            "provider_login": "back",
            "games": next((key for key in layout if key.startswith("game:")), "back"),
            "game_tests": next((k for k in layout if k.startswith("test:")), "tests_refresh"),
            "game_test_report": "report_next" if "report_next" in layout else "back",
            "team": "new_goal", "team_goal": "char:q", "keyboard": "char:q", "rename": "clear_name", "provider_token": "char:q",
        }
        key = preferred.get(self.view, "record" if self.mode else "games")
        return key if key in layout else next(iter(layout), None)

    def move_studio_focus(self, *, direction=None, step=None):
        layout = self.action_layout()
        if not layout:
            return
        if self.studio_focus not in layout:
            self.studio_focus = self.default_focus()
        elif step is not None:
            actions = list(layout)
            index = actions.index(self.studio_focus)
            self.studio_focus = actions[(index + step) % len(actions)]
        else:
            x, y, w, h = layout[self.studio_focus]
            dx, dy = direction
            ranked = []
            for key, (left, top, width, height) in layout.items():
                delta_x, delta_y = left + width / 2 - (x + w / 2), top + height / 2 - (y + h / 2)
                forward = dx * delta_x + dy * delta_y
                if forward <= 0:
                    continue
                across = abs(dy * delta_x - dx * delta_y)
                alignment = (w + width) / 2 if dy else (h + height) / 2
                ranked.append((across >= alignment, forward + across * .6, across, key))
            if ranked:
                self.studio_focus = min(ranked)[-1]
        self.dirty = True

    def activate_studio_control(self):
        layout = self.action_layout()
        if self.studio_focus not in layout:
            self.studio_focus = self.default_focus()
        if self.studio_focus in layout:
            self.action(self.studio_focus)

    def touch(self, x, y):
        if not self.screen_visible:
            return
        now = time.monotonic()
        for action, (left, top, width, height) in self.action_layout().items():
            if left <= x <= left + width and top <= y <= top + height:
                if self.last_touch and self.last_touch[0] == action and now - self.last_touch[1] < .12:
                    return
                self.last_touch = action, now
                if not self.view:
                    print("Touch action", action, flush=True)
                view = self.view
                self.action(action)
                if self.view == view and action in self.action_layout() and action not in MODES:
                    self.studio_focus = action
                return

    def action_layout(self):
        if self.native_handoff.editor_open and self.view is None:
            if getattr(self, "native_finish_context", None) and not self.native_finish_context.get("failed"):
                return {"activity": (34, 648, 956, 76)}
            layout = {"native_resume": (662, 26, 328, 70), "conversation": (34, 556, 302, 72),
                      "activity": (361, 556, 302, 72), "native_capture": (688, 556, 302, 72),
                      "native_finish": (34, 648, 460, 76)}
            if self.native_update_build():
                layout["native_update"] = (530, 648, 460, 76)
            if self.selected and self.selected["game"].get("project_id") == self.native_bound_project:
                if not self.pending:
                    layout["type"] = (34, 464, 460 if getattr(self,"voice_available",True) else 956, 76)
                if (self.capture or not self.pending) and getattr(self,"voice_available",True):
                    layout["record"] = (530, 464, 460, 76)
            return layout
        if self.view in ("native_finish", "native_update"):
            layout = {"back": (34, 648, 460, 76)}
            if self.view == "native_finish":
                layout["native_finish_confirm"] = (530, 648, 460, 76)
            else:
                pages = max(1, (len(self.native_review_lines()) + 7) // 8)
                self.native_review_page = min(self.native_review_page, pages - 1)
                layout["native_review_section"] = (344, 555, 334, 64)
                if self.native_review_page:
                    layout["native_review_back"] = (34, 555, 290, 64)
                if self.native_review_page + 1 < pages:
                    layout["native_review_next"] = (690, 555, 300, 64)
                if self.native_review_build() and getattr(self, "native_review_origin", "maker") != "library":
                    layout["native_update_finish"] = (530, 648, 460, 76)
            return layout
        if self.view == "menu":
            menu = ["resume"]
            if self.player or self.game:
                menu.extend(("builder", "stop_game"))
            elif self.menu_return == "game":
                menu.append("manage_game")
            if not (self.player or self.game):
                menu.extend(("archive_shelf", "agent_settings"))
            menu.append("exit")
            return {key: (34, 120 + index * 105, 956, 83) for index, key in enumerate(menu)}
        if self.view in ("settings", "provider", "models", "provider_login"):
            return self.provider_layout()
        if self.view == "game_tests":
            board = self.team_board
            layout = {"back": ACTIONS["back"]}
            for i,row in enumerate(board.visible_tests):
                layout["test:"+row["job_id"]] = (34, 143+i*84, 956, 70)
            if board.test_page:
                layout["tests_prev"] = (34,650,300,72)
            if board.test_page*5+5<len(board.tests):
                layout["tests_next"] = (690,650,300,72)
            layout["tests_refresh"] = (360,650,304,72)
            return layout
        if self.view in ("team_report","game_test_report"):
            board = self.team_board
            game_test = self.view == "game_test_report"
            lines = board.test_lines(self.bottom) if game_test else board.report_lines(self.bottom)
            pages = max(1,(len(lines)+10)//11)
            if game_test:
                page = board.test_report_page = min(board.test_report_page,pages-1)
            else:
                page = board.report_page = min(board.report_page,pages-1)
            layout = {"back": ACTIONS["back"]}
            if page:
                layout["report_prev"] = (34, 650, 300, 72)
            if page+1<pages:
                layout["report_next"] = (690, 650, 300, 72)
            if game_test:
                layout["tests_refresh"] = (360,650,304,72)
            return layout
        if self.view == "team":
            board = self.team_board
            layout = {"back": ACTIONS["back"], "team_role": (34, 228, 320, 72),
                      "new_goal": (374, 228, 302, 72), "game_tests": (696, 228, 294, 72)}
            if board.task:
                layout["team_report"] = (680, 340, 310, 64)
            if len(board.tasks) > 1:
                layout.update(team_prev=(34, 650, 270, 72), team_next=(720, 650, 270, 72))
            if board.task and board.task["state"] in {"queued", "running", "waiting"}:
                layout["team_stop"] = (355, 650, 314, 72)
            return layout
        if self.view in ("manage", "archive_confirm", "rollback_confirm"):
            layout = {"back": ACTIONS["back"]}
            if self.project_request or not self.library_build:
                return layout
            archived = self.project_info(self.library_build["lineage"]).get("archived")
            if self.view == "archive_confirm":
                layout["archive_game"] = (532, 648, 458, 81)
            elif self.view == "rollback_confirm":
                layout["restore_build"] = (532, 648, 458, 81)
            elif archived:
                layout["restore_game"] = (34, 270, 956, 84)
            else:
                layout["rename_game"] = (34, 270, 956, 84)
                layout["archive_game"] = (34, 385, 956, 84)
                layout["development_team"] = (34, 489, 956, 84)
                if self.library_build["version"] != self.projects[self.library_build["lineage"]][0]["version"]:
                    layout["restore_build"] = (34, 610, 956, 84)
            return layout
        if self.builder_hidden:
            return {"show_builder": ACTIONS["show_builder"]}
        if self.view == "activity":
            pages = max(1, (len(self.native_activity_lines()) + 11) // 12)
            self.activity_page = min(self.activity_page, pages - 1)
            layout = {"back": ACTIONS["back"], "activity_details": (361, 648, 302, 72)}
            if self.activity_page:
                layout["activity_back"] = (34, 648, 302, 72)
            if self.activity_page + 1 < pages:
                layout["activity_next"] = (688, 648, 302, 72)
            return layout
        if self.view == "games":
            layout = {"back": ACTIONS["back"]}
            lineages = self.library_lineages
            self.game_page = min(self.game_page, max(0, (len(lineages) - 1) // 6))
            for index, lineage in enumerate(lineages[self.game_page * 6:self.game_page * 6 + 6]):
                layout[f"game:{lineage}"] = (34 + (index % 3) * 324, 106 + (index // 3) * 260, 308, 239)
            if self.game_page:
                layout["games_newer"] = (34, 675, 245, 63)
            if (self.game_page + 1) * 6 < len(lineages):
                layout["games_older"] = (745, 675, 245, 63)
            return layout
        if self.view == "game":
            layout = {"back": ACTIONS["back"]}
            build = self.library_build
            if build:
                versions = self.projects[build["lineage"]]
                if build != versions[-1]:
                    layout["older_build"] = (34, 541, 458, 70)
                if build != versions[0]:
                    layout["newer_build"] = (532, 541, 458, 70)
                if build["game"].get("format") == "native":
                    if "older_build" in layout: layout["older_build"] = (34, 541, 300, 70)
                    if "newer_build" in layout: layout["newer_build"] = (690, 541, 300, 70)
                    layout["review_build"] = (362, 541, 300, 70)
                if not self.library_archive:
                    layout["play_only"] = (34, 648, 458, 81)
                    if not self.pending:
                        layout["edit_game"] = (532, 648, 458, 81)
            return layout
        if self.view in ("keyboard", "rename", "provider_token", "team_goal"):
            return self.keyboard_layout()
        if self.view == "conversation":
            messages, index, _, pages = self.reader()
            layout = {"back": ACTIONS["back"]}
            if self.conversation_entries()[index].get("failure"):
                layout["read_details"] = (584, 15, 220, 52)
            if index or self.reader_page:
                layout["read_back"] = ACTIONS["read_back"]
            if index < len(messages) - 1 or self.reader_page < len(pages) - 1:
                layout["read_next"] = ACTIONS["read_next"]
            return layout
        if not self.mode and not (self.player or self.game):
            return {key: rect for key, rect in HOME_LAYOUT.items()
                    if (key not in ("play", "feedback") or self.selected) and (key != "activity" or self.activity_job)}
        layout = {key: ACTIONS[key] for key in STUDIO_CONTROLS if not self.mode or key not in MODES}
        if not self.selected:
            layout.pop("play", None)
            layout.pop("feedback", None)
        layout["conversation"] = ACTIONS["conversation"]
        if self.activity_job:
            layout["activity"] = ACTIONS["activity"]
        if self.mode:
            layout["close_mode"] = ACTIONS["close_mode"]
            if self.capture or not self.pending:
                layout["record"] = ACTIONS["record"]
            if not self.pending:
                layout["type"] = ACTIONS["type"]
            if self.retry:
                layout[self.mode] = (570, 607, 420, 65)
        if self.player:
            layout["restart"] = ACTIONS["restart"]
        return layout

    def provider_layout(self):
        layout = {"back": ACTIONS["back"]}
        if self.provider_task:
            return {}
        if self.view == "provider_login":
            return layout
        if self.view == "settings":
            for index, name in enumerate(providers.LABELS):
                layout[f"provider:{name}"] = (34, 250 + index * 100, 956, 80)

        elif self.view == "provider":
            provider = self.provider_choice
            if provider == "chatgpt" and not self.provider_profile.get("chatgpt"):
                layout["chatgpt_login"] = (34, 373, 956, 85)
            elif provider == "copilot" and self.provider_profile.get("copilot_installed"):
                layout["copilot_token"] = (34, 373, 956, 85)
            if provider == "api" or self.provider_profile.get(provider):
                layout["choose_model"] = (34, 488, 956, 85)
        else:
            start = self.provider_page * 5
            for index in range(start, min(start + 5, len(self.provider_models))):
                layout[f"model:{index}"] = (34, 125 + (index - start) * 96, 956, 78)
            if start:
                layout["model_newer"] = (34, 660, 276, 66)
            if start + 5 < len(self.provider_models):
                layout["model_older"] = (714, 660, 276, 66)
        return layout




    def keyboard_layout(self):
        layout = {"back": ACTIONS["back"], "symbols": (34, 648, 135, 78),
                  "char: ": (181, 648, 499, 78), "erase": (692, 648, 136, 78)}
        if self.keyboard_text.strip() and not (self.view == "rename" and self.project_request) and not (
                self.view == "provider_token" and self.provider_task):
            layout["send"] = (840, 648, 150, 78)
        if self.view == "rename" and self.name_draft:
            layout["clear_name"] = (800, 278, 152, 51)
        if not self.symbols:
            layout["shift"] = (34, 559, 126, 78)
        rows = SYMBOL_ROWS if self.symbols else LETTER_ROWS
        for row, values in enumerate(rows):
            left = (34, 82, 178)[row] if not self.symbols else (34, 82, 34)[row]
            for column, char in enumerate(values):
                key = char.upper() if self.shift and not self.symbols else char
                layout["char:" + key] = (left + column * 96, 381 + row * 89, 86, 78)
        pages, index = self.draft_pages()
        if index:
            layout["draft_back"] = (735, 282, 109, 56)
        if index < len(pages) - 1:
            layout["draft_next"] = (860, 282, 109, 56)
        return layout

    def draw_backdrop(self, screen):
        screen.fill(BG)
        screen.gradient((24, 30, 54), (38, 33, 64), (0, 4, 1024, 764))
        for x, y in ((68, 98), (104, 618), (284, 701), (350, 100), (533, 62), (979, 80),
                     (974, 617), (758, 699), (498, 708), (598, 81)):
            screen.fill((88, 84, 120), (x, y, 3, 3))

    def draw_arcade_mark(self, screen, x, y, color, size=24):
        offset = size // 2
        screen.fill(color, (x + offset - 2, y, 4, size))
        screen.fill(color, (x, y + offset - 2, size, 4))
        screen.rounded(color, (x + 5, y + 5, size - 10, size - 10), 5)

    def game_cover_data(self, lineage):
        key = lineage, self.state.get("covers", {}).get(str(lineage))
        return key, self.cover_cache.get(key)

    def draw_cover_art(self, screen, build, rect):
        lineage = build["lineage"]
        key, picture = self.game_cover_data(lineage)
        if picture:
            screen.game_cover(key, picture, rect)
            return
        x, y, w, h = rect
        scale = min(w, h) / 100
        def shape(color, dx, dy, width, height, radius=8):
            screen.rounded(color, (int(x + w / 2 + dx * scale), int(y + h / 2 + dy * scale),
                                   int(width * scale), int(height * scale)), max(1, int(radius * scale)))

        frog = build["game"].get("hero") == "🐸"
        jelly = build["game"].get("hero") == "🪼"
        base = (77, 63, 103) if frog else (39, 81, 112)
        screen.rounded(base, rect, 17)
        for dx, dy in ((-77, -25), (-61, 15), (57, -31), (65, 12), (82, 31), (-83, 32)):
            if abs(dx) * scale < w / 2 - 8:
                shape((232, 199, 160), dx, dy, 4, 4, 2)
        if frog:
            green, shadow = (154, 242, 172), (78, 164, 133)
            shape(shadow, -37, -33, 27, 33, 13)
            shape(shadow, 9, -33, 27, 33, 13)
            shape(green, -39, -22, 78, 50, 24)
            shape(green, -34, -33, 23, 25, 10)
            shape(green, 10, -33, 23, 25, 10)
            shape(INK, -27, -24, 7, 12, 4)
            shape(INK, 17, -24, 7, 12, 4)
            shape(INK, -13, 6, 26, 5, 3)
            shape(PINK, -34, 3, 11, 5, 2)
            shape(PINK, 23, 3, 11, 5, 2)
        elif jelly:
            for dx, length in ((-23, 25), (-9, 36), (6, 29), (20, 21)):
                shape((172, 220, 246), dx, 9, 6, length, 3)
            shape((92, 167, 217), -34, -32, 68, 56, 24)
            shape((174, 230, 251), -34, -32, 68, 43, 22)
            shape((228, 247, 255), -21, -26, 25, 7, 3)
            shape(INK, -15, -6, 6, 7, 3)
            shape(INK, 9, -6, 6, 7, 3)
            shape(PINK, -5, 3, 10, 5, 2)
        else:
            self.draw_arcade_mark(screen, x + w // 2 - h // 5, y + h * 3 // 10, LIME, h * 2 // 5)

    def draw_game_preview(self, build=None):
        top = self.top
        self.draw_backdrop(top)
        self.draw_arcade_mark(top, 42, 31, LIME)
        top.text("POCKET GAME STUDIO", 79, 28, 27, IVORY, bold=True)
        if not build:
            top.text("Your arcade awaits", 42, 245, 56, IVORY, bold=True)
            top.text("Make a game to start your collection.", 42, 350, 30, FOG)
            top.present()
            return
        top.rounded((16, 20, 38), (500, 149, 493, 491), 34)
        top.rounded((80, 107, 117), (492, 133, 493, 491), 34)
        top.rounded(PANEL, (497, 138, 483, 481), 29)
        self.draw_cover_art(top, build, (515, 193, 447, 336))
        title = self.project_title(build)
        top.text(f"BUILD {build['version']}", 47, 167, 23, PINK, bold=True)
        for row, line in enumerate(top.wrap(title, 54, 409, bold=True)[:3]):
            top.text(line, 42, 218 + row * 61, 54, IVORY, bold=True)
        for row, line in enumerate(top.wrap(build["game"]["tagline"], 26, 408)[:5]):
            top.text(line, 45, 435 + row * 34, 26, FOG)
        top.present()

    def draw_settings_context(self):
        top = self.top
        active = self.provider_profile.get("active", "")
        current = self.provider_profile.get("model")
        label = f"In use · {providers.LABELS.get(active, active)}" if current else "Coding connection"
        current = current or "Check your connection on the lower screen."
        title = "Your creative partner"
        detail = "Choose how your agent helps you make games. Codex handles game code and artwork together."
        footer = "Use the lower screen to choose. Back returns to your studio."
        if self.view == "models":
            title = "Choose your coding model"
            detail = f"Choose from the models available through {providers.LABELS.get(self.provider_choice, 'your provider')} below."
            footer = "The model in use stays the same until you choose another."
        elif self.view == "provider_token":
            title = "Connect GitHub Copilot"
            detail = "Enter your GitHub token on the lower screen, then save to check available models."
            footer = "Back returns to connection settings."
        elif self.view == "provider_login":
            title = "Connect Codex"
            detail = "Use the device code on your phone or computer."
            footer = "Your account will be checked after sign-in."
        elif self.view == "provider":
            title = providers.LABELS.get(self.provider_choice, "Connect your agent")
            detail = "Manage this connection and check its available models on the lower screen."
            footer = "Back returns to Agent settings."
        if self.provider_status:
            detail = self.provider_status
        self.draw_backdrop(top)
        self.draw_arcade_mark(top, 42, 31, LIME)
        top.text("POCKET GAME STUDIO", 79, 28, 27, IVORY, bold=True)
        top.text("AGENT SETTINGS", 42, 140, 23, PINK, bold=True)
        top.text(title, 42, 190, 44, IVORY, bold=True, width=940)
        for row, line in enumerate(top.wrap(detail, 28, 920)[:3]):
            top.text(line, 42, 285 + row * 37, 28, FOG)
        top.rounded(PANEL, (42, 420, 940, 185), 24)
        top.text(label, 68, 444, 23, FOG, width=890)
        top.text(current, 68, 489, 28, IVORY, bold=True, width=890)
        top.text(footer, 42, 656, 24, FOG, width=920)
        top.present()

    def draw_top(self):
        top = self.top
        if self.native_handoff.active:
            self.draw_backdrop(top)
            top.text("Opening your game", 74, 260, 46, IVORY, bold=True)
            top.text(self.status, 74, 340, 26, FOG)
            top.present()
            return
        if self.view in ("settings", "provider", "models", "provider_login", "provider_token"):
            self.draw_settings_context()
            return
        if not self.game:
            if self.view == "games":
                selected = self.studio_focus or ""
                lineage = (int(selected.split(":")[1]) if selected.startswith("game:") else
                           next(iter(self.library_lineages), None))
                self.draw_game_preview(self.projects.get(lineage, [None])[0])
                return
            if self.view == "game" or not self.view and not self.mode:
                build = self.library_build if self.view else next(
                    (entry for entry in self.builds if entry["version"] == self.ready_version), self.selected)
                self.draw_game_preview(build)
                return
        build = self.library_build if self.view in ("manage", "rename", "archive_confirm", "rollback_confirm", "team", "team_goal", "team_report", "game_tests", "game_test_report") else self.selected
        spec = build["game"] if build else None
        top.fill(PALETTES.get(spec.get("palette"), BG) if spec else BG)
        for x, y in self.stars:
            top.fill((79, 73, 115), (x, y, 2, 2))
        top.text("POCKET GAME STUDIO", 35, 23, 23, PINK, bold=True)
        if not spec:
            top.text("Choose a game to play" if self.state else "Opening your game shelf…", 35, 101, 39, bold=True)
        else:
            top.text(self.project_title(build), 35, 66, 45, bold=True, width=860)
            top.text(f"v{build['version']}", 910, 29, 27, FOG)
            if self.game and not self.game.result:
                run = self.game
                for x, y in run.prizes:
                    top.fill((255, 217, 106), (x - 11, y - 11, 22, 22))
                    top.fill((255, 238, 162), (x - 5, y - 5, 10, 10))
                for x, y, _ in run.enemies:
                    top.fill((255, 96, 154), (x - 12, y - 12, 24, 24))
                if run.powerup:
                    x, y = run.powerup
                    top.fill((121, 220, 248), (x - 13, y - 13, 26, 26))
                if run.time >= run.protect_until or int(run.time * 12) % 2:
                    top.fill(LIME, (run.x - 15, run.y - 15, 30, 30))
                    top.fill(BG, (run.x + 2, run.y - 9, 7, 7))
                top.text(f"{run.score}/{spec['goal']}   •   {run.hearts} hearts   •   {max(0, math.ceil(spec['seconds']-run.time))}s",
                         35, 710, 26, FOG)
            else:
                top.text(self.game.result if self.game else "Ready to play", 35, 253, 62, LIME, bold=True)
                top.text(spec["tagline"], 35, 353, 33, width=895)
                top.text("Tap Play below. Move with the D-pad or stick.", 35, 698, 26, FOG)
        top.present()

    def draw_bottom(self):
        bottom = self.bottom
        bottom.fill(BG)
        if self.native_handoff.editor_open and self.view is None:
            self.draw_native_editor()
            bottom.present()
            return
        if self.view or self.builder_hidden:
            if self.view == "menu":
                bottom.text("POCKET GAME STUDIO", 34, 27, 28, PINK, bold=True)
                builder = "Show builder" if self.builder_hidden else "Hide builder"
                self.draw_view_buttons({"resume": "Resume", "builder": builder,
                                        "stop_game": "End playtest", "exit": "Exit Pocket Game Studio",
                                        "manage_game": "Manage this game", "archive_shelf": "Archived games",
                                        "agent_settings": "Agent settings"}, ("resume",))
                bottom.text("Start or B returns  •  D-pad selects  •  A opens", 34, 693, 22, FOG)
            elif self.view in ("keyboard", "rename", "provider_token", "team_goal"):
                self.draw_keyboard()
            elif self.view in ("manage", "archive_confirm", "rollback_confirm"):
                self.draw_manage()
            elif self.view == "team":
                self.draw_team()
            elif self.view == "game_tests":
                board = self.team_board
                self.bottom.text("GAME TESTS", 34, 24, 28, PINK, bold=True)
                self.bottom.text(f"Build {board.version} · Page {board.test_page+1} of {max(1,(len(board.tests)+4)//5)}", 34, 94, 25, FOG)
                if board.test_status:
                    self.bottom.text(board.test_status,34,590,24,FOG,width=940)
                labels = {"back":"Back","tests_prev":"Previous","tests_next":"Next","tests_refresh":"Refresh"}
                labels.update({"test:"+row["job_id"]:board.test_label(row) for row in board.visible_tests})
                self.draw_view_buttons(labels)
            elif self.view in ("team_report","game_test_report"):
                board = self.team_board
                game_test = self.view=="game_test_report"
                title = (board.test_name(next((r for r in board.tests if r["job_id"]==board.test_id),{})).upper() if game_test else "SPECIALIST REPORT")
                self.bottom.text(title, 34, 24, 28, PINK, bold=True)
                page = board.test_report_page if game_test else board.report_page
                lines = board.test_lines(self.bottom) if game_test else board.report_lines(self.bottom)
                self.bottom.text(f"Page {page+1} of {max(1,(len(lines)+10)//11)}",34,85,22,FOG)
                for i, line in enumerate(lines[page*11:(page+1)*11]):
                    self.bottom.text(line, 34, 130 + i * 43, 25, IVORY)
                self.draw_view_buttons({"back":"Back","report_next":"Next page","report_prev":"Previous page","tests_refresh":"Refresh"})
            elif self.view in ("settings", "provider", "models", "provider_login"):
                self.draw_provider()
            elif self.view == "conversation":
                self.draw_conversation()
            elif self.view in ("games", "game"):
                self.draw_library()
            elif self.view == "activity":
                self.draw_activity()
            elif self.view in ("native_finish", "native_update"):
                self.draw_native_decision()
            else:
                bottom.text("PLAYTEST", 34, 27, 28, PINK, bold=True)
                if self.selected:
                    bottom.text(self.selected["game"]["title"], 34, 105, 42, bold=True)
                bottom.text("Start opens menu  •  Select shows the builder", 34, 679, 22, FOG, width=610)
                self.draw_view_buttons({"show_builder": "Show builder"})
            bottom.present()
            return
        if not self.mode and not (self.player or self.game):
            self.draw_home()
            bottom.present()
            return
        self.draw_backdrop(bottom)
        bottom.text(MODES[self.mode][0] if self.mode else "POCKET GAME STUDIO", 34, 24, 28, PINK, bold=True)
        bottom.rounded(PANEL, (34, 172, 956, 307))
        messages = self.conversation_turns
        if self.mode == "edit":
            messages = [turn for turn in messages if turn["created"] >= self.editing_since]
        welcome = "What should we change in this game?" if self.mode == "edit" else self.state.get("welcome")
        reply = messages[-1].get("reply") if messages else welcome
        job = self.activity_job
        working = job and job["status"] in ("queued", "working", "waiting")
        steps = job.get("activity", []) if working else []
        title = ("Work is queued" if job["status"] == "waiting" else "Working on your idea") if working else "Game partner" if self.mode else "Your game workshop"
        bottom.text(title, 56, 194, 22, PINK, bold=True)
        if working:
            words = "\n".join(steps[-4:]) or "Idea sent · Up next"
        elif not self.mode:
            words = "Make a game from your idea, or open My games to pick one to play."
        else:
            words = reply or "What should we make today?"
        lines = bottom.wrap(words, 29, 906)
        for row, line in enumerate(lines[:5]):
            bottom.text(line, 56, 239 + row * 37, 29)
        if len(lines) > 5:
            bottom.text("Read the rest in Conversation ↑", 56, 437, 21, FOG)
        play_label = "Back to studio" if self.player or self.game else "Play new build" if self.ready_version else "Play"
        labels = {"games": "My games", "activity": "Activity", "play": play_label,
                  "talk": "Talk & build", "build": "Make a game", "feedback": "Suggest a change",
                  "restart": "Restart game", "close_mode": "Done",
                  "conversation": "Conversation", "type": "Type  ›"}
        layout = self.action_layout()
        if self.mode:
            left = 352 if "type" in layout else 148 if "record" in layout else 34
            bottom.fill(PANEL, (left, 506, 990 - left, 88))
            bottom.text(self.status, left + 16, 531, 25, FOG, width=968 - left, bold=True)
        for action, (x, y, w, h) in layout.items():
            if action == self.studio_focus:
                bottom.rounded(IVORY, (x - 4, y - 4, w + 8, h + 8), 19)
            if action == "record":
                self.draw_microphone(x, y, w, h)
                continue
            accent = action == "play" or action == self.mode or (action == "build" and not self.mode)
            bottom.rounded(LIME if accent else PANEL, (x, y, w, h), 15)
            ink = BG if accent else (247, 242, 250)
            label = "Try sending again" if self.retry and action == self.mode else labels[action]
            bottom.text(label, x + 18, y + (h - 34) // 2, 25, ink, bold=True)
        if not self.mode:
            bottom.text(self.status, 34, 678, 21, FOG, width=820)
        play_hint = "B returns to game" if self.studio_focus else "L moves focus to studio"
        bottom.text(f"{play_hint}   •   Select hides builder   •   Start opens menu" if self.player or self.game
                    else "D-pad moves   •   A opens   •   Start opens menu", 34, 728, 19, FOG)
        bottom.present()

    def draw_home(self):
        screen = self.bottom
        self.draw_backdrop(screen)
        self.draw_arcade_mark(screen, 39, 33, LIME, 33)
        screen.text("Pocket Game Studio", 88, 21, 43, IVORY, bold=True)
        labels = {"games": "My games", "build": "Make a game", "play": "Play",
                  "conversation": "Conversation", "talk": "Talk & build", "feedback": "Give feedback",
                  "activity": "Activity"}
        for key, (x, y, w, h) in self.action_layout().items():
            screen.rounded((12, 17, 31), (x, y + 8, w, h), 22)
            if self.studio_focus == key:
                screen.rounded(IVORY, (x - 4, y - 4, w + 8, h + 8), 26)
            color = (141, 228, 201) if key == "games" else (251, 175, 143) if key == "build" else PANEL
            screen.rounded(color, (x, y, w, h), 22)
            if key in ("games", "build"):
                if key == "games":
                    for dx, dy, color in ((0,0,(28,82,83)),(41,0,(53,131,122)),(0,41,(53,131,122)),(41,41,(28,82,83))):
                        screen.rounded(color, (x + 35 + dx, y + 34 + dy, 34, 34), 8)
                else:
                    self.draw_arcade_mark(screen, x + 35, y + 33, (106, 57, 78), 70)
                    self.draw_arcade_mark(screen, x + 110, y + 21, (153, 70, 83), 28)
                screen.text(labels[key], x + 31, y + 137, 46, INK, bold=True)
            elif key == "play":
                build = next((item for item in self.builds if item["version"] == self.ready_version), self.selected)
                if build:
                    self.draw_cover_art(screen, build, (x + 12, y + 11, 187, h - 22))
                    name = self.project_title(build)
                    screen.text(name, x + 225, y + 32, 31, IVORY, width=550, bold=True)
                screen.text("Play  ›", x + w - 145, y + 41, 33, LIME, bold=True)
            else:
                screen.text(labels[key], x + 19, y + (h - 38) // 2, 27, IVORY, bold=True)
        job = self.activity_job
        if job and job["status"] in ("queued", "working", "waiting"):
            current = (job.get("activity") or ["Idea sent · Up next"])[-1]
            screen.text(current, 34, 664, 22, LIME, width=900)
        screen.text("D-pad moves   ·   A opens   ·   Start opens menu", 34, 714, 22, FOG)

    def draw_library(self):
        bottom = self.bottom
        self.draw_backdrop(bottom)
        bottom.text("Archived games" if self.library_archive else "My games", 42, 19, 49, IVORY, bold=True)
        if self.view == "games":
            labels = {"back": "Back", "games_newer": "‹  Previous", "games_older": "More games  ›"}
            for action, (x, y, w, h) in self.action_layout().items():
                if not action.startswith("game:"):
                    continue
                lineage = int(action.split(":")[1])
                versions = self.projects[lineage]
                bottom.rounded((13, 17, 33), (x, y + 7, w, h), 20)
                if action == self.studio_focus:
                    bottom.rounded(IVORY, (x - 4, y - 4, w + 8, h + 8), 23)
                bottom.rounded(PANEL, (x, y, w, h), 20)
                title = self.project_title(versions[0])
                self.draw_cover_art(bottom, versions[0], (x + 12, y + 12, w - 24, 119))
                title_lines = bottom.wrap(title, 25, w - 34, bold=True)
                for row, line in enumerate(title_lines[:2]):
                    bottom.text(line + ("…" if row == 1 and len(title_lines) > 2 else ""),
                                x + 17, y + 145 + row * 31, 25, bold=True)
                count = len(versions)
                bottom.text(f"{count} " + ("build" if count == 1 else "builds"), x + 17, y + 211, 19, FOG)
            self.draw_view_buttons(labels, only=set(labels))
            if not self.library_lineages:
                bottom.text("No archived games." if self.library_archive else "Your games will appear here.",
                            34, 140, 32, FOG)
            if self.project_status:
                bottom.text(self.project_status, 34, 635, 22, FOG)
            bottom.text("A opens   ·   B goes back", 34, 738, 19, FOG)
            return
        build = self.library_build
        if not build:
            self.draw_view_buttons({"back": "My games"})
            return
        bottom.fill(PANEL, (34, 112, 956, 400))
        title = self.project_title(build)
        title_lines = bottom.wrap(title, 43, 890)
        for row, line in enumerate(title_lines[:2]):
            bottom.text(line, 56, 142 + row * 51, 43, bold=True)
        version = build["version"]
        latest = self.projects[build["lineage"]][0]["version"]
        bottom.text(f"Build {version}" + (" · Latest" if version == latest else ""), 56, 256, 23, PINK, bold=True)
        for row, line in enumerate(bottom.wrap(build["game"]["tagline"], 29, 890)[:3]):
            bottom.text(line, 56, 293 + row * 36, 29)
        notes = bottom.wrap(build["note"], 23, 860)
        for row, line in enumerate(notes[:3]):
            bottom.text(line + ("…" if row == 2 and len(notes) > 3 else ""), 56, 407 + row * 30, 23, FOG)
        if self.project_status:
            bottom.text(self.project_status, 56, 476, 20, PINK)
        self.draw_view_buttons({"back": "Back", "older_build": "‹  Older build", "newer_build": "Newer build  ›",
                                "play_only": "Play only", "edit_game": "Edit with agent", "review_build": "Review build"}, ("play_only",))

    def draw_provider(self):
        bottom = self.bottom
        title = "AGENT SETTINGS" if self.view == "settings" else "CHOOSE A MODEL" if self.view == "models" else providers.LABELS[self.provider_choice]
        bottom.text(title, 34, 25, 28, PINK, bold=True)
        labels = {"back": "Back", "chatgpt_login": "Connect Codex", "copilot_token": "Enter GitHub token",
                  "choose_model": "Try again" if self.provider_model_error else "Choose a model",
                  "model_newer": "‹  Previous", "model_older": "More models  ›"}
        if self.view == "settings":
            active = self.provider_profile.get("active", "")
            model = self.provider_profile.get("model")
            if model:
                bottom.text(f"In use  ·  {providers.LABELS.get(active, active)}", 34, 125, 33, bold=True)
                bottom.text(model, 34, 177, 26, FOG)
            for provider, name in providers.LABELS.items():
                labels[f"provider:{provider}"] = name
        elif self.view == "provider":
            if self.provider_model_error:
                text = self.provider_status
            elif self.provider_choice == "chatgpt":
                text = ("Choose the model you want to use with your ChatGPT plan."
                        if self.provider_profile.get("chatgpt") else
                        "Sign in to Codex using a code on your phone or computer.")
            elif self.provider_choice == "copilot":
                text = ("Add a fine-grained GitHub token with the Copilot Requests permission. "
                        "Create it in GitHub Settings under Developer settings.")
                if not self.provider_profile.get("copilot_installed"):
                    text = "The Copilot SDK is not installed on this handheld."
            else:
                text = "Use the OpenAI API profile already configured on this handheld."
            bottom.text(text, 34, 126, 28, width=940)
        elif self.view == "models":
            for key in self.action_layout():
                if key.startswith("model:"):
                    _, name, requires_model_opt_in = self.provider_models[int(key.split(":")[1])]
                    labels[key] = name[:52] + (" *" if requires_model_opt_in else "")
            if any(model[2] for model in self.provider_models) and not self.provider_status:
                bottom.text("* Listed by your provider. Unverified by this runtime.", 34, 624, 23, FOG, width=950)
        if self.provider_status and not (self.view == "provider" and self.provider_model_error):
            bottom.text(self.provider_status, 34, 690 if self.view == "settings" else 610, 24, FOG, width=950)
        self.draw_view_buttons(labels)


    def draw_team(self):
        board = self.team_board
        self.bottom.text("DEVELOPMENT TEAM", 34, 24, 28, PINK, bold=True)
        self.bottom.text(self.project_title(self.library_build), 34, 104, 35, IVORY, bold=True, width=940)
        self.bottom.text(f"Build {board.version}", 34, 158, 25, FOG)
        task = board.task
        if task:
            self.bottom.text(f"{task['role'].title()} · {task['state']}", 40, 350, 26, PINK, bold=True, width=615)
            lines = self.bottom.wrap(task["goal"], 25, 935)[:2]
            lines += self.bottom.wrap(task["result"] or task["activity"], 25, 935)[:3]
            for i, line in enumerate(lines):
                self.bottom.text(line, 40, 423 + i * 34, 25, IVORY)
        if board.status:
            self.bottom.text(board.status, 40, 594, 24, FOG, width=935)
        self.draw_view_buttons({"back": "Back", "team_role": "Role · " + board.role.title(), "new_goal": "Assign a goal", "game_tests": "Game tests",
                                "team_prev": "Previous", "team_next": "Next", "team_stop": "Stop task", "team_report": "Read report"}, ("new_goal",))

    def draw_manage(self):
        build = self.library_build
        self.bottom.text({"archive_confirm":"ARCHIVE GAME?", "rollback_confirm":"RESTORE THIS BUILD?"}.get(self.view,"MANAGE GAME"),
                         34, 25, 28, PINK, bold=True)
        if build:
            self.bottom.text(self.project_title(build), 34, 111, 37, width=945, bold=True)
        if self.view == "archive_confirm":
            self.bottom.text("You can restore this game with all its builds and conversations.",
                             34, 230, 28, width=900)
        if self.view == "rollback_confirm" and build:
            self.bottom.text(f"Make build {build['version']} the one that opens from My games?", 34, 230, 28, width=940)
            self.bottom.text("Your saves and newer builds stay available.", 34, 306, 25, FOG, width=940)
        if self.project_status:
            self.bottom.text(self.project_status, 34, 585, 22, FOG)
        self.draw_view_buttons({"back": "Back", "rename_game": "Rename", "archive_game": "Archive game",
                                "restore_game": "Restore to My games", "development_team": "Development team",
                                "restore_build": "Restore build" if self.view == "rollback_confirm" else "Make this build current"})

    def draw_activity(self):
        self.action_layout()  # Clamp the page before drawing after a live update.
        bottom = self.bottom
        bottom.text("ACTIVITY", 34, 25, 28, PINK, bold=True)
        bottom.fill(PANEL, (34, 98, 956, 526))
        title = self.project_title(self.selected) if self.selected else "Your project"
        bottom.text(title, 58, 122, 30, IVORY, bold=True, width=900)
        if getattr(self, "activity_origin", None):
            job = self.activity_job or {}
            version = job.get("target_version", job.get("version"))
            label = f"Saved note · Build {version}" if version is not None else "Saved conversation note"
            bottom.text(label, 58, 170, 24, LIME)
        elif self.native_handoff.editor_open:
            bottom.text(session_label(self.native_handoff.last_status, self.version), 58, 170, 24, LIME)
        first = self.activity_page * 12
        for row, line in enumerate(self.native_activity_lines()[first:first + 12]):
            bottom.text(line, 58, 221 + row * 31, 25, IVORY if row else LIME)
        self.draw_view_buttons({"back": "Back", "activity_details": "Summary" if self.activity_details else "Details",
                                "activity_back": "Previous", "activity_next": "More"})

    def draw_native_decision(self):
        self.action_layout()
        screen = self.bottom
        self.draw_backdrop(screen)
        if self.view == "native_finish":
            screen.text("Finish this playtest?", 34, 34, 38, IVORY, bold=True)
            paragraphs = ["This closes the game. Next time, you start from your last saved checkpoint. Your note and screenshot stay with the original build."]
            if self.pending and self.pending[0] == "sending":
                paragraphs.append("Your note is still sending. We’ll keep its reply here.")
            if self.native_confirm_context.get("review_version"):
                paragraphs.append("Next, review the update in My games. Choose Play to start it.")
            lines = [line for text in paragraphs for line in screen.wrap(text, 28, 920)]
            for row, line in enumerate(lines):
                screen.text(line, 44, 136 + row * 36, 28, FOG)
            self.draw_view_buttons({"back": "Not now", "native_finish_confirm": "Finish playtest"})
        else:
            library_review = getattr(self, "native_review_origin", "maker") == "library"
            screen.text("Build details" if library_review else "Review update", 34, 34, 38, IVORY, bold=True)
            subtitle = f"Build {self.native_review_version}" if library_review else f"Playing build {self.version} · Review build {self.native_review_version}"
            screen.text(subtitle, 34, 101, 27, LIME)
            screen.text("Builder’s checks" if self.native_review_section == "checks" else "What changed", 34, 159, 27, IVORY, bold=True)
            first = self.native_review_page * 8
            for row, line in enumerate(self.native_review_lines()[first:first + 8]):
                screen.text(line, 44, 211 + row * 34, 25, IVORY)
            self.draw_view_buttons({"back": "Back to My games" if library_review else "Keep current game", "native_update_finish": "Finish & review build",
                                    "native_review_back": "Previous", "native_review_next": "More",
                                    "native_review_section": "What changed" if self.native_review_section == "checks" else "Builder’s checks"})

    def draw_native_editor(self):
        screen = self.bottom
        self.draw_backdrop(screen)
        screen.text("PLAY & CREATE", 34, 30, 28, PINK, bold=True)
        screen.text(session_label(self.native_handoff.last_status, self.version), 34, 99, 24, LIME)
        title = self.project_title(self.selected) if self.selected else "Native playtest"
        screen.text(title, 34, 137, 34, IVORY, bold=True, width=940)
        screen.rounded(PANEL, (34, 193, 956, 247), 20)
        jobs = self.native_project_jobs()
        active = work_message(jobs, title, self.native_handoff.session_id)
        message = self.status
        if active and not self.pending and not self.retry and not getattr(self, "native_finish_context", None):
            message = active
        for index, line in enumerate(screen.wrap(message, 24, 900)[:3]):
            screen.text(line, 58, 211 + index * 29, 24, LIME)
        turns = self.conversation_turns
        latest = turns[-1] if turns else None
        context = getattr(self, "native_draft_context", None)
        if self.transcript and context and context.get("version") != self.version and context.get("version"):
            reply = f"Your unsent note is for build {context['version']}. Edit note keeps its original game moment attached."
        elif any(entry.get("state") == "waiting_resources" for entry in jobs):
            reply = "You can keep playing. Choose Finish playtest when you’re ready. Activity explains what happens next."
        elif latest and latest.get("status") in ("queued", "working", "waiting"):
            reply = (latest.get("activity") or ["Your game partner is reviewing this playtest."])[-1]
        elif latest and latest.get("status") == "failed":
            reply = ("Your note: " + latest["text"] if latest.get("text") and message == failed_note_message(latest)
                     else failed_note_message(latest))
        elif latest and latest.get("reply"):
            reply = latest["reply"]
        else:
            reply = "Describe this moment. The saved screenshot and game state can help us investigate. Open Activity to follow the work."
        preview = screen.wrap(reply, 25, 900)
        for index, line in enumerate(preview[:3]):
            if index == 2 and len(preview) > 3:
                line = line[:-3] + "…"
            screen.text(line, 58, 322 + index * 31, 25, IVORY)
        layout = self.action_layout()
        self.draw_view_buttons({"native_resume": self.native_return_label, "type": "Edit note" if self.transcript else "Type a note",
                                "conversation": "Conversation", "activity": "Activity", "native_finish": "Finish playtest",
                                "native_update": "Review update", "native_capture": "Saving…" if self.native_capture_task else
                                    "Paused view saved" if self.native_evidence and self.native_evidence.get("reused_capture") else "Save screenshot"},
                               only=set(layout) - {"record"})
        if "record" in layout:
            x, y, width, height = layout["record"]
            if self.studio_focus == "record":
                screen.rounded(IVORY, (x - 4, y - 4, width + 8, height + 8), 19)
            screen.rounded(PANEL, (x, y, width, height), 15)
            self.draw_microphone(x + 12, y + 6, 58, 62)
            screen.text("Stop and send" if self.capture else "Add voice" if self.transcript else "Say a note", x + 95, y + 21, 26, IVORY, bold=True)
        context = getattr(self, "native_draft_context", None)
        note = (f"Unsent note · Build {context['version']}" + (" · original captured moment" if context.get("evidence_id") else "")) if self.transcript and context and context.get("version") else "Screenshots available · Clips are not available in this build"
        screen.text(note, 34, 741, 20, FOG, width=950)

    def draw_view_buttons(self, labels, highlighted=(), only=None):
        for action, (x, y, w, h) in self.action_layout().items():
            if only is not None and action not in only:
                continue
            if action == self.studio_focus:
                self.bottom.rounded(IVORY, (x - 4, y - 4, w + 8, h + 8), 19)
            accent = action in highlighted
            self.bottom.rounded(LIME if accent else PANEL, (x, y, w, h), 15)
            label = labels.get(action, action.removeprefix("char:"))
            left = x + (w - self.bottom.text_width(label, 25, True)) // 2
            self.bottom.text(label, left, y + (h - 32) // 2, 25, BG if accent else FOG, bold=True)


    def draw_keyboard(self):
        renaming = self.view == "rename"
        secret = self.view == "provider_token"
        self.bottom.text("GITHUB TOKEN" if secret else "RENAME GAME" if renaming else "ASSIGN A GOAL" if self.view == "team_goal" else "TYPE YOUR MESSAGE", 34, 25, 28, PINK, bold=True)
        self.bottom.fill(PANEL, (34, 91, 956, 260))
        self.bottom.text("PRIVATE TOKEN" if secret else "GAME NAME" if renaming else self.team_board.role.title() if self.view == "team_goal" else MODES[self.mode][0], 56, 112, 20, PINK, bold=True)
        pages, index = self.draft_pages()
        if self.keyboard_text:
            for row, line in enumerate(pages[index]):
                self.bottom.text(line, 56, 151 + row * 33, 27)
        else:
            self.bottom.text("Type or paste the GitHub token." if secret else "What would you like to say?", 56, 151, 27, FOG)
        counter = self.provider_status if secret else self.project_status if renaming and self.project_status else f"{len(self.keyboard_text)} / {48 if renaming else 6000 if self.view == 'team_goal' else DRAFT_LIMIT}"
        if len(pages) > 1:
            counter += f"   •   Page {index + 1} of {len(pages)}"
        self.bottom.text(counter, 56, 298, 19, FOG)
        labels = {"back": "Back", "symbols": "ABC" if self.symbols else "123 ?",
                  "char: ": "Space", "shift": "Shift", "erase": "Erase", "send": "Save" if renaming or secret else "Send",
                  "draft_back": "‹", "draft_next": "›", "clear_name": "Clear"}
        self.draw_view_buttons(labels, ("send", "shift") if self.shift else ("send",))

    def draw_conversation(self):
        messages, index, speaker, pages = self.reader()
        self.bottom.text("CONVERSATION", 34, 25, 28, PINK, bold=True)
        self.bottom.fill(PANEL, (34, 91, 956, 551))
        self.bottom.text(speaker, 56, 113, 22, PINK, bold=True)
        page = min(self.reader_page, len(pages) - 1)
        for row, line in enumerate(pages[page]):
            self.bottom.text(line, 56, 150 + row * 34, 29)
        position = f"Message {index + 1} of {len(messages)}"
        if len(pages) > 1:
            position += f"   •   Page {page + 1} of {len(pages)}"
        self.bottom.text(position, 306, 692, 23, FOG)
        self.draw_view_buttons({"back": "Back", "read_details": "Details", "read_back": "‹  Previous", "read_next": "Next  ›"})

    def draw_microphone(self, x, y, width, height):
        center_x = x + width // 2
        center_y = y + height // 2
        ink = (247, 242, 250)
        self.bottom.fill((114, 36, 74) if self.capture else PANEL, (x, y, width, height))
        if self.capture:
            self.bottom.fill(ink, (center_x - 14, center_y - 14, 28, 28))
            return
        strokes = (
            (-7, -22, 14, 27), (-5, -24, 10, 31),
            (-15, -8, 3, 13), (12, -8, 3, 13),
            (-12, 5, 3, 5), (9, 5, 3, 5), (-9, 10, 18, 3),
            (-1, 13, 3, 8), (-8, 21, 16, 3),
        )
        for offset_x, offset_y, w, h in strokes:
            self.bottom.fill(ink, (center_x + offset_x, center_y + offset_y, w, h))

    def run(self):
        last_frame = time.monotonic()
        try:
            while self.running:
                active = self.game is not None and not self.game.result and self.view != "menu"
                event = sdl.event(12 if self.player else 20)
                while event:
                    self.handle(event)
                    event = sdl.event(0)
                if not self.native_handoff.active or self.native_handoff.editor_open and not self.native_inputs_released:
                    was_visible = self.screen_visible
                    samples = [(self.panel_touch.tap_serial, point) for point in self.panel_touch.taps()]
                    self.sync_touch_activity()
                    for point in self.touch_wake_gate.filter(self.panel_touch, samples, was_visible=was_visible):
                        self.touch(*point)
                now = time.monotonic()
                self.update(now)
                visible = self.screen_guard.tick(now)
                self.screen_input = False
                if visible and not self.screen_visible:
                    self.dirty = True
                self.screen_visible = visible
                if self.player and self.player.poll() is None:
                    if not visible and not self.screen_browser_paused:
                        os.killpg(self.player.pid, signal.SIGSTOP)
                        self.screen_browser_paused = True
                    elif visible and self.screen_browser_paused:
                        os.killpg(self.player.pid, signal.SIGCONT)
                        self.screen_browser_paused = False
                if not self.screen_guard.render_allowed(now):
                    continue
                if active and self.game and self.view != "menu" and now - last_frame >= 1 / 30 and not self.top.resources_released:
                    dx, dy = self.movement()
                    if (dx or dy) and "move" not in self.buttons:
                        self.buttons.add("move")
                        print("Game movement received", round(dx, 2), round(dy, 2), flush=True)
                    self.game.advance(min(now - last_frame, .06), dx, dy)
                    self.draw_top()
                    last_frame = now
                elif self.dirty and not self.player and not self.native_handoff.playing and self.top is not self.bottom and not self.top.resources_released:
                    self.draw_top()
                    last_frame = now
                if self.dirty and not self.bottom.resources_released and (not self.native_handoff.playing or self.native_handoff.editor_open):
                    if (self.view or not (self.player or self.game)) and self.studio_focus not in self.action_layout():
                        self.studio_focus = self.default_focus()
                    self.draw_bottom()
                    self.dirty = False
        finally:
            self.screen_guard.close()
            if self.native_handoff.editor_open or self.native_handoff.editor_closing:
                if not self.native_inputs_released:
                    self.release_native_inputs()
                with suppress(OSError, RuntimeError):
                    api(self.base, "play-session", {"action": "editor/close", "session_id": self.native_handoff.session_id, "arguments": {}})
            if self.native_handoff.launch_id:
                with suppress(OSError, RuntimeError):
                    api(self.base, "play-session", {"action": "cancel_launch", "launch_id": self.native_handoff.launch_id})
            if self.player:
                self.close_player()
            self.browser_profile.cleanup()
            if self.capture:
                self.discard_audio.set()
                self.stop_recording()
            self.pool.shutdown(wait=False, cancel_futures=True)
            if self.native_input_restore is not None:
                self.native_input_restore.release()
            self.game_inputs.close()
            self.panel_touch.close()
            self.bottom.close()
            self.top.close()


@contextmanager
def enabled_digitizer():
    # The stock launcher lets individual apps gate the physical touch panel.
    # Set it before opening evdev so a controller-only app cannot leave it off.
    control = Path("/sys/class/anbernic_misc/tpctrl")
    try:
        previous = control.read_text().strip()
    except FileNotFoundError:
        previous = None
    if previous == "1":
        control.write_text("0\n")
    try:
        yield
    finally:
        if previous == "1" and control.read_text().strip() == "0":
            control.write_text("1\n")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--studio", default="http://127.0.0.1:17652")
    parser.add_argument("--draft-file", type=Path)
    parser.add_argument("--attach-session")
    parser.add_argument("--qa-screen-seconds", type=float, default=0)
    arguments = parser.parse_args()
    attach_status = initial_evidence = None
    if arguments.attach_session:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                status = api(arguments.studio, "play-session")
                if status.get("session_id") != arguments.attach_session:
                    raise RuntimeError("The requested play session has changed.")
                if status.get("editor_open") and status.get("input_owner") == "editor":
                    attach_status = status
                    break
            except OSError:
                pass
            time.sleep(.15)
        if attach_status is None:
            raise SystemExit("The game did not hand its controls to the editor.")
        with suppress(OSError, RuntimeError, ValueError, KeyError):
            initial_evidence = api(arguments.studio, "play-session", {"action": "capture",
                "session_id": arguments.attach_session, "version": int(attach_status["build_id"]),
                "arguments": {}, "id": str(uuid4())})
        if arguments.draft_file is None:
            arguments.draft_file = Path(os.environ.get("POCKET_PLAY_SOCKET", "/mnt/pocket-game-studio/data/run/play-session.sock")).parent / ("feedback-" + arguments.attach_session)
    with enabled_digitizer():
        sdl.initialize()
        try:
            app = Arcade(arguments.studio, arguments.draft_file, attach_status, initial_evidence, arguments.qa_screen_seconds)
            signal.signal(signal.SIGTERM, lambda *_: setattr(app, "running", False))
            app.run()
        finally:
            sdl.font_quit()
            sdl.Quit()


if __name__ == "__main__":
    main()
