"""Hand a maker request back to the scheduler while its team works."""
import json
from uuid import UUID

from game_team import TERMINAL as GOAL_TERMINAL

SCHEMA = """
CREATE TABLE IF NOT EXISTS lead_team_waits (
    table_name TEXT NOT NULL, item_id TEXT NOT NULL, version INTEGER NOT NULL REFERENCES builds(version),
    targets TEXT NOT NULL, next_step TEXT NOT NULL, armed INTEGER NOT NULL,
    PRIMARY KEY(table_name,item_id)
)
"""
ASSIGNMENTS = """CREATE TABLE IF NOT EXISTS lead_assignments(
    table_name TEXT NOT NULL, item_id TEXT NOT NULL, version INTEGER NOT NULL, goal_id TEXT NOT NULL,
    PRIMARY KEY(table_name,item_id,goal_id))"""
AFTER_ASSIGNMENT = ("Review each assigned specialist's result, including failures and remaining work. "
                    "Continue the original player request through its requested validation and release.")


def find_wait(db, table, identity):
    return db.execute("SELECT * FROM lead_team_waits WHERE table_name=? AND item_id=?",
                      (table, identity)).fetchone()


def outcomes(db, ids, version, *, validate=False):
    """Use the team's durable terminal marker even after ephemeral job files have been reclaimed."""
    items = []
    for ident in ids:
        goal = db.execute("SELECT version,role,state,result FROM team_goals WHERE id=?", (ident,)).fetchone()
        test = db.execute("SELECT version,delivery,error FROM team_device_qa WHERE id=?", (ident,)).fetchone()
        if goal is not None and test is None and goal["version"] == version:
            items.append({"id": ident, "kind": "specialist", "role": goal["role"], "state": goal["state"],
                          "pending": goal["state"] not in GOAL_TERMINAL, "result": goal["result"][:800]})
        elif test is not None and goal is None and test["version"] == version:
            items.append({"id": ident, "kind": "device_check", "delivery": test["delivery"],
                          "pending": test["delivery"] in ("new", "sent"), "error": test["error"]})
        elif validate:
            raise ValueError("Choose an existing, unambiguous specialist or device test from the selected build.")
        else:
            items.append({"id": ident, "kind": "unavailable", "pending": False})
    return items


def checkpoint(db, wait):
    return {"next_step": wait["next_step"], "version": wait["version"],
            "receipts": outcomes(db, json.loads(wait["targets"]), wait["version"])}

def record(db, table, identity, version, targets, step):
    db.execute("""INSERT INTO lead_team_waits(table_name,item_id,version,targets,next_step,armed)
                  VALUES (?,?,?,?,?,1) ON CONFLICT(table_name,item_id) DO UPDATE SET
                  version=excluded.version,targets=excluded.targets,next_step=excluded.next_step,armed=1""",
               (table, identity, version, json.dumps(targets), step))


def assigned(db, table, identity, version, goal_id):
    """Called inside the same transaction that accepts a maker's assignment."""
    if table not in ("turns", "feedback"):
        raise ValueError("Invalid assignment owner.")
    column = "target_version" if table == "turns" else "version"
    row = db.execute(f"SELECT status,{column} FROM {table} WHERE id=?", (identity,)).fetchone()
    if not row or row["status"] != "working" or row[column] not in (None, version):
        raise ValueError("Assign from an active request on the selected game.")
    if not db.execute("INSERT OR IGNORE INTO lead_assignments VALUES(?,?,?,?)",
                      (table, identity, version, goal_id)).rowcount:
        return
    previous = find_wait(db, table, identity)
    targets = [goal_id]
    step = AFTER_ASSIGNMENT
    if previous and previous["armed"]:
        if previous["version"] != version:
            raise ValueError("Finish the active team handoff before assigning another game.")
        targets = list(dict.fromkeys(json.loads(previous["targets"]) + targets))
        step = previous["next_step"]
    record(db, table, identity, version, targets, step)


def yield_to_device(studio, table, item, tool):
    """A specialist can reserve the hardware while the lead is already in a background round."""
    if not item.get("continuation") or not studio.team.device_jobs.reserved.is_set():
        return None
    version = item.get("target_version") if table == "turns" else item.get("version")
    if not version:
        return None
    with studio.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM team_device_qa WHERE delivery IN ('new','sent') LIMIT 1").fetchone():
            return None
        previous = find_wait(db, table, item["id"])
        step = previous["next_step"] if previous else "Continue the player's original request after the hardware test."
        # Global hardware reservations can belong to another game. Keep this
        # turn's own checkpoint and rely on claim() to wait for device admission.
        targets = json.loads(previous["targets"]) if previous else []
        record(db, table, item["id"], version, targets, step)
    return {"continuation_saved": True, "executed": False, "tool": tool,
            "message": "The handheld needs memory for a team device test. This tool did not run. End this reply; the same request will resume with its earlier results."}


def save(studio, table, identity, version, ids, next_step):
    if table not in ("turns", "feedback") or type(version) is not int:
        raise ValueError("Choose a game build for this team handoff.")
    if not isinstance(ids, list) or not 1 <= len(ids) <= 32:
        raise ValueError("Choose between one and 32 task or device check IDs.")
    targets = list(dict.fromkeys(str(UUID(value)) for value in ids))
    step = next_step.strip()
    if not 1 <= len(step) <= 1200:
        raise ValueError("Describe what remains to do after this work finishes.")
    with studio.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        bound_version = "target_version" if table == "turns" else "version"
        row = db.execute(f"SELECT status,{bound_version} AS version FROM {table} WHERE id=?", (identity,)).fetchone()
        if not row or row["status"] != "working" or (row["version"] is not None and row["version"] != version):
            raise ValueError("Wait from an active request on the selected build.")
        previous = find_wait(db, table, identity)
        if previous and previous["armed"]:
            if previous["version"] != version:
                raise ValueError("Finish the active team handoff before waiting on another game.")
            targets = list(dict.fromkeys(json.loads(previous["targets"]) + targets))
        reports = outcomes(db, targets, version, validate=True)
        if not any(r["pending"] for r in reports):
            return {"continuation_saved": False, "receipts": reports,
                    "message": "These receipts have settled. Inspect the results and continue in this turn."}
        record(db, table, identity, version, targets, step)
        return {"continuation_saved": True, "receipts": reports,
                "message": "Your next step is saved. End this reply to free the handheld. The maker will resume the same request when these results settle."}
