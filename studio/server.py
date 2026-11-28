"""Local Pocket Game Studio studio and player for versioned game builds."""

import argparse
from base64 import b64encode
import fcntl
import hashlib
from hmac import compare_digest
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import sqlite3
import ssl
import threading
import time
import re
import signal
import subprocess
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen
from uuid import UUID, uuid4

from agent import HOME, ROOT, TurnInterrupted, check_game, studio_turn
from authoring import author_session
import studio_tools
from native_projects import NativeProjects
from native_history import export_git_history, reclaim_retired, retire_run, restore_library_build
from play_session import PlaySession
from evidence import Evidence
from game_team import GameTeam, ROLES
import lead_handoff

PUBLIC = Path(__file__).with_name("public")
STATE = Path(os.environ.get("POCKET_STUDIO_HOME", ROOT / ".local/studio")).resolve()
RELEASE_DELAY = 45
SAMPLE = check_game({
    "title": "Controls playground", "tagline": "Move to collect the markers and learn the controls.",
    "palette": "space", "hero": "●", "prize": "◆", "hazard": "■",
    "goal": 8, "seconds": 55, "hazards": 3, "speed": 2, "motion": "bounce", "power": "shield",
})
WELCOME = "Tell me a game you'd love to play. Who's the hero, and what are they trying to do?"


