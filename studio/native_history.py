"""Release history, portable Git export and retirement of disposable launch copies."""
import gzip
import hashlib
import json
import logging
import os
import sqlite3
from pathlib import Path
import stat
import threading
import time
from uuid import UUID, uuid4


def copy_release(db, version):
    restored = db.execute("SELECT MAX(version)+1 FROM builds").fetchone()[0]
    db.execute("""INSERT INTO builds(version,game,note,released,lineage,script)
                  SELECT ?,game,?,?,lineage,script FROM builds WHERE version=?""",
               (restored, f"Restored build {version}.", time.time(), version))
    db.execute("""INSERT INTO native_builds(version,project_id,manifest,qualification,launch,content_id)
        SELECT ?,project_id,manifest,qualification,launch,content_id FROM native_builds WHERE version=?""",
               (restored, version))
    return restored


def restore_library_build(studio, db, body):
    lineage, version, expected = (body.get(k) for k in ("lineage", "version", "expected_latest"))
    if not all(type(v) is int for v in (lineage,version,expected)):
        raise ValueError("Choose an earlier release from this game.")
    request = str(UUID(body["id"]))
    prior = db.execute("SELECT lineage,source_version,prior_version,version FROM release_restores WHERE id=?",
                       (request,)).fetchone()
    if prior:
        if tuple(prior)[:3] != (lineage,version,expected):
            raise ValueError("This request belongs to another restore.")
        return {"version": prior["version"], "restored_from": version}
    latest = db.execute("SELECT MAX(version) FROM builds WHERE lineage=?", (lineage,)).fetchone()[0]
    row = db.execute("SELECT game FROM builds WHERE version=? AND lineage=?", (version,lineage)).fetchone()
    if not row or expected != latest or version >= expected:
        raise ValueError("The library changed. Choose an earlier release again.")
    if json.loads(row["game"]).get("format") == "native" and not studio.native.build(version):
        raise ValueError("The native archive is unavailable.")
    restored = copy_release(db, version)
    db.execute("INSERT INTO release_restores VALUES (?,?,?,?,?)", (request,lineage,version,expected,restored))
    return {"version":restored, "restored_from":version}


def restore_release(projects, identity, version, table, item_id):
    """Make a previous release current without resnapshotting a changing workspace."""
    build = projects.build(version)
    if not build or build["project_id"] != identity:
        raise ValueError("Select a release of the current project.")
    if table not in ("turns", "feedback"):
        raise ValueError("Unknown release request.")
    field = "build_version" if table == "turns" else "released"
    with projects.studio.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        request = db.execute(f"SELECT {field} FROM {table} WHERE id=?", (item_id,)).fetchone()
        if request is None:
            raise ValueError("The release request no longer exists.")
        if request[0]:
            prior = db.execute("SELECT project_id,content_id FROM native_builds WHERE version=?", (request[0],)).fetchone()
            if not prior or tuple(prior) != (identity, build["content_id"]):
                raise ValueError("This request already released another build.")
            restored = request[0]
        else:
            restored = copy_release(db, version)
            db.execute(f"UPDATE {table} SET {field}=? WHERE id=?", (restored, item_id))
    return {"version": restored, "restored_from": version, "project_id": identity, "published": True,
            "content_id": build["content_id"],
            "workspace": "Original working edits retained. Use project_fork_release to edit from this release."}


def source_path(name):
    parts = Path(name).parts
    return not any(p in (".godot", "__pycache__", ".git") for p in parts)


def quote_git_path(name):
    # Git fast-import accepts C-style octal byte escapes, including for UTF-8.
    return b'"' + b''.join(bytes([ch]) if 32 <= ch < 127 and ch not in (34, 92)
                           else b'\\%03o' % ch for ch in name.encode("utf-8")) + b'"'


