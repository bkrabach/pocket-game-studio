"""Pocket Game Studio's client for the official, locally installed Codex app server."""
import base64
import json
import os
from pathlib import Path
import sys
from uuid import UUID
from codex_catalog import thread_for_operation

ROOT = Path(os.environ.get("PGS_CODEX_ROOT", Path.home() / ".local/share/pocket-game-studio/codex"))
ART_INSTRUCTIONS = """Use Codex's built-in image_gen and view_image tools for generation, reference editing and visual inspection. Keep each original. To copy a generated full-resolution PNG into the project, call project_write with encoding=generated_png, content=its absolute Codex output path, and path=the project-relative destination. Use the Studio project tools for game files, jobs and publishing."""

class StudioCodex:
    def __init__(self, model, tools, dispatch, track, request_id=None, operation=None):
        self.request_id = request_id
        self.operation = operation or request_id
        self.model = model
        self.tools = [{k: t[k] for k in ("name","description","inputSchema")} for t in tools]
        self.dispatch = dispatch
        self.track = track

    def tool_result(self, params, thread):
        name, args = params["tool"], params["arguments"]
        if params["threadId"] != thread:
            raise ValueError("Tool belongs to another conversation.")
        if name == "project_write" and args.get("encoding") == "generated_png":
            data = self.adapter.original_for_path(thread, self.operation, args["content"])
            args = {**args, "encoding":"base64","content":base64.b64encode(data).decode()}
        result = dict(self.dispatch(name, args))
        pictures = result.pop("images", [])
        if (shot := result.pop("screenshot", None)) is not None:
            pictures.append({"data":shot,"mime_type":"image/png"})
        content = [{"type":"inputText","text":json.dumps(result)}]
        for im in pictures:
            content.append({"type":"inputImage","imageUrl":"data:"+im["mime_type"]+";base64,"+base64.b64encode(im["data"]).decode()})
        return {"success":True,"contentItems":content}

    def definitions(self):
        return [{"type": "function", **entry} for entry in self.tools]

    def call(self, sid, cwd, name, arguments, guard):
        guard()
        try:
            return self.tool_result({"threadId": sid, "tool": name, "arguments": arguments}, sid)
        except (OSError, ValueError, RuntimeError) as exc:
            return {"success": False, "contentItems": [{"type": "inputText", "text": str(exc)}]}

    def prompt(self, text, replying):
        # The released adapter owns the Codex process, identity checks and receipts.
        archive = ROOT / "shared/codex-app-server-adapter.pyz"
        if not archive.is_file():
            raise RuntimeError("Install the Pocket Game Studio Codex adapter to use this account.")
        if str(archive) not in sys.path:
            sys.path.insert(0, str(archive))
        from adapter import Adapter
        if not Path(sys.modules["adapter"].__file__).is_relative_to(archive):
            raise RuntimeError("An unexpected Codex adapter was loaded.")

        op = str(UUID(self.operation))
        chat = str(UUID(self.request_id))
        home = ROOT / "private"
        workspace = home / "studio-workspaces" / chat
        workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
        state = home / "studio-receipts"
        launcher = Path(__file__).with_name("codex_background.py")
        binary = launcher if Path("/run/pocket-game-studio-game-power").is_dir() and os.access(launcher, os.X_OK) else ROOT / "codex"
        adapter = Adapter(binary, home / ".codex", state, True, self.model, workspace_write=True)
        try:
            adapter.host = self
            self.adapter = adapter
            # Studio supplies this chat's history, project and saved handoff on
            # each new operation. The native tool catalog is fixed at thread/start.
            with thread_for_operation(adapter, workspace, op, self.definitions()) as sid:
                answer, _ = adapter.prompt(sid, op, text, lambda _: self.track("Saved original artwork", building=True))
            replying()
            return answer
        finally:
            adapter.close()
