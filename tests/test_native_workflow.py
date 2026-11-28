import concurrent.futures
from contextlib import nullcontext
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4
from http.server import ThreadingHTTPServer
from urllib.request import Request, urlopen
from urllib.error import HTTPError

from server import Studio, Handler
from play_session import PlaySession, PlaySessionError
from native_authoring import NativeAuthor
from authoring import author_session
from handheld.native_session import NativeHandoff
from project_jobs import ResourceMonitor
from agent import TurnInterrupted


class NativeWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.studio = Studio(self.root / "studio")
        self.project = self.studio.native.create("Test native game", "Explore the station", "godot", ["python3", "game.py"])
        self.studio.native.write(self.project["id"], "game.py", "print('native ready')\n")

    def tearDown(self):
        self.studio.native.commands.close(cancel=True)
        self.studio.lock.close()
        self.temp.cleanup()

    def publish(self):
        return self.studio.native.publish(self.project["id"], "Test build", {"summary": "Source test only", "state": "unverified"})

    def test_native_builds_preserve_source_history_and_library_management(self):
        first = self.publish()
        self.studio.native.write(self.project["id"], "game.py", "print('changed')\n")
        second = self.publish()
        self.assertEqual(first["lineage"], second["lineage"])
        restored = self.root / "restored"
        self.studio.native.materialize(first["version"], restored)
        self.assertEqual((restored / "game.py").read_text(), "print('native ready')\n")
        self.studio.submit("/project", {"lineage": first["lineage"], "action": "rename", "name": "Renamed"})
        self.studio.submit("/project", {"lineage": first["lineage"], "action": "archive"})
        self.studio.submit("/project", {"lineage": first["lineage"], "action": "restore"})
        state = self.studio.state()
        self.assertEqual(len(state["builds"]), 3)
        self.assertFalse(state["projects"][str(first["lineage"])]["archived"])
        self.assertEqual(state["projects"][str(first["lineage"])]["name"], "Renamed")
        self.assertNotIn("format", state["builds"][-1]["game"])

    def test_real_project_command_and_native_authoring_selected_context(self):
        build = self.publish()
        item = {"id": str(uuid4()), "target_version": build["version"]}
        author = NativeAuthor(self.studio, "turns", item, lambda *a, **k: None)
        result = author.call("project_run", {"command": "python3 game.py > result.txt", "cwd": "."})
        deadline = time.monotonic() + 5
        while result["pending"] and time.monotonic() < deadline:
            time.sleep(.02)
            result = author.call("project_job", {"job_id": result["job_id"], "stop": False})
        self.assertEqual(result["exit_code"], 0)
        content = author.call("project_read", {"path": "result.txt", "offset": 0, "length": 100})
        self.assertEqual(content["content"], "native ready\n")
        other = self.studio.native.create("Other", "Other project", "custom", [])
        with self.assertRaises(ValueError):
            self.studio.native.job(other["id"], result["job_id"])

    def test_conversation_mcp_creates_writes_validates_publishes_and_revises(self):
        """Exercise the HTTP boundary used by the actual agent, not direct file calls."""
        identity = str(uuid4())
        self.studio.submit("/turn", {"id": identity, "text": "Create a game", "intent": "build"})
        _, item = self.studio.claim()
        with author_session(self.studio, "turns", item, Handler) as (connection, _):
            def invoke(name, arguments):
                headers = {entry["name"]: entry["value"] for entry in connection["headers"]}
                headers["Content-Type"] = "application/json"
                body = {"jsonrpc": "2.0", "id": str(uuid4()), "method": "tools/call",
                        "params": {"name": name, "arguments": arguments}}
                with urlopen(Request(connection["url"], data=json.dumps(body).encode(), headers=headers)) as response:
                    return json.load(response)["result"]
            def call(name, arguments):
                response = invoke(name, arguments)
                self.assertFalse(response.get("isError"), response)
                return json.loads(response["content"][0]["text"])
            project = call("project_create", {"title": "MCP game", "description": "HTTP contract",
                                              "engine": "custom", "entrypoint": ["python3", "game.py"]})
            call("project_write", {"path": "game.py", "content": "print('first build')\n", "encoding": "utf8"})
            call("project_write", {"path": "asset.bin", "content": "AP8=", "encoding": "base64"})
            self.assertEqual(call("project_read", {"path": "asset.bin", "offset": 0, "length": 20})["content"], "AP8=")
            # Malformed calls return an MCP error without tearing down the connection.
            self.assertTrue(invoke("project_write", {"path": [], "content": "bad", "encoding": "utf8"})["isError"])
            self.assertTrue(invoke("project_select", {"project_id": 7})["isError"])
            self.assertTrue(invoke("project_open", {"version": True})["isError"])
            self.assertTrue(invoke("project_job", {"job_id": "bad", "stop": "false"})["isError"])
            self.assertIn("game.py", {f["path"] for f in call("project_files", {})["files"]})
            job = call("project_run", {"command": "python3 game.py", "cwd": "."})
            deadline = time.monotonic() + 5
            while job["pending"] and time.monotonic() < deadline:
                time.sleep(.02)
                job = call("project_job", {"job_id": job["job_id"], "stop": False})
            self.assertEqual(job["exit_code"], 0)
            first = call("project_publish", {"release_note": "First", "qualification": {"summary": "Python run passed; gameplay unverified"}})
            configured = call("project_configure", {"engine": "custom-v2", "entrypoint": ["python3", "game.py", "--new"]})
            self.assertEqual(configured["project"]["engine"], "custom-v2")
            call("project_write", {"path": "game.py", "content": "print('feedback revision')\n", "encoding": "utf8"})
            second = call("project_publish", {"release_note": "Updated", "qualification": {"summary": "Source only; gameplay unverified"}})
            self.assertEqual(first["launch"]["entrypoint"], ["python3", "game.py"])
            self.assertEqual(second["launch"]["entrypoint"], ["python3", "game.py", "--new"])
            self.assertEqual(first["lineage"], second["lineage"])
            self.assertNotEqual(first["version"], second["version"])
            call("project_open", {"version": first["version"]})
            current = call("project_read", {"path": "game.py", "offset": 0, "length": 100})
            self.assertIn("feedback revision", current["content"])
            restored = self.root / "mcp-first"
            self.studio.native.materialize(first["version"], restored)
            self.assertEqual((restored / "game.py").read_text(), "print('first build')\n")
            self.assertEqual(project["id"], self.studio.native.build(second["version"])["project_id"])

    def test_project_file_tools_do_not_follow_outside_symlinks(self):
        outside = self.root / "outside.txt"
        outside.write_text("preserve")
        root = Path(self.project["workspace"])
        (root / "link").symlink_to(outside)
        with self.assertRaises(ValueError):
            self.studio.native.write(self.project["id"], "link", "replace")
        with self.assertRaises(ValueError):
            self.publish()
        self.assertEqual(outside.read_text(), "preserve")

    def test_activity_reports_saved_file_only_after_success(self):
        identity = str(uuid4())
        self.studio.submit("/turn", {"id": identity, "text": "Revise the game", "intent": "build"})
        labels = []
        author = NativeAuthor(self.studio, "turns", {"id": identity},
                              lambda label, **kwargs: labels.append(label))
        author.call("project_select", {"project_id": self.project["id"]})
        author.call("project_read", {"path": "game.py", "offset": 0, "length": 10})
        update = {"path": "game.py", "content": "broken encoding!", "encoding": "base64"}
        with self.assertRaises(ValueError):
            author.call("project_write", update)
        self.assertEqual(labels, ["Reading game.py"])
        author.call("project_write", {**update, "encoding": "utf8", "content": "print(1)"})
        self.assertEqual(labels[-1], "Saved game.py")

    def test_unpublished_project_can_be_resumed_with_its_conversation(self):
        identity = str(uuid4())
        self.studio.submit("/turn", {"id": identity, "text": "Build a new game", "intent": "build"})
        self.studio.remember_native_project("turns", identity, self.project["id"])
        next_id = str(uuid4())
        self.studio.submit("/turn", {"id": next_id, "text": "Please continue", "intent": "talk"})
        author = NativeAuthor(self.studio, "turns", {"id": next_id}, lambda *a, **k: None)
        self.assertIn(self.project["id"], {p["id"] for p in author.call("project_list", {})["projects"]})
        author.call("project_select", {"project_id": self.project["id"]})
        self.assertEqual(author.call("project_read", {"path": "game.py", "offset": 0, "length": 100})["content"], "print('native ready')\n")
        self.assertEqual({t["id"] for t in author.call("project_history", {})["conversation"]}, {identity, next_id})

    def test_corrupt_blob_cannot_be_launched(self):
        build = self.publish()
        manifest = self.studio.native.build(build["version"])["manifest"]
        blob = self.studio.native.directory / "blobs" / manifest["game.py"]["sha256"]
        blob.write_text("damaged")
        with self.assertRaises(RuntimeError):
            self.studio.native.materialize(build["version"], self.root / "bad")
        self.assertFalse((self.root / "bad").exists())

    def test_godot_import_retains_runtime_assets_but_not_editor_state(self):
        original = self.root / "source-godot"
        (original / ".godot/imported").mkdir(parents=True)
        (original / ".godot/editor").mkdir()
        (original / "project.godot").write_text("config_version=5\n")
        (original / ".godot/imported/scene.ctex").write_bytes(b"runtime imported texture")
        (original / ".godot/global_script_class_cache.cfg").write_text("registered scripts")
        (original / ".godot/editor/scene.tscn-folding.cfg").write_text("editor arrangement")
        imported = self.studio.native.import_directory(original, "Imported", "A native game", "godot", ["godot"])
        materialized = self.root / "materialized-godot"
        self.studio.native.materialize(imported["version"], materialized)
        self.assertEqual((materialized / ".godot/imported/scene.ctex").read_bytes(), b"runtime imported texture")
        self.assertEqual((materialized / ".godot/global_script_class_cache.cfg").read_text(), "registered scripts")
        self.assertFalse((materialized / ".godot/editor").exists())
        self.assertTrue((original / ".godot/editor/scene.tscn-folding.cfg").exists())

    def test_feedback_evidence_is_immutable_and_bound_to_build(self):
        build = self.publish()
        captures = self.root / "captures"
        captures.mkdir()
        picture = captures / "top.png"
        picture.write_bytes(b"captured screen bytes")
        self.studio.evidence.capture_root = captures.resolve()
        class Session:
            def request(inner, *args):
                return {"session_id": "session-a", "project_id": self.project["id"], "build_id": build["version"],
                        "save_id": "qa-save", "state": {"hp": 4},
                        "capture_source":"engine_and_host_renderers", "physical_panels_verified":False,
                        "reused_capture":True, "capture_age_ms":350, "state_is_pre_freeze_snapshot":True,
                        "artifacts": [{"path": str(picture), "kind": "top", "mime_type": "image/png",
                                       "capture_metadata":{"source":"engine_viewport","captured_ticks_usec":1234,
                                                           "physical_panel_verified":False}}]}
        self.studio.play_session = Session()
        receipt = self.studio.evidence.capture("session-a", build["version"])
        picture.write_bytes(b"later frame")
        saved, _ = self.studio.evidence.asset(receipt["id"], "00.png")
        self.assertEqual(saved, b"captured screen bytes")
        self.assertTrue(receipt["reused_capture"])
        self.assertEqual(receipt["capture_age_ms"], 350)
        self.assertEqual(receipt["artifacts"][0]["capture_metadata"]["captured_ticks_usec"], 1234)
        self.assertFalse(receipt["physical_panels_verified"])
        identity = str(uuid4())
        body = {"id": identity, "text": "The ledge looks solid but I pass through it", "version": build["version"],
                "evidence_id": receipt["id"]}
        self.studio.submit("/feedback", body)
        self.studio.submit("/feedback", body)
        self.assertEqual(len(self.studio.state()["feedback"]), 1)
        self.assertEqual(self.studio.state()["feedback"][0]["evidence_id"], receipt["id"])
        with self.assertRaises(ValueError):
            self.studio.submit("/feedback", {**body, "id": str(uuid4()), "version": 1})
        with self.assertRaises(ValueError):
            self.studio.evidence.capture("session-b", build["version"], identity=receipt["id"])

    def test_native_turn_can_revise_after_first_playtest_without_losing_prior_build(self):
        identity = str(uuid4())
        self.studio.submit("/turn", {"id": identity, "text": "Make a native game", "intent": "build"})
        first = self.studio.native.publish(self.project["id"], "Draft", {"summary": "Draft"}, "turns", identity)
        same = self.studio.native.publish(self.project["id"], "Draft", {"summary": "Draft"}, "turns", identity)
        self.assertEqual(first["version"], same["version"])
        self.studio.native.write(self.project["id"], "game.py", "print('fixed')\n")
        fixed = self.studio.native.publish(self.project["id"], "Fixed", {"summary": "Fixed"}, "turns", identity)
        self.assertGreater(fixed["version"], first["version"])
        self.assertEqual(len(self.studio.state()["builds"]), 3)

    def test_resource_wait_survives_restart_then_continues_request_without_replaying_command(self):
        class LowMemory(ResourceMonitor):
            def sample(inner):
                return {"available_mib": 173, "total_mib": 2048, "foreground_active": True,
                        "foreground_unknown": False, "session_id": "playing", "sampled_at": time.time()}
        self.studio.native.commands.monitor = LowMemory()
        identity = str(uuid4())
        self.studio.submit("/turn", {"id": identity, "text": "Build this native idea", "intent": "build"})
        table, item = self.studio.claim()
        self.studio.remember_native_project(table, identity, self.project["id"])
        author = NativeAuthor(self.studio, table, item, lambda *a, **k: None)
        job = author.call("project_run", {"command": "python3 -c 'open(\"once.txt\",\"a\").write(\"one execution\\n\")'", "cwd": "."})
        self.assertEqual(job["state"], "waiting_resources")
        with patch("server.author_session", return_value=nullcontext({})), \
                patch("server.studio_turn", return_value="The build is queued while you play."):
            self.studio.work(table, item)
        self.assertEqual(self.studio.state()["turns"][-1]["status"], "waiting")
        self.assertIsNone(self.studio.claim())
        self.studio.native.commands.close()
        self.studio.lock.close()
        self.studio = Studio(self.root / "studio")
        self.studio.native.commands.monitor = LowMemory()
        self.assertEqual(self.studio.state()["turns"][-1]["status"], "waiting")
        self.assertIsNone(self.studio.claim())
        self.studio.native.commands.monitor = ResourceMonitor()
        self.studio.native.commands.tick()
        deadline = time.monotonic() + 5
        resumed = None
        while time.monotonic() < deadline:
            resumed = self.studio.claim()
            if resumed: break
            time.sleep(.02)
        self.assertIsNotNone(resumed)
        resumed_table, resumed_item = resumed
        self.assertTrue(resumed_item["continuation"])
        contexts = []
        with patch("server.author_session", return_value=nullcontext({})), \
                patch("server.studio_turn", side_effect=lambda context, *_: contexts.append(context) or "Validation can now finish."):
            self.studio.work(resumed_table, resumed_item)
        self.assertEqual(contexts[0]["command_receipts"][0]["state"], "completed")
        self.assertIn("Do not repeat a shell command", contexts[0]["continuation"]["instruction"])
        self.assertEqual(contexts[0]["native_project"]["id"], self.project["id"])
        self.assertEqual((Path(self.project["workspace"]) / "once.txt").read_text(), "one execution\n")
        self.assertEqual(self.studio.state()["turns"][-1]["status"], "done")
        self.assertEqual(len(self.studio.native.commands.records()), 1)

    def test_native_launch_uses_immutable_build_and_does_not_restart_on_retry(self):
        build = self.publish()
        self.studio.native.write(self.project["id"], "game.py", "raise RuntimeError('unpublished draft')\n")
        class NoRunningSession:
            def request(self, *args):
                raise RuntimeError("No game running")
        self.studio.play_session = NoRunningSession()
        prepared = self.studio.prepare_native(build["version"])
        self.assertIsNone(self.studio.native_player)
        result = self.studio.launch_native(build["version"], prepared["launch_id"])
        process = self.studio.native_player
        process.wait(timeout=5)
        self.assertEqual(process.returncode, 0)
        retried = self.studio.launch_native(build["version"], result["launch_id"])
        self.assertEqual(retried["status"], "stopped")
        self.assertIs(self.studio.native_player, process)
        self.studio.cancel_native_launch(result["launch_id"])
        with self.assertRaises(ValueError):
            self.studio.launch_native(build["version"], result["launch_id"])

    def test_http_launch_timestamp_cannot_authorize_screen_wake(self):
        build = self.publish()
        prepared = self.studio.prepare_native(build["version"], screen_activity_at=time.monotonic())
        self.assertNotIn("screen_activity_at", self.studio.native_prepared[prepared["launch_id"]])
        with patch.dict(os.environ, {"POCKET_SCREEN_ACTIVITY_AT": "999999"}), \
                patch("server.subprocess.Popen") as launched:
            self.studio.launch_native(build["version"], prepared["launch_id"])
        self.assertNotIn("POCKET_SCREEN_ACTIVITY_AT", launched.call_args.kwargs["env"])

    def test_http_session_api_uses_same_session_and_keeps_origin_checks(self):
        calls = []
        class Session:
            def request(self, action, session_id=None, arguments=None, request_id=None):
                calls.append((action, session_id, arguments))
                return {"session_id": "actual-session", "build_id": 2, "paused": action == "pause"}
        self.studio.play_session = Session()
        class QuietHandler(Handler):
            def log_message(self, *args):
                pass
        with ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler) as server:
            origin = f"http://127.0.0.1:{server.server_port}"
            server.studio, server.scheme = self.studio, "http"
            server.hosts, server.authorization, server.tool_authorization = {f"127.0.0.1:{server.server_port}"}, None, None
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                with urlopen(origin + "/api/play-session") as response:
                    self.assertEqual(json.load(response)["session_id"], "actual-session")
                body = json.dumps({"action": "pause", "session_id": "actual-session", "arguments": {}}).encode()
                request = Request(origin + "/api/play-session", data=body,
                                  headers={"Origin": origin, "Content-Type": "application/json"})
                with urlopen(request) as response:
                    self.assertTrue(json.load(response)["paused"])
                self.assertEqual(calls[-1], ("pause", "actual-session", {}))
                with self.assertRaises(HTTPError) as rejected:
                    urlopen(Request(origin + "/api/play-session", data=body, headers={"Content-Type": "application/json"}))
                self.assertEqual(rejected.exception.code, 403)
                rejected.exception.close()
                self.assertEqual(len(calls), 2)
            finally:
                server.shutdown()
                thread.join()


    def test_unfinished_project_context_and_history_survive_recent_chat_window(self):
        identity = str(uuid4())
        self.studio.submit("/turn", {"id": identity, "text": "Build my station game", "intent": "build"})
        self.studio.remember_native_project("turns", identity, self.project["id"])
        with self.studio.connect() as db:
            db.execute("UPDATE turns SET status='done',reply='Workspace started' WHERE id=?", (identity,))
            for index in range(45):
                db.execute("INSERT INTO turns(id,text,intent,status,reply,created) VALUES (?,?,?,'done',?,?)",
                           (str(uuid4()), f"Unrelated {index}", "talk", "Discussion", time.time()))
        followup = str(uuid4())
        self.studio.submit("/turn", {"id": followup, "text": "Continue the station", "intent": "talk"})
        _, item = self.studio.claim()
        author = NativeAuthor(self.studio, "turns", item, lambda *a, **k: None)
        author.call("project_select", {"project_id": self.project["id"]})
        self.assertEqual([t["id"] for t in author.call("project_history", {})["conversation"]], [identity, followup])
        contexts = []
        with patch("server.author_session", return_value=nullcontext({})), \
                patch("server.studio_turn", side_effect=lambda context, *_: contexts.append(context) or "Files updated."):
            self.studio.work("turns", item)
        self.assertEqual(contexts[0]["recent_discussion"][0]["native_project_id"], self.project["id"])
        self.assertEqual(contexts[0]["recent_discussion"][0]["outcome"], "work_saved")
        self.assertIn("did not publish", self.studio.state()["turns"][-1]["reply"])
        self.assertIsNone(self.studio.state()["turns"][-1]["build_version"])

    def test_budget_continuation_preserves_project_and_stops_repeating_without_progress(self):
        identity = str(uuid4())
        self.studio.submit("/turn", {"id": identity, "text": "Build the station", "intent": "build"})
        self.studio.remember_native_project("turns", identity, self.project["id"])
        for attempt, expected in enumerate(("waiting", "waiting", "failed")):
            table, item = self.studio.claim()
            self.assertEqual(item["id"], identity)
            if attempt:
                self.assertTrue(item["continuation"])
            with patch("server.author_session", return_value=nullcontext({})), \
                    patch("server.studio_turn", side_effect=TurnInterrupted("budget_exhausted", "Working on it.")):
                self.studio.work(table, item)
            self.assertEqual(self.studio.state()["turns"][-1]["status"], expected)
            self.assertEqual(self.studio.native_task(table, identity)["project_id"], self.project["id"])
            if attempt == 0:
                self.studio.native.commands.close()
                self.studio.lock.close()
                self.studio = Studio(self.root / "studio")
        self.assertEqual(self.studio.native_task("turns", identity)["stalled"], 2)
        self.assertIn("stopped making progress", self.studio.state()["turns"][-1]["reply"])

    def test_provider_stop_preserves_live_command_then_continues_without_replay(self):
        identity = str(uuid4())
        self.studio.submit("/turn", {"id": identity, "text": "Build station", "intent": "build"})
        table, item = self.studio.claim()
        self.studio.remember_native_project(table, identity, self.project["id"])
        author = NativeAuthor(self.studio, table, item, lambda *a, **k: None)
        receipt = author.call("project_run", {"command": "printf once > calls.txt; sleep 1.5", "cwd": "."})
        self.assertTrue(receipt["pending"])
        with patch("server.author_session", return_value=nullcontext({})), \
                patch("server.studio_turn", side_effect=TurnInterrupted("connection_closed", "Command queued.")):
            self.studio.work(table, item)
        self.assertEqual(self.studio.state()["turns"][-1]["status"], "waiting")
        deadline = time.monotonic() + 5
        continued = None
        while time.monotonic() < deadline and continued is None:
            continued = self.studio.claim()
            time.sleep(.03)
        self.assertEqual(continued[1]["id"], identity)
        self.assertTrue(continued[1]["continuation"])
        self.assertEqual((Path(self.project["workspace"]) / "calls.txt").read_text(), "once")
        self.assertEqual(len(self.studio.native.commands.records()), 1)

    def test_native_recovery_does_not_call_source_only_release_playable(self):
        identity = str(uuid4())
        self.studio.submit("/turn", {"id": identity, "text": "Build station", "intent": "build"})
        self.studio.native.publish(self.project["id"], "Source", {"summary": "Not played"}, "turns", identity)
        with self.studio.connect() as db:
            db.execute("UPDATE turns SET status='working' WHERE id=?", (identity,))
        self.studio.native.commands.close()
        self.studio.lock.close()
        self.studio = Studio(self.root / "studio")
        self.assertNotIn("ready to play", self.studio.state()["turns"][-1]["reply"])
        self.assertIn("validation notes", self.studio.state()["turns"][-1]["reply"])

    def test_native_launch_imports_actual_sdk_and_capture_adapter_from_forwarded_paths(self):
        import shutil
        sdk = self.root / "sdk"
        sdk.mkdir()
        shutil.copyfile(Path(__file__).resolve().parents[1] / "studio/native-sdk/session_bridge.py", sdk / "session_bridge.py")
        handheld = Path(__file__).resolve().parents[1] / "studio/handheld"
        code = "import os,sys\nsys.path[:0]=[os.environ['POCKET_NATIVE_SDK_ROOT'],os.environ['POCKET_HANDHELD_MODULES']]\nfrom session_bridge import PlaySession\nfrom native_capture import capture_runner\nprint(PlaySession.__name__, capture_runner.__name__,os.environ['POCKET_CAPTURE_SOCKET'])\n"
        code += "print(*(os.environ[name] for name in ('WAYLAND_DISPLAY','SDL_VIDEODRIVER','PULSE_SERVER')))\n"
        self.studio.native.write(self.project["id"], "game.py", code)
        build = self.publish()
        with patch.dict(os.environ, {"POCKET_NATIVE_SDK_ROOT": str(sdk), "POCKET_HANDHELD_MODULES": str(handheld),
                                     "POCKET_CAPTURE_SOCKET": "/not-contacted/in-this-test",
                                     "WAYLAND_DISPLAY":"fixture-wayland","SDL_VIDEODRIVER":"fixture-video",
                                     "PULSE_SERVER":"fixture-audio"}):
            result = self.studio.launch_native(build["version"])
        self.studio.native_player.wait(timeout=5)
        self.assertEqual(self.studio.native_player.returncode, 0)
        log = self.studio.native.directory / "runs" / (result["launch_id"] + ".log")
        self.assertIn("PlaySession capture_runner /not-contacted/in-this-test", log.read_text())
        self.assertIn("fixture-wayland fixture-video fixture-audio",log.read_text())


