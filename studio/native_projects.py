"""Native project workspaces, immutable source builds and command receipts.

Commands deliberately use the studio account and real filesystem. The selected
working directory provides project context, not an operating-system sandbox.
"""

from base64 import b64decode, b64encode
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import threading
import time
from uuid import UUID, uuid4
from project_jobs import ProjectJobs
from native_images import read_image
from native_history import LaunchRetirements


def excluded_from_build(relative):
    parts = Path(relative).parts
    if set(parts) & {".git", "__pycache__"}:
        return True
    if ".godot" in parts:
        tail = parts[parts.index(".godot") + 1:]
        # A direct runtime project launch needs imported textures/audio and
        # script registrations. These are build artifacts, unlike editor UI,
        # transient locks and machine-specific shader caches. An exported .pck
        # remains an equally valid project artifact/entrypoint.
        return bool(tail) and tail[0] not in {
            "imported", "global_script_class_cache.cfg", "uid_cache.bin", "extension_list.cfg"}
    return False


def digest(path, *, copy_to=None):
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(chunk)
            if copy_to is not None:
                copy_to.write(chunk)
    return value.hexdigest()


def launch_configuration(engine, entrypoint, *, origin="published"):
    if not isinstance(engine, str) or not engine.strip():
        raise ValueError("Name the project's engine.")
    if (not isinstance(entrypoint, list) or any(not isinstance(arg, str) or "\0" in arg for arg in entrypoint)
            or (entrypoint and not entrypoint[0].strip())):
        raise ValueError("The launch command must be an argument list with a valid executable.")
    return {"engine": engine.strip(), "entrypoint": list(entrypoint), "origin": origin}


