"""Persistent, independently scheduled specialist goals for Pocket Game Studio."""
import json
import re
import sqlite3
from pathlib import Path
import threading
import time
from uuid import UUID, uuid4, uuid5

ROLES = {
    "playtester": "Play the supplied route using player controls. Look for confusion, discoverability, collision, animation and pacing failures. Capture actual gameplay.",
    "qa": "Triage observations against exact builds, group duplicate reports, reproduce defects and file actionable feedback. Distinguish hypotheses from observed failures.",
    "engine": "Implement or improve the engine, physics and device integration. Preserve compatibility with existing games and saves.",
    "level": "Design functional spaces, progression, traversal and environmental wayfinding.",
    "art": "Develop art direction, branding, environment art, coherent lighting and reusable assets.",
    "animation": "Create and verify character poses, contact, locomotion and transitions against the actual gameplay.",
    "audio": "Design sound and music, balance levels and verify triggers. Keep unattended tests silent.",
    "gameplay": "Design and implement mechanics, controls, combat and game feel.",
    "performance": "Measure frame delivery and memory, isolate a cause, then compare on the same route.",
    "accessibility": "Evaluate controls, legibility, difficulty and ways different players can reach the goal.",
    "release": "Verify candidate behavior and rollback readiness using evidence and exact versions.",
}
TERMINAL = {"completed", "blocked", "failed", "cancelled", "interrupted"}
READ_ONLY = {"playtester", "qa", "accessibility", "release"}


def external_power(root=Path("/sys/class/power_supply")):
    lines = []
    charging = False
    for supply in root.glob("*"):
        try:
            if (supply / "type").read_text().strip() == "Battery":
                charging |= (supply / "status").read_text().strip() == "Charging"
            else:
                lines.append((supply / "online").read_text().strip() == "1")
        except OSError:
            continue
    # A full battery can be unplugged. Prefer the supply's actual line state.
    return any(lines) if lines else charging


def capacity(sample, plugged):
    # Keep memory for the lead agent and the game. Additional sessions cost
    # memory even when the subscription runs inference off-device.
    available = sample.get("available_mib")
    if available is None or sample.get("foreground_active") or available < 270:
        return 0
    return 2 if plugged and available >= 510 else 1


