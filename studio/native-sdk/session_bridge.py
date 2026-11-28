"""Generation-bound local play-session control, evidence and intentional freeze.

The SDL/input owner pumps mutations on its own thread. Socket workers can inspect
snapshots and capture physical displays without blocking game/input delivery.
"""

from collections import OrderedDict, deque
from concurrent.futures import Future, TimeoutError
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import queue
import signal
import socket
import stat
import struct
import subprocess
import threading
import time
import uuid
import zlib

PROTOCOL = 1
DEFAULT_SOCKET = "/var/lib/pocket-game-studio/run/play-session.sock"
DEFAULT_CAPTURES = "/mnt/sdcard/.pocket-game-studio/evidence/captures"


def png_from_bgra(pixels, width=1024, height=768):
    if len(pixels) != width*height*4:
        raise ValueError("Physical panel returned an unexpected buffer size")
    rows = bytearray()
    for start in range(0, len(pixels), width*4):
        source = pixels[start:start+width*4]
        row = bytearray(width*3)
        row[0::3], row[1::3], row[2::3] = source[2::4], source[1::4], source[0::4]
        rows += b"\0" + row
    def chunk(tag, body):
        return struct.pack(">I",len(body)) + tag + body + struct.pack(">I",zlib.crc32(tag+body))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR",struct.pack(">2I5B",width,height,8,2,0,0,0))
            + chunk(b"IDAT",zlib.compress(rows,2)) + chunk(b"IEND",b""))