def export_git_history(projects, identity):
    """A gzip-compressed git fast-import stream. Git is optional on the handheld."""
    projects.project(identity)
    with projects.studio.connect() as db:
        versions = db.execute("""SELECT b.version, b.released, b.note FROM builds b
            JOIN native_builds n ON n.version=b.version WHERE n.project_id=? ORDER BY b.version""",
                              (identity,)).fetchall()
    if not versions:
        raise ValueError("Publish the project before exporting its history.")
    root = projects.directory / "exports"
    root.mkdir(exist_ok=True)
    path = root / f"{identity}.git-stream.gz"
    temporary = path.with_suffix("." + uuid4().hex + ".pending")
    marks = {}
    try:
        with gzip.open(temporary, "wb", compresslevel=1) as out:
            for version, released, note in versions:
                build = projects.build(version)
                tree = []
                for name, info in sorted(build["manifest"].items()):
                    if not source_path(name):
                        continue
                    sha = info["sha256"]
                    if sha not in marks:
                        mark = len(marks) + 1
                        marks[sha] = mark
                        out.write(f"blob\nmark :{mark}\ndata {info['bytes']}\n".encode())
                        digest = hashlib.sha256()
                        with (projects.directory / "blobs" / sha).open("rb") as source:
                            if os.fstat(source.fileno()).st_size != info["bytes"]:
                                raise RuntimeError("Source archive length failed verification.")
                            for chunk in iter(lambda: source.read(262144), b""):
                                digest.update(chunk)
                                out.write(chunk)
                        if digest.hexdigest() != sha:
                            raise RuntimeError("Source archive verification failed.")
                        out.write(b"\n")
                    mode = "100755" if info["mode"] & 0o111 else "100644"
                    tree.append(f"M {mode} :{marks[sha]} ".encode() + quote_git_path(name) + b"\n")
                message = (f"Build {version}: {note}\n\n" + json.dumps(build["launch"], ensure_ascii=True)).encode()
                out.write(f"commit refs/heads/main\ncommitter Pocket Game Studio <studio@localhost> {int(released)} +0000\ndata {len(message)}\n".encode())
                out.write(message + b"\ndeleteall\n")
                out.writelines(tree)
                out.write(b"\n")
            out.write(b"done\n")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return {"path": str(path), "releases": len(versions), "latest": versions[-1][0], "bytes": path.stat().st_size,
            "format": "gzip-compressed git fast-import", "branch": "main",
            "download_url": f"/api/project/{identity}/source-history.git-stream.gz"}


def discard_clean_run(projects, launch_id, version, can_read=lambda: True, *, preview=False):
    """Called exclusively for a retired, Studio-owned launch. Preserve sidecar saves and changed files."""
    try:
        if UUID(launch_id).hex != launch_id:
            return False
    except (ValueError, AttributeError):
        return False
    root = projects.directory / "runs" / launch_id
    if root.is_symlink() or not root.is_dir():
        return False
    build = projects.build(version)
    if not build:
        return False
    manifest = build["manifest"]
    expected_dirs = {parent for n in manifest for parent in Path(n).parents} - {Path(".")}
    files = []
    dirs = []
    for path in root.rglob("*"):
        if not can_read():
            return None
        relative = path.relative_to(root)
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode) and relative in expected_dirs:
            dirs.append(path)
            continue
        info = manifest.get(str(relative))
        if not info or not stat.S_ISREG(mode) or path.stat().st_size != info["bytes"] or stat.S_IMODE(mode) != info["mode"]:
            return False
        digest = hashlib.sha256()
        blob = projects.directory / "blobs" / info["sha256"]
        if blob.is_symlink() or not blob.is_file() or blob.stat().st_size != info["bytes"]:
            return False
        with path.open("rb") as source, blob.open("rb") as retained:
            for chunk in iter(lambda: source.read(262144), b""):
                if retained.read(len(chunk)) != chunk:
                    return False
                if not can_read():
                    return None
                digest.update(chunk)
        if digest.hexdigest() != info["sha256"]:
            return False
        files.append(path)
    if len(files) != len(manifest):
        return False
    if preview:
        return True
    # Unlink only the inventory. Unexpected directory entries can never be removed.
    for path in files:
        path.unlink()
    for path in sorted(dirs, key=lambda p: len(p.parts), reverse=True):
        path.rmdir()
    root.rmdir()
    return True


