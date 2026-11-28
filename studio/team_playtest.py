"""A specialist plays a versioned game via its own protected session and save."""
import json
import os
import re
import stat
import time
from pathlib import Path
import shlex
from uuid import UUID
from types import SimpleNamespace

from evidence import Evidence, execution_origin
from native_projects import build_identity, digest
from native_authoring import image_preview
from play_session import PlaySession
from project_jobs import PENDING
from studio_tools import tool

TOOLS = [
    tool("team_play_start", "Start a muted private hardware test. Use candidate_content_id for an explicitly reviewed, installed unpublished candidate. Keep one target per goal; subsequent grants resume its isolated checkpoint. Inspect status for actual readiness.", {"candidate_content_id":{"type":"string"}}, optional=("candidate_content_id",)),
    tool("team_play_status", "Read this private game's live state or why it is waiting. The user's current game is never selected.", {}, True),
    tool("team_play_input", "Send this game's input mask for up to 3000 ms. Read the selected game's controls before choosing buttons. Read state afterward to verify the effect.", {"buttons":{"type":"integer","minimum":0,"maximum":65535},"duration_ms":{"type":"integer","minimum":0,"maximum":3000}}),
    tool("team_play_capture", "Save the private game's screen images and state to Studio evidence. Inspect the returned images. Link the receipt when filing feedback.", {}),
]


REVIEW_OWNER = 0


def reviewed_file(path, *, folder=False):
    try:
        info = path.lstat()
    except FileNotFoundError as exc:
        raise ValueError(f"Missing {path.name} in the reviewed player installation.") from exc
    is_directory = stat.S_ISDIR(info.st_mode)
    is_file = stat.S_ISREG(info.st_mode)
    right_kind = is_file or is_directory
    if folder is not None:
        right_kind = is_directory if folder else is_file
    if not right_kind or info.st_uid != REVIEW_OWNER or info.st_mode & 0o022:
        raise ValueError("A reviewed candidate requires an administrator-owned, write-protected installation.")
    return info


def reviewed_candidate(root, version, published, content, *, progress=None):
    if not isinstance(content, str) or not re.fullmatch("[0-9a-f]{64}", content) or content == published["content_id"]:
        raise ValueError("Choose the exact SHA-256 of an unpublished candidate.")
    directory = root / content
    reviewed_file(root, folder=True)
    reviewed_file(directory, folder=True)
    reviewed_file(directory / "candidate-review.json")
    review = json.loads((directory / "candidate-review.json").read_text())
    verify_reviewed_image(directory, review, version, published, content, progress=progress)
    return review


def verify_reviewed_image(directory, review, version, published, content, *, progress=None):
    """Verify the candidate from disk, including before an install becomes visible."""
    for folder in (directory, directory/"source"):
        reviewed_file(folder, folder=True)
    for name in ("source.ready", "game", "game.pck"):
        reviewed_file(directory/name)
    if not os.access(directory/"game", os.X_OK):
        raise ValueError("The reviewed player executable cannot be launched.")
    if (review.get("schema") != 1 or review.get("baseline_version") != version
            or review.get("project_id") != published["project_id"] or review.get("baseline_content_id") != published["content_id"]
            or review.get("launch") != published["launch"] or review.get("content_id") != content
            or (directory/"source.ready").read_text().strip() != content):
        raise ValueError("The candidate review does not match the selected project, release and launch.")
    manifest = review["manifest"]
    if build_identity(manifest, review["launch"]) != content:
        raise ValueError("Candidate source manifest differs from the review.")
    source=directory/"source"
    seen=set()
    verified_bytes=0
    last_report=0.0
    if progress:
        progress(f"Verifying {len(manifest)} installed source files.")
    for path in source.rglob("*"):
        info=reviewed_file(path,folder=None)
        if stat.S_ISDIR(info.st_mode):
            continue
        name=path.relative_to(source).as_posix()
        entry=manifest.get(name)
        if progress and time.monotonic()-last_report>=3:
            progress(f"Verified {len(seen)}/{len(manifest)} files ({verified_bytes//1048576} MiB); reading {name}.")
            last_report=time.monotonic()
        if (not entry or info.st_size != entry["bytes"] or bool(info.st_mode & 0o111) != bool(entry["mode"] & 0o111)
                or digest(path)!=entry["sha256"]):
            raise ValueError("Installed candidate source differs from its reviewed manifest.")
        seen.add(name)
        verified_bytes+=entry["bytes"]
    if seen!=set(manifest):
        raise ValueError("A reviewed source file is missing.")
    for name,key in (("game","player_sha256"),("game.pck","pck_sha256")):
        if progress:
            progress(f"Verifying {name} ({(directory/name).stat().st_size//1048576} MiB).")
        if digest(directory/name)!=review.get(key):
            raise ValueError("Installed candidate player or game pack differs from its review.")


