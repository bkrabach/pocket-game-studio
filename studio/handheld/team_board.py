"""Controller-facing specialist tasks for one selected library build."""

from datetime import datetime
from uuid import uuid4


SUITE_NAMES = {"logic": "Game logic", "motion": "Character motion", "motion_viewport": "Rendered character motion", "campaign": "Campaign", "route": "Campaign"}
SOURCE_NAMES = {
    "working": "Working copy",
    "published": "Library build",
    "installed_candidate": "Reviewed candidate",
}
STAGES = (
    "Opening",
    "Checkpoint",
    "Return route",
    "Encounter approach",
    "Encounter and finish",
)
OUTCOMES = {"pass": "Passed", "fail": "Failed", "measurement": "Measured", "unverified": "Unverified"}


def readable(text):
    return str(text).replace("_", " ").strip()


def fields(value, label=""):
    """Preserve nested case and stage measurements while keeping them readable on a narrow screen."""
    if isinstance(value, dict):
        for key, child in value.items():
            name = (label + " · " if label else "") + readable(key)
            yield from fields(child, name)
    elif isinstance(value, list):
        for i, child in enumerate(value, 1):
            yield from fields(child, label + " " + str(i))
    elif value is not None:
        yield (label + " · " if label else "") + (
            ("yes" if value else "no") if isinstance(value, bool) else readable(value)
        )


def test_sections(test):
    saved = test.get("report")
    partial = (test.get("partial_report") or {}).get("report")
    report = saved if isinstance(saved, dict) else partial if isinstance(partial, dict) else {}
    source = test.get("source")
    yield (
        SOURCE_NAMES.get(source, "Game source unrecorded")
        + (" · build " if source == "published" else " · based on build ")
        + str(test["version"])
    )
    host = (test.get("provenance", {}).get("execution_origin") or {}).get("host")
    device = (
        "RG DS Plus"
        if host == "rg_ds_plus" or (not host and test.get("origin") == "handheld")
        else ("Studio host" if host == "local_studio" else host or "Execution device unrecorded")
    )
    mode = {"headless": "simulation without a display", "protected_viewport": "protected game viewport"}.get(
        report.get("mode"), report.get("mode")
    )
    yield device + (" · " + mode if mode else "")
    outcome = readable(report.get("state") or test.get("state") or "Unknown").capitalize()
    yield ("In progress · provisional results" if partial and not saved else outcome)
    if report.get("error") or test.get("stop_code") or not report:
        yield str(report.get("error") or test.get("reason") or "Waiting for a test report.")
    if report.get("suite", test.get("suite")) == "motion" and report.get("mode") == "headless":
        yield "Pose and gait study from the game's artwork."
    if report.get("visual_review_required"):
        yield "Visual review requested."
    rows = report.get("cases")
    if isinstance(rows, list):
        rows = [r for r in rows if isinstance(r, dict)]
        counts = [
            str(n) + " " + text.lower()
            for code, text in OUTCOMES.items()
            if (n := sum(r.get("outcome") == code for r in rows))
        ]
        yield str(len(rows)) + " checks" + (" · " + " · ".join(counts) if counts else "")
        for row in sorted(rows, key=lambda r: r.get("outcome") in {"pass", "measurement"}):
            yield OUTCOMES.get(row.get("outcome"), "Outcome unknown") + " · " + readable(row.get("case", "Check"))
            yield from fields(row.get("details"))
    stages = [s for s in (report.get("stages") or []) if isinstance(s, dict)]
    for stage in stages:
        n = stage.get("stage")
        label = STAGES[n] if type(n) is int and 0 <= n < len(STAGES) else "Stage " + str(n)
        outcome = {True: "Passed", False: "Failed"}.get(stage.get("passed"), "Incomplete")
        yield label + " · " + outcome
        for key, value in stage.items():
            if key not in {"stage", "passed"}:
                yield from fields(value, readable(key))
    current = report.get("current_stage")
    if type(current) is int and 0 <= current < len(STAGES) and not any(s.get("stage") == current for s in stages):
        yield STAGES[current] + " · awaiting stage result"
    if test.get("content_id"):
        yield "Source snapshot"
        yield test["content_id"]


