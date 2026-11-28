"""Bind Pocket Game Studio conversations to official Codex threads with the right host tools."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import tempfile
from uuid import UUID


def save_atomic(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
            os.replace(temporary, path)
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)


def catalog_id(tools):
    ordered = sorted(tools, key=lambda tool: (tool.get("namespace") or "", tool["name"]))
    return hashlib.sha256(json.dumps(ordered, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def same_binding(adapter, old, new, cwd):
    original = adapter.db.execute("SELECT binding,cwd FROM sessions WHERE sid=?", (old,)).fetchone()
    current = adapter.db.execute("SELECT binding,cwd FROM sessions WHERE sid=?", (new,)).fetchone()
    if not original or not current or tuple(original) != tuple(current) or adapter.check(new) != cwd:
        raise ValueError("The Codex account, workspace, or route changed during the tool update.")


@contextmanager
def thread_for_operation(adapter, workspace, operation, definitions):
    """A repeated operation always returns to its native receipts, across tool updates."""
    cwd = str(workspace)
    original_file = workspace.with_suffix(".thread")
    manifest = workspace.with_suffix(".catalog.json")
    fingerprint = catalog_id(definitions)
    with workspace.with_suffix(".catalog.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if original_file.exists():
            original = str(UUID(original_file.read_text().strip()))
            if manifest.exists():
                segments = json.loads(manifest.read_text())
                if not isinstance(segments, list) or not segments or segments[0]["thread"] != original:
                    raise ValueError("The saved chat has an inconsistent Codex thread catalog.")
            else:
                # The old implementation recorded only the first native thread.
                segments = [{"thread": original, "catalog": None}]
            current = str(UUID(segments[-1]["thread"]))
            if adapter.check(current) != cwd:
                raise ValueError("The saved game workspace changed.")
            matches = [entry["thread"] for entry in segments if adapter.db.execute(
                "SELECT 1 FROM operations WHERE sid=? AND op=?", (entry["thread"], operation)).fetchone()]
            if len(matches) > 1:
                raise ValueError("The saved operation has ambiguous native receipts.")
            if matches or segments[-1]["catalog"] == fingerprint:
                sid = matches[0] if matches else current
                adapter.resume(sid, cwd)
            else:
                with adapter.lease(current):
                    # Match the adapter's own eligibility for a new operation.
                    # An uncertain effect without a stop or acceptance receipt
                    # must be reconciled on the exact original thread.
                    if adapter.db.execute(
                        """SELECT 1 FROM operations o WHERE o.sid=? AND o.done IS NULL
                           AND NOT EXISTS(SELECT 1 FROM stops s WHERE s.sid=o.sid AND s.op=o.op)
                           AND NOT EXISTS(SELECT 1 FROM accepted_effects a WHERE a.sid=o.sid AND a.op=o.op)
                           LIMIT 1""", (current,)
                    ).fetchone():
                        raise ValueError("Reconcile the unfinished Codex operation before changing this chat's tools.")
                    sid = adapter.start(cwd)
                    same_binding(adapter, current, sid, cwd)
                    segments.append({"thread": sid, "catalog": fingerprint})
                    save_atomic(manifest, json.dumps(segments))
        else:
            if manifest.exists():
                raise ValueError("The original native chat binding is missing.")
            sid = adapter.start(cwd)
            save_atomic(original_file, sid)
            save_atomic(manifest, json.dumps([{"thread": sid, "catalog": fingerprint}]))
        yield sid
