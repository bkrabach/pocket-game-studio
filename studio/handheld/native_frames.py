"""Pair genuine engine and lower-host frames without changing display power."""

from concurrent.futures import CancelledError, Future, TimeoutError
from pathlib import Path
import struct
import threading
import time
from uuid import uuid4
import zlib

try:
    from .input_ownership import private_render_session
    from .renderer_frames import CaptureUnavailable, MAX_FRAME_BYTES, rgba_buffer_size
except ImportError:
    from input_ownership import private_render_session
    from renderer_frames import CaptureUnavailable, MAX_FRAME_BYTES, rgba_buffer_size


def png_dimensions(data):
    """Reject corrupt/truncated PNG receipts before claiming image evidence."""
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise CaptureUnavailable("The engine capture is not a PNG image")
    offset, dimensions, ended, pixels = 8, None, False, bytearray()
    while offset + 12 <= len(data):
        length, kind = struct.unpack(">I4s", data[offset:offset+8])
        end = offset + 12 + length
        if end > len(data):
            raise CaptureUnavailable("The engine capture is truncated")
        payload = data[offset+8:end-4]
        if zlib.crc32(kind + payload) & 0xffffffff != struct.unpack(">I", data[end-4:end])[0]:
            raise CaptureUnavailable("The engine capture failed its PNG checksum")
        if kind == b"IHDR":
            if dimensions is not None or length != 13 or offset != 8:
                raise CaptureUnavailable("The engine capture has an invalid image header")
            width, height, depth, color, compression, filtering, interlace = struct.unpack(">IIBBBBB", payload)
            rgba_buffer_size(width, height)
            if depth != 8 or color not in (0, 2, 4, 6) or compression or filtering or interlace:
                raise CaptureUnavailable("The engine capture uses an unsupported PNG format")
            dimensions = width, height
            expected = height * (1 + width * {0:1, 2:3, 4:2, 6:4}[color])
        elif kind == b"IDAT":
            pixels.extend(payload)
        elif kind == b"IEND":
            ended = length == 0 and end == len(data)
            break
        offset = end
    if not dimensions or not ended or not pixels:
        raise CaptureUnavailable("The engine capture is missing image data")
    try:
        decoder = zlib.decompressobj()
        raw = decoder.decompress(pixels, expected + 1)
        if len(raw) != expected or not decoder.eof or decoder.unused_data:
            raise CaptureUnavailable("The engine capture contains incomplete pixels")
        stride = expected // dimensions[1]
        if any(raw[row] > 4 for row in range(0, expected, stride)):
            raise CaptureUnavailable("The engine capture has an invalid PNG row filter")
    except zlib.error as error:
        raise CaptureUnavailable("The engine capture pixels could not be decoded") from error
    return dimensions


