"""Passive lower-screen maker: network work never owns game input or rendering."""
from concurrent.futures import Future
import json
import queue
import threading
from urllib.request import Request, urlopen
from uuid import uuid4

LAYOUT = {"speak": (34, 442, 294, 96), "type": (365, 442, 294, 96),
          "edit": (696, 442, 294, 96), "capture": (34, 575, 956, 86)}

def failed_note_message(item):
    """Presentation only: a persisted failure is not a judgment on the idea."""
    if item.get("status") != "failed":
        return ""
    return "Your note is saved. This change couldn’t finish. Open Activity → Details to see why."



class _Worker:
    """Two bounded requests; an unavailable Studio cannot hold game exit open."""
    def __init__(self):
        self.queue = queue.Queue(maxsize=2)
        self.closed = threading.Event()
        threading.Thread(target=self.run, name="maker-panel", daemon=True).start()

    def submit(self, function, *args):
        future = Future()
        if self.closed.is_set():
            future.set_exception(RuntimeError("The maker panel closed"))
            return future
        try:
            self.queue.put_nowait((future, function, args))
        except queue.Full:
            future.set_exception(RuntimeError("The maker panel is busy"))
        return future

    def run(self):
        while not self.closed.is_set():
            try:
                future, function, args = self.queue.get(timeout=.2)
            except queue.Empty:
                continue
            try:
                if future.set_running_or_notify_cancel():
                    try: future.set_result(function(*args))
                    except Exception as error: future.set_exception(error)
            finally:
                self.queue.task_done()

    def close(self):
        self.closed.set()
        while True:
            try:
                future, _, _ = self.queue.get_nowait()
                future.cancel()
                self.queue.task_done()
            except queue.Empty:
                return


def request(base, route, body=None):
    data = None if body is None else json.dumps(body).encode()
    query = Request(base.rstrip("/") + "/api/" + route, data=data,
                    headers={"Origin": base, "Content-Type": "application/json"})
    with urlopen(query, timeout=12 if body else 3) as response:
        payload = response.read(2_000_001)
    if len(payload) > 2_000_000:
        raise ValueError("Studio response was too large")
    return json.loads(payload)


def hit_test(x, y):
    return next((name for name, (left, top, width, height) in LAYOUT.items()
                 if left <= x < left + width and top <= y < top + height), None)