class ProtocolTests(unittest.TestCase):
    def exchange(self, transform, action="status", session_id=None):
        with tempfile.TemporaryDirectory() as temp:
            path = str(Path(temp) / "session.sock")
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                listener.bind(path)
                listener.listen()
                def serve():
                    connection, _ = listener.accept()
                    with connection, connection.makefile("rb") as stream:
                        request = json.loads(stream.readline())
                        connection.sendall(json.dumps(transform(request)).encode() + b"\n")
                thread = threading.Thread(target=serve)
                thread.start()
                try:
                    return PlaySession(path).request(action, session_id)
                finally:
                    thread.join(timeout=3)

    def test_request_matches_generation_and_receipt(self):
        result = self.exchange(lambda req: {"protocol": 1, "id": req["id"], "ok": True,
                                            "result": {"session_id": "generation-a", "paused": True}}, "pause", "generation-a")
        self.assertTrue(result["paused"])
        with self.assertRaises(PlaySessionError):
            self.exchange(lambda req: {"protocol": 1, "id": req["id"], "ok": True,
                                       "result": {"session_id": "generation-b"}}, "pause", "generation-a")

    def test_missing_session_cannot_mutate(self):
        with self.assertRaises(ValueError):
            PlaySession("/does/not/exist").request("pause")


