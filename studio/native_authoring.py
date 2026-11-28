"""Project and native-play tools shared by the conversation and studio."""

import io
import time
from pathlib import Path

from studio_tools import tool, VERSION, REQUEST_ID
from native_projects import digest
from game_team import READ_ONLY, TERMINAL
import native_sdk
import native_history


TOOLS = [
    tool("project_list", "List editable native projects, including unfinished games with no published build.", {}, True),
    tool("project_select", "Resume an existing native workspace by its exact project ID, including an unfinished first build. Preserves its files and conversation.",
         {"project_id": {"type": "string"}}),
    tool("project_sdk", "Read the native device/host contract and installed reusable host modules before creating an engine entrypoint. Pass an empty module for inventory, or its exact module name for source.",
         {"module": {"type": "string"}}, True),
    tool("project_create", "Create a real editable native game project. Choose its engine and argument-list launch command.",
         {"title": {"type": "string"}, "description": {"type": "string"}, "engine": {"type": "string"},
          "entrypoint": {"type": "array", "items": {"type": "string"}}}),
    tool("project_configure", "Change the selected working project's engine and argument-list launch command. Publish a new build to use the change; older releases retain their own configuration and saves stay with this project.",
         {"engine": {"type": "string"}, "entrypoint": {"type": "array", "items": {"type": "string"}}}),
    tool("project_open", "Select a native library build's working project without discarding existing edits. Reports its files and immutable build manifest.",
         {"version": VERSION}),
    tool("project_restore_release", "When asked to roll back, make this release current in the same library project with its usual saves. Preserves later working edits and history. To edit from the earlier source use project_fork_release.",
         {"version": VERSION}),
    tool("project_fork_release", "Make a separate editable project from the exact files and launch settings of a release, preserving the existing project's drafts and saves.",
         {"version": VERSION, "title": {"type": "string"}}),
    tool("project_export_git", "Export the selected project's release-by-release source and asset history as a local compressed Git import stream. Explicit export can take disk space; the library already deduplicates files across releases.", {}),
    tool("project_files", "List files in the selected native project.", {}, True),
    tool("project_history", "Read the selected project's conversation history and feedback so earlier plans and priorities remain available.", {}, True),
    tool("project_read", "Read a file in the selected native project, including binary assets as base64. Use byte ranges for large files.",
         {"path": {"type": "string"}, "offset": {"type": "integer"}, "length": {"type": "integer"}}, True),
    tool("project_image", "Inspect an existing PNG, JPEG or WebP in the selected editable native workspace as an actual image. Returns exact file hash, path, dimensions and provenance; it does not capture a running game or prove where/how the image was produced.",
         {"path":{"type":"string"}}, True),
    tool("project_write", "Write or replace a file in the selected native project. Supports text and base64 assets.",
         {"path": {"type": "string"}, "content": {"type": "string"}, "encoding": {"type": "string", "enum": ["utf8", "base64"]}}),
    tool("project_run", "Queue a full shell command in the selected project as the studio account. Build engines, create assets, run tests or inspect files. Memory-heavy jobs wait for available memory. If waiting_resources blocks further work, keep the queued command, call project_wait with its job_id, then finish your response to let the coding session retire. The studio continues the same request with saved receipts after its commands settle; do not cancel/requeue merely to escape a resource wait. Optional render_seconds (up to120) grants a bounded GPU test with both screens already Off, isolated test saves/session, and no foreground game; it never wakes screens. Omit or zero for ordinary commands. Returns a durable receipt; inspect pending/state, not just running. Restart recovery never replays uncertain commands.",
         {"command": {"type": "string"}, "cwd": {"type": "string"},
          "render_seconds": {"type": "number", "minimum":0,"maximum":120}}, optional=("render_seconds",)),
    tool("project_jobs", "List this project's durable command queue, measured resource waits, interruptions and completed work.", {}, True),
    tool("project_job", "Read command output and completion, or stop a command belonging to this project.",
         {"job_id": {"type": "string"}, "stop": {"type": "boolean"}}),
    tool("project_wait", "Save a continuation for this request's existing command, then end your response with a short progress update. The studio resumes the same request in a fresh agent session after all its command receipts settle, even if this job finishes before your response ends. It supplies saved results for validation or failure diagnosis; no command is replayed. This does not cancel a job, bypass resource/display checks, or block while waiting. Use only when handing off remaining work; inspect already completed work directly when possible.",
         {"job_id": {"type": "string"}}),
    tool("project_publish", "Preserve the project's current files as an immutable native library build. For installed reference game players use project_stage_release and project_promote_release. Report actual validation and remaining gaps; source publication alone does not establish playability.",
         {"release_note": {"type": "string"}, "qualification": {"type": "object"}}),
    tool("play_session", "Inspect the native game actually running, including build/save/session identity and supported actions.", {}, True),
    tool("play_start", "Start an immutable native library build on the handheld. Inspect play_session until its build/session identity is ready; a launch receipt alone is not a successful playtest.",
         {"version": VERSION}),
    tool("play_control", "Control the inspected native session. Use its exact session_id to avoid touching a replacement game. Only use actions advertised by the game.",
         {"session_id": {"type": "string"}, "action": {"type": "string", "enum": ["pause", "resume", "input", "screen_mode", "stop", "editor/open", "editor/close"]},
          "arguments": {"type": "object"}}),
    tool("play_capture", "Capture both native screens and game state into durable evidence bound to the exact library build. Inspect returned images before drawing conclusions.",
         {"session_id": {"type": "string"}, "version": VERSION, "arguments": {"type": "object"}}),
    tool("play_evidence", "Read a previously captured evidence receipt, state and available images.",
         {"id": {"type": "string"}}, True),
]