def build_identity(manifest, launch):
    """Identity of stored files and declared launch, not external host binaries."""
    encoded = json.dumps({"manifest": manifest, "launch": launch}, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


class NativeProjects:
    @property
    def image_assets(self):
        from native_image_assets import ImageAssets
        return ImageAssets(self)

    def __init__(self, studio, directory):
        self.studio = studio
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.retirements = LaunchRetirements()
        self.commands = ProjectJobs(self.directory / "jobs", before_close=self.retirements.close)
        self.lock = threading.RLock()
        with studio.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS native_projects (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL, description TEXT NOT NULL,
                    engine TEXT NOT NULL, lineage INTEGER, entrypoint TEXT NOT NULL, created REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS native_builds (
                    version INTEGER PRIMARY KEY REFERENCES builds(version),
                    project_id TEXT NOT NULL REFERENCES native_projects(id),
                    manifest TEXT NOT NULL, qualification TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS play_evidence (
                    id TEXT PRIMARY KEY, version INTEGER REFERENCES builds(version),
                    session_id TEXT NOT NULL, manifest TEXT NOT NULL, created REAL NOT NULL
                );
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(native_builds)")}
            for name in ("launch", "content_id"):
                if name not in columns:
                    db.execute(f"ALTER TABLE native_builds ADD COLUMN {name} TEXT")
            # Old versions never stored their launch arguments. Freeze the last
            # available project arguments once, preserving the engine advertised
            # by that release and recording the migration's provenance honestly.
            for row in db.execute("""SELECT native_builds.version,native_builds.manifest,builds.game,
                native_projects.engine,native_projects.entrypoint FROM native_builds
                JOIN native_projects ON native_projects.id=native_builds.project_id
                JOIN builds ON builds.version=native_builds.version WHERE native_builds.launch IS NULL""").fetchall():
                metadata = json.loads(row["game"])
                launch = launch_configuration(metadata.get("engine") or row["engine"], json.loads(row["entrypoint"]),
                                              origin="legacy_project_configuration")
                db.execute("UPDATE native_builds SET launch=?,content_id=? WHERE version=?",
                           (json.dumps(launch), build_identity(json.loads(row["manifest"]), launch), row["version"]))

    def projects(self):
        with self.studio.connect() as db:
            identities = [row[0] for row in db.execute("SELECT id FROM native_projects ORDER BY created DESC")]
        return [self.project(identity) for identity in identities]

    def project(self, identity):
        identity = str(UUID(identity))
        with self.studio.connect() as db:
            row = db.execute("SELECT * FROM native_projects WHERE id=?", (identity,)).fetchone()
        if row is None:
            raise ValueError("Choose a native project from the library.")
        return {**dict(row), "entrypoint": json.loads(row["entrypoint"]),
                "workspace": str(self.directory / "projects" / identity / "workspace")}

    def build(self, version):
        with self.studio.connect() as db:
            row = db.execute("SELECT * FROM native_builds WHERE version=?", (version,)).fetchone()
        if row is None:
            return None
        result = {**dict(row), "manifest": json.loads(row["manifest"]), "launch": json.loads(row["launch"]),
                  "qualification": json.loads(row["qualification"])}
        if result["content_id"] != build_identity(result["manifest"], result["launch"]):
            raise RuntimeError("The stored native build's files or launch metadata failed its integrity check.")
        return result

    def create(self, title, description, engine, entrypoint):
        if not isinstance(title, str) or not title.strip() or len(title) > 60:
            raise ValueError("Give the native project a short title.")
        if not isinstance(description, str):
            raise ValueError("Describe the project and name its engine.")
        launch = launch_configuration(engine, entrypoint)
        identity = str(uuid4())
        root = self.directory / "projects" / identity / "workspace"
        root.mkdir(parents=True)
        with self.studio.connect() as db:
            db.execute("INSERT INTO native_projects VALUES (?,?,?,?,NULL,?,?)",
                       (identity, title.strip(), description, launch["engine"], json.dumps(launch["entrypoint"]), time.time()))
        return self.project(identity)

    def configure(self, identity, engine, entrypoint):
        project = self.project(identity)
        launch = launch_configuration(engine, entrypoint)
        with self.studio.connect() as db:
            db.execute("UPDATE native_projects SET engine=?,entrypoint=? WHERE id=?",
                       (launch["engine"], json.dumps(launch["entrypoint"]), project["id"]))
        return {"project": self.project(identity), "message": "Working project launch updated. Publish a new build to use it; existing builds retain their own launch configuration."}

    def path(self, identity, name, *, directory=False):
        root = Path(self.project(identity)["workspace"]).resolve()
        if not isinstance(name, str):
            raise ValueError("Use a project-relative path.")
        path = (root / name).resolve()
        if not path.is_relative_to(root):
            raise ValueError("This file is outside the selected project.")
        if not directory and path == root:
            raise ValueError("Choose a file inside the selected project.")
        return path

    def files(self, identity):
        root = Path(self.project(identity)["workspace"])
        return [{"path": str(path.relative_to(root)), "bytes": path.stat().st_size}
                for path in sorted(root.rglob("*")) if path.is_file() and not path.is_symlink()
                and not set(path.relative_to(root).parts) & {".git", ".godot", "__pycache__"}]

    def read(self, identity, name, offset=0, length=65536):
        if type(offset) is not int or offset < 0 or type(length) is not int or not 1 <= length <= 4 * 1024 * 1024:
            raise ValueError("Choose a byte range up to 4 MiB; large files can be read in parts.")
        path = self.path(identity, name)
        with path.open("rb") as stream:
            stream.seek(offset)
            data = stream.read(length)
        try:
            content, encoding = data.decode("utf-8"), "utf8"
        except UnicodeError:
            content, encoding = b64encode(data).decode(), "base64"
        return {"path": name, "content": content, "encoding": encoding, "offset": offset,
                "next_offset": offset + len(data), "total_bytes": path.stat().st_size}

    def image(self, identity, name):
        project = self.project(identity)
        return read_image(project["workspace"], name, project_id=project["id"])

    def write(self, identity, name, content, encoding="utf8", *, expected_sha256=...):
        if not isinstance(content, str) or encoding not in {"utf8", "base64"}:
            raise ValueError("Supply text or base64 file content.")
        data = content.encode() if encoding == "utf8" else b64decode(content, validate=True)
        path = self.path(identity, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".pending-" + uuid4().hex)
        try:
            temporary.write_bytes(data)
            with self.lock:
                if expected_sha256 is not ...:
                    current = digest(path) if path.exists() else None
                    if current != expected_sha256:
                        raise ValueError("That file changed since inspection. Read the latest version before editing.")
                os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
        return {"path": name, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}

    def run(self, identity, command, cwd=".", render_seconds=0):
        if not isinstance(command, str) or not command.strip():
            raise ValueError("Enter a project command.")
        workdir = self.path(identity, cwd, directory=True)
        result = self.commands.enqueue(identity, command, workdir, render_seconds=render_seconds)
        # Fast inspection commands often finish before another model call.
        # Never wait for admission, and never change the resource policy here.
        deadline = time.monotonic() + .75
        while result["pending"] and result["state"] != "waiting_resources" and time.monotonic() < deadline:
            time.sleep(.025)
            result = self.commands.get(identity, result["job_id"])
        return result

    def job(self, identity, job_id, stop=False):
        return self.commands.get(identity, job_id, stop)

    def snapshot(self, identity):
        root = Path(self.project(identity)["workspace"])
        manifest = {}
        blobs = self.directory / "blobs"
        blobs.mkdir(exist_ok=True)
        for path in sorted(root.rglob("*")):
            relative = path.relative_to(root)
            if excluded_from_build(relative):
                continue
            if path.is_symlink():
                raise ValueError(f"Package {relative} as a regular project file before publishing.")
            if not path.is_file():
                continue
            checksum = digest(path)
            blob = blobs / checksum
            if not blob.exists():
                pending = blobs / (checksum + ".pending-" + uuid4().hex)
                shutil.copyfile(path, pending)
                if digest(pending) != checksum:
                    pending.unlink()
                    raise RuntimeError("A project file changed during release. Finish the command and retry.")
                os.replace(pending, blob)
            manifest[str(relative)] = {"sha256": checksum, "bytes": path.stat().st_size,
                                       "mode": path.stat().st_mode & 0o777}
        if not manifest:
            raise ValueError("Create project files before publishing a native build.")
        return manifest

    def publish(self, identity, note, qualification, table=None, item_id=None, *, tested=None):
        project = self.project(identity)
        launch = launch_configuration(project["engine"], project["entrypoint"])
        if not isinstance(note, str) or not note.strip() or not isinstance(qualification, dict):
            raise ValueError("Describe the release and the checks actually performed.")
        if not qualification.get("summary"):
            raise ValueError("Record the checks performed and remaining gaps before publishing.")
        if self.commands.pending(identity):
            raise ValueError("Wait for project commands to finish before capturing this build.")
        manifest = self.snapshot(identity)
        content_id = build_identity(manifest, launch)
        if tested and (content_id != tested["content_id"] or launch != tested["launch"]):
            raise ValueError("The working source or launch changed. Stage and test that revision before publishing it.")
        with self.studio.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if table is not None:
                if table not in {"turns", "feedback"}:
                    raise ValueError("Unknown release request.")
                field = "build_version" if table == "turns" else "released"
                row = db.execute(f"SELECT {field} FROM {table} WHERE id=?", (item_id,)).fetchone()
                if not row:
                    raise ValueError("The release request no longer exists.")
                if row[0]:
                    prior = db.execute("SELECT project_id,content_id FROM native_builds WHERE version=?", (row[0],)).fetchone()
                    if prior and prior["project_id"] == identity and prior["content_id"] == content_id:
                        return {"version": row[0], "published": True, "already_published": True,
                                "content_id": content_id, "launch": launch}
                    if tested:
                        raise ValueError("This request already published a different release.")
            if tested:
                latest = db.execute("SELECT version,content_id FROM native_builds WHERE project_id=? ORDER BY version DESC LIMIT 1",
                                    (identity,)).fetchone()
                if latest and latest["content_id"] == content_id:
                    if table:
                        db.execute(f"UPDATE {table} SET {field}=? WHERE id=?", (latest["version"],item_id))
                    return {"version":latest["version"],"published":True,"already_published":True,
                            "content_id":content_id,"launch":launch}
                if not latest or latest["version"] != tested["baseline_version"] or latest["content_id"] != tested["baseline_content_id"]:
                    raise ValueError("My games has a newer release. Stage against the current build.")
                current = db.execute("SELECT engine,entrypoint FROM native_projects WHERE id=?", (identity,)).fetchone()
                if launch_configuration(current["engine"],json.loads(current["entrypoint"])) != launch:
                    raise ValueError("The working launch command changed. Review this revision again.")
                busy = db.execute("""SELECT 1 FROM team_goals WHERE state IN ('running','queued','waiting','cancelling')
                    AND role NOT IN ('playtester','release','qa','accessibility')
                    AND version IN (SELECT version FROM native_builds WHERE project_id=?) LIMIT 1""",(identity,)).fetchone()
                if busy:
                    raise ValueError("Wait for the project's editing specialists to finish before releasing.")
            version = db.execute("SELECT COALESCE(MAX(version),0)+1 FROM builds").fetchone()[0]
            lineage = project["lineage"] or version
            metadata = {"title": project["title"], "tagline": project["description"], "format": "native",
                        "engine": project["engine"], "project_id": identity,
                        "validation": qualification.get("state", "unverified")}
            db.execute("INSERT INTO builds(version,game,note,released,lineage) VALUES (?,?,?,?,?)",
                       (version, json.dumps(metadata), note.strip(), time.time(), lineage))
            db.execute("INSERT INTO native_builds(version,project_id,manifest,qualification,launch,content_id) VALUES (?,?,?,?,?,?)",
                       (version, identity, json.dumps(manifest), json.dumps(qualification), json.dumps(launch), content_id))
            db.execute("UPDATE native_projects SET lineage=? WHERE id=?", (lineage, identity))
            if table:
                db.execute(f"UPDATE {table} SET {field}=? WHERE id=?", (version, item_id))
        return {"version": version, "project_id": identity, "lineage": lineage, "published": True,
                "qualification": qualification, "files": len(manifest), "launch": launch, "content_id": content_id,
                "message": ("The tested player is now in My games." if tested else
                            "Native source build preserved. Use the running game and captured evidence to verify playability.")}

    def import_directory(self, directory, title, description, engine, entrypoint):
        source = Path(directory).resolve()
        if not source.is_dir():
            raise ValueError("The native source directory does not exist.")
        project = self.create(title, description, engine, entrypoint)
        def ignored(directory, names):
            return [name for name in names if excluded_from_build((Path(directory) / name).relative_to(source))]
        shutil.copytree(source, project["workspace"], dirs_exist_ok=True,
                        ignore=ignored, symlinks=True)
        result = self.publish(project["id"], "Imported existing native project; original source preserved.",
                              {"summary": "Source imported. Hardware playability must be verified separately.",
                               "state": "unverified"})
        return {**result, "workspace": project["workspace"]}

    def materialize(self, version, destination):
        build = self.build(version)
        if not build:
            raise ValueError("Choose a native build.")
        destination = Path(destination)
        destination.mkdir(parents=True, exist_ok=False)
        try:
            root = destination.resolve()
            for name, info in build["manifest"].items():
                path = (root / name).resolve()
                if not path.is_relative_to(root):
                    raise ValueError("The build contains an invalid path.")
                source = self.directory / "blobs" / info["sha256"]
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as target:
                    copied_hash = digest(source, copy_to=target)
                if copied_hash != info["sha256"]:
                    raise RuntimeError("A stored native build failed its integrity check.")
                path.chmod(info["mode"])
        except BaseException:
            shutil.rmtree(destination)
            raise
        project = self.project(build["project_id"])
        return {**project, "engine": build["launch"]["engine"], "entrypoint": build["launch"]["entrypoint"],
                "launch": build["launch"], "content_id": build["content_id"]}