class PrivatePlaytest:
    tools = TOOLS

    def __init__(self, studio, job):
        self.studio = studio
        self.version = job["version"]
        self.goal_id = str(UUID(job["id"]))
        self.save_home = studio.native.directory / "team-test-saves" / self.goal_id
        self.run_id = None
        self.client = None
        self.target = next((note["play_target"] for note in job.get("observations", [])
                            if note.get("kind") == "play_target"), None)
        self.build = None
        self.review = None

    def bind(self, target):
        with self.studio.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            notes = [json.loads(row[0]) for row in db.execute("SELECT data FROM team_observations WHERE goal_id=? ORDER BY seq",(self.goal_id,))]
            prior = next((n["play_target"] for n in notes if n["kind"]=="play_target"),None)
            if prior is not None and prior != target:
                raise ValueError("Start a separate goal to test a different build or candidate.")
            if prior is None:
                if target["kind"]=="candidate" and db.execute(
                    "SELECT 1 FROM native_builds WHERE project_id=? AND content_id=?",
                    (target["project_id"], target["content_id"]),
                ).fetchone():
                    raise ValueError("This candidate has been published. Start a goal on its library version.")
                if target["kind"]=="candidate" and any(n["kind"] in {"private_play","input","capture","finding"} for n in notes):
                    raise ValueError("Use a new goal for the candidate; this goal already has published-build observations.")
                entry={"kind":"play_target","summary":self.target_label(target),"time":time.time(),"play_target":target}
                db.execute("INSERT INTO team_observations(goal_id,data) VALUES(?,?)",(self.goal_id,json.dumps(entry)))
        self.target=target

    @staticmethod
    def target_label(target):
        if target["kind"] == "candidate":
            return f"Unpublished candidate {target['content_id'][:12]} based on build {target['baseline_version']}"
        return f"Published build {target['baseline_version']}"

    @property
    def candidate(self):
        return self.target if self.target and self.target["kind"]=="candidate" else None

    def start(self, candidate_content_id=None):
        if self.target and candidate_content_id is not None and candidate_content_id!=self.target["content_id"]:
            raise ValueError("Use a separate goal to change the playtest target.")
        if self.run_id and self.record()["pending"]:
            return self.status()
        self.build = self.studio.native.build(self.version)
        if not self.build:
            raise ValueError("This test needs a native build with a private game-session adapter.")
        content = self.build["content_id"]
        root = Path(os.environ.get("POCKET_INSTALLED_BUILDS", "/var/lib/pocket-game-studio/players/players"))
        if candidate_content_id is None and self.candidate:
            candidate_content_id = self.candidate['content_id']
        target = {"kind":"published", "baseline_version":self.version, "project_id":self.build["project_id"], "content_id":content}
        if candidate_content_id is not None:
            review = reviewed_candidate(root, self.version, self.build, candidate_content_id)
            target.update(kind="candidate",baseline_content_id=content,content_id=candidate_content_id,
                          pck_sha256=review["pck_sha256"],player_sha256=review["player_sha256"])
            content=candidate_content_id
        directory = root / content
        if not (directory / "source.ready").is_file() or (directory / "source.ready").read_text().strip() != content:
            raise ValueError("The exact native build has no installed test image on this device.")
        entry = self.build["launch"]["entrypoint"]
        # This host contract forwards Godot arguments and supports private saves,
        # screen protection, input, and capture. Other engines need their own contract.
        if self.build["launch"]["engine"].lower() != "godot" or entry != ["/usr/bin/python3", "handheld.py"]:
            raise ValueError("This entrypoint has no verified silent private testing adapter.")
        self.bind(target)
        if self.candidate:
            self.review = review
            self.save_home = self.studio.native.directory / 'team-test-saves' / self.goal_id / content
        self.save_home.mkdir(mode=0o700, parents=True, exist_ok=True)
        saves_root = self.studio.native.directory / "team-test-saves"
        if any(path.is_symlink() for path in (saves_root, saves_root / self.goal_id, self.save_home)):
            raise ValueError("Private playtest saves must reside in the Studio.")
        args = ["exec", "env", "POCKET_SAVE_HOME="+str(self.save_home),
                "GAME_DATA_HOME="+str(self.save_home), "GAME_SAVE_ROOT="+str(self.save_home),
                "XDG_DATA_HOME="+str(self.save_home), "HOME="+str(self.save_home), "POCKET_BUILD_ID="+self.runtime_id,"POCKET_BUILD_CONTENT_ID="+content,
                "POCKET_QA_OFFSCREEN_SECONDS=120","SDL_AUDIODRIVER=dummy",
                "XDG_RUNTIME_DIR=/var/run","WAYLAND_DISPLAY=wayland-0","SDL_VIDEODRIVER=wayland",
                "PULSE_SERVER=unix:/tmp/pulse-socket"]
        # Passing an alternate binary tells the handheld wrapper to open the
        # project source. A reviewed export needs its own adjacent pack instead.
        command = shlex.join(args + entry + ["--audio-driver", "Dummy"])
        matching_commands = {command}
        if self.candidate:
            raise ValueError("Use a published native project for this playtest. Sealed game packages require a compatible adapter.")
        queue = self.studio.native.commands
        cwd = directory / "source"
        # The command includes the private goal save and exact target. Recover a
        # queued grant even if the previous worker exited before saving its note.
        with queue.mutex:
            record = next((r for r in queue.records() if r.get("installed_private_player")
                           and r["project_id"] == self.build["project_id"] and r["command"] in matching_commands
                           and r["cwd"] == str(cwd) and r["state"] in PENDING), None)
            if record is None:
                record = queue.enqueue(self.build["project_id"], command, cwd, render_seconds=120, installed_private_player=True)
            self.run_id = record["job_id"]
            notes = self.studio.team.get(self.goal_id)["observations"]
            if not any(n["kind"]=="private_play" and n.get("job_id")==self.run_id for n in notes):
                self.studio.team.note(self.goal_id, "private_play", "Started private gameplay test", job_id=self.run_id,
                                      project_id=self.build["project_id"], play_target=self.target)
        self.directory = queue.directory / self.run_id
        self.client = PlaySession(self.directory / "play.sock", timeout=2)
        return self.status()

    def candidate_source(self):
        root=Path(os.environ.get("POCKET_INSTALLED_BUILDS","/var/lib/pocket-game-studio/players/players"))
        if not self.review:
            published=self.studio.native.build(self.version)
            review=reviewed_candidate(root,self.version,published,self.candidate["content_id"])
            if any((review[key] != self.candidate[key] for key in ('player_sha256', 'pck_sha256'))):
                raise ValueError('The reviewed player or pack changed since this goal began.')
            self.review=review
        return self.review["manifest"], root/self.candidate["content_id"]/"source"

    def record(self):
        return self.studio.native.commands.get(self.build["project_id"], self.run_id)

    @property
    def runtime_id(self):
        return "candidate-" + self.candidate["content_id"] if self.candidate else str(self.version)

    def live(self):
        if not self.client:
            raise ValueError("Start this specialist's private playtest first.")
        state = self.client.request("status")
        if (state.get("project_id") != self.build["project_id"] or str(state.get("build_id")) != self.runtime_id
                or state.get("build_content_id") != (self.target or self.build)["content_id"]
                or state.get("save_id") != str(self.save_home)):
            raise ValueError("The private session does not match the requested build and save.")
        return state

    def status(self):
        if not self.run_id:
            return {"state":"idle","play_target":self.target}
        record = self.record()
        result = {key: record.get(key) for key in ("job_id","state","reason","stop_code","resources")}
        result["play_target"]=self.target
        if record["state"] == "running" and self.client.path.exists():
            result["play"] = self.live()
        elif not record["pending"]:
            result["diagnostic"] = record.get("output","")[-1000:]
        return result

    def call(self, name, args):
        if name == "team_play_start":
            return self.start(args.get("candidate_content_id"))
        if name == "team_play_status":
            return self.status()
        state = self.live()
        if name == "team_play_input":
            return {**self.client.request("input", state["session_id"], args), "play_target":self.target}
        if name != "team_play_capture":
            raise ValueError("Unknown private play action.")
        proxy = SimpleNamespace(connect=self.studio.connect, native=self.studio.native, play_session=self.client)
        store = Evidence(proxy, self.studio.evidence.directory, self.directory / "captures")
        receipt = store.capture(state["session_id"], self.version, candidate=self.candidate, expected_save_id=str(self.save_home),
                                provenance={"validation_source":"private_supervised_native_player",
                                            "execution_origin":execution_origin(), "job_id":self.run_id, "goal_id":self.goal_id})
        previews = []
        for item in receipt["artifacts"]:
            if item["mime_type"].startswith("image/"):
                data, mime = store.asset(receipt["id"], item["name"])
                previews.extend(image_preview({"images":[{"data":data,"mime_type":mime}]})["images"])
        if not previews:
            raise ValueError("This capture returned no screen images.")
        return {**receipt,"images":previews}

    def close(self):
        if self.run_id:
            if self.record()["pending"]:
                try:
                    state = self.live()
                    self.client.request("stop", state["session_id"])
                except (ValueError, RuntimeError):
                    pass
                self.studio.native.commands.get(self.build["project_id"], self.run_id, stop=True)
            self.run_id = None