def fork_release(projects, identity, version, title, request_id):
    """Materialize a selected release in a new editable project, once per request."""
    from uuid import uuid5
    build = projects.build(version)
    if not build or build["project_id"] != identity:
        raise ValueError("Select a release of the current project.")
    if not isinstance(title, str) or not 1 <= len(title.strip()) <= 60:
        raise ValueError("Name the editable copy (up to 60 characters).")
    new_id = str(uuid5(UUID(identity), json.dumps([request_id, version, title.strip()])))
    root = projects.directory / "projects" / new_id / "workspace"
    with projects.lock:
        with projects.studio.connect() as db:
            exists = db.execute("SELECT id FROM native_projects WHERE id=?", (new_id,)).fetchone()
        if not exists:
            source = projects.materialize(version, root)
            with projects.studio.connect() as db:
                db.execute("""INSERT INTO native_projects(id,title,description,engine,lineage,entrypoint,created)
                              VALUES (?,?,?,?,NULL,?,?)""",
                           (new_id, title.strip(), source["description"], source["engine"],
                            json.dumps(source["entrypoint"]), time.time()))
    return projects.project(new_id)


class LaunchRetirements:
    """Own all launch-copy workers until the project scheduler relinquishes the library."""
    def __init__(self):
        self.stopping = threading.Event()
        self.lock = threading.Lock()
        self.workers = set()

    def start(self, target, *args):
        def run():
            try:
                target(*args)
            finally:
                with self.lock:
                    self.workers.discard(threading.current_thread())
        with self.lock:
            if self.stopping.is_set():
                return
            worker = threading.Thread(target=run, name="retire-game-copy", daemon=True)
            self.workers.add(worker)
            worker.start()

    def close(self):
        with self.lock:
            self.stopping.set()
            workers = list(self.workers)
        for worker in workers:
            worker.join()


def retire_run(studio, launch_id, version, player=None):
    """Retire launch copies only once the foreground process group has finished."""
    if player is not None:
        # Closing Studio may leave a real player running. Stop observing it and
        # retain that copy. An already-finished player can still persist a receipt.
        while player.poll() is None:
            if studio.native.retirements.stopping.wait(.1):
                return
        if player.returncode != 0:
            return
        try:
            os.killpg(player.pid, 0)
        except ProcessLookupError:
            pass
        except PermissionError:
            return
        else:
            return
    try:
        if studio.database.exists():
            with studio.connect() as db:
                db.execute("INSERT OR IGNORE INTO retired_launches VALUES (?,?)", (launch_id, version))
            reclaim_retired(studio)
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        logging.info("Launch copy retained for inspection", exc_info=True)


def reclaim_retired(studio):
    # Pending receipts survive a competing foreground launch or Studio restart.
    def idle():
        return (not studio.native.retirements.stopping.is_set()
                and not Path("/run/pocket-game-studio-game-power/previous.json").exists()
                and (not studio.native_player or studio.native_player.poll() is not None))
    if not studio.retirement_lock.acquire(blocking=False):
        return
    try:
        # Give the performance lease time to expire when the game exits.
        for _ in range(10):
            if idle():
                break
            if studio.native.retirements.stopping.wait(.3):
                return
        if not studio.database.exists() or not idle():
            return
        with studio.connect() as db:
            rows = db.execute("SELECT launch_id,version FROM retired_launches").fetchall()
        for launch_id, version in rows:
            if not idle():
                break
            result = discard_clean_run(studio.native, launch_id, version, idle)
            if result is None:
                break
            with studio.connect() as db:
                db.execute("DELETE FROM retired_launches WHERE launch_id=?", (launch_id,))
    finally:
        studio.retirement_lock.release()