class NativeFrames:
    def __init__(self, send, generation, identity, engine_root, screen, render_allowed, request_draw):
        self.send, self.generation = send, generation
        self.identity = {name:str(identity[name]) for name in ("session_id","project_id","build_id","save_id")}
        self.engine_root = Path(engine_root).resolve()
        self.screen, self.render_allowed, self.request_draw = screen, render_allowed, request_draw
        self.lock = threading.Lock()
        self.pending = None
        self.lower_pending = None
        self.closed = False

    def observe(self, packet):
        value = packet.get("host_capture") if isinstance(packet, dict) else None
        with self.lock:
            pending = self.pending
            if (not isinstance(value, dict) or not pending or value.get("protocol") != 1
                    or value.get("generation") != self.generation or value.get("capture_id") != pending[0]
                    or any(value.get(name) != expected for name,expected in self.identity.items())):
                return False
            future = pending[1]
            if future.done():
                return False
            if value.get("ok") is not True:
                future.set_exception(CaptureUnavailable(str(value.get("error", "Engine capture unavailable"))[:500]))
            else:
                future.set_result(value)
            return True

    def capture(self, status, timeout=None):
        """Called on a capture worker, never a render/input callback."""
        if timeout is None:
            # Idle jobs run at low priority. Allow the engine's full PNG
            # encoding window while the guardian owns the private render lease.
            timeout = 5.0 if private_render_session() else 2.0
        if not self.render_allowed():
            raise CaptureUnavailable("No active render permission. Capture did not wake the screens.")
        if status.get("process_stopped"):
            raise CaptureUnavailable("The game is frozen; request its saved pre-freeze frames instead.")
        if any(str(status.get(name)) != value for name,value in self.identity.items()):
            raise CaptureUnavailable("The game identity changed before capture")
        identity, future = str(uuid4()), Future()
        deadline = time.monotonic() + timeout
        with self.lock:
            if self.closed or self.pending:
                raise CaptureUnavailable("The frame capture is closed or already busy")
            self.pending = identity, future
        command = {"generation":self.generation, "token":identity, "capture_id":identity, **self.identity}
        lower = None
        try:
            if self.screen is not None:
                lower = self.screen.request_capture(timeout=timeout)
                with self.lock:
                    closed = self.closed
                    if not closed:
                        self.lower_pending = lower
                if closed:
                    lower.cancel()
                    raise CaptureUnavailable("The play session closed during capture")
                self.request_draw()  # Owner may present once only if its normal policy permits.
            self.send({**command,"command":"host_capture","timeout_ms":int(timeout*1000),
                       "deadline_wall_ns":time.time_ns()+int(timeout*1e9)})
            engine = future.result(timeout=max(0, deadline-time.monotonic()))
            frame = lower.result(timeout=max(0, deadline-time.monotonic())) if lower is not None else None
            path = Path(engine["path"]).resolve()
            if path != self.engine_root / (identity + ".png") or not path.is_file() or path.stat().st_size > MAX_FRAME_BYTES:
                raise CaptureUnavailable("The engine returned an invalid capture path or size")
            with path.open("rb") as stream:
                top = stream.read(MAX_FRAME_BYTES+1)
            if len(top) > MAX_FRAME_BYTES or png_dimensions(top) != (engine.get("width"), engine.get("height")):
                raise CaptureUnavailable("The engine frame dimensions do not match its receipt")
            if engine.get("source") != "engine_viewport" or engine.get("physical_panel_verified") is not False:
                raise CaptureUnavailable("The engine frame did not identify its real capture source")
            for name in ("captured_ticks_usec", "captured_wall_ns", "frame_sequence"):
                if type(engine.get(name)) is not int or engine[name] < 0:
                    raise CaptureUnavailable("The engine frame is missing its original timestamp or frame sequence")
            top_metadata = {key:engine[key] for key in ("source","width","height","frame_sequence",
                "captured_ticks_usec","captured_wall_ns","physical_panel_verified")}
            top_metadata.update(source_clock="godot_ticks_usec", received_monotonic_ns=time.monotonic_ns())
            frames = [{"kind":"top","png":top,"metadata":top_metadata}]
            if frame is not None:
                frames.append({"kind":"bottom","png":frame.png_bytes(),"metadata":frame.metadata()})
            if time.monotonic() >= deadline:
                raise CaptureUnavailable("Renderer evidence processing exceeded the capture deadline")
            with self.lock:
                if self.closed or self.pending != (identity, future):
                    raise CaptureUnavailable("The play session closed during capture")
                return {"frames":frames,
                        "state":engine.get("state", {}), "state_captured_at":engine["captured_wall_ns"]/1e9,
                        "capture_source":"engine_and_host_renderers" if frame is not None else "engine_viewport",
                        "physical_panels_verified":False}
        except CancelledError as error:
            raise CaptureUnavailable("The play session closed or cancelled its renderer capture") from error
        except TimeoutError as error:
            detail = "both fresh renderer frames" if self.screen is not None else "its fresh engine frame"
            raise CaptureUnavailable("The game did not produce " + detail + " before the capture deadline") from error
        finally:
            if lower and not lower.done():
                lower.cancel()
            with self.lock:
                self.pending = None
                self.lower_pending = None
            if not future.done():
                future.cancel()
            try:
                self.send({**command,"command":"host_capture_cancel"})
            except OSError:
                pass  # The owning play session may have closed its socket.

    def close(self):
        with self.lock:
            self.closed = True
            if self.pending and not self.pending[1].done():
                self.pending[1].set_exception(CaptureUnavailable("The play session closed during capture"))
            lower = self.lower_pending
        # SDL Future callbacks are arbitrary caller code; never invoke them
        # while holding this provider's lock.
        if lower and not lower.done():
            lower.cancel()