class Studio:
    def __init__(self, directory):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.lock = (directory / "studio.lock").open("a")
        fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.database = directory / "studio.sqlite"
        self.wake = threading.Event()
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS builds (
                    version INTEGER PRIMARY KEY, game TEXT NOT NULL, note TEXT NOT NULL, released REAL NOT NULL,
                    lineage INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS turns (
                    id TEXT PRIMARY KEY, text TEXT NOT NULL, intent TEXT NOT NULL, status TEXT NOT NULL,
                    reply TEXT, created REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS feedback (
                    id TEXT PRIMARY KEY, text TEXT NOT NULL, version INTEGER NOT NULL REFERENCES builds(version),
                    next INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'queued',
                    created REAL NOT NULL, released INTEGER REFERENCES builds(version), error TEXT
                );
                CREATE TABLE IF NOT EXISTS projects (
                    lineage INTEGER PRIMARY KEY, name TEXT, archived INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS release_restores (
                    id TEXT PRIMARY KEY, lineage INTEGER NOT NULL, source_version INTEGER NOT NULL,
                    prior_version INTEGER NOT NULL, version INTEGER NOT NULL REFERENCES builds(version)
                );
                CREATE TABLE IF NOT EXISTS covers (
                    lineage INTEGER PRIMARY KEY, version INTEGER NOT NULL, jpeg BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY CHECK(id=1), auto INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS native_tasks (
                    table_name TEXT NOT NULL, item_id TEXT NOT NULL, project_id TEXT NOT NULL,
                    jobs TEXT NOT NULL DEFAULT '[]', PRIMARY KEY(table_name,item_id)
                );
                INSERT OR IGNORE INTO settings VALUES (1, 0);
            """)
            if "lineage" not in {column["name"] for column in db.execute("PRAGMA table_info(builds)")}:
                db.execute("ALTER TABLE builds ADD COLUMN lineage INTEGER NOT NULL DEFAULT 2")
                db.execute("UPDATE builds SET lineage=1 WHERE version=1")
            if "script" not in {column["name"] for column in db.execute("PRAGMA table_info(builds)")}:
                db.execute("ALTER TABLE builds ADD COLUMN script TEXT")
            columns = {column["name"] for column in db.execute("PRAGMA table_info(turns)")}
            for name, definition in {
                "build_version": "INTEGER REFERENCES builds(version)",
                "target_version": "INTEGER REFERENCES builds(version)",
                "proposal": "TEXT",
                "approved_from": "TEXT REFERENCES turns(id)",
                "execution": "TEXT",
            }.items():
                if name not in columns:
                    db.execute(f"ALTER TABLE turns ADD COLUMN {name} {definition}")
            for table in ("turns", "feedback"):
                if "activity" not in {column["name"] for column in db.execute(f"PRAGMA table_info({table})")}:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN activity TEXT NOT NULL DEFAULT '[]'")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_approval_per_proposal ON turns(approved_from)")
            db.execute("INSERT OR IGNORE INTO builds(version,game,note,released,lineage) VALUES (1, ?, ?, ?, 1)",
                       (json.dumps(SAMPLE), "Sample game · ready to play", time.time()))
            for table in ("turns", "feedback"):
                if "evidence_id" not in {column["name"] for column in db.execute(f"PRAGMA table_info({table})")}:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN evidence_id TEXT")
            task_columns = {row["name"] for row in db.execute("PRAGMA table_info(native_tasks)")}
            for name, definition in {"checkpoint": "TEXT", "stalled": "INTEGER NOT NULL DEFAULT 0",
                                     "provider_operation": "TEXT", "stop_reason": "TEXT", "resume_after_jobs": "INTEGER NOT NULL DEFAULT 0"}.items():
                if name not in task_columns:
                    db.execute(f"ALTER TABLE native_tasks ADD COLUMN {name} {definition}")
            # Only an explicitly saved handoff may survive an interrupted
            # model call as waiting. Other working rows retain prior recovery.
            db.execute(lead_handoff.SCHEMA)
            db.execute(lead_handoff.ASSIGNMENTS)
            for table in ("turns", "feedback"):
                published = "build_version" if table == "turns" else "released"
                db.execute(f"""UPDATE {table} SET status='waiting' WHERE status='working' AND {published} IS NULL AND id IN
                              (SELECT item_id FROM lead_team_waits WHERE table_name=? AND armed=1)""", (table,))
            for task in db.execute("SELECT * FROM native_tasks WHERE resume_after_jobs=1").fetchall():
                if task["table_name"] not in ("turns", "feedback"):
                    continue
                try:
                    jobs = json.loads(task["jobs"])
                    linked = isinstance(jobs, list) and any(
                        isinstance(job, dict) and job.get("project_id") == task["project_id"]
                        and str(UUID(job["job_id"])) == job["job_id"] for job in jobs)
                except (ValueError, TypeError, KeyError, AttributeError):
                    linked = False
                if linked:
                    db.execute(f"UPDATE {task['table_name']} SET status='waiting' WHERE id=? AND status='working'",
                               (task["item_id"],))
            db.execute("""UPDATE turns SET status='failed', reply='That turn was interrupted. Send it again when ready.'
                       WHERE status='working'""")
            db.execute("""UPDATE feedback SET status='failed', error='That build was interrupted. Tap Retry to run it again.'
                       WHERE status='working'""")
            db.execute("""UPDATE turns SET status='done',reply='Your build is ready to play.'
                       WHERE status='failed' AND build_version IS NOT NULL AND
                       reply='That turn was interrupted. Send it again when ready.'""")
            db.execute("""UPDATE feedback SET status='released',error=NULL
                       WHERE status='failed' AND released IS NOT NULL AND
                       error='That build was interrupted. Tap Retry to run it again.'""")
        self.native = NativeProjects(self, Path(os.environ.get("POCKET_NATIVE_HOME", directory / "native")))
        with self.connect() as db:
            db.execute("""UPDATE turns SET reply='The native source build was preserved before this turn stopped. Check its validation notes before playing.'
                       WHERE reply='Your build is ready to play.' AND build_version IN (SELECT version FROM native_builds)""")
        self.play_session = PlaySession()
        self.evidence = Evidence(self, Path(os.environ.get("POCKET_EVIDENCE_HOME", self.native.directory / "evidence")))
        self.native_player = None
        self.native_prepared = {}
        self.native_launch_id = None
        self.native_launch_lock = threading.Lock()
        self.retirement_lock = threading.Lock()
        with self.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS retired_launches (launch_id TEXT PRIMARY KEY,version INTEGER NOT NULL)")
            if db.execute("SELECT 1 FROM retired_launches LIMIT 1").fetchone():
                self.native.retirements.start(reclaim_retired, self)
        self.team = GameTeam(self)

    def connect(self):
        db = sqlite3.connect(self.database, factory=Connection)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def state(self):
        with self.connect() as db:
            db.execute("BEGIN")
            state = {
                "welcome": WELCOME,
                "capabilities": {"voice": (HOME / "secrets/pocket-model").is_file(),
                                 "maker_configured": (HOME / "engine/runtime.json").is_file()},
                "projects": {str(row["lineage"]): {"name": row["name"], "archived": bool(row["archived"])}
                             for row in db.execute("SELECT lineage,name,archived FROM projects")},
                "covers": {str(row["lineage"]): row["version"] for row in db.execute("SELECT lineage,version FROM covers")},
                "builds": [{**{key: row[key] for key in ("version", "note", "released", "lineage")},
                            "game": json.loads(row["game"]),
                            **({"reported_checks": summary} if row["qualification"]
                               and isinstance(summary := json.loads(row["qualification"]).get("summary"), str) else {})} for row in
                           db.execute("SELECT b.version,b.game,b.note,b.released,b.lineage,n.qualification "
                                      "FROM builds b LEFT JOIN native_builds n ON n.version=b.version ORDER BY b.version DESC")],
                "turns": [{**dict(row), "activity": json.loads(row["activity"])} for row in db.execute(
                    """SELECT recent.*,task.project_id AS native_project_id FROM
                       (SELECT * FROM turns ORDER BY created DESC LIMIT 40) recent LEFT JOIN native_tasks task
                       ON task.table_name='turns' AND task.item_id=recent.id ORDER BY recent.created""")],
                "feedback": [{**dict(row), "activity": json.loads(row["activity"])} for row in db.execute(
                    "SELECT * FROM feedback ORDER BY next DESC, created")],
                "auto": bool(db.execute("SELECT auto FROM settings").fetchone()[0]),
            }
        # Job logs live on the card, outside this SQLite snapshot. A pending
        # commit must not wait for a scan of the entire filesystem job history.
        state["native_jobs"] = self.native.commands.summary()
        return state

    def project_turns(self, lineage, before=None, limit=-1):
        with self.connect() as db:
            rows = db.execute("""
                SELECT turns.* FROM turns LEFT JOIN builds target ON target.version=turns.target_version
                LEFT JOIN builds released ON released.version=turns.build_version
                WHERE (target.lineage=? OR released.lineage=?)
                AND (? IS NULL OR (turns.created < ? AND turns.reply IS NOT NULL))
                ORDER BY turns.created DESC, turns.rowid DESC LIMIT ?
            """, (lineage, lineage, before, before, limit)).fetchall()
            return [dict(row) for row in reversed(rows)]

    def native_project_turns(self, project_id, before=None, limit=-1):
        """Include pre-publication conversation beyond the recent-chat window."""
        with self.connect() as db:
            rows = db.execute("""SELECT turns.*,task.project_id AS native_project_id FROM turns
                LEFT JOIN native_tasks task ON task.table_name='turns' AND task.item_id=turns.id
                LEFT JOIN builds target ON target.version=turns.target_version
                LEFT JOIN builds released ON released.version=turns.build_version
                WHERE (task.project_id=? OR target.lineage=(SELECT lineage FROM native_projects WHERE id=?)
                    OR released.lineage=(SELECT lineage FROM native_projects WHERE id=?))
                AND (? IS NULL OR turns.created < ?) ORDER BY turns.created DESC,turns.rowid DESC LIMIT ?""",
                (project_id, project_id, project_id, before, before, limit)).fetchall()
            return [dict(row) for row in reversed(rows)]

    def script(self, version):
        with self.connect() as db:
            row = db.execute("SELECT script FROM builds WHERE version=?", (version,)).fetchone()
            return row["script"] if row else None

    def submit(self, path, body):
        if path == "/project" and body.get("action") == "export_git":
            version = body.get("version")
            build = self.native.build(version) if type(version) is int else None
            if not build:
                raise ValueError("Choose a published native project to export.")
            return export_git_history(self.native, build["project_id"])
        receipt = {}
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if path == "/project":
                lineage = body.get("lineage")
                action = body.get("action")
                if type(lineage) is not int or not db.execute(
                        "SELECT 1 FROM builds WHERE lineage=?", (lineage,)).fetchone():
                    raise ValueError("Choose a game from your library.")
                if action == "rename":
                    name = body.get("name")
                    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 48 or not name.isprintable():
                        raise ValueError("Enter a game name between 1 and 48 characters.")
                    db.execute("""INSERT INTO projects(lineage,name) VALUES (?,?)
                                ON CONFLICT(lineage) DO UPDATE SET name=excluded.name""", (lineage, name.strip()))
                elif action == "restore_build":
                    receipt = restore_library_build(self, db, body)
                elif action in ("archive", "restore"):
                    db.execute("""INSERT INTO projects(lineage,archived) VALUES (?,?)
                                ON CONFLICT(lineage) DO UPDATE SET archived=excluded.archived""",
                               (lineage, action == "archive"))
                else:
                    raise ValueError("Choose rename, archive or restore.")
            elif path == "/auto":
                if type(body.get("enabled")) is not bool:
                    raise ValueError("Choose whether to keep building.")
                db.execute("UPDATE settings SET auto=?", (body["enabled"],))
            elif path in {"/priority", "/retry"}:
                identity = str(UUID(body["id"]))
                item = db.execute("SELECT * FROM feedback WHERE id=?", (identity,)).fetchone()
                if not item or item["status"] not in {"queued", "failed"}:
                    raise ValueError("That idea is already being built or released.")
                if path == "/retry" and item["status"] != "failed":
                    raise ValueError("Only interrupted builds can be retried.")
                db.execute("UPDATE feedback SET next=0 WHERE next=1")
                db.execute("UPDATE feedback SET next=1,status='queued',error=NULL,activity='[]' WHERE id=?", (identity,))
            else:
                identity = str(UUID(body["id"]))
                content = body.get("text")
                if not isinstance(content, str) or not 1 <= len(content.strip()) <= 1200:
                    raise ValueError("Enter between 1 and 1,200 characters.")
                content = content.strip()
                version = body.get("version")
                if path == "/feedback" or version is not None:
                    if type(version) is not int or not db.execute(
                        "SELECT 1 FROM builds WHERE version=?", (version,)).fetchone():
                        raise ValueError("Choose a playable build first.")
                intent = body.get("intent") if path == "/turn" else "feedback"
                if intent not in {"talk", "build", "feedback", "edit"} or (path == "/turn" and intent == "feedback"):
                    raise ValueError("Choose Talk or Make it playable.")
                if intent == "edit" and version is None:
                    raise ValueError("Choose the game you want to edit.")
                if path == "/feedback":
                    self.add_once(db, "feedback", identity, content, "version", version,
                                  "INSERT INTO feedback(id,text,version,created) VALUES (?,?,?,?)")
                else:
                    prior_turn = db.execute("SELECT target_version FROM turns WHERE id=?", (identity,)).fetchone()
                    if prior_turn and prior_turn["target_version"] != version:
                        raise ValueError("This message ID already belongs to a different selected build.")
                    self.add_once(db, "turns", identity, content, "intent", intent,
                                  "INSERT INTO turns(id,text,intent,created,status) VALUES (?,?,?,?,'queued')")
                    if version is not None:
                        db.execute("UPDATE turns SET target_version=? WHERE id=? AND target_version IS NULL",
                                   (version, identity))
                evidence_id = body.get("evidence_id")
                if evidence_id:
                    evidence = self.evidence.get(evidence_id)
                    if version != evidence["version"]:
                        raise ValueError("Feedback evidence must belong to the selected build.")
                    target = "feedback" if path == "/feedback" else "turns"
                    prior = db.execute(f"SELECT evidence_id FROM {target} WHERE id=?", (identity,)).fetchone()[0]
                    if prior and prior != evidence_id:
                        raise ValueError("This message is already attached to different evidence.")
                    db.execute(f"UPDATE {target} SET evidence_id=? WHERE id=?", (evidence_id, identity))
                if not receipt:
                    receipt = {"id": identity, "kind": intent}
        self.wake.set()
        return receipt

    def add_once(self, db, table, identity, content, field, value, statement):
        prior = db.execute(f"SELECT * FROM {table} WHERE id=?", (identity,)).fetchone()
        if prior:
            if (prior["text"], prior[field]) != (content, value):
                raise ValueError("This message ID already belongs to a different request.")
            return
        # Saving a playtest note does not ask the maker to start another turn.
        if table == "turns" and db.execute(
                "SELECT COUNT(*) FROM turns WHERE status IN ('queued','working','waiting')").fetchone()[0] >= 32:
            raise ValueError("The queue is full. Try another idea after a build ships.")
        db.execute(statement, (identity, content, value, time.time()))

    def claim(self):
        with self.connect() as db:
            if self.team.device_jobs.reserved.is_set() and not db.execute(
                    "SELECT 1 FROM turns WHERE status='queued' LIMIT 1").fetchone():
                return None
            db.execute("BEGIN IMMEDIATE")
            turn = db.execute("SELECT * FROM turns WHERE status='queued' ORDER BY created LIMIT 1").fetchone()
            if turn:
                db.execute("UPDATE turns SET status='working' WHERE id=?", (turn["id"],))
                return "turns", dict(turn)
            # The game test needs the memory currently used by a subscription
            # client. Accept fresh player turns above; defer background reasoning
            # and ambient feedback until the reserved device work retires.
            if self.team.device_jobs.reserved.is_set():
                return None
            # A waiting command is a durable receipt, not a replayable prompt.
            # Continue reasoning after all its receipts settle, including failed
            # or interrupted ones, so the agent can inspect what actually ran.
            for table in ("turns", "feedback"):
                for waiting in db.execute(f"SELECT * FROM {table} WHERE status='waiting' ORDER BY created").fetchall():
                    team_wait = lead_handoff.find_wait(db, table, waiting["id"])
                    if team_wait and team_wait["armed"]:
                        handoff = lead_handoff.checkpoint(db, team_wait)
                        if any(r["pending"] for r in handoff["receipts"]):
                            continue
                    task = db.execute("SELECT * FROM native_tasks WHERE table_name=? AND item_id=?",
                                      (table, waiting["id"])).fetchone()
                    receipts = self.native_receipts(dict(task)) if task else []
                    if any(receipt["pending"] for receipt in receipts):
                        continue
                    operation = str(uuid4())
                    db.execute("UPDATE lead_team_waits SET armed=0 WHERE table_name=? AND item_id=?", (table, waiting["id"]))
                    db.execute("UPDATE native_tasks SET resume_after_jobs=0,provider_operation=? WHERE table_name=? AND item_id=?",
                               (operation, table, waiting["id"]))
                    db.execute(f"UPDATE {table} SET status='working' WHERE id=?", (waiting["id"],))
                    return table, {**dict(waiting), "continuation": True, "provider_operation": operation}
            auto = db.execute("SELECT auto FROM settings").fetchone()[0]
            build = db.execute("SELECT released FROM builds ORDER BY version DESC LIMIT 1").fetchone()[0]
            item = db.execute(
                """SELECT * FROM feedback WHERE status='queued' AND (next=1 OR ?)
                   ORDER BY next DESC, created LIMIT 1""",
                (auto and time.time() - build >= RELEASE_DELAY,),
            ).fetchone()
            if item:
                db.execute("UPDATE feedback SET status='working' WHERE id=?", (item["id"],))
                return "feedback", dict(item)
        return None

    def native_task(self, table, identity):
        with self.connect() as db:
            row = db.execute("SELECT * FROM native_tasks WHERE table_name=? AND item_id=?", (table, identity)).fetchone()
            return dict(row) if row else None

    def remember_native_project(self, table, identity, project_id, job_id=None):
        if table not in ("turns", "feedback"):
            raise ValueError("Unknown studio conversation")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""INSERT INTO native_tasks(table_name,item_id,project_id) VALUES (?,?,?)
                       ON CONFLICT(table_name,item_id) DO UPDATE SET project_id=excluded.project_id""",
                       (table, identity, project_id))
            if job_id:
                jobs = json.loads(db.execute("SELECT jobs FROM native_tasks WHERE table_name=? AND item_id=?",
                                             (table, identity)).fetchone()[0])
                receipt = {"project_id": project_id, "job_id": job_id}
                if receipt not in jobs:
                    jobs.append(receipt)
                    db.execute("UPDATE native_tasks SET jobs=? WHERE table_name=? AND item_id=?",
                               (json.dumps(jobs), table, identity))

    def wait_native_job(self, table, identity, project_id, job_id):
        if table not in ("turns", "feedback"):
            raise ValueError("Unknown studio conversation")
        receipt = self.native.commands.get(project_id, job_id)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(f"SELECT status FROM {table} WHERE id=?", (identity,)).fetchone()
            task = db.execute("SELECT * FROM native_tasks WHERE table_name=? AND item_id=?", (table, identity)).fetchone()
            linked = {"project_id": project_id, "job_id": receipt["job_id"]}
            if not row or row["status"] != "working" or not task or task["project_id"] != project_id or linked not in json.loads(task["jobs"]):
                raise ValueError("Wait only for a command linked to this active request and selected project.")
            db.execute("UPDATE native_tasks SET resume_after_jobs=1 WHERE table_name=? AND item_id=?", (table, identity))
        return {"continuation_saved": True, "job": receipt,
                "message": "End your response now. I’ll continue this request from its saved command results after all its jobs settle."}

    def native_receipts(self, task):
        receipts = []
        for job in json.loads(task["jobs"]):
            try:
                receipt = self.native.commands.get(job["project_id"], job["job_id"])
            except (ValueError, OSError) as error:
                receipt = {**job, "state": "unavailable", "pending": False, "error": str(error),
                           "message": "The command receipt is unavailable. Inspect the workspace; do not replay blindly."}
            receipts.append(receipt)
        return receipts

    def native_checkpoint(self, task, receipts):
        """Cheap durable progress marker, not a claim of gameplay improvement."""
        workspace = Path(self.native.project(task["project_id"])["workspace"])
        files = []
        for path in sorted(workspace.rglob("*")):
            if path.is_file() and not path.is_symlink():
                stat = path.stat()
                files.append((str(path.relative_to(workspace)), stat.st_size, stat.st_mtime_ns))
        commands = [(row["job_id"], row["state"], row.get("exit_code"), row.get("output_bytes")) for row in receipts]
        return hashlib.sha256(json.dumps([files, commands], separators=(",", ":")).encode()).hexdigest()

    def track(self, table, identity, label, building=False):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(f"SELECT activity FROM {table} WHERE id=? AND status='working'", (identity,)).fetchone()
            if row is None:
                return
            steps = json.loads(row["activity"])
            if not steps or steps[-1] != label:
                db.execute(f"UPDATE {table} SET activity=? WHERE id=?", (json.dumps((steps + [label])[-12:]), identity))
            if building and table == "turns":
                db.execute("UPDATE turns SET execution='build' WHERE id=?", (identity,))

    def work(self, table, item):
        self.track(table, item["id"], "Reading your request")
        snapshot = self.state()
        version = item["version"] if table == "feedback" else item["target_version"]
        task = self.native_task(table, item["id"])
        prior = [row for row in snapshot["turns"] if row["created"] < item["created"] and row["reply"]]
        if version is not None:
            lineage = next(build["lineage"] for build in snapshot["builds"] if build["version"] == version)
            prior = self.project_turns(lineage, item["created"], limit=12)
        selected_native = self.native.build(version) if version is not None else None
        if task or selected_native:
            project_id = task["project_id"] if task else selected_native["project_id"]
            prior = self.native_project_turns(project_id, item["created"], limit=12)
        history = [{"player": row["text"], "studio": row["reply"], "build": row["build_version"],
                    "native_project_id": row.get("native_project_id"), "status": row["status"],
                    "outcome": "published" if row["build_version"] else "work_saved" if row.get("native_project_id") else "conversation"}
                   for row in prior]
        current = next((build for build in snapshot["builds"] if build["version"] == version), snapshot["builds"][0])
        context = {
            "library_name": snapshot["projects"].get(str(current["lineage"]), {}).get("name") or current["game"]["title"],
            "recent_discussion": history[-12:], "message": item["text"],
            "current_version": version, "latest_library_version": snapshot["builds"][0]["version"],
            "entry_point": item["intent"] if table == "turns" else "queued playtest feedback",
            "native_projects": [{"project_id": project["id"], "title": project["title"], "engine": project["engine"],
                                  "has_published_build": project["lineage"] is not None}
                                 for project in self.native.projects()[:12]],
            "project_selection": "For a continuation of unfinished work, use project_select with its exact ID. "
                                 "Latest library version is context, not an instruction to edit a different game. "
                                 "project_history includes plans and feedback before the first published build.",
        }
        if version is not None:
            context["playtest_feedback"] = [
                {key: row[key] for key in ("id", "version", "next", "status", "text", "evidence_id")}
                for row in studio_tools.recent_feedback(snapshot["feedback"], version, 8)
            ]
            goals = sorted(self.team.list(version), key=lambda row: row["state"] in lead_handoff.GOAL_TERMINAL)
            context["specialists"] = [{**{key: row[key] for key in ("id", "role", "state", "activity")},
                                       "goal": row["goal"][:600], "result": row["result"][:450]} for row in goals[:12]]
        if task:
            context["native_project"] = self.native.project(task["project_id"])
            context["command_receipts"] = [{**receipt, "output": receipt.get("output", "")[-6000:]}
                                           for receipt in self.native_receipts(task)]
        if item.get("continuation"):
            with self.connect() as db:
                team_wait = lead_handoff.find_wait(db, table, item["id"])
                if team_wait:
                    context["team_handoff"] = lead_handoff.checkpoint(db, team_wait)
            context["continuation"] = {"previous_reply": item.get("reply") or item.get("error"),
                "instruction": "Continue the same request from its workspace, team handoff and retained receipts. Read the "
                               "specialist reports and device results by ID before deciding which steps still need work. "
                               "Do not repeat a shell command just to recover context. Inspect failures and retained files, "
                               "retain completed artwork and edits, then finish validation and publication or report what still needs work."}
            context["continuation"]["stop_reason"] = task.get("stop_reason") if task else None
        if selected_native:
            native_build = selected_native
            context.setdefault("native_project", self.native.project(native_build["project_id"]))
            context["native_build"] = {"version": current["version"], "qualification": native_build["qualification"]}
        if item.get("evidence_id"):
            context["playtest_evidence"] = self.evidence.get(item["evidence_id"])
        if item.get("approved_from"):
            with self.connect() as db:
                source = db.execute("SELECT proposal FROM turns WHERE id=?", (item["approved_from"],)).fetchone()
            if source and source["proposal"]:
                context["prior_approved_proposal"] = json.loads(source["proposal"])
        try:
            with author_session(self, table, item, Handler) as tools:
                reply = studio_turn(context, tools, lambda: self.track(table, item["id"], "Writing your reply"))
        except TurnInterrupted as error:
            if self.waiting_for_team(table, item["id"], error.partial_reply):
                return
            task = self.native_task(table, item["id"])
            receipts = self.native_receipts(task) if task else []
            pending = [receipt for receipt in receipts if receipt["pending"]]
            if not task:
                raise
            self.track(table, item["id"], "Agent turn stopped: " + error.stop_reason)
            budget_stop = error.stop_reason in {"budget_exhausted", "max_turn_requests", "max_model_calls", "max_tool_calls"}
            handoff = bool(task.get("resume_after_jobs"))
            checkpoint = self.native_checkpoint(task, receipts) if budget_stop else task.get("checkpoint")
            stalled = task.get("stalled", 0) + 1 if checkpoint and checkpoint == task.get("checkpoint") else 0
            continue_reasoning = budget_stop and stalled < 2
            with self.connect() as db:
                db.execute("UPDATE native_tasks SET checkpoint=?,stalled=?,stop_reason=? WHERE table_name=? AND item_id=?",
                           (checkpoint, stalled, error.stop_reason, table, item["id"]))
                field = "reply" if table == "turns" else "error"
                message = error.partial_reply or "The agent stopped before completing this request."
                message += "\n\nYour project files and command receipts are saved. "
                message += ("I’ll continue after the queued work finishes." if pending else
                            "I’ll continue from this saved workspace." if continue_reasoning or handoff else
                            "The agent stopped making progress. The saved workspace is available to inspect and resume." if budget_stop else
                            "This request remains unfinished; continue the conversation to resume this project.")
                db.execute(f"UPDATE {table} SET status=?,{field}=? WHERE id=?",
                           ("waiting" if pending or continue_reasoning or handoff else "failed", message, item["id"]))
            return
        if self.waiting_for_team(table, item["id"], reply):
            return
        task = self.native_task(table, item["id"])
        pending = [receipt for receipt in self.native_receipts(task) if receipt["pending"]] if task else []
        if pending or task and task.get("resume_after_jobs"):
            self.track(table, item["id"], pending[0]["message"] if pending else "Continuing from saved command results", building=True)
            with self.connect() as db:
                field = "reply" if table == "turns" else "error"
                db.execute(f"UPDATE {table} SET status='waiting',{field}=? WHERE id=?",
                           (reply or ("Your project work is queued. I’ll continue when it finishes." if pending else
                                      "I’ll continue from the saved command results."), item["id"]))
            return
        with self.connect() as db:
            if table == "turns":
                published = db.execute("SELECT build_version FROM turns WHERE id=?", (item["id"],)).fetchone()[0]
                if task and not published:
                    reply = (reply + "\n\n" if reply else "") + "Your project files are saved; this turn did not publish a new build."
                db.execute("UPDATE turns SET status='done',reply=? WHERE id=?",
                           (reply or "What would you like to make next?", item["id"]))
            else:
                db.execute("""UPDATE feedback SET status=CASE WHEN released IS NULL THEN 'needs detail'
                           ELSE 'released' END,error=CASE WHEN released IS NULL THEN ? END WHERE id=?""",
                           (reply or "What would you like me to change?", item["id"]))

    def waiting_for_team(self, table, identity, reply=None):
        field = "reply" if table == "turns" else "error"
        publication = "build_version" if table == "turns" else "released"
        with self.connect() as db:
            changed = db.execute(f"""UPDATE {table} SET status='waiting',{field}=? WHERE id=? AND status='working' AND {publication} IS NULL
                                 AND EXISTS (SELECT 1 FROM lead_team_waits WHERE table_name=? AND item_id=? AND armed=1)""",
                                 (reply or "The team is working. I’ll continue when its results are ready.",
                                  identity, table, identity)).rowcount
        return bool(changed)

    def cover(self, lineage, version):
        with self.connect() as db:
            row = db.execute("SELECT jpeg FROM covers WHERE lineage=? AND version=?", (lineage, version)).fetchone()
            return row["jpeg"] if row else None

    def prepare_native(self, version, parent_studio=False, parent_studio_pid=None, screen_activity_at=None):
        """Validate and materialize before the studio relinquishes its input devices."""
        with self.native_launch_lock:
            if parent_studio_pid is not None and (type(parent_studio_pid) is not int or parent_studio_pid <= 0):
                raise ValueError("Use the native studio process identity.")
            # Kept in the API signature for old frontends, but never trusted as
            # wake authorization. Only physical readers and verified Apps
            # ancestry report events directly to the independent guardian.
            try:
                current = self.play_session.request("status")
            except RuntimeError:
                current = None
            if current:
                raise RuntimeError("A game is already running. Stop it before starting another build.")
            if self.native_player and self.native_player.poll() is None:
                raise RuntimeError("The native game is still opening. Check the play-session status shortly.")
            build = self.native.build(version)
            if not build:
                raise ValueError("Choose a native build from My games.")
            project = self.native.project(build["project_id"])
            if not build["launch"]["entrypoint"]:
                raise ValueError("This build has no launch command. Configure the working project and publish a new build before playing.")
            self.native.commands.reserve_foreground()
            launch_id = uuid4().hex
            launch_dir = self.native.directory / "runs" / launch_id
            installed_root = os.environ.get("POCKET_INSTALLED_BUILDS")
            content = build["content_id"]
            installed = (Path(installed_root) / content if installed_root and len(content) == 64
                         and all(ch in "0123456789abcdef" for ch in content) else None)
            if (installed and (installed / "source.ready").is_file() and (installed / "source").is_dir()
                    and (installed / "source.ready").read_text().strip() == content):
                # Administratively prepared, immutable source. The installer
                # verifies the entire manifest before making this marker visible.
                launch_dir = installed / "source"
                project.update(engine=build["launch"]["engine"], entrypoint=build["launch"]["entrypoint"],
                               launch=build["launch"], content_id=build["content_id"])
            else:
                project = self.native.materialize(version, launch_dir)
            prefix = json.loads(os.environ.get("POCKET_NATIVE_LAUNCHER", "[]"))
            if not isinstance(prefix, list) or not all(isinstance(x, str) for x in prefix):
                raise RuntimeError("The native launch adapter is not configured correctly.")
            self.native_prepared[launch_id] = {"project": project, "directory": launch_dir,
                                               "version": version, "prefix": prefix,
                                               "started": False, "cancelled": False, "parent_studio": bool(parent_studio),
                                               "parent_studio_pid": parent_studio_pid}
            return {"launch_id": launch_id, "build_id": version, "project_id": project["id"], "status": "prepared"}

    def launch_native(self, version, launch_id=None):
        if launch_id is None:
            launch_id = self.prepare_native(version)["launch_id"]
        with self.native_launch_lock:
            prepared = self.native_prepared.get(launch_id)
            if not prepared or prepared["version"] != version:
                raise ValueError("Prepare this native build before launching it.")
            if prepared["cancelled"]:
                raise ValueError("This launch was cancelled. Prepare a new launch to play again.")
            if prepared["started"]:
                running = launch_id == self.native_launch_id and self.native_player and self.native_player.poll() is None
                return {"launch_id": launch_id, "build_id": version, "status": "starting" if running else "stopped"}
            if self.native_player and self.native_player.poll() is None:
                if launch_id == self.native_launch_id:
                    return {"launch_id": launch_id, "build_id": version, "status": "starting"}
                raise RuntimeError("A native launch is already running.")
            project, launch_dir = prepared["project"], prepared["directory"]
            save_home = self.native.directory / "saves" / project["id"]
            save_home.mkdir(parents=True, exist_ok=True)
            environment = {key: value for key, value in os.environ.items()
                           if key in {"PATH", "HOME", "USER", "LANG", "LD_LIBRARY_PATH", "DISPLAY", "XDG_RUNTIME_DIR",
                                      "WAYLAND_DISPLAY", "SDL_VIDEODRIVER", "SDL_AUDIODRIVER", "PULSE_SERVER",
                                      "POCKET_PLAY_SOCKET", "POCKET_CAPTURE_ROOT", "POCKET_CAPTURE_SOCKET",
                                      "POCKET_NATIVE_SDK_ROOT", "POCKET_HANDHELD_MODULES", "POCKET_STUDIO_URL"}}
            environment.setdefault("POCKET_NATIVE_SDK_ROOT", str(PUBLIC.parent / "native-sdk"))
            environment.setdefault("POCKET_HANDHELD_MODULES", str(PUBLIC.parent / "handheld"))
            environment.update(POCKET_PROJECT_ID=project["id"], POCKET_BUILD_ID=str(version),
                               POCKET_SAVE_HOME=str(save_home), POCKET_LAUNCH_ID=launch_id,
                               POCKET_BUILD_CONTENT_ID=project["content_id"], POCKET_ENGINE=project["engine"],
                               POCKET_PARENT_STUDIO="1" if prepared["parent_studio"] else "0")
            if prepared["parent_studio_pid"]:
                environment["POCKET_PARENT_STUDIO_PID"] = str(prepared["parent_studio_pid"])
            environment.pop("POCKET_SCREEN_ACTIVITY_AT", None)
            log_dir = self.native.directory / "runs"
            log_dir.mkdir(exist_ok=True)
            log = log_dir / (launch_id + ".log")
            with log.open("wb") as output:
                self.native_player = subprocess.Popen(prepared["prefix"] + project["entrypoint"], cwd=launch_dir,
                                                       env=environment, stdin=subprocess.DEVNULL,
                                                       stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
            self.native_launch_id = launch_id
            prepared["started"] = True
            if launch_dir == self.native.directory / "runs" / launch_id:
                self.native.retirements.start(retire_run, self, launch_id, version, self.native_player)
            return {"launch_id": launch_id, "build_id": version, "project_id": project["id"],
                    "status": "starting", "message": "The game is starting; inspect its play session for readiness."}

    def cancel_native_launch(self, launch_id):
        with self.native_launch_lock:
            if launch_id not in self.native_prepared:
                raise ValueError("That native launch receipt is unavailable.")
            prepared = self.native_prepared[launch_id]
            if (not prepared["cancelled"] and not prepared["started"]
                    and prepared["directory"] == self.native.directory / "runs" / launch_id):
                self.native.retirements.start(retire_run, self, launch_id, prepared["version"])
            prepared["cancelled"] = True
            if launch_id == self.native_launch_id and self.native_player and self.native_player.poll() is None:
                os.killpg(self.native_player.pid, signal.SIGTERM)
                try:
                    self.native_player.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    os.killpg(self.native_player.pid, signal.SIGKILL)
                    self.native_player.wait(timeout=2)
            return {"launch_id": launch_id, "stopped": True}

    def publish(self, table, identity, draft, note):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            field = "build_version" if table == "turns" else "released"
            existing = db.execute(f"SELECT {field} FROM {table} WHERE id=?", (identity,)).fetchone()[0]
            if existing:
                return {"version": existing, "published": True, "message": "This turn already released this version."}
            version = db.execute("SELECT MAX(version)+1 FROM builds").fetchone()[0]
            metadata = {"title": draft["title"], "tagline": draft["how_to_play"], "format": "canvas"}
            db.execute("INSERT INTO builds(version,game,note,released,lineage,script) VALUES (?,?,?,?,?,?)",
                       (version, json.dumps(metadata), note, time.time(), draft["lineage"] or version, draft["source"]))
            db.execute(f"UPDATE {table} SET {field}=? WHERE id=?", (version, identity))
            cover = draft.get("cover")
            if cover and len(cover) <= 150000:
                db.execute("""INSERT INTO covers(lineage,version,jpeg) VALUES (?,?,?)
                              ON CONFLICT(lineage) DO UPDATE SET version=excluded.version,jpeg=excluded.jpeg""",
                           (draft["lineage"] or version, version, cover))
        return {"version": version, "published": True, "title": draft["title"]}

    def run(self):
        def resume_after_maintenance(studio):
            return True
        check_recovery = True
        next_check = 0
        while True:
            self.wake.clear()
            try:
                if check_recovery and time.monotonic() >= next_check:
                    check_recovery = not resume_after_maintenance(self)
                    next_check = time.monotonic()+10
                claimed = self.claim()
            except sqlite3.OperationalError as exc:
                name = getattr(exc, "sqlite_errorname", "")
                if not name.startswith(("SQLITE_BUSY", "SQLITE_LOCKED")) and str(exc) not in (
                        "database is locked", "database table is locked"):
                    raise
                # The claim transaction did not commit. No model, test or
                # command has been started for it. Keep the maker available.
                self.wake.wait(2)
                continue
            if claimed is None:
                self.wake.wait(2)
                continue
            table, item = claimed
            try:
                self.work(table, item)
            except Exception as exc:
                # One unexpected work failure must not retire the queue worker
                # or strand its claimed row. Process cancellation still escapes
                # through BaseException (including SystemExit/KeyboardInterrupt).
                logging.warning("Turn %s failed (%s)", item["id"], type(exc).__name__)
                if self.waiting_for_team(table, item["id"]):
                    continue
                unexpected = not isinstance(exc, (OSError, RuntimeError, ValueError, sqlite3.Error))
                diagnostic = f"{type(exc).__name__}: {exc}" if unexpected else None
                message = str(exc) if isinstance(exc, RuntimeError) else "The build could not finish. Try again."
                column = "reply" if table == "turns" else "error"
                with self.connect() as db:
                    field = "build_version" if table == "turns" else "released"
                    released = db.execute(f"SELECT {field} FROM {table} WHERE id=?", (item["id"],)).fetchone()[0]
                    if released:
                        status = "done" if table == "turns" else "released"
                        native = db.execute("SELECT 1 FROM native_builds WHERE version=?", (released,)).fetchone()
                        if native:
                            message = f"Native build {released} was preserved, but this turn did not finish. Check its validation notes before playing."
                        else:
                            message = f"Build {released} is ready to play." if table == "turns" else None
                    else:
                        status = "failed"
                    task = db.execute("SELECT resume_after_jobs FROM native_tasks WHERE table_name=? AND item_id=?",
                                      (table, item["id"])).fetchone()
                    if task and task["resume_after_jobs"]:
                        status = "waiting"
                        message = (message or "This agent call stopped.") + "\n\nI’ll continue this request from its saved command results."
                    if diagnostic is not None:
                        activity = db.execute(f"SELECT activity FROM {table} WHERE id=?", (item["id"],)).fetchone()[0]
                        steps = json.loads(activity)
                        steps.append(diagnostic)
                        db.execute(f"UPDATE {table} SET activity=? WHERE id=?",
                                   (json.dumps(steps[-12:]), item["id"]))
                    db.execute(f"UPDATE {table} SET status=?,{column}=? WHERE id=?", (status, message, item["id"]))


class Connection(sqlite3.Connection):
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


def transcribe(audio, audio_type):
    suffix = {"audio/webm": "webm", "audio/mp4": "m4a", "audio/ogg": "ogg", "audio/wav": "wav"}.get(audio_type)
    if not suffix:
        raise ValueError("This browser recorded an unsupported audio format. You can type your idea.")
    boundary = uuid4().hex
    body = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="model"\r\n\r\ngpt-4o-mini-transcribe\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="idea.{suffix}"\r\n'
        f'Content-Type: {audio_type}\r\n\r\n'
    ).encode() + audio + f"\r\n--{boundary}--\r\n".encode()
    request = Request("https://api.openai.com/v1/audio/transcriptions", data=body, headers={
        "Authorization": f"Bearer {(HOME / 'secrets/pocket-model').read_text().strip()}",
        "Content-Type": f"multipart/form-data; boundary={boundary}",
    })
    try:
        with urlopen(request, timeout=25) as response:
            return json.load(response)["text"].strip()
    except (URLError, TimeoutError) as exc:
        raise RuntimeError("Voice transcription is unavailable. Type your idea or try again.") from exc


class Handler(BaseHTTPRequestHandler):
    server_version = "PocketArcade"
    protocol_version = "HTTP/1.0"

    def reply(self, status, body, mime="application/json; charset=utf-8", policy=None):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.reply_headers(status, mime, len(body), policy)
        self.wfile.write(body)

    def reply_headers(self, status, mime, size, policy=None):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", policy or
                         "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        self.send_header("Permissions-Policy", "camera=(), geolocation=(), payment=()")
        if status == 401:
            self.send_header("WWW-Authenticate", 'Basic realm="Pocket Game Studio", charset="UTF-8"')
        self.end_headers()

    def allowed(self):
        if self.headers.get("Host") not in self.server.hosts:
            self.reply(403, {"error": "This address is not enabled."})
            return False
        supplied = self.headers.get("Authorization", "").encode()
        if self.server.authorization and not compare_digest(supplied, self.server.authorization):
            self.reply(401, {"error": "Sign in to Pocket Game Studio."})
            return False
        return True

    def do_GET(self):
        if not self.allowed():
            return
        path = urlsplit(self.path).path
        if path == "/mcp" and self.server.tool_authorization:
            return self.reply(405, {"error": "Use POST for tool requests."})
        if path == "/api/state":
            return self.reply(200, self.server.studio.state())
        if path == "/api/device-checks" or path.startswith("/api/device-checks/"):
            try:
                if path == "/api/device-checks":
                    version = parse_qs(urlsplit(self.path).query).get("version", [None])[0]
                    tests = self.server.studio.team.device_qa_list(int(version) if version else None)
                    return self.reply(200, {"tests": tests})
                identity = str(UUID(path.removeprefix("/api/device-checks/")))
                return self.reply(200, self.server.studio.team.device_qa_result(identity))
            except (KeyError, ValueError):
                return self.reply(404, {"error": "That device check could not be found."})
        if path == "/api/team" or path.startswith("/api/team/"):
            try:
                if path == "/api/team":
                    values = parse_qs(urlsplit(self.path).query)
                    version = int(values["version"][0]) if "version" in values else None
                    return self.reply(200, {"tasks": self.server.studio.team.list(version), "roles": list(ROLES)})
                identity = str(UUID(path.removeprefix("/api/team/")))
                return self.reply(200, self.server.studio.team.get(identity))
            except (KeyError, ValueError):
                return self.reply(404, {"error": "That game or specialist task could not be found."})
        if path == "/api/play-session":
            try:
                return self.reply(200, self.server.studio.play_session.request("status"))
            except (OSError, RuntimeError) as exc:
                return self.reply(503, {"error": str(exc), "code": getattr(exc, "code", "unavailable")})
        evidence = re.fullmatch(r"/api/evidence/([a-f0-9-]{36})(?:/([a-zA-Z0-9_.-]+))?", path)
        if evidence:
            identity, name = evidence.groups()
            sending = False
            try:
                if name:
                    with self.server.studio.evidence.open_asset(identity, name) as (blocks, size, mime):
                        sending = True
                        self.reply_headers(200, mime, size)
                        for block in blocks:
                            self.wfile.write(block)
                    return
                return self.reply(200, self.server.studio.evidence.get(identity))
            except (OSError, ValueError, RuntimeError):
                if sending:
                    self.close_connection = True
                    return
                return self.reply(404, {"error": "That evidence is unavailable."})
        export = re.fullmatch(r"/api/project/([a-f0-9-]{36})/source-history\.git-stream\.gz", path)
        if export:
            try:
                ident = str(UUID(export.group(1)))
                self.server.studio.native.project(ident)
                source = self.server.studio.native.directory / "exports" / (ident + ".git-stream.gz")
                if source.is_symlink():
                    raise ValueError("Invalid export path.")
                archive = source.open("rb")
            except (ValueError, OSError):
                return self.reply(404, {"error": "Export this game's source history first."})
            with archive:
                self.send_response(200)
                self.send_header("Content-Type", "application/gzip")
                self.send_header("Content-Disposition", 'attachment; filename="pocket-game-studio-source-history.git-stream.gz"')
                self.send_header("Content-Length", str(os.fstat(archive.fileno()).st_size))
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                while block := archive.read(65536):
                    self.wfile.write(block)
            return
        project_chat = re.fullmatch(r"/api/project/([1-9][0-9]{0,9})/conversation", path)
        if project_chat:
            return self.reply(200, {"turns": self.server.studio.project_turns(int(project_chat.group(1)))})
        cover = re.fullmatch(r"/api/project/([1-9][0-9]{0,9})/cover/([1-9][0-9]{0,9})", path)
        if cover:
            picture = self.server.studio.cover(*map(int, cover.groups()))
            if picture:
                return self.reply(200, picture, "image/jpeg")
            return self.reply(404, {"error": "Game cover is unavailable."})
        target = re.fullmatch(r"/(play|canvas)/([1-9][0-9]{0,9})", path)
        if target:
            route, version_text = target.groups()
            version = int(version_text)
            script = self.server.studio.script(version)
            if not script:
                return self.reply(404, {"error": "This game could not be opened."})
            if route == "play":
                parameters = parse_qs(urlsplit(self.path).query)
                managed = "input" in parameters and "ticket" in parameters
                markup = ((PUBLIC / "player.html").read_text().replace("@VERSION@", version_text)
                          .replace("@DEVICE@", "?managed=1" if managed else ""))
                policy = ("default-src 'self'; connect-src 'self' http://127.0.0.1:*; "
                          "object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
                return self.reply(200, markup.encode(), "text/html; charset=utf-8", policy)
            nonce = uuid4().hex
            markup = (PUBLIC / "canvas.html").read_text().replace("@NONCE@", nonce)
            source = json.dumps(script).replace("<", "\\u003c")
            markup = markup.replace("@SCRIPT@", source)
            policy = (f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                      "worker-src blob:; connect-src 'none'; frame-ancestors 'self'; sandbox allow-scripts")
            return self.reply(200, markup.encode(), "text/html; charset=utf-8", policy)
        assets = {"/": ("index.html", "text/html"), "/style.css": ("style.css", "text/css"),
                  "/studio.js": ("studio.js", "text/javascript"), "/game.js": ("game.js", "text/javascript"),
                  "/team.js": ("team.js", "text/javascript"),
                  "/player.js": ("player.js", "text/javascript"), "/player.css": ("player.css", "text/css")}
        if path not in assets:
            return self.reply(404, {"error": "Page not found."})
        filename, mime = assets[path]
        self.reply(200, (PUBLIC / filename).read_bytes(), mime + "; charset=utf-8")

    def do_POST(self):
        if not self.allowed():
            return
        if self.path == "/codex/responses":
            return self.reply(404, {"error": "Use the official Codex app server."})
        if self.path == "/mcp" and self.server.tool_authorization:
            return self.handle_tools()
        if self.headers.get("Origin") != f"{self.server.scheme}://{self.headers.get('Host')}":
            return self.reply(403, {"error": "Open Pocket Game Studio directly to make changes."})
        self.connection.settimeout(9)
        try:
            route = self.path.removeprefix("/api")
            mime = self.headers.get_content_type()
            limit = 2_000_000 if route == "/voice" else (32768 if route == "/team" else 8192)
            length = int(self.headers.get("Content-Length", 0))
            if not 1 <= length <= limit:
                return self.reply(413, {"error": "That message is too large or empty."})
            if route == "/voice" and self.path == "/api/voice":
                text = transcribe(self.rfile.read(length), mime)
                return self.reply(200, {"text": text})
            if self.path not in {"/api" + name for name in ("/auto", "/priority", "/retry", "/feedback", "/turn", "/project", "/play-session", "/team")}:
                return self.reply(404, {"error": "Action not found."})
            if mime != "application/json":
                return self.reply(415, {"error": "Expected a game studio request."})
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError("Expected a game studio request.")
            if route == "/team":
                action = body.get("action")
                if action == "device_check":
                    from device_checks import run_check
                    result = run_check(self.server.studio, body["version"], body["suite"], body["id"],
                                       body.get("candidate"), body.get("source", "published"))
                elif action == "launch":
                    result = self.server.studio.team.launch(body["version"],body["role"],body.get("goal"),body["id"],
                                                           campaign_candidate=body.get("campaign_candidate"))
                elif action == "cancel":
                    result = self.server.studio.team.cancel(body["id"])
                else:
                    raise ValueError("Choose a specialist action.")
                return self.reply(HTTPStatus.ACCEPTED, result)
            if route == "/play-session":
                action = body.get("action")
                if action == "start":
                    result = self.server.studio.launch_native(body["version"], body.get("launch_id"))
                elif action == "prepare":
                    result = self.server.studio.prepare_native(body["version"], body.get("parent_studio", False),
                                                               body.get("parent_studio_pid"), body.get("screen_activity_at"))
                elif action == "cancel_launch":
                    result = self.server.studio.cancel_native_launch(body["launch_id"])
                elif action == "capture":
                    result = self.server.studio.evidence.capture(body["session_id"], body["version"],
                                                                  body.get("arguments"), body.get("id"))
                else:
                    result = self.server.studio.play_session.request(action, body.get("session_id"),
                                                                      body.get("arguments"), body.get("id"))
                return self.reply(200, result)
            receipt = self.server.studio.submit(route, body)
            self.reply(HTTPStatus.ACCEPTED, {"accepted": True, **receipt})
        except (KeyError, ValueError, TypeError, AttributeError):
            self.reply(400, {"error": "The request was invalid or is no longer available. Refresh and try again."})
        except (OSError, RuntimeError) as exc:
            self.reply(503, {"error": str(exc) if isinstance(exc, RuntimeError) else "That action is unavailable."})

    def handle_tools(self):
        supplied = self.headers.get("Authorization", "").encode()
        if self.headers.get("Origin") is not None or not compare_digest(supplied, self.server.tool_authorization):
            return self.reply(403, {"error": "This connection is not authorized for studio tools."})
        self.connection.settimeout(9)
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 1 <= length <= getattr(self.server, "tool_body_limit", 8192) or self.headers.get_content_type() != "application/json":
                raise ValueError("Invalid tool request.")
            message = json.loads(self.rfile.read(length))
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                raise ValueError("Invalid tool request.")
            method = message.get("method")
            params = message.get("params", {})
            if not isinstance(params, dict):
                raise ValueError("Invalid tool parameters.")
        except (OSError, ValueError):
            return self.reply(400, {"jsonrpc": "2.0", "id": None,
                                    "error": {"code": -32600, "message": "Invalid tool request."}})
        if "id" not in message:
            return self.reply(202, b"")
        response = {"jsonrpc": "2.0", "id": message["id"]}
        if method == "initialize":
            version = params.get("protocolVersion")
            result = {"protocolVersion": version if version in ("2025-03-26", "2025-06-18", "2025-11-25")
                      else "2025-06-18", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "pocket-game-studio", "version": "1.0"},
                      "instructions": "These tools use the handheld's live studio. Use a receipt to check whether a "
                                      "build is ready. After release, choose it from Pocket Game Studio on the handheld."}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": getattr(self.server, "tool_list", studio_tools.TOOLS)}
        elif method == "tools/call":
            try:
                run_tool = getattr(self.server, "run_tool", None)
                name, args = params.get("name"), params.get("arguments", {})
                outcome = run_tool(name, args) if run_tool else studio_tools.call(self.server.studio, name, args)
                screenshot = outcome.pop("screenshot", None)
                images = outcome.pop("images", [])
                result = {"content": [{"type": "text", "text": json.dumps(outcome)}]}
                if screenshot is not None:
                    result["content"].append({"type": "image", "mimeType": "image/png",
                                              "data": b64encode(screenshot).decode()})
                for picture in images:
                    result["content"].append({"type": "image", "mimeType": picture["mime_type"],
                                              "data": b64encode(picture["data"]).decode()})
            except (KeyError, TypeError, ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
                result = {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
        else:
            return self.reply(200, {**response, "error": {"code": -32601, "message": "Tool method unavailable."}})
        return self.reply(200, {**response, "result": result})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--tls-cert")
    parser.add_argument("--tls-key")
    parser.add_argument("--private-address")
    parser.add_argument("--password-file", type=Path)
    args = parser.parse_args()
    local = args.bind == "127.0.0.1"
    if not local and (not args.tls_cert or not args.tls_key or not args.private_address
                      or args.bind == "0.0.0.0" or not args.password_file):
        parser.error("Use a specific private interface, trusted TLS certificate, private hostname and password file.")
    password = args.password_file.read_text().strip() if args.password_file else ""
    if args.password_file and len(password) < 16:
        parser.error("Choose an access password with at least 16 characters.")
    tool_token_file = os.environ.get("POCKET_STUDIO_TOOLS_TOKEN_FILE")
    if tool_token_file and (not local or args.password_file):
        parser.error("Studio tools require their own token on the local studio listener.")
    tool_token = Path(tool_token_file).read_text().strip() if tool_token_file else ""
    if tool_token_file and (len(tool_token) < 32 or not tool_token.isascii()):
        parser.error("Use a private studio tool token with at least 32 ASCII characters.")
    os.umask(0o077)
    studio = Studio(STATE)
    with ThreadingHTTPServer((args.bind, args.port), Handler) as server:
        server.studio = studio
        server.tool_authorization = f"Bearer {tool_token}".encode() if tool_token else None
        server.authorization = b"Basic " + b64encode(f"player:{password}".encode()) if password else None
        server.scheme = "http"
        server.hosts = {f"{name}:{args.port}" for name in
                        ({"localhost", "127.0.0.1"} if local else {args.private_address})}
        if args.tls_cert:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(args.tls_cert, args.tls_key)
            server.socket = context.wrap_socket(server.socket, server_side=True)
            server.scheme = "https"
        threading.Thread(target=studio.run, daemon=True).start()
        print(f"Pocket Game Studio is open at {server.scheme}://{args.private_address or args.bind}:{args.port}", flush=True)
        try:
            server.serve_forever()
        finally:
            studio.team.close()
            studio.native.commands.close()


if __name__ == "__main__":
    main()
