"""Bounded, on-demand host-renderer frames; independent of SDL and display power.

A frame records pixels produced by the application's renderer. It is not proof
of what a physical panel displayed. Waiting, PNG encoding and file/network I/O
belong on a worker, never in a rendering callback.
"""

from concurrent.futures import Future, InvalidStateError
from dataclasses import dataclass, field
import math
import logging
import queue
import struct
import threading
import time
import zlib

MAX_FRAME_BYTES = 16 * 1024 * 1024
MAX_DIMENSION = 4096


class CaptureUnavailable(RuntimeError):
    """A fresh renderer frame could not be obtained."""


class CaptureBusy(CaptureUnavailable):
    pass


class CaptureExpired(CaptureUnavailable):
    pass


class ScreenClosed(CaptureUnavailable):
    pass


class _CaptureFuture(Future):
    """Publish terminal state under the queue lock, dispatch callbacks after it.

    Only public Future methods are used. Registered wrappers enqueue callbacks
    instead of executing application code inside set_result/set_exception.
    """

    def __init__(self):
        super().__init__()
        self._ready_callbacks = queue.SimpleQueue()

    def add_done_callback(self, fn):
        # Future retains its callbacks after completion. Refer to the argument,
        # not this Future through a closure, so a completed screenshot releases
        # its pixel buffer as soon as the consumer lets it go.
        super().add_done_callback(lambda future: future._ready_callbacks.put(fn))
        if self.done():
            self._dispatch_callbacks()

    def cancel(self):
        result = super().cancel()
        self._dispatch_callbacks()
        return result

    def _dispatch_callbacks(self):
        while True:
            try:
                callback = self._ready_callbacks.get_nowait()
            except queue.Empty:
                return
            try:
                callback(self)
            except Exception:
                logging.getLogger(__name__).exception("Renderer capture completion callback failed")


def rgba_buffer_size(width, height, pitch=None):
    """Validate before allocating an SDL readback buffer; RGBA is four bytes."""
    if (type(width) is not int or type(height) is not int
            or not 1 <= width <= MAX_DIMENSION or not 1 <= height <= MAX_DIMENSION):
        raise ValueError("Renderer dimensions must be positive integers up to 4096")
    pitch = width * 4 if pitch is None else pitch
    if type(pitch) is not int or pitch < width * 4 or pitch * height > MAX_FRAME_BYTES:
        raise ValueError("Renderer RGBA pitch or frame exceeds the capture budget")
    return pitch * height


@dataclass(frozen=True)
class RendererFrame:
    width: int
    height: int
    rgba: bytes
    frame_sequence: int
    captured_monotonic_ns: int
    captured_wall_ns: int
    source: str = field(default="host_renderer", init=False)

    def __post_init__(self):
        expected = rgba_buffer_size(self.width, self.height)
        if type(self.rgba) is not bytes or len(self.rgba) != expected:
            raise ValueError("Frame must contain exactly the immutable RGBA pixels")
        if type(self.frame_sequence) is not int or self.frame_sequence < 1:
            raise ValueError("Frame sequence must be a positive integer")
        for stamp in (self.captured_monotonic_ns, self.captured_wall_ns):
            if type(stamp) is not int or stamp < 0:
                raise ValueError("Capture timestamps must be nonnegative integer nanoseconds")

    @classmethod
    def from_rgba(cls, width, height, pixels, *, pitch=None, frame_sequence,
                  captured_monotonic_ns, captured_wall_ns):
        """Remove only row padding. No resizing, channel conversion or art edits."""
        expected = rgba_buffer_size(width, height, pitch)
        pitch = width * 4 if pitch is None else pitch
        view = memoryview(pixels).cast("B")
        if view.nbytes != expected:
            raise ValueError("Renderer returned an incomplete or oversized RGBA buffer")
        if pitch == width * 4:
            rgba = pixels if type(pixels) is bytes else view.tobytes()
        else:
            rgba = b"".join(view[y * pitch:y * pitch + width * 4] for y in range(height))
        return cls(width, height, rgba, frame_sequence, captured_monotonic_ns, captured_wall_ns)

    def metadata(self, *, now_monotonic_ns=None):
        now = time.monotonic_ns() if now_monotonic_ns is None else now_monotonic_ns
        return {"source": self.source, "width": self.width, "height": self.height,
                "pixel_format": "RGBA8", "pitch": self.width * 4,
                "frame_sequence": self.frame_sequence,
                "captured_monotonic_ns": self.captured_monotonic_ns,
                "captured_wall_ns": self.captured_wall_ns,
                "age_ms": max(0, now - self.captured_monotonic_ns) / 1_000_000,
                "physical_panel_verified": False}

    def png_bytes(self):
        """Losslessly encode the original pixels; call this on a worker."""
        def chunk(kind, payload):
            return (struct.pack(">I", len(payload)) + kind + payload
                    + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF))

        compressor = zlib.compressobj(level=3)
        compressed = []
        pixels = memoryview(self.rgba)
        pitch = self.width * 4
        for y in range(self.height):
            compressed.append(compressor.compress(b"\0"))  # PNG filter: None
            compressed.append(compressor.compress(pixels[y * pitch:(y + 1) * pitch]))
        compressed.append(compressor.flush())
        header = struct.pack(">IIBBBBB", self.width, self.height, 8, 6, 0, 0, 0)
        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
                + chunk(b"IDAT", b"".join(compressed)) + chunk(b"IEND", b""))