def content_identity(root):
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if not path.is_file() or any(part.startswith(".") or part == "__pycache__" for part in relative.parts):
            continue
        digest.update(str(relative).encode()+b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


class SessionError(Exception):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


class PlaySession:
    def __init__(self, process, send_input, send_command, *, project_id, build_id, save_id,
                 socket_path=None, capture_root=None, capture_runner=subprocess.run, engine=None,
                 require_render_ready=False, session_id=None, capture_provider=None,
                 surface_kinds=("top", "bottom"), display_topology="dual_panel"):
        self.process, self.send_input, self.send_command = process, send_input, send_command
        self.session_id = str(uuid.UUID(session_id)) if session_id else str(uuid.uuid4())
        self.project_id, self.build_id, self.save_id = project_id, build_id, save_id
        self.engine = engine or os.environ.get("POCKET_ENGINE", "godot")
        self.build_content_id = os.environ.get("POCKET_BUILD_CONTENT_ID")
        self.require_render_ready = require_render_ready
        self.presentation_ready = False
        self.readiness_scope = "unreported"
        self.socket_path = Path(socket_path or os.environ.get("POCKET_PLAY_SOCKET", DEFAULT_SOCKET))
        self.capture_root = Path(capture_root or os.environ.get("POCKET_CAPTURE_ROOT", DEFAULT_CAPTURES))
        self.capture_runner = capture_runner
        self.capture_provider = capture_provider
        if tuple(surface_kinds) not in (("top",), ("top", "bottom")):
            raise ValueError("Declare the actual game surface, with an optional lower host surface")
        self.surface_kinds = tuple(surface_kinds)
        self.display_topology = display_topology
        self.editor_capture_future = None
        self.editor_capture_deadline = None
        self.pause_evidence = None
        self.pause_evidence_at = None
        self.pause_evidence_generation = None
        self.pause_generation = 0
        self.capture_epoch = 0
        self.pause_capture_enabled = False
        self.editor_capture_error = None
        self.state = None
        self.state_at = 0.0
        self.paused = False
        self.editor_open = False
        self.editor_owns_pause = False
        self.on_editor_change = None
        self.before_pause = None
        self.after_continue = None
        self.pause_pending = False
        self.pause_error = None
        self.pause_source = None
        self.process_stopped = False
        self.resume_audio_ready = False
        self.editor_pause_owned = None
        self.before_resume = None
        self.on_resume_cancel = None
        self.resume_pending = False
        self.resume_error = None
        self.resume_source = None
        self.screen_user_activity_at = 0.0
        self.editor_screen_activity_at = None
        self.editor_intent = "edit"
        self.screen_mode = "dual"
        self.stop_requested = False
        self.remote_mask, self.remote_until = 0, 0.0
        self.events = deque(maxlen=600)
        self.commands = queue.Queue(maxsize=32)
        self.deferred_commands = deque()
        self.requests = OrderedDict()
        self.lock = threading.RLock()
        self.capture_lock = threading.Lock()
        self.closed = threading.Event()
        self.server = None
        self.thread = None
        self.event("session_started", {"pid":process.pid})

    def event(self, kind, data):
        with self.lock:
            self.events.append({"time":time.time(),"monotonic":time.monotonic(),"kind":kind,"data":data})

    def update(self, state):
        with self.lock:
            self.state = state
            self.state_at = time.time()
            metadata = state if isinstance(state, dict) else state[18] if isinstance(state, (list, tuple)) and len(state)>18 and isinstance(state[18],dict) else {}
            self.screen_mode = metadata.get("screen_mode", self.screen_mode)
            self.presentation_ready = metadata.get("presentation_ready") is True
            self.readiness_scope = metadata.get("readiness_scope", "unreported")

    def status(self):
        with self.lock:
            return {"session_id":self.session_id,"project_id":self.project_id,"build_id":self.build_id,
                    "save_id":self.save_id,"engine":self.engine,"pid":self.process.pid,
                    "build_content_id":self.build_content_id,
                    "surfaces":list(self.surface_kinds),"display_topology":self.display_topology,
                    "running":self.process.poll() is None,"paused":self.paused,"screen_mode":self.screen_mode,
                    "ready":self.process.poll() is None and self.state is not None and (not self.require_render_ready or self.presentation_ready),
                    "simulation_ready":self.process.poll() is None and self.state is not None,
                    "readiness_scope":self.readiness_scope,
                    "resume_pending":self.resume_pending,"resume_error":self.resume_error,
                    "pause_pending":self.pause_pending,"pause_error":self.pause_error,
                    "process_stopped":self.process_stopped,
                    "pause_source":self.pause_source,
                    "editor_capture_error":self.editor_capture_error,
                    "pre_freeze_capture_available":self.pause_evidence is not None,
                    "pause_mode":"engine_coordinated" if self.before_pause else "process_only",
                    "state":self.state,"state_captured_at":self.state_at,
                    "capabilities":["status","capture","pause","resume","input","stop","screen_mode","editor/open","editor/close"] +
                        (["window/activate"] if self.display_topology == "single_window" else []),
                    "editor_open":self.editor_open,
                    "editor_intent":self.editor_intent,
                    "editor_returns_paused":self.editor_open and not self.editor_owns_pause,
                    "screen_user_activity_at":self.screen_user_activity_at,
                    "input_owner":"editor" if self.editor_open else "game"}

    def start(self):
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        if self.socket_path.exists():
            with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as probe:
                probe.settimeout(.25)
                try:
                    probe.connect(str(self.socket_path))
                except (ConnectionRefusedError, FileNotFoundError):
                    if stat.S_ISSOCK(self.socket_path.lstat().st_mode):
                        self.socket_path.unlink()
                    else:
                        raise RuntimeError("Session path is not a socket")
                else:
                    raise RuntimeError("A native play session already owns the device")
        self.server = socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
        self.server.bind(str(self.socket_path))
        os.chmod(self.socket_path,0o660)
        if os.geteuid() == 0:
            import pwd
            with suppress(KeyError):
                owner = pwd.getpwnam("pocketarcade")
                os.chown(self.socket_path,owner.pw_uid,owner.pw_gid)
        self.socket_inode = self.socket_path.stat().st_ino
        self.server.listen(4)
        self.server.settimeout(.2)
        self.thread = threading.Thread(target=self._serve, name="play-session", daemon=True)
        self.thread.start()

    def _serve(self):
        while not self.closed.is_set():
            try:
                connection,_ = self.server.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(target=self._client,args=(connection,),daemon=True).start()

    def _client(self, connection):
        with connection:
            connection.settimeout(12)
            request_id = None
            try:
                raw = bytearray()
                while b"\n" not in raw:
                    packet = connection.recv(4096)
                    if not packet: return
                    raw += packet
                    if len(raw)>65536: raise SessionError("invalid_request","Request is too large")
                request = json.loads(raw.split(b"\n",1)[0])
                request_id = request.get("id")
                result = self.request(request)
                response = {"protocol":PROTOCOL,"id":request_id,"ok":True,"result":result}
            except SessionError as error:
                response = {"protocol":PROTOCOL,"id":request_id,"ok":False,
                            "error":{"code":error.code,"message":str(error)}}
            except (ValueError, TypeError, KeyError, OSError, subprocess.SubprocessError) as error:
                response = {"protocol":PROTOCOL,"id":request_id,"ok":False,
                            "error":{"code":"operation_failed","message":str(error)}}
            with suppress(OSError):
                connection.sendall(json.dumps(response,separators=(",",":")).encode()+b"\n")

    def request(self, request):
        if not isinstance(request,dict) or request.get("protocol")!=PROTOCOL:
            raise SessionError("invalid_request","Unsupported play-session protocol")
        request_id, action = request.get("id"), request.get("action")
        if not isinstance(request_id,str) or not 1<=len(request_id)<=128:
            raise SessionError("invalid_request","A request id is required")
        if action == "status": return self.status()
        if request.get("session_id") != self.session_id:
            raise SessionError("session_changed","The running game changed. Refresh the session first.")
        arguments = request.get("arguments",{})
        if not isinstance(arguments,dict): raise SessionError("invalid_request","Arguments must be an object")
        signature = json.dumps(request,sort_keys=True,separators=(",",":"))
        with self.lock:
            if request_id in self.requests:
                previous, future = self.requests[request_id]
                if signature != previous:
                    raise SessionError("request_conflict","Request id was already used for another action")
                fresh = False
            else:
                future, fresh = Future(), True
                self.requests[request_id] = signature, future
                while len(self.requests)>256:
                    oldest = next(iter(self.requests))
                    if not self.requests[oldest][1].done(): break
                    self.requests.pop(oldest)
        if fresh:
            if action == "capture":
                try: future.set_result(self.capture())
                except Exception as error: future.set_exception(error)
            elif action in ("pause","resume","input","stop","screen_mode","editor/open","editor/close","window/activate"):
                try: self.commands.put_nowait((action,arguments,future))
                except queue.Full: future.set_exception(SessionError("busy","Play-session queue is full"))
            else:
                future.set_exception(SessionError("unsupported_action","This session does not support that action"))
        try: return future.result(timeout=10)
        except TimeoutError:
            raise SessionError("pending","Action is pending; retry using the same request id")

    def pump(self):
        """Run only on the wrapper's input thread."""
        deferred, self.deferred_commands = self.deferred_commands, deque()
        work = list(deferred)
        while True:
            try:
                work.append(self.commands.get_nowait())
                self.commands.task_done()
            except queue.Empty:
                break
        for action, arguments, future in work:
            try:
                if self.process.poll() is not None: raise SessionError("game_exited","The game has exited")
                if action == "pause":
                    if not self.pause_local():
                        self.deferred_commands.append((action,arguments,future))
                        continue
                elif action == "resume":
                    if self.editor_open:
                        raise SessionError("editor_owns_input","Close the editor before resuming gameplay")
                    self.resume_local()
                elif action in ("editor/open","editor/close"):
                    # A remote command cannot manufacture a physical screen
                    # event. The independent guardian already receives actual
                    # evdev activity from whichever frontend owns the controls.
                    self.editor_screen_activity_at = None
                    if self.set_editor(action=="editor/open", arguments.get("source", "supervisor"),
                                       intent=arguments.get("intent", "edit")) is None:
                        self.deferred_commands.append((action,arguments,future))
                        continue
                elif action == "stop":
                    self.stop_requested = True
                    self.event("stop_requested",{})
                elif action == "window/activate":
                    if self.display_topology != "single_window" or self.editor_open or self.paused:
                        raise SessionError("window_unavailable","The game window does not currently own input")
                    self.send_command({"command":"desktop_focus"})
                elif action == "input":
                    if self.paused or self.pause_pending: raise SessionError("game_paused","Resume the game before sending input")
                    mask, duration = arguments.get("buttons",0), arguments.get("duration_ms",100)
                    if type(mask) is not int or not 0<=mask<=65535 or type(duration) is not int or not 0<=duration<=3000:
                        raise SessionError("invalid_input","Input requires a valid button mask and duration from 0 to 3000 ms")
                    self.remote_mask = mask
                    self.remote_until = time.monotonic()+duration/1000
                    self.event("input",{"buttons":mask,"duration_ms":duration})
                elif action == "screen_mode":
                    mode = arguments.get("mode")
                    if mode not in ("single","dual"): raise SessionError("invalid_mode","Choose single or dual")
                    if mode == "dual" and self.display_topology == "single_window":
                        raise SessionError("display_unavailable","This device has one game display; use the top map and menu")
                    self.send_command({"command":"screen_mode","mode":mode})
                    self.event("screen_mode_requested",{"mode":mode})
                future.set_result(self.status())
            except Exception as error:
                future.set_exception(error)
        if self.remote_mask and time.monotonic()>=self.remote_until:
            self.remote_mask = 0
        if self.pause_pending and not self.stop_requested:
            try:
                self.pause_local(self.pause_source)
            except Exception:
                pass  # Error and emergency freeze are visible in session status.
        if self.resume_pending and not self.editor_open and not self.stop_requested:
            self.resume_local(self.resume_source)

    def discard_pause_capture(self, error=None):
        """Invalidate an old worker without waiting for its renderer/filesystem."""
        with self.lock:
            self.capture_epoch += 1
            pending = self.editor_capture_future
            self.editor_capture_future = self.editor_capture_deadline = None
            self.pause_evidence = self.pause_evidence_at = self.pause_evidence_generation = None
            self.editor_capture_error = error
        if pending is not None:
            pending.cancel()  # A running daemon worker rejects its expired epoch before publication.

    def pause_local(self, source="supervisor"):
        was_continuing = self.resume_pending and not self.process_stopped
        self.resume_pending = False
        if self.on_resume_cancel:
            self.on_resume_cancel()
        self.resume_audio_ready = False
        if self.pause_error:
            raise SessionError("pause_failed", self.pause_error)
        if not self.paused or not self.process_stopped:
            protective = source in {"screens_off", "idle", "lid", "emergency"}
            if was_continuing or not self.paused and not self.pause_pending:
                self.pause_generation += 1
                self.discard_pause_capture()
                self.pause_capture_enabled = not protective
            elif protective and self.pause_capture_enabled:
                # Protection preempts screenshot work. It never waits for a
                # screenshot or promotes a late frame into this frozen state.
                self.discard_pause_capture("Screen protection paused without requesting new renderer frames.")
                self.pause_capture_enabled = False
            self.remote_mask = 0
            self.send_input(0)
            self.send_command({"command":"release_inputs", **({"preserve_motion":True} if self.before_pause else {})})
            if self.before_pause:
                try:
                    if not self.before_pause():
                        self.pause_pending, self.pause_source = True, source
                        return False
                except Exception as error:
                    self.discard_pause_capture("The engine could not confirm a safe capture pause.")
                    os.kill(self.process.pid,signal.SIGSTOP)
                    self.paused, self.process_stopped, self.pause_pending = True, True, False
                    self.pause_error = str(error)
                    self.event("pause_failed", {"source":source,"message":self.pause_error})
                    raise
            if self.pause_capture_enabled and self.capture_provider:
                if not self.prepare_editor_capture():
                    self.pause_pending, self.pause_source = True, source
                    return False
            os.kill(self.process.pid,signal.SIGSTOP)
            self.paused, self.process_stopped, self.pause_pending = True, True, False
            self.pause_source = source
            self.event("paused",{"source":source})
        return True

    def prepare_editor_capture(self):
        """For explicit pauses, capture after quiescence and before OS freeze.

        The existing editor field/method names remain compatible with clients.
        Ordinary user/maker pauses share the same bounded evidence lifecycle.
        """
        if self.editor_capture_future is None:
            self.pause_evidence, self.pause_evidence_at, self.editor_capture_error = None, None, None
            future = self.editor_capture_future = Future()
            self.editor_capture_deadline = time.monotonic()+3
            generation, epoch, deadline = self.pause_generation, self.capture_epoch, self.editor_capture_deadline
            def capture():
                if not future.set_running_or_notify_cancel(): return
                try:
                    future.set_result(self.capture(fresh=True, pre_freeze=True, deadline=deadline,
                                                   pause_generation=generation, capture_epoch=epoch))
                except Exception as error:
                    future.set_exception(error)
            threading.Thread(target=capture, daemon=True, name="pause-frame-capture").start()
            return False
        if time.monotonic() >= self.editor_capture_deadline:
            self.discard_pause_capture("Capture did not finish before the pause deadline. The game remains safely frozen.")
            self.pause_capture_enabled = False
            self.event("editor_capture_failed", {"message":self.editor_capture_error})
            return True
        if not self.editor_capture_future.done():
            return False
        try:
            self.pause_evidence = self.editor_capture_future.result()
            if self.pause_evidence.get("pause_generation") != self.pause_generation:
                raise SessionError("capture_unavailable", "The renderer receipt belongs to an earlier pause.")
            self.pause_evidence_generation = self.pause_generation
            self.pause_evidence_at = self.pause_evidence["capture_age_observed_monotonic"]
        except Exception as error:
            self.pause_evidence = self.pause_evidence_at = self.pause_evidence_generation = None
            self.editor_capture_error = str(error)
            self.event("editor_capture_failed", {"message":str(error)})
        # A failed capture does not strand editor controls or prevent typed
        # feedback. Its explicit absence remains visible in the session.
        return True

    def queue_editor(self, source="game_menu", intent="edit"):
        future = Future()
        try:
            self.commands.put_nowait(("editor/open", {"source":source,"intent":intent}, future))
        except queue.Full:
            future.set_exception(SessionError("busy", "Play-session queue is full"))
        return future

    def resume_local(self, source="supervisor"):
        if self.pause_pending or self.pause_error:
            raise SessionError("pause_pending", self.pause_error or "The game is still confirming its pause.")
        if self.paused:
            if self.editor_open:
                raise SessionError("editor_owns_input","Close the editor before resuming gameplay")
            if self.before_resume and not self.resume_audio_ready:
                try:
                    ready = self.before_resume()
                except Exception as error:
                    self.resume_pending = False
                    self.resume_error = str(error)
                    self.event("resume_failed", {"source":source,"message":self.resume_error})
                    return False
                if not ready:
                    if not self.resume_pending:
                        self.event("resume_waiting", {"source":source,"reason":"Checking device volume"})
                    self.resume_pending, self.resume_source, self.resume_error = True, source, None
                    return False
                self.resume_audio_ready = True
            self.send_input(0)
            self.send_command({"command":"release_inputs", **({"preserve_motion":True} if self.before_pause else {})})
            if self.process_stopped:
                self.discard_pause_capture()
                os.kill(self.process.pid,signal.SIGCONT)
                self.process_stopped = False
            if self.after_continue:
                try:
                    if not self.after_continue():
                        self.resume_pending, self.resume_source = True, source
                        return False
                except Exception as error:
                    os.kill(self.process.pid,signal.SIGSTOP)
                    self.process_stopped, self.resume_pending = True, False
                    self.resume_error = self.pause_error = str(error)
                    self.event("resume_failed", {"source":source,"message":self.resume_error})
                    return False
            self.resume_pending, self.resume_error, self.resume_audio_ready = False, None, False
            self.paused = False
            self.discard_pause_capture()
            self.event("resumed",{"source":source})
        return True

    def set_editor(self, opened, source="supervisor", *, intent="edit"):
        if bool(opened)==self.editor_open: return self.status()
        if self.on_editor_change is None:
            raise SessionError("unsupported_action","This launcher does not provide an editor handoff")
        if opened:
            if intent not in ("edit", "type", "speak"):
                raise SessionError("invalid_intent", "Choose edit, type or speak")
            if self.editor_pause_owned is None:
                self.editor_pause_owned = not self.paused and not self.pause_pending
                self.editor_intent = intent
            if not self.pause_local(source):
                return None
            owned_pause, self.editor_pause_owned = self.editor_pause_owned, None
            try:
                self.on_editor_change(True)
            except Exception:
                # A partial transfer can leave an input/audio owner retiring.
                # Keep the game frozen; an explicit resume rechecks that owner.
                self.event("editor_transfer_failed", {"source":source})
                raise
            self.editor_owns_pause = owned_pause
            self.editor_open = True
        else:
            # The caller releases editor input before this synchronous acknowledgement.
            self.on_editor_change(False)
            self.editor_open = False
            if self.editor_owns_pause: self.resume_local(source)
            self.editor_owns_pause = False
        self.event("editor_opened" if opened else "editor_closed",{"source":source})
        return self.status()

    def capture(self, *, fresh=False, pre_freeze=False, deadline=None, pause_generation=None, capture_epoch=None):
        with self.capture_lock:
            def ensure_active():
                if self.closed.is_set():
                    raise SessionError("game_exited", "The play session closed during capture")
                if deadline is not None and time.monotonic() >= deadline:
                    raise SessionError("capture_unavailable", "Capture exceeded the pause deadline")
                if (pause_generation is not None and pause_generation != self.pause_generation
                        or capture_epoch is not None and capture_epoch != self.capture_epoch):
                    raise SessionError("capture_unavailable", "The pause changed before its capture completed")
            ensure_active()
            with self.lock:
                ensure_active()
                if self.capture_provider and self.process_stopped and not fresh:
                    if self.pause_evidence is None or self.pause_evidence_generation != self.pause_generation:
                        raise SessionError("capture_unavailable", self.editor_capture_error or
                                           "The game is frozen and no pre-freeze renderer frames are available. Capture did not resume it.")
                    # One coherent snapshot linearizes before resume/close.
                    age = max(0,time.monotonic()-self.pause_evidence_at)*1000
                    return {**self.pause_evidence, "reused_capture":True,
                            "capture_age_ms":self.pause_evidence.get("capture_age_ms", 0) + age,
                            "receipt_age_ms":age,
                            "reuse_reason":"Actual renderer frames captured before this process freeze; timestamps are unchanged.",
                            "current_paused":self.paused, "current_editor_open":self.editor_open}
            if not self.capture_provider and (self.surface_kinds != ("top","bottom") or self.display_topology != "dual_panel"):
                raise SessionError("capture_unavailable","This display topology needs an actual renderer capture provider")
            self.capture_root.mkdir(parents=True,exist_ok=True)
            receipt_id = str(uuid.uuid4())
            destination = self.capture_root/receipt_id
            destination.mkdir(mode=0o755)
            status = self.status()
            captured_at = time.time()
            artifacts = []
            def record(kind, name, payload, mime_type, timestamp, metadata=None):
                path = destination/name
                path.write_bytes(payload)
                os.chmod(path,0o644)
                artifacts.append({"kind":kind,"path":str(path),"mime_type":mime_type,
                                  "sha256":hashlib.sha256(payload).hexdigest(),"captured_at":timestamp,
                                  "capture_metadata":metadata or {}})
            source = "physical_drm_buffers"
            physical = True
            if self.capture_provider:
                captured = self.capture_provider(status)
                ensure_active()
                frames = captured["frames"]
                if sorted(frame.get("kind") for frame in frames) != sorted(self.surface_kinds):
                    raise SessionError("capture_unavailable", "Every declared renderer surface is required")
                for frame in frames:
                    metadata = frame["metadata"]
                    record(frame["kind"],frame["kind"]+".png",frame["png"],"image/png",
                           metadata["captured_wall_ns"]/1e9,metadata)
                status.update(state=captured["state"], state_captured_at=captured["state_captured_at"])
                source, physical = captured["capture_source"], captured["physical_panels_verified"]
            else:
                for kind,connector in (("top",177),("bottom",179)):
                    pixels = self.capture_runner(["/usr/bin/kmsgrab","--connector",str(connector)],
                        capture_output=True,check=True,timeout=4).stdout
                    timestamp = time.time()
                    record(kind,kind+".png",png_from_bgra(pixels),"image/png",timestamp,
                           {"source":"drm_framebuffer", "connector":connector, "physical_panel_verified":False})
            record("state","state.json",json.dumps(status,indent=2).encode(),"application/json",status.get("state_captured_at", captured_at))
            with self.lock: events = list(self.events)
            record("log","events.json",json.dumps(events,indent=2).encode(),"application/json",time.time())
            receipt = {**status,"receipt_id":receipt_id,"captured_at":captured_at,"capture_requested_at":captured_at,"artifacts":artifacts,
                       "state_is_pre_freeze_snapshot":pre_freeze or self.paused,"panels_synchronized":False,
                       "capture_source":source, "physical_panels_verified":False,
                       "framebuffer_readback":physical, "reused_capture":False}
            if pause_generation is not None: receipt["pause_generation"] = pause_generation
            frame_times = [item["captured_at"] for item in artifacts if item["kind"] in {"top", "bottom"}]
            receipt.update(capture_age_observed_monotonic=time.monotonic(),
                           capture_age_ms=max(0, time.time()-min(frame_times))*1000,
                           receipt_age_ms=0, capture_age_basis="oldest original frame wall timestamp plus elapsed monotonic time when reused")
            # Filesystem work stays on this worker, outside the input-owner
            # lock. Only a fully written, still-current receipt is returned or
            # adopted as pause evidence. Interrupted writes remain uncommitted.
            staging, published = destination/"receipt.pending", destination/"receipt.json"
            try:
                ensure_active()
                staging.write_text(json.dumps(receipt,indent=2)+"\n")
                ensure_active()
                staging.replace(published)
                with self.lock:
                    ensure_active()
                    self.event("capture",{"receipt_id":receipt_id})
                    return receipt
            except Exception:
                with suppress(OSError): staging.unlink()
                with suppress(OSError): published.unlink()
                raise

    def close(self):
        with self.lock:
            self.closed.set()
            self.discard_pause_capture("The play session closed.")
        if self.paused and self.process.poll() is None:
            with suppress(ProcessLookupError): os.kill(self.process.pid,signal.SIGCONT)
            self.paused = False
        if self.server:
            self.server.close()
            with suppress(OSError):
                if self.socket_path.stat().st_ino == self.socket_inode: self.socket_path.unlink()
        while True:
            try: _,_,future = self.commands.get_nowait()
            except queue.Empty: break
            if not future.done(): future.set_exception(SessionError("game_exited","The session closed"))
            self.commands.task_done()
        while self.deferred_commands:
            _, _, future = self.deferred_commands.popleft()
            if not future.done(): future.set_exception(SessionError("game_exited","The session closed"))
