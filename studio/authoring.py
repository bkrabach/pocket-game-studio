"""A private studio tool connection for one conversation turn."""

from base64 import b64decode
from copy import deepcopy
import hashlib
import tempfile
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
from threading import Lock, Thread
from uuid import uuid4

from canvas_playtest import run_canvas_check
from codex_app_server import ROOT as CODEX_ROOT, StudioCodex
from studio_tools import overview, tool, VERSION, validate_arguments, TEAM_NAMES, TEAM_TOOLS, team_call
from native_authoring import NativeAuthor, TOOLS as NATIVE_TOOLS
import lead_handoff

PUBLIC = Path(__file__).with_name("public")
KEYS = ["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Enter", "Escape", "Space", "r"]
PROGRESS = {"design": "Designing your game", "write": "Planning the first build", "revise": "Planning the update"}
TOOLS = [
    tool("team_wait", "Continue this same player request after selected specialist tasks or device checks settle. "
         "Use their existing IDs, including tasks from earlier messages. Include the next decision or acceptance criteria. "
         "After continuation_saved=true finish your response and release the model. Other conversations remain available.",
         {"version": VERSION, "ids": {"type": "array", "minItems": 1, "maxItems": 32, "items": {"type": "string"}},
          "next_step": {"type": "string", "minLength": 1, "maxLength": 1200}}),
    tool("team_read_draft", "Read the saved Canvas draft from a specialist task, including its source build and test receipt, for review and ordinary playtest/publish.", {"id":{"type":"string"}}, True),
    tool("progress", "Tell the player what is starting before working on game code.",
         {"phase": {"type": "string", "enum": list(PROGRESS)}}),
    tool("library", "See playable versions, releases and the feedback queue.", {}, True),
    tool("read_game", "Read the source and rules for a playable version. Read before revising.", {"version": VERSION}, True),
    tool("playtest", "Run a draft on the handheld, send optional in-game keys and inspect the resulting screen. "
         "Pass base_version 0 for a new game, or the version being revised. "
         "You can run and revise the draft repeatedly before publishing.",
         {"base_version": {"type": "integer", "minimum": 0},
          "title": {"type": "string"}, "how_to_play": {"type": "string"},
          "source": {"type": "string"}, "keys": {"type": "array", "items": {"type": "string", "enum": KEYS}}}),
    tool("publish", "Release the last successful playtest as a new playable build. For an update, "
         "earlier versions remain playable.", {"release_note": {"type": "string"}}),
    tool("feedback", "Save a note for a playable version. Set next to true to move it to the front of the queue.",
         {"version": VERSION, "text": {"type": "string"}, "next": {"type": "boolean"}}),
    tool("prioritize", "Move an existing queued feedback note to the front.", {"id": {"type": "string"}}),
    tool("background_updates", "Turn automatic releases from the feedback queue on or off.", {"enabled": {"type": "boolean"}}),
] + NATIVE_TOOLS + deepcopy(TEAM_TOOLS)

# The external queue and Team board can dispatch a standalone task. A task the
# maker launches for a player request also needs to report back to that request.
MAKER_ASSIGN = next(t for t in TOOLS if t["name"] == "team_launch")
MAKER_ASSIGN["description"] += (" This request automatically resumes to review the result. Use dispatch_only=true "
                                "only when the player specifically asks to assign the task without following up.")
MAKER_ASSIGN["inputSchema"]["properties"]["dispatch_only"] = {"type": "boolean"}