class TeamBoard:
    def __init__(self, version, submit):
        self.version, self.submit = version, submit
        self.role, self.goal = "playtester", ""
        self.roles, self.tasks = [], []
        self.selected = self.request = self.request_key = None
        self.tests = []
        self.test_page = self.test_report_page = 0
        self.test_id = self.test_request = self.test_report = None
        self.test_status = ""
        self.test_wrap = None
        self.refresh_at = 0
        self.report = None
        self.report_page = 0
        self.status = "Opening team…"

    @property
    def task(self):
        return next((row for row in self.tasks if row["id"] == self.selected), None)

    def cycle_role(self):
        if self.roles:
            self.role = self.roles[(self.roles.index(self.role) + 1) % len(self.roles)]

    def navigate(self, direction):
        if self.tasks:
            ids = [row["id"] for row in self.tasks]
            self.selected = ids[(ids.index(self.selected) + direction) % len(ids)]
            self.report = None

    def open_report(self):
        if not self.task:
            return
        self.report, self.report_page = None, 0
        self.status = "Reading report…"
        self.request = "report", self.submit("team/" + self.selected, None)

    def report_lines(self, screen):
        if not self.report:
            return screen.wrap(self.status, 25, 925)
        task = self.report
        parts = [task["goal"], task["result"] or task["activity"]]
        parts.extend(note["summary"] for note in task["observations"])
        return [line for part in parts for line in screen.wrap(part, 25, 925)]

    @property
    def visible_tests(self):
        return self.tests[self.test_page * 5 : (self.test_page + 1) * 5]

    @staticmethod
    def test_name(test):
        return SUITE_NAMES.get(test.get("suite"), "Game test")

    def test_label(self, test):
        state = readable(test.get("report_state") or test.get("state") or "unknown").capitalize()
        source = SOURCE_NAMES.get(test.get("source"), "Unknown source")
        created = test.get("created")
        stamp = datetime.fromtimestamp(created).strftime("%b %d %H:%M") if isinstance(created, (int, float)) else ""
        return " · ".join(filter(None, (self.test_name(test), source, state, stamp)))

    def open_tests(self):
        if self.test_request and self.test_request[0] is None and not self.test_request[1].done():
            return
        self.test_status = "Checking for game tests…"
        self.test_request = (None, self.submit("device-checks?version=" + str(self.version), None))

    def open_test(self, identity, refresh=False):
        if not any(row["job_id"] == identity for row in self.tests):
            return
        if self.test_request and self.test_request[0] == identity and not self.test_request[1].done():
            return
        self.test_id = identity
        if not refresh:
            self.test_report = None
            self.test_report_page = 0
        self.test_wrap = None
        self.test_status = "Reading test report…"
        self.test_request = (identity, self.submit("device-checks/" + identity, None))

    def update_tests(self):
        if not self.test_request or not self.test_request[1].done():
            return False
        selection, future = self.test_request
        self.test_request = None
        try:
            data = future.result()
            if selection is None:
                self.tests = [row for row in data["tests"] if row.get("version") == self.version]
                self.test_page = min(self.test_page, max(0, (len(self.tests) - 1) // 5))
                self.test_status = "" if self.tests else "No game tests for this build yet."
            elif selection == self.test_id:
                if data.get("version") != self.version or data.get("job_id") != selection:
                    raise ValueError("This test belongs to a different game or build.")
                self.test_report = data
                self.test_status = ""
        except (ValueError, KeyError, OSError) as exc:
            self.test_status = str(exc) or "Test unavailable. Try Refresh."
        self.test_wrap = None
        return True

    def test_lines(self, screen):
        if self.test_wrap is None:
            parts = list(test_sections(self.test_report)) if self.test_report else []
            if self.test_status:
                parts.insert(0, self.test_status)
            self.test_wrap = [line for part in parts for line in screen.wrap(part, 25, 925)]
        return self.test_wrap

    def assign(self):
        goal = self.goal.strip()
        if (self.request and self.request[0] != "poll") or not goal:
            return
        key = (self.role, goal, self.version)
        if not self.request_key or self.request_key[0] != key:
            self.request_key = (key, str(uuid4()))
        body = dict(action="launch", id=self.request_key[1], version=self.version, role=self.role, goal=goal)
        self.request = "assign", self.submit("team", body)
        self.status = "Assigning goal…"

    def cancel(self):
        if (not self.request or self.request[0] == "poll") and self.task:
            self.request = "stop", self.submit("team", {"action": "cancel", "id": self.selected})
            self.status = "Stopping task…"

    def update(self, now, visible):
        changed = False
        if self.request and self.request[1].done():
            operation, future = self.request
            self.request = None
            try:
                data = future.result()
                if operation == "poll":
                    self.roles = data["roles"]
                    self.tasks = data["tasks"]
                    if not self.task:
                        self.selected = self.tasks[0]["id"] if self.tasks else None
                    self.status = "" if self.tasks else "No tasks for this build yet."
                elif operation == "report":
                    self.report = data
                    self.status = ""
                else:
                    self.selected = data["id"]
                    if operation == "assign":
                        self.goal = ""
                        self.request_key = None
                    self.status = data["activity"]
                    self.refresh_at = 0
            except (OSError, ValueError, KeyError) as exc:
                self.status = str(exc) or "Team unavailable. Try again."
            changed = True
        if visible and not self.request and now >= self.refresh_at:
            self.refresh_at = now + 4
            self.request = "poll", self.submit("team?version=" + str(self.version), None)
        return changed