class MakerPanel:
    def __init__(self, base, identity, *, api=request, pool=None):
        self.base, self.identity, self.api = base, dict(identity), api
        self.pool = pool or _Worker()
        self.owns_pool = pool is None
        self.task = self.capture_task = None
        self.next_poll = 0
        self.title = "Your game"
        self.activity = "Connecting to your game partner…"
        self.notice = ""
        self.receipt = None
        self.closed = False
        try:
            self.version = int(identity["build_id"])
        except (KeyError, TypeError, ValueError):
            self.version = None

    def update(self, now, *, active):
        changed = False
        if self.closed:
            return False
        if self.task and self.task.done():
            task, self.task = self.task, None
            try:
                state = task.result()
                build = next((x for x in state.get("builds", []) if x.get("version") == self.version
                              and x.get("game", {}).get("project_id") == self.identity["project_id"]), None)
                if not build:
                    raise ValueError("This running build is not in My games.")
                self.title = state.get("projects", {}).get(str(build["lineage"]), {}).get("name") or build["game"].get("title", "Your game")
                turns = [x for x in state.get("turns", []) if x.get("native_project_id") == self.identity["project_id"]
                         or x.get("target_version") == self.version]
                latest = turns[-1] if turns else None
                jobs = [x for x in state.get("native_jobs", []) if x.get("project_id") == self.identity["project_id"]
                        and x.get("state") in {"queued", "waiting_resources", "starting", "running", "cancelling"}]
                if jobs:
                    self.activity = jobs[-1].get("message") or "Work is queued for this game."
                elif latest and latest.get("status") in {"queued", "working", "waiting"}:
                    self.activity = (latest.get("activity") or ["Your game partner is working…"])[-1]
                elif latest and latest.get("status") == "failed":
                    self.activity = failed_note_message(latest).replace("Open Activity", "Open maker, then Activity")
                elif latest and latest.get("reply"):
                    self.activity = latest["reply"]
                else:
                    self.activity = "Keep exploring. When you have an idea, pause here to talk or type."
            except Exception as error:
                # A failed refresh is visibly unavailable, never a fabricated idle/ready state.
                self.activity = "Game partner unavailable. Open the maker to reconnect."
                self.notice = str(error)[:160]
            changed = True
        if self.capture_task and self.capture_task.done():
            task, self.capture_task = self.capture_task, None
            try:
                value = task.result()
                if (value.get("session_id") != self.identity["session_id"] or value.get("version") != self.version
                        or value.get("project_id") != self.identity["project_id"]):
                    raise ValueError("The game changed before the screenshot was saved.")
                if value.get("reused_capture"):
                    raise ValueError("The game is frozen. Open the maker to use its earlier paused view.")
                self.receipt = value
                self.notice = "Screenshot saved with this build and game state. Keep playing."
            except Exception as error:
                self.notice = "Screenshot unavailable: " + str(error)[:150]
            changed = True
        if active and not self.task and not self.capture_task and now >= self.next_poll:
            self.task = self.pool.submit(self.api, self.base, "state")
            self.next_poll = now + 4
        return changed

    def capture(self):
        if self.closed or self.capture_task:
            return False
        if self.version is None:
            self.notice = "Add this native build to My games before saving feedback."
            return False
        self.notice = "Saving this moment… You can keep playing."
        self.capture_task = self.pool.submit(self.api, self.base, "play-session",
            {"action": "capture", "session_id": self.identity["session_id"], "version": self.version,
             "arguments": {}, "id": str(uuid4())})
        return True

    def close(self):
        self.closed = True
        for task in (self.task, self.capture_task):
            if task:
                task.cancel()
        if self.owns_pool:
            self.pool.close()

    def draw(self, screen, *, ready, paused=False):
        screen.fill((9, 23, 29))
        screen.text("POCKET ARCADE", 34, 30, 25, (124, 226, 207), bold=True)
        screen.text(self.title, 34, 88, 38, (239, 246, 235), width=950, bold=True)
        screen.text("Game above · maker here" if ready else "Opening your game…", 34, 144, 23, (157, 184, 187))
        screen.rounded((20, 45, 50), (34, 199, 956, 206), 20)
        for index, line in enumerate(screen.wrap(self.activity, 25, 900)[:5]):
            screen.text(line, 58, 222 + index * 31, 25, (236, 244, 238))
        labels = {"speak": "Speak", "type": "Type", "edit": "Open maker",
                  "capture": "Saving screenshot…" if self.capture_task else "Save this moment"}
        for name, rectangle in LAYOUT.items():
            x, y, w, h = rectangle
            screen.rounded((34, 66, 69), rectangle, 18)
            if name == "speak":
                # A microphone pictogram, never the old unexplained record dot.
                screen.rounded((163, 238, 212), (x+25, y+23, 19, 30), 9)
                screen.fill((163, 238, 212), (x+32, y+52, 5, 18))
                screen.fill((163, 238, 212), (x+23, y+68, 23, 4))
            screen.text(labels[name], x+(66 if name == "speak" else 25), y+29, 26, (241, 246, 237), bold=True, width=w-50)
        note = self.notice or "Speak, Type or Open maker pauses play. Select opens the map; Start opens settings."
        for index, line in enumerate(screen.wrap(note, 21, 950)[:3]):
            screen.text(line, 34, 690+index*25, 21, (170, 194, 194))


def editor_return_label(status):
    if status.get("editor_returns_paused"):
        return "Back to paused game"
    state = status.get("state")
    meta = state if isinstance(state, dict) else state[18] if isinstance(state, list) and len(state) > 18 else {}
    menu = meta.get("menu", {}) if isinstance(meta, dict) else {}
    if menu.get("visible") or menu.get("maker_suspended"):
        return "Back to pause menu"
    return "Continue playing"