@contextmanager
def author_session(studio, table, item, handler):
    token = uuid4().hex + uuid4().hex
    stage_token = "/" + uuid4().hex
    draft = None
    tested = None
    tool_lock = Lock()
    waiting = False

    class AuthorHandler(handler):
        def do_GET(self):
            if self.path != stage_token or draft is None or not self.allowed():
                return self.reply(404, {"error": "No active playtest."})
            nonce = uuid4().hex
            source = json.dumps(draft["source"]).replace("<", "\\u003c")
            markup = (PUBLIC / "canvas.html").read_text().replace("@NONCE@", nonce).replace("@SCRIPT@", source)
            policy = (f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                      "worker-src blob:; connect-src 'none'; sandbox allow-scripts")
            return self.reply(200, markup.encode(), "text/html; charset=utf-8", policy)

        def do_POST(self):
            if self.path != "/mcp":
                return self.reply(404, {"error": "Tool endpoint unavailable."})
            if self.allowed():
                return self.handle_tools()

        def log_message(self, *args):
            pass

    def track(label, building=False):
        studio.track(table, item["id"], label, building)

    native = NativeAuthor(studio, table, item, track)
    native_names = {entry["name"] for entry in NATIVE_TOOLS}

    home = os.environ.get("POCKET_AGENT_HOME")
    provider = {}
    if home and (config_path := Path(home) / "engine/runtime.json").is_file():
        provider = json.loads(config_path.read_text())["provider"]
    use_native = provider.get("auth") == "codex" and any(t.get("type") == "image_generation" for t in provider.get("native", {}).get("tools", []))
    offered = TOOLS
    artifacts = None
    official = provider.get("auth") == "codex" and (CODEX_ROOT / "codex").is_file()
    if official:
        offered = deepcopy([t for t in TOOLS if t["name"] != "project_generate_image"])
    if use_native and not official:
        raise ValueError("Hosted subscription artwork requires the official Codex app server.")

    def receive_artwork(content):
        identity = content.get("_meta", {}).get("io.github.microsoft.agent-runtime", {}).get("artifactId")
        if not identity or content.get("type") != "image":
            return
        data = content["data"]
        if len(data) > 24 * 1024 * 1024 or hashlib.sha256(data.encode("ascii")).hexdigest() != identity:
            raise ValueError("Generated image differs from its artifact ID")
        (Path(artifacts.name) / identity).write_text(data, encoding="ascii")

    def park(version, ids, next_step):
        nonlocal waiting
        outcome = lead_handoff.save(studio, table, item["id"], version, ids, next_step)
        waiting = outcome["continuation_saved"]
        if waiting:
            track("Waiting for the game team's results", building=True)
        return outcome

    def record_device_booking(name, args, result):
        if name not in {"team_device_check", "team_release_playthrough", "project_stage_release"}:
            return result
        ids = result.get("job_ids") or [result["job_id"]]
        step = ("Read the results of the booked device work and continue the player's original request. "
                "Use the exact tested candidate and inspect evidence before publication.")
        if result.get("qualification_id"):
            step += " Playthrough qualification: " + result["qualification_id"] + "."
        handoff = park(args.get("version") or result["version"], ids, step)
        return {**result, **handoff}

    def call(name, args):
        nonlocal draft, tested, waiting
        if waiting:
            raise ValueError("Your continuation is already saved. End this reply to release the model.")
        schema = next((entry["inputSchema"] for entry in offered if entry["name"] == name), None)
        if schema is None or not isinstance(args, dict):
            raise ValueError("Check the tool name and required arguments.")
        validate_arguments(args, schema)
        if name == "team_wait":
            return park(**args)
        paused = lead_handoff.yield_to_device(studio, table, item, name)
        if paused:
            waiting = True
            track("Giving the handheld to the game tester", building=True)
            return paused
        if name == "project_write" and args.get("encoding") == "artifact":
            identity = args["content"]
            if not artifacts or len(identity) != 64 or any(c not in "0123456789abcdef" for c in identity):
                raise ValueError("Use an exact generated artifact ID from this turn.")
            path = Path(artifacts.name) / identity
            if not path.is_file():
                raise ValueError("No matching generated artifact in this turn.")
            args = {**args, "encoding": "base64", "content": path.read_text(encoding="ascii")}
        if name == "team_read_draft":
            return studio.team.draft(args["id"])
        if name in TEAM_NAMES:
            if name == "team_launch":
                opts = dict(args)
                standalone = opts.pop("dispatch_only", False)
                result = studio.team.launch(**opts, maker=None if standalone else (table, item["id"]))
                track(f"Assigned a goal to the {result['role']} specialist")
                return {**result, "follow_up": "standalone" if standalone else "The maker will review this result on the same request."}
            result = team_call(studio, name, args)
            return record_device_booking(name, args, result)
        if name in native_names:
            return record_device_booking(name, args, native.call(name, args))
        if name == "progress":
            phase = args["phase"]
            if not isinstance(phase, str) or phase not in PROGRESS:
                raise ValueError("Choose one of the progress phases.")
            track(PROGRESS[phase], building=True)
            return {"reported": phase}
        if name == "library":
            track("Looking through your games")
            return {**overview(studio), "feedback": studio.state()["feedback"][:24]}
        if name in ("read_game", "playtest", "feedback"):
            version = args["base_version" if name == "playtest" else "version"]
            if type(version) is not int or version < 0:
                raise ValueError("Choose a build number.")
            base = next((b for b in studio.state()["builds"] if b["version"] == version), None)
            if base is None and (version != 0 or name != "playtest"):
                raise ValueError("That build is not in the library.")
        if name == "read_game":
            track(f"Reading build {version}’s game code")
            if base["game"].get("format") == "native":
                return {**base, "native": studio.native.build(version),
                        "next": "Use project_open to inspect and edit this native project's real files."}
            return {**base, "source": studio.script(version)}
        if name == "feedback":
            if type(args["next"]) is not bool:
                raise ValueError("Choose whether to prioritize the note.")
            identity = str(uuid4())
            studio.submit("/feedback", {"id": identity, "version": version, "text": args["text"]})
            if args["next"]:
                studio.submit("/priority", {"id": identity})
            return {"id": identity, "status": "queued"}
        if name == "prioritize":
            studio.submit("/priority", args)
            return {"id": args["id"], "status": "next"}
        if name == "background_updates":
            studio.submit("/auto", args)
            return args
        if name == "playtest":
            for key, size in (("title", 60), ("how_to_play", 160), ("source", 192000)):
                if not isinstance(args[key], str) or not 1 <= len(args[key].strip()) <= size:
                    raise ValueError(f"Check the {key} field. Maximum length is {size}.")
            keys = args["keys"]
            if not isinstance(keys, list) or len(keys) > 20 or any(key not in KEYS for key in keys):
                raise ValueError("Pass up to 20 supported keys, or an empty list.")
            track("Checking the game code", building=True)
            tested = None
            draft = {**args, "lineage": base["lineage"] if base else None}
            checked = subprocess.run(["node", "--check", "-"], input=args["source"], text=True,
                                     capture_output=True, timeout=8)
            if checked.returncode:
                track("Found a code issue to fix")
                raise ValueError("The game source did not parse. " + " ".join(checked.stderr.split()[-5:]))
            track("Playtesting on the handheld")
            try:
                run = run_canvas_check(["node", str(PUBLIC.parent / "playtest.cjs"), origin + stage_token,
                                        json.dumps(keys)], track)
                if run.returncode:
                    track("Playtest stopped · checking what went wrong")
                    raise ValueError("Playtest failed. " + run.stderr.strip()[-400:])
                result = json.loads(run.stdout)
            except subprocess.TimeoutExpired as exc:
                track("Playtest timed out · checking what went wrong")
                raise RuntimeError("The game did not respond during the playtest.") from exc
            tested = {**draft, "cover": b64decode(result.get("preview", ""))}
            track("Playtest passed")
            return {"ready": True, "keys_sent": keys, "screenshot": b64decode(result["screenshot"])}
        note = args["release_note"]
        if tested is None or not isinstance(note, str) or not 1 <= len(note.strip()) <= 800:
            raise ValueError("Run a successful playtest and provide a short release note first.")
        track("Publishing a playable build")
        result = studio.publish(table, item["id"], tested, note.strip())
        track(f"Build {result['version']} is ready")
        return result

    def run_tool(name, args):
        with tool_lock:
            return call(name, args)

    if official:
        session = StudioCodex(provider["model"], deepcopy(offered), run_tool, track, item["id"], item.get("provider_operation"))
        write = next(t for t in session.tools if t["name"] == "project_write")
        write["inputSchema"]["properties"]["encoding"]["enum"].append("generated_png")
        write["description"] += " Use generated_png and the Codex PNG path to import artwork from this turn."

    with ThreadingHTTPServer(("127.0.0.1", 0), AuthorHandler) as server:
        origin = f"http://127.0.0.1:{server.server_port}"
        server.hosts = {f"127.0.0.1:{server.server_port}"}
        server.authorization = None
        server.tool_authorization = f"Bearer {token}".encode()
        server.tool_body_limit = 1200000
        server.tool_list = offered
        server.run_tool = run_tool
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            connection = ({"name": "pocket_studio", "type": "http", "url": origin + "/mcp",
                    "headers": [{"name": "Authorization", "value": f"Bearer {token}"}]},
                   {entry["name"] for entry in offered})
            yield session if official else ((*connection, receive_artwork) if use_native else connection)
        finally:
            server.shutdown()
            thread.join()
            if artifacts:
                artifacts.cleanup()