# Image generation calls the subscription provider.
for entry in TOOLS:
    if entry["name"] == "project_generate_image":
        entry["annotations"]["openWorldHint"] = True


def image_preview(result):
    try:
        from PIL import Image
    except ImportError:
        return result
    with Image.open(io.BytesIO(result["images"][0]["data"])) as im:
        im.thumbnail((384,384), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        im.save(out,format="PNG")
        result["preview_dimensions"] = list(im.size)
        result["images"] = [{"mime_type":"image/png","data":out.getvalue()}]
    return result


class NativeAuthor:
    def __init__(self, studio, table, item, track):
        self.studio, self.table, self.item, self.track = studio, table, item, track
        self.inspected = {}
        version = item.get("version") if table == "feedback" else item.get("target_version")
        build = studio.native.build(version) if version else None
        task = studio.native_task(table, item["id"])
        self.selected = task["project_id"] if task else build["project_id"] if build else None

    def call(self, name, args):
        projects = self.studio.native
        if name == "project_list":
            return {"projects": projects.projects()}
        if name == "project_select":
            project = projects.project(args["project_id"])
            self.selected = project["id"]
            self.studio.remember_native_project(self.table, self.item["id"], self.selected)
            return {"project": project, "working_files": projects.files(self.selected)}
        if name == "project_sdk":
            return native_sdk.read(args["module"])
        if name == "project_create":
            project = projects.create(**args)
            self.selected = project["id"]
            self.studio.remember_native_project(self.table, self.item["id"], self.selected)
            self.track("Created native game workspace", building=True)
            return project
        if name == "project_open":
            build = projects.build(args["version"])
            if not build:
                raise ValueError("That library build is not a native project.")
            self.selected = build["project_id"]
            self.studio.remember_native_project(self.table, self.item["id"], self.selected)
            return {"project": projects.project(self.selected), "selected_build": build,
                    "working_files": projects.files(self.selected),
                    "note": "This is the current editable workspace; opening an older build does not discard later edits."}
        if name == "play_session":
            return self.studio.play_session.request("status")
        if name == "play_start":
            self.track("Opening native game build")
            return self.studio.launch_native(args["version"])
        if name == "play_control":
            self.track("Controlling native play session")
            return self.studio.play_session.request(args["action"], args["session_id"], args["arguments"])
        if name in {"play_capture", "play_evidence"}:
            receipt = (self.studio.evidence.capture(args["session_id"], args["version"], args["arguments"])
                       if name == "play_capture" else self.studio.evidence.get(args["id"]))
            images = []
            for artifact in receipt["artifacts"]:
                if artifact["mime_type"] in {"image/png", "image/jpeg", "image/webp"}:
                    data, mime = self.studio.evidence.asset(receipt["id"], artifact["name"])
                    images.append({"data": data, "mime_type": mime})
            return {**receipt, "images": images}
        if not self.selected:
            raise ValueError("Create or open a native project first.")
        if name == "project_restore_release":
            return native_history.restore_release(projects, self.selected, args["version"], self.table, self.item["id"])
        if name == "project_fork_release":
            project = native_history.fork_release(projects, self.selected, args["version"], args["title"], self.item["id"])
            self.selected = project["id"]
            self.studio.remember_native_project(self.table, self.item["id"], self.selected)
            return project
        if name == "project_export_git":
            return native_history.export_git_history(projects, self.selected)
        if name == "project_configure":
            result = projects.configure(self.selected, **args)
            self.studio.remember_native_project(self.table, self.item["id"], self.selected)
            self.track("Updating native launch configuration", building=True)
            return result
        if name == "project_files":
            self.track("Looking through the game files")
            return {"project": projects.project(self.selected), "files": projects.files(self.selected)}
        if name == "project_history":
            lineage = projects.project(self.selected)["lineage"]
            versions = {build["version"] for build in self.studio.state()["builds"] if build["lineage"] == lineage}
            return {"conversation": self.studio.native_project_turns(self.selected),
                    "feedback": [entry for entry in self.studio.state()["feedback"] if entry["version"] in versions]}
        if name == "project_read":
            self.track("Reading " + Path(args["path"]).name[:64])
            with projects.lock:
                target = projects.path(self.selected, args["path"])
                result = projects.read(self.selected, args["path"], args["offset"], args["length"])
                current = digest(target)
                if args["offset"] and target in self.inspected and self.inspected[target] != current:
                    raise ValueError("Another editor changed this file between chunks. Read it again from offset zero.")
                self.inspected[target] = current
            return result
        if name == "project_image":
            return projects.image(self.selected, args["path"])
        if name == "project_generate_image":
            result = projects.image_assets.enqueue(self.selected, {"table": self.table, "item_id": self.item["id"]}, **args)
            self.studio.remember_native_project(self.table, self.item["id"], self.selected, result["job_id"])
            self.track(result["message"], building=result["pending"])
            deadline = time.monotonic() + 55
            while result["pending"] and time.monotonic() < deadline:
                time.sleep(1)
                job = projects.job(self.selected,result["job_id"])
                result.update(job)
                if job["state"] == "waiting_resources":
                    break
            if result["state"] == "completed":
                result.update(projects.image_assets.preview(self.selected,result) or image_preview(projects.image(self.selected,args["path"])))
                result["next"] = "Inspect this preview, then revise with the PNG as reference or integrate it."
            return result
        if name == "project_write":
            target = projects.path(self.selected, args["path"])
            expected = self.inspected.get(target, ...)
            if expected is ...:
                lineage = projects.project(self.selected)["lineage"]
                if lineage is not None:
                    with self.studio.connect() as db:
                        editors = db.execute("""SELECT g.role,g.state FROM team_goals g JOIN builds b
                                                ON b.version=g.version WHERE b.lineage=?""", (lineage,)).fetchall()
                    if any(r["role"] not in READ_ONLY and r["state"] not in TERMINAL for r in editors):
                        if target.exists():
                            raise ValueError("A specialist is editing this project. Read the latest file before making a change.")
                        expected = None
            result = projects.write(self.selected, args["path"], args["content"], args["encoding"], expected_sha256=expected)
            self.inspected[target] = result["sha256"]
            self.track("Saved " + Path(args["path"]).name[:64], building=True)
            return result
        if name == "project_run":
            result = projects.run(self.selected, **args)
            self.studio.remember_native_project(self.table, self.item["id"], self.selected, result["job_id"])
            self.track(result["message"], building=True)
            return result
        if name == "project_jobs":
            return {"jobs": projects.commands.summary(self.selected)}
        if name == "project_job":
            result = projects.job(self.selected, **args)
            result.update(projects.image_assets.preview(self.selected, result))
            self.track(result["message"], building=result["pending"])
            return result
        if name == "project_wait":
            return self.studio.wait_native_job(self.table, self.item["id"], self.selected, args["job_id"])
        if name == "project_publish":
            self.track("Publishing the native game build", building=True)
            return projects.publish(self.selected, args["release_note"], args["qualification"], self.table, self.item["id"])
        raise ValueError("Unknown native project tool.")
