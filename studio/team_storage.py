"""Retain goal evidence once and reclaim disposable copies after successful playtests."""
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import stat
import tempfile
import time
from uuid import UUID

from native_projects import digest
from project_jobs import read_record


def compact_evidence(studio, identity):
    receipt = studio.evidence.get(identity)
    directory = studio.evidence.directory
    sources = []
    hashes = {}
    for art in receipt["artifacts"]:
        name, sha = art["name"], art["sha256"]
        if Path(name).name != name or len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
            raise ValueError("Invalid evidence manifest.")
        if art.get("storage") == "team-sha256":
            # Previously consolidated receipts may no longer have a per-session copy.
            hashes[sha] = art["bytes"]
            continue
        source = directory / identity / name
        if source.is_symlink() or not source.is_file() or source.stat().st_size != art["bytes"] or digest(source) != sha:
            raise ValueError("Evidence changed, retaining capture directory.")
        dest = directory / "team-blobs" / sha
        dest.parent.mkdir(exist_ok=True)
        if not dest.exists():
            with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as f:
                temp = Path(f.name)
            try:
                shutil.copyfile(source, temp)
                if digest(temp) != sha:
                    raise ValueError("Failed to verify evidence copy.")
                os.replace(temp, dest)
            finally:
                temp.unlink(missing_ok=True)
        if dest.is_symlink() or not dest.is_file() or digest(dest) != sha:
            raise ValueError("Stored evidence failed verification.")
        art["storage"] = "team-sha256"
        hashes[sha] = art["bytes"]
        sources.append(source)
    # Readers which already obtained an older manifest retry the canonical path.
    if sources:
        with studio.connect() as db:
            db.execute("UPDATE play_evidence SET manifest=? WHERE id=?", (json.dumps(receipt), identity))
        for source in sources:
            source.unlink(missing_ok=True)
    return hashes


def retire_team_storage(studio, goal_id):
    """Run only for this terminal goal. Failures preserve their private saves/configs."""
    with studio.connect() as db:
        goal = db.execute("SELECT state FROM team_goals WHERE id=?", (goal_id,)).fetchone()
        notes = [json.loads(r[0]) for r in db.execute("SELECT data FROM team_observations WHERE goal_id=?", (goal_id,))]
    if goal is None or goal[0] not in {"completed", "failed", "interrupted", "blocked", "cancelled"}:
        return
    pending = False
    has_finding = any(n.get("kind") in {"finding","candidate_finding"} for n in notes)
    hashes = {}
    for note in notes:
        if note.get("kind") == "capture":
            hashes.update(compact_evidence(studio, str(UUID(note["evidence_id"]))))
    for note in notes:
        if note.get("kind") != "private_play":
            continue
        run = str(UUID(note["job_id"]))
        root = studio.native.commands.directory / run
        record = read_record(root)
        if record and record.get("state") in {"starting", "running", "cancelling"}:
            pending = True
            continue
        if (root.is_symlink() or not record or record["job_id"] != run
                or record["project_id"] != note["project_id"] or not record.get("render_seconds")
                or record.get("render_cleanup_pending") is not False
                or record["state"] not in {"completed","failed","interrupted","cancelled"}):
            continue
        # Durable capture hashes prove these temporary copies can be recovered.
        captures = root / "captures"
        if captures.is_dir() and not captures.is_symlink():
            for path in captures.rglob("*"):
                if stat.S_ISREG(path.lstat().st_mode) and path.stat().st_size in hashes.values():
                    sha = digest(path)
                    dest = studio.evidence.directory / "team-blobs" / sha
                    if sha in hashes and dest.is_file() and digest(dest) == sha:
                        path.unlink()
        if goal[0] == "completed":
            for name in (("cache", "config") if has_finding else ("cache", "config", "saves")):
                disposable = root / name
                if disposable.is_dir() and not disposable.is_symlink():
                    shutil.rmtree(disposable)
    if not pending and goal[0] == "completed" and not has_finding and any(n.get("kind")=="private_play" for n in notes):
        private = studio.native.directory / "team-test-saves" / str(UUID(goal_id))
        if private.is_dir() and not private.is_symlink() and not private.parent.is_symlink():
            shutil.rmtree(private)
    return pending


def after_goal(studio, identity):
    try:
        for _ in range(6):
            if not retire_team_storage(studio, identity):
                break
            time.sleep(1)
    except Exception:
        logging.exception("Retained remaining specialist evidence and scratch data")
