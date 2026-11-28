"""Project-bound maker presentation and durable unsent-note context."""
import hashlib
import json
import os

PENDING_JOBS = {"queued", "waiting_resources", "starting", "running", "cancelling"}


def failure_details(item):
    """Keep the exact diagnostic text even when progress activity also exists."""
    steps = list(item.get("activity") or [])
    for key in ("reply", "error"):
        value = item.get(key)
        if value and value not in steps:
            steps.append(value)
    return steps or ["No diagnostic was recorded for this attempt."]


def related_jobs(state, project_id):
    if not project_id:
        return []
    return sorted((job for job in state.get("native_jobs", [])
                   if job.get("project_id") == project_id and job.get("state") in PENDING_JOBS),
                  key=lambda job: job.get("created") or 0)


def work_message(jobs, title, session_id=None):
    if not jobs:
        return ""
    job = next((job for job in jobs if job.get("state") == "waiting_resources"), jobs[-1])
    reason = job.get("reason") or job.get("message") or "Waiting for project work."
    if job.get("state") == "waiting_resources":
        resources = job.get("resources") or {}
        this_game = bool(session_id and resources.get("session_id") == session_id
                         and resources.get("foreground_active"))
        if this_game and job.get("render_seconds"):
            return "Your update needs a graphics check. Finish playing when you’re ready."
        if this_game and "memory" in reason.lower():
            return "Your update is waiting for you to finish playing."
        if "memory" in reason.lower():
            return "Your update is waiting for more room on the device."
        if "project command" in reason.lower() or "project work" in reason.lower():
            return "Your update is waiting for earlier work to finish."
        if "foreground" in reason.lower():
            return "Your update is waiting while a game opens."
        return "Your update is waiting. Open Activity for details."
    return {"queued": "Your note is queued.", "starting": "Getting ready to work on your update…",
            "running": "Your game partner is working on your update.",
            "cancelling": "Stopping this work safely…"}.get(job.get("state"), "Checking your update…")


def session_label(status, version):
    label = "Game paused" if status.get("paused") is True else "Game running" if status.get("paused") is False else "Checking game pause"
    return f"{label} · Build {version}"


DRAFT_HEADER = "POCKET_ARCADE_DRAFT_V1\n"


def _context_valid(context):
    return (context is None or isinstance(context, dict) and
            (context.get("unavailable") is True or
             isinstance(context.get("version"), int) and
             bool(context.get("project_id")) and bool(context.get("session_id"))))


def read_draft(draft_path):
    if not draft_path or not draft_path.is_file():
        return "", None
    raw = draft_path.read_text()
    if not raw.startswith(DRAFT_HEADER):
        return raw, load_context(draft_path, raw)
    try:
        value = json.loads(raw[len(DRAFT_HEADER):])
        if (not isinstance(value, dict) or not isinstance(value.get("text"), str)
                or "context" not in value or not _context_valid(value["context"])):
            raise ValueError("Invalid draft record")
        return value["text"], value["context"]
    except (ValueError, KeyError, TypeError):
        # Keep recoverable words visible, but never reinterpret a damaged
        # native record as a legacy generic note for the current game.
        return raw, {"unavailable": True}


def write_draft(draft_path, text, context):
    if not draft_path:
        return
    if not _context_valid(context):
        raise ValueError("Invalid draft context")
    # Text and its original build/evidence context commit as one record.
    # Empty notes use the same replacement protocol, so an interrupted clear
    # restores either the previous bound note or a complete empty record.
    value = DRAFT_HEADER + json.dumps({"text": text, "context": context}, ensure_ascii=False)
    temporary = draft_path.with_name(draft_path.name + ".tmp")
    with temporary.open("w") as stream:
        stream.write(value)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, draft_path)
    directory = os.open(draft_path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def newer_build(builds, project_id, current_version):
    if not project_id or not isinstance(current_version, int):
        return None
    return max((build for build in builds if build.get("game", {}).get("format") == "native"
                and build["game"].get("project_id") == project_id
                and build.get("version", 0) > current_version),
               key=lambda build: build["version"], default=None)


def note_context(status, version, evidence):
    if not status.get("project_id") or not status.get("session_id") or not isinstance(version, int):
        return None
    result = {"project_id": status["project_id"], "version": version, "session_id": status["session_id"]}
    if (evidence and evidence.get("session_id") == result["session_id"]
            and evidence.get("version") == version and evidence.get("project_id") == result["project_id"]):
        result["evidence_id"] = evidence["id"]
    return result


def context_path(draft_path):
    return draft_path.with_name(draft_path.name + ".context.json") if draft_path else None


def load_context(draft_path, text):
    if draft_path and draft_path.is_file() and draft_path.read_text().startswith(DRAFT_HEADER):
        saved_text, context = read_draft(draft_path)
        return context if saved_text == text else {"unavailable": True}
    path = context_path(draft_path)
    if not text or not path or not path.exists():
        return None
    try:
        value = json.loads(path.read_text())
        if (value.pop("text_sha256") != hashlib.sha256(text.encode()).hexdigest()
                or not isinstance(value.get("version"), int) or not value.get("project_id")):
            raise ValueError("Draft context does not match")
        return value
    except (OSError, ValueError, KeyError, TypeError):
        return {"unavailable": True}


def save_context(draft_path, text, context):
    path = context_path(draft_path)
    if not path:
        return
    if not text or context is None:
        path.unlink(missing_ok=True)
        return
    value = {**context, "text_sha256": hashlib.sha256(text.encode()).hexdigest()}
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False))
    os.replace(temporary, path)