class GameTeam:
    def __init__(self, studio, *, runner=None, autostart=True):
        self.studio = studio
        from device_qa_queue import DeviceQueue
        self.device_jobs = DeviceQueue(studio)
        self.runner = runner
        self.autostart = autostart
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.active = {}
        self.scheduler = None
        self.closed = False
        with studio.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS team_goals(
                    id TEXT PRIMARY KEY, version INTEGER NOT NULL REFERENCES builds(version),
                    role TEXT NOT NULL, goal TEXT NOT NULL, state TEXT NOT NULL,
                    activity TEXT NOT NULL, result TEXT NOT NULL DEFAULT '',
                    steps INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL, updated REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS team_observations(
                    seq INTEGER PRIMARY KEY, goal_id TEXT NOT NULL REFERENCES team_goals(id),
                    data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS team_canvas_drafts(
                    goal_id TEXT PRIMARY KEY REFERENCES team_goals(id),source TEXT NOT NULL,
                    screenshot_sha256 TEXT NOT NULL,updated REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS team_command_handoffs(
                    goal_id TEXT NOT NULL REFERENCES team_goals(id),job_id TEXT NOT NULL,
                    round INTEGER NOT NULL,PRIMARY KEY(goal_id,job_id));
                CREATE TABLE IF NOT EXISTS team_device_yields(
                    goal_id TEXT PRIMARY KEY REFERENCES team_goals(id),round INTEGER NOT NULL);
                CREATE INDEX IF NOT EXISTS team_notes ON team_observations(goal_id,seq);
            """)
            db.execute("""UPDATE team_goals SET state='queued',activity='Waiting for device QA',updated=?
                          WHERE state='running' AND EXISTS(SELECT 1 FROM team_device_yields y
                          WHERE y.goal_id=team_goals.id AND y.round=team_goals.steps)""",(time.time(),))
            # After the confirmed wait tool, this specialist cannot submit another
            # action during its turn. A producer restart can safely resume after the
            # existing command, including when the command already settled.
            from project_jobs import read_record
            for goal_id, job_id in db.execute("""SELECT g.id,h.job_id FROM team_goals g JOIN team_command_handoffs h
                                                ON h.goal_id=g.id AND h.round=g.steps WHERE g.state='running'""").fetchall():
                receipt = read_record(studio.native.commands.directory / str(UUID(job_id)))
                if receipt and receipt.get("project_id")==goal_id and receipt.get("job_id")==job_id:
                    db.execute("UPDATE team_goals SET state='waiting',activity='Checking saved command receipts',updated=? WHERE id=?",
                               (time.time(),goal_id))
            interrupted = [r[0] for r in db.execute("SELECT id FROM team_goals WHERE state IN ('running','cancelling')")]
            db.execute("""UPDATE team_goals SET state='interrupted',activity='Studio restarted',
                          result='Review saved receipts before starting more work.',updated=?
                          WHERE state IN ('running','cancelling')""", (time.time(),))
            pending = db.execute("SELECT 1 FROM team_goals WHERE state IN ('queued','waiting') LIMIT 1").fetchone()
            waiting_ids = {r[0] for r in db.execute("SELECT id FROM team_goals WHERE state IN ('waiting','queued')")}
        studio.native.commands.bound_specialist_pending(waiting_ids)
        for identity in interrupted:
            self._stop_jobs(identity)
            self.reconcile_edits(identity)
        if pending or self.device_jobs.reserved.is_set():
            self._start()

    def device_qa(self, version, command, request_id, files=None, candidate=None, render_seconds=0, source="published"):
        with self.lock:
            identity=self.device_jobs.submit(version,command,request_id,files,candidate,render_seconds,source)
            self._start()
        return self.device_qa_result(identity)

    def device_qa_result(self, job_id):
        return self.device_jobs.result(job_id)

    def device_qa_list(self, version=None):
        return self.device_jobs.list(version)

    def save_device_yield(self, identity, checkpoint):
        with self.studio.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            goal=db.execute("SELECT steps,state FROM team_goals WHERE id=?",(identity,)).fetchone()
            if goal is None or goal["state"]!="running":
                raise ValueError("Only the active specialist can yield its slot.")
            db.execute("INSERT OR REPLACE INTO team_device_yields VALUES(?,?)",(identity,goal["steps"]))
            db.execute("INSERT INTO team_observations(goal_id,data) VALUES(?,?)",(identity,json.dumps(
                {"kind":"yield","summary":str(checkpoint)[:1200],"time":time.time()})))

    def _start(self):
        with self.lock:
            if self.closed:
                raise RuntimeError("The game team is shutting down.")
            if self.autostart and self.scheduler is None:
                self.scheduler = threading.Thread(target=self._schedule, daemon=True, name="game-team")
                self.scheduler.start()
            self.wake.set()

    def launch(self, version, role, goal=None, request_id=None, *, maker=None, campaign_candidate=None):
        if type(version) is not int or not isinstance(role, str) or not role.strip() or len(role)>48 or not role.isprintable():
            raise ValueError("Choose a game and name a team role.")
        identity = str(UUID(request_id)) if request_id is not None else str(uuid4())
        role=role.strip().lower()
        plan=None
        if campaign_candidate is not None:
            raise ValueError("Supply a natural-language playtest goal. This installation has no game-specific campaign pack.")
        if not isinstance(goal,str) or not goal.strip() or len(goal)>12000:
            raise ValueError("Describe a goal in up to 12,000 characters.")
        goal=goal.strip()
        with self.studio.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM builds WHERE version=?", (version,)).fetchone():
                raise ValueError("Choose an existing game build.")
            old = db.execute("SELECT version,role,goal FROM team_goals WHERE id=?", (identity,)).fetchone()
            if old and tuple(old)!=(version,role,goal):
                raise ValueError("This request ID already refers to another goal.")
            if old:
                first=db.execute("SELECT data FROM team_observations WHERE goal_id=? ORDER BY seq LIMIT 1",(identity,)).fetchone()
                first=json.loads(first[0]) if first else {}
                stored=first.get("campaign") if first.get("kind")=="assigned_campaign" else None
                if stored != plan:
                    raise ValueError("This request ID already has a different playtest assignment.")
            if not old:
                now=time.time()
                db.execute("""INSERT INTO team_goals(id,version,role,goal,state,activity,created,updated)
                              VALUES(?,?,?,?,'queued','Waiting for a specialist',?,?)""", (identity,version,role,goal,now,now))
                if plan:
                    note={"kind":"assigned_campaign","summary":"Full muted campaign and encounter review","time":now,"campaign":plan}
                    db.execute("INSERT INTO team_observations(goal_id,data) VALUES(?,?)",(identity,json.dumps(note)))
            if maker:
                import lead_handoff
                lead_handoff.assigned(db, *maker, version, identity)
        self._start()
        return self.get(identity)

    def list(self, version=None):
        with self.studio.connect() as db:
            rows=db.execute("""SELECT * FROM team_goals WHERE (? IS NULL OR version=?)
                               ORDER BY created DESC LIMIT 100""", (version,version))
            return [dict(row) for row in rows]

    def get(self, identity):
        with self.studio.connect() as db:
            row=db.execute("SELECT * FROM team_goals WHERE id=?", (str(UUID(identity)),)).fetchone()
            if row is None:
                raise ValueError("Unknown specialist goal.")
            observations=db.execute("SELECT data FROM team_observations WHERE goal_id=? ORDER BY seq",(identity,))
            return {**dict(row),"observations":[json.loads(x[0]) for x in observations]}

    def wait_for_command(self, identity, job_id):
        record = self.studio.native.commands.get(identity, str(UUID(job_id)))
        with self.studio.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            goal = db.execute("SELECT state,steps FROM team_goals WHERE id=?", (identity,)).fetchone()
            if goal is None or goal["state"] != "running":
                raise ValueError("Only a running specialist can hand off its command.")
            earlier = db.execute("SELECT round FROM team_command_handoffs WHERE goal_id=? AND job_id=?",
                                 (identity, job_id)).fetchone()
            if earlier and earlier[0] != goal["steps"]:
                raise ValueError("This command already resumed the specialist. Inspect its saved outcome.")
            db.execute("INSERT OR IGNORE INTO team_command_handoffs VALUES(?,?,?)", (identity, job_id, goal["steps"]))
        return {"job_id":job_id,"state":record["state"],"resume_after_command":True}

    def has_handoff(self, identity):
        with self.studio.connect() as db:
            return bool(db.execute("""SELECT 1 FROM team_command_handoffs h JOIN team_goals g ON g.id=h.goal_id
                                      WHERE g.id=? AND h.round=g.steps AND g.state IN ('running','waiting')""", (identity,)).fetchone())

    def draft(self, identity):
        with self.studio.connect() as db:
            row = db.execute("""SELECT g.version AS base_version,g.id AS goal_id,d.source,d.screenshot_sha256,d.updated
                                FROM team_goals g JOIN team_canvas_drafts d ON d.goal_id=g.id WHERE g.id=?""",
                             (str(UUID(identity)),)).fetchone()
        if not row:
            raise ValueError("This specialist has no tested Canvas draft.")
        return dict(row)

    def note(self, identity, kind, summary, **receipt):
        data={"kind":kind, "summary":str(summary)[:1200], "time":time.time(), **receipt}
        with self.studio.connect() as db:
            db.execute("INSERT INTO team_observations(goal_id,data) VALUES(?,?)",(identity,json.dumps(data)))
        return data

    def reconcile_edits(self, identity):
        """Inspect unresolved writes after a restart. Observation never replays an edit."""
        from native_projects import digest
        notes = self.get(identity)["observations"]
        settled = {n.get("operation") for n in notes if n["kind"] in {"edit", "edit_error", "edit_recovery"}}
        for n in notes:
            if n["kind"] != "edit_intent" or n["operation"] in settled:
                continue
            try:
                path = self.studio.native.path(n["project_id"], n["path"])
                actual = digest(path) if path.exists() else None
                if actual == n["sha256"]:
                    outcome = "intended bytes present"
                elif actual == n["previous_sha256"]:
                    outcome = "previous bytes present"
                else:
                    outcome = "current bytes differ; inspect before continuing"
            except (OSError, ValueError, RuntimeError):
                outcome = "current bytes unavailable"
            self.note(identity, "edit_recovery", n["path"] + ": " + outcome, operation=n["operation"], path=n["path"])

    def activity(self, identity, label):
        with self.studio.connect() as db:
            db.execute("""UPDATE team_goals SET activity=?,updated=? WHERE id=? AND state='running'""",
                       (str(label)[:200],time.time(),identity))

    def cancel(self, identity):
        with self.lock, self.studio.connect() as db:
            if identity in self.active:
                self.active[identity][1].set()
                db.execute("UPDATE team_goals SET state='cancelling',activity='Stopping specialist',updated=? WHERE id=? AND state='running'",
                           (time.time(),identity))
            else:
                db.execute("""UPDATE team_goals SET state='cancelled',activity='Cancelled',updated=?
                              WHERE id=? AND state IN ('queued','waiting')""",(time.time(),identity))
        self._stop_jobs(identity)
        self.wake.set()
        return self.get(identity)

    def _stop_jobs(self, identity):
        from project_jobs import PENDING
        notes = self.get(identity)["observations"]
        private_runs = {(n["project_id"], n["job_id"]) for n in notes if n["kind"] == "private_play"}
        for row in self.studio.native.commands.records():
            owned = row["project_id"] == identity or (row["project_id"], row["job_id"]) in private_runs
            if owned and row["state"] in PENDING:
                self.studio.native.commands.get(row["project_id"],row["job_id"],True)

    def tick(self):
        with self.lock:
            if self.closed:
                return
            if self.device_jobs.advance(bool(self.active)):
                return
            with self.studio.connect() as db:
                pending=db.execute("""SELECT g.*,b.lineage FROM team_goals g JOIN builds b ON g.version=b.version
                                      WHERE g.state IN ('queued','waiting') ORDER BY g.updated,g.created,g.id""").fetchall()
            if not pending:
                return
            from project_jobs import PENDING
            pending_commands = {r["project_id"] for r in self.studio.native.commands.records() if r["state"] in PENDING}
            with self.studio.connect() as db:
                owners = {r["id"]:r["lineage"] for r in db.execute("SELECT g.id,g.role,b.lineage FROM team_goals g JOIN builds b ON b.version=g.version")
                          if r["id"] in pending_commands and r["role"] not in READ_ONLY}
            sample = self.studio.native.commands.monitor.sample()
            limit = capacity(sample,external_power())
            waiting_labels = []
            eligible = []
            for row in pending:
                identity = row["id"]
                writer_busy = row["role"] not in READ_ONLY and (
                    any(other != identity and lineage == row["lineage"] for other,lineage in owners.items()) or
                    any(lineage == row["lineage"] and role not in READ_ONLY for _,_,lineage,role in self.active.values()))
                if identity in pending_commands:
                    label = "Waiting for command receipts"
                elif writer_busy:
                    label = "Waiting for the project’s current editor"
                elif not limit:
                    label = "Waiting for foreground play or more memory"
                elif len(self.active) >= limit:
                    label = "Ready · waiting for a worker slot"
                else:
                    eligible.append(row)
                    label = "Ready for a specialist"
                if row["activity"] != label:
                    waiting_labels.append((label, identity))
            # Labels do not change a goal's place in line. At round completion
            # _run advances updated, rotating it behind other ready goals.
            if waiting_labels:
                with self.studio.connect() as db:
                    db.executemany("UPDATE team_goals SET activity=? WHERE id=? AND state IN ('queued','waiting')",waiting_labels)
            for row in eligible:
                identity = row["id"]
                with self.studio.connect() as db:
                    changed=db.execute("""UPDATE team_goals SET state='running',steps=steps+1,
                                          activity='Reading goal and saved receipts',updated=? WHERE id=? AND state=?""",
                                       (time.time(),identity,row["state"])).rowcount
                if changed:
                    stop=threading.Event()
                    worker=threading.Thread(target=self._run,args=(identity,stop),daemon=True,name="specialist-"+row["role"])
                    self.active[identity]=(worker,stop,row["lineage"],row["role"])
                    worker.start()
                    # Sample memory again after starting one client.
                    return

    def _run(self, identity, stop):
        state, result = "interrupted", "The specialist stopped before recording an outcome. Check retained receipts."
        try:
            if self.runner is None:
                from game_team_worker import run_goal
                runner=run_goal
            else:
                runner=self.runner
            state,result=runner(self,self.get(identity),stop)
            if state not in {"completed","waiting","queued","blocked"}:
                raise RuntimeError("Specialist returned an unknown outcome.")
        except Exception as exc:
            state,result="failed",str(exc)[:1200] or type(exc).__name__
        finally:
            with self.lock:
                with self.studio.connect() as db:
                    yielded=db.execute("""SELECT 1 FROM team_device_yields y JOIN team_goals g ON g.id=y.goal_id
                                          WHERE g.id=? AND g.state='running' AND g.steps=y.round""",(identity,)).fetchone()
                if self.closed and yielded:
                    state,result="queued","Checkpoint saved before Studio stopped."
                elif self.closed and state != "cancelled" and self.has_handoff(identity):
                    state, result = "waiting", "Checking the saved command after Studio restart."
                elif stop.is_set():
                    state,result=("interrupted","Studio stopped. Review prior actions before continuing.") if self.closed else ("cancelled","Cancelled. Prior actions and observations are retained.")
                with self.studio.connect() as db:
                    db.execute("UPDATE team_goals SET state=?,activity=?,result=?,updated=? WHERE id=?",
                               (state,{"waiting":"Waiting for command receipts","queued":"Continuing goal"}.get(state,state.capitalize()),result,time.time(),identity))
                self.active.pop(identity,None)
                self.wake.set()
            if state in TERMINAL:
                from team_storage import after_goal
                after_goal(self.studio, identity)

    def _schedule(self):
        while not self.closed:
            self.wake.wait(2)
            self.wake.clear()
            try:
                self.tick()
                with self.lock:
                    if not self.active:
                        with self.studio.connect() as db:
                            pending = db.execute("SELECT 1 FROM team_goals WHERE state IN ('queued','waiting') LIMIT 1").fetchone()
                        if not pending and not self.device_jobs.reserved.is_set():
                            self.scheduler = None
                            return
            except (OSError,RuntimeError,sqlite3.OperationalError):
                # Storage contention must never retire the scheduler while a
                # goal is waiting. The durable queue is sampled again next tick.
                if self.closed:
                    return

    def close(self):
        with self.lock:
            self.closed=True
            tasks=list(self.active.items())
            for _,(_,stop,_,_) in tasks:
                stop.set()
            self.wake.set()
        scheduler = self.scheduler
        if scheduler:
            scheduler.join(timeout=3)
        for identity,(worker,*_) in tasks:
            if not self.has_handoff(identity):
                self._stop_jobs(identity)
            worker.join(timeout=4)