class CaptureRequests:
    """Small thread-safe queue with real deadlines, even while rendering stops.

    Requests never schedule drawing or touch display power. One normal present
    may satisfy all outstanding requests with the same immutable frame. Cancel
    removes a request; an expired or closed request cannot later succeed.
    """

    def __init__(self, max_pending=2, *, clock=time.monotonic, timer_factory=threading.Timer):
        if type(max_pending) is not int or not 1 <= max_pending <= 8:
            raise ValueError("Capture queue must contain between one and eight requests")
        self._limit = max_pending
        self._clock = clock
        self._timer_factory = timer_factory
        self._lock = threading.Lock()
        self._entries = {}
        self._closed = False

    def request(self, timeout=2.0):
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or not 0 < timeout <= 10):
            raise ValueError("Capture deadline must be greater than zero and at most ten seconds")
        future = _CaptureFuture()
        error = None
        with self._lock:
            if self._closed:
                error = ScreenClosed("The renderer screen is closed")
            elif len(self._entries) >= self._limit:
                error = CaptureBusy("The renderer capture queue is full")
            else:
                timer = self._timer_factory(timeout, lambda: self._finish(
                    future, error=CaptureExpired("No fresh renderer frame arrived before the capture deadline")))
                timer.daemon = True
                self._entries[future] = [self._clock() + timeout, timer, False]
        if error:
            future.set_exception(error)
            return future
        future.add_done_callback(self._discard)
        try:
            timer.start()
        except RuntimeError as error:
            self._finish(future, error=CaptureUnavailable("Could not start capture deadline: " + str(error)))
        return future

    def _discard(self, future):
        with self._lock:
            entry = self._entries.pop(future, None)
        if entry:
            entry[1].cancel()

    def _finish(self, future, frame=None, error=None):
        with self._lock:
            entry = self._entries.pop(future, None)
            if entry is None:
                return
            entry[1].cancel()
            if error is None and entry[0] <= self._clock():
                error = CaptureExpired("Renderer readback exceeded the capture deadline")
            try:
                # Terminal publication is atomic with close and deadline
                # arbitration. Future wrappers only enqueue callbacks here.
                if error is None:
                    future.set_result(frame)
                else:
                    future.set_exception(error)
            except InvalidStateError:
                # Cancellation may race readback. It stays cancelled.
                pass
        future._dispatch_callbacks()

    def take(self):
        """Called only by an ordinary present; no allocation/readback if empty."""
        expired, ready = [], []
        with self._lock:
            now = self._clock()
            for future, entry in self._entries.items():
                if entry[0] <= now:
                    expired.append(future)
                elif not entry[2] and not future.done():
                    entry[2] = True
                    ready.append(future)
        for future in expired:
            self._finish(future, error=CaptureExpired("No fresh renderer frame arrived before the capture deadline"))
        return ready

    def resolve(self, requests, frame):
        for future in requests:
            self._finish(future, frame=frame)

    def fail(self, requests, error):
        for future in requests:
            self._finish(future, error=error)

    def close(self):
        with self._lock:
            self._closed = True
            entries, self._entries = self._entries, {}
            for future, entry in entries.items():
                entry[1].cancel()
                try:
                    future.set_exception(ScreenClosed("The renderer screen closed before capture completed"))
                except InvalidStateError:
                    pass
        for future in entries:
            future._dispatch_callbacks()