class ImmediatePool:
    def submit(self, function, *args):
        result = concurrent.futures.Future()
        try:
            result.set_result(function(*args))
        except Exception as exc:
            result.set_exception(exc)
        return result


class HandoffTests(unittest.TestCase):
    def test_editor_input_handoff_closes_without_changing_prior_pause(self):
        events = []
        status = {"build_id": 7, "session_id": "game-seven", "editor_open": True,
                  "input_owner": "editor", "paused": True, "ready": True}
        def request(body):
            if body:
                events.append(body["action"])
                return {**status, "editor_open": False, "input_owner": "game", "paused": True}
            return {**status, "editor_open": False, "input_owner": "game", "paused": True}
        handoff = NativeHandoff(ImmediatePool(), request, lambda: events.append("release-editor-input"),
                                lambda: None, lambda message: None,
                                lambda observed: events.append("show-editor"), lambda: events.append("hide-editor"))
        with self.assertRaises(ValueError):
            handoff.attach({**status, "input_owner": "game"})
        handoff.attach(status)
        self.assertEqual(events, ["show-editor"])
        stale = concurrent.futures.Future()
        stale.set_result(status)
        handoff.task = stale
        handoff.close_editor()
        self.assertEqual(events[-2:], ["release-editor-input", "editor/close"])
        handoff.update(time.monotonic())
        self.assertIn("hide-editor", events)
        self.assertFalse(handoff.editor_open)
        self.assertEqual(events.count("show-editor"), 1)
        self.assertNotIn("resume", events)

    def test_grabs_released_after_preparation_panels_hidden_only_after_exact_session(self):
        events = []
        def request(body):
            if body is None:
                events.append("status")
                return {"build_id": 7, "session_id": "session-seven", "ready": True}
            events.append(body["action"])
            return {"launch_id": "launch-seven"}
        handoff = NativeHandoff(ImmediatePool(), request, lambda: events.append("release"),
                                lambda: events.append("hide"), lambda message: events.append("restore"))
        handoff.start(7)
        now = time.monotonic()
        self.assertEqual(events, ["prepare"])
        handoff.update(now)
        self.assertEqual(events, ["prepare", "release", "start"])
        handoff.update(now + .1)
        self.assertNotIn("hide", events)
        handoff.update(now + .2)
        self.assertTrue(handoff.playing)
        self.assertEqual(events[-1], "hide")

    def test_launch_failure_closes_only_owned_launch_before_restoring(self):
        events = []
        def request(body):
            events.append(body["action"])
            if body["action"] == "start":
                raise OSError("launch failed")
            return {"launch_id": "owned-launch", "stopped": True}
        handoff = NativeHandoff(ImmediatePool(), request, lambda: events.append("release"),
                                lambda: events.append("hide"), lambda message: events.append("restore"))
        handoff.start(7)
        now = time.monotonic()
        handoff.update(now)
        handoff.update(now + .1)
        self.assertNotIn("restore", events)
        handoff.update(now + .2)
        self.assertEqual(events[-2:], ["cancel_launch", "restore"])
        self.assertFalse(handoff.active)
        self.assertNotIn("hide", events)

    def test_explicit_not_ready_heartbeat_keeps_loading_until_actual_frame_ready(self):
        events, ready = [], [False]
        def request(body):
            if body is None:
                return {"build_id":7,"session_id":"session-seven","ready":ready[0],"state_captured_at":1234}
            return {"launch_id":"launch-seven"}
        handoff = NativeHandoff(ImmediatePool(), request, lambda: events.append("release"),
                                lambda: events.append("hide"), lambda message: events.append("restore"))
        handoff.start(7)
        now = time.monotonic()
        for step in range(6): handoff.update(now + step*.4)
        self.assertNotIn("hide", events)
        self.assertFalse(handoff.playing)
        ready[0] = True
        for step in range(6,10): handoff.update(now + step*.4)
        self.assertTrue(handoff.playing)
        self.assertEqual(events.count("hide"), 1)


if __name__ == "__main__":
    unittest.main()
