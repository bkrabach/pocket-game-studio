"""Small binding for the RG DS Plus stock SDL2 and SDL_ttf libraries."""

from collections import OrderedDict
import ctypes as c
from ctypes.util import find_library
from math import isqrt
import os
from pathlib import Path
import sys
import threading
import time

try:
    from .renderer_frames import CaptureRequests, CaptureUnavailable, RendererFrame, ScreenClosed, rgba_buffer_size
except ImportError:
    from renderer_frames import CaptureRequests, CaptureUnavailable, RendererFrame, ScreenClosed, rgba_buffer_size

def library(stock_name, name):
    try:
        return c.CDLL(stock_name)
    except OSError:
        discovered = find_library(name)
        if discovered:
            return c.CDLL(discovered)
        raise RuntimeError(f"Install {name} for the Pocket Game Studio desktop maker.")


sdl = library("libSDL2-2.0.so.0", "SDL2")
ttf = library("libSDL2_ttf-2.0.so.0", "SDL2_ttf")
image = library("libSDL2_image-2.0.so.0", "SDL2_image")
Pointer = c.c_void_p
Int = c.c_int
UInt = c.c_uint32
String = c.c_char_p


class Rect(c.Structure):
    _fields_ = [(name, Int) for name in ("x", "y", "w", "h")]


class Color(c.Structure):
    _fields_ = [(name, c.c_uint8) for name in ("r", "g", "b", "a")]


def bind(library, name, result, *arguments):
    function = getattr(library, name)
    function.restype, function.argtypes = result, arguments
    return function


def optional_heap_trim():
    """Resolve glibc's free-page release when the host provides it."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        return bind(c.CDLL(None), "malloc_trim", c.c_int, c.c_size_t)
    except (AttributeError, OSError):
        return None


_heap_trim = optional_heap_trim()


def calls(library, prefix, definitions):
    for name, (result, *arguments) in definitions.items():
        globals()[name] = bind(library, prefix + name, result, *arguments)


calls(sdl, "SDL_", {
    "Init": (Int, UInt), "Quit": (None,), "GetError": (String,),
    "GetNumVideoDisplays": (Int,), "GetWindowID": (UInt, Pointer),
    "GetKeyboardFocus": (Pointer,),
    "RaiseWindow": (None, Pointer), "GetWindowFlags": (UInt, Pointer),
    "SetWindowSize": (None, Pointer, Int, Int), "GetWindowSize": (None, Pointer, c.POINTER(Int), c.POINTER(Int)),
    "CreateWindow": (Pointer, String, Int, Int, Int, Int, UInt),
    "SetWindowFullscreen": (Int, Pointer, UInt), "DestroyWindow": (None, Pointer),
    "StartTextInput": (None,), "StopTextInput": (None,),
    "RWFromConstMem": (Pointer, Pointer, Int),
    "GetClipboardText": (c.c_void_p,), "free": (None, c.c_void_p),
    "ShowWindow": (None, Pointer), "HideWindow": (None, Pointer),
    "CreateRenderer": (Pointer, Pointer, Int, UInt), "DestroyRenderer": (None, Pointer),
    "SetRenderDrawColor": (Int, Pointer, c.c_uint8, c.c_uint8, c.c_uint8, c.c_uint8),
    "RenderClear": (Int, Pointer), "RenderFillRect": (Int, Pointer, c.POINTER(Rect)),
    "RenderDrawLine": (Int, Pointer, Int, Int, Int, Int),
    "RenderPresent": (None, Pointer), "RenderCopy": (Int, Pointer, Pointer, Pointer, c.POINTER(Rect)),
    "GetRendererOutputSize": (Int, Pointer, c.POINTER(Int), c.POINTER(Int)),
    "RenderSetLogicalSize": (Int, Pointer, Int, Int),
    "RenderReadPixels": (Int, Pointer, c.POINTER(Rect), UInt, Pointer, Int),
    "CreateTextureFromSurface": (Pointer, Pointer, Pointer),
    "CreateTexture": (Pointer, Pointer, UInt, Int, Int, Int),
    "SetRenderTarget": (Int, Pointer, Pointer),
    "QueryTexture": (Int, Pointer, Pointer, Pointer, c.POINTER(Int), c.POINTER(Int)),
    "DestroyTexture": (None, Pointer), "FreeSurface": (None, Pointer),
    "PollEvent": (Int, Pointer), "WaitEventTimeout": (Int, Pointer, Int), "PushEvent": (Int, Pointer),
    "IsGameController": (Int, Int), "GameControllerOpen": (Pointer, Int), "GameControllerClose": (None, Pointer),
    "NumJoysticks": (Int,), "JoystickOpen": (Pointer, Int), "JoystickClose": (None, Pointer),
    "JoystickGetHat": (c.c_uint8, Pointer, Int), "JoystickNumHats": (Int, Pointer),
    "JoystickNumAxes": (Int, Pointer), "JoystickGetAxis": (c.c_int16, Pointer, Int),
    "SetHint": (Int, String, String),
})
calls(ttf, "TTF_", {
    "OpenFont": (Pointer, String, Int), "CloseFont": (None, Pointer),
    "SizeUTF8": (Int, Pointer, String, c.POINTER(Int), c.POINTER(Int)),
    "RenderUTF8_Blended_Wrapped": (Pointer, Pointer, String, Color, UInt),
})
font_init = bind(ttf, "TTF_Init", Int)
font_quit = bind(ttf, "TTF_Quit", None)
def font_path(bold=False):
    candidates = [os.environ.get("POCKET_FONT_BOLD" if bold else "POCKET_FONT", ""),
                  "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/dejavu/DejaVuSans.ttf",
                  "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                  "/System/Library/Fonts/Supplemental/Arial Bold.ttf" if bold else "/System/Library/Fonts/Supplemental/Arial.ttf"]
    return os.fsencode(next((path for path in candidates if path and Path(path).is_file()), candidates[1]))


FONT, BOLD = font_path(), font_path(True)

# SDL_Event is a 56-byte union in the stock SDL2 ABI.
EVENT = (c.c_uint64 * 7)()

# SDL_PIXELFORMAT_RGBA32 is byte-ordered RGBA, unlike the endian-sensitive
# packed RGBA8888 integer format. These values match SDL_pixels.h.
RGBA32 = 0x16762004 if sys.byteorder == "little" else 0x16462004


def event(wait_ms):
    pointer = c.byref(EVENT)
    if not (PollEvent(pointer) if not wait_ms else WaitEventTimeout(pointer, wait_ms)):
        return None
    words = c.cast(pointer, c.POINTER(UInt))
    return [words[index] for index in range(14)]


load_image = bind(image, "IMG_Load_RW", Pointer, Pointer, Int)


def initialize():
    SetHint(b"SDL_TOUCH_MOUSE_EVENTS", b"1")
    SetHint(b"SDL_JOYSTICK_ALLOW_BACKGROUND_EVENTS", b"1")
    if Init(0x20 | 0x200 | 0x2000) < 0 or font_init() < 0:
        raise RuntimeError(GetError().decode())
    count = GetNumVideoDisplays()
    if count < 1:
        raise RuntimeError("No display is available for Pocket Game Studio.")
    return count


class Screen:
    def __init__(self, index, title, *, hidden=False, fullscreen=True, resizable=False,
                 size=(1024, 768), logical_size=None):
        if not 0 <= index < GetNumVideoDisplays():
            raise RuntimeError("The requested display is no longer connected.")
        position = 0x2FFF0000 | index
        flags = (0x8 if hidden else 0x4) | (0x20 | 0x2000 if resizable else 0)
        self.window = CreateWindow(title.encode(), position, position, *size, flags)
        if not self.window:
            raise RuntimeError(GetError().decode())
        if fullscreen and SetWindowFullscreen(self.window, 0x1001) < 0:
            DestroyWindow(self.window)
            raise RuntimeError(GetError().decode())
        if hidden:
            HideWindow(self.window)
        self.id = GetWindowID(self.window)
        self.renderer = self._logical_target = None
        self._logical_size = logical_size
        self.fonts = {}
        self.textures = OrderedDict()
        self._render_thread = threading.get_ident()
        self._frame_sequence = 0
        self._capture_requests = CaptureRequests()
        self._closed = False
        self._render_error = None
        try:
            self.restore_resources()
        except BaseException:
            self._capture_requests.close()
            DestroyWindow(self.window)
            raise

    @property
    def resources_released(self):
        return self.renderer is None

    def _require_renderer(self):
        if self._closed:
            raise ScreenClosed("The renderer screen is closed")
        if self._render_error:
            raise CaptureUnavailable(self._render_error)
        if self.renderer is None:
            raise CaptureUnavailable("This screen released its renderer to the other input owner")

    def restore_resources(self):
        """Recreate render resources on the owner thread, retaining window ID.

        No image is presented here: the owner must draw its current complete
        view before acknowledging a return to gameplay. Old capture requests
        never become requests for this new renderer.
        """
        if threading.get_ident() != self._render_thread:
            raise RuntimeError("SDL resources must be restored on their rendering thread")
        if self._closed:
            raise ScreenClosed("The renderer screen is closed")
        if self.renderer is not None:
            return
        renderer = ((None if os.environ.get("POCKET_SDL_RENDERER") == "software" else CreateRenderer(self.window,-1,0x2))
                    or CreateRenderer(self.window,-1,0x1))
        if not renderer:
            raise CaptureUnavailable("Could not restore the screen renderer: "+GetError().decode())
        target = None
        try:
            if self._logical_size:
                if RenderSetLogicalSize(renderer,*self._logical_size) < 0:
                    raise CaptureUnavailable("Could not restore the maker dimensions: "+GetError().decode())
                target = CreateTexture(renderer,RGBA32,2,*self._logical_size)
                if not target or SetRenderTarget(renderer,target) < 0:
                    raise CaptureUnavailable("Could not restore the maker drawing surface: "+GetError().decode())
        except BaseException:
            if target: DestroyTexture(target)
            DestroyRenderer(renderer)
            raise
        self._capture_requests.close()
        self._capture_requests = CaptureRequests()
        self.renderer, self._logical_target, self._render_error = renderer, target, None

    def release_resources(self):
        """Retire hidden-owner GPU/font resources, without closing its window.

        This does not capture, hide, wake, or present. Whether the compositor
        retains its last committed pixels is platform-specific qualification.
        """
        if threading.get_ident() != self._render_thread:
            raise RuntimeError("SDL resources must be released on their rendering thread")
        had_resources = bool(self.renderer or self._logical_target or self.textures or self.fonts)
        self._capture_requests.close()
        for texture, _, _ in self.textures.values():
            DestroyTexture(texture)
        self.textures.clear()
        for font in self.fonts.values():
            CloseFont(font)
        self.fonts.clear()
        if self._logical_target:
            DestroyTexture(self._logical_target)
            self._logical_target = None
        if self.renderer:
            DestroyRenderer(self.renderer)
            self.renderer = None
        # Large SDL/font allocations can remain in glibc's free arenas after
        # retirement. Return free pages at this infrequent ownership boundary
        # before the next owner allocates, never during ordinary frame drawing.
        if had_resources and _heap_trim is not None:
            _heap_trim(0)

    def fill(self, rgb, rect=None):
        self._require_renderer()
        SetRenderDrawColor(self.renderer, *rgb, 255)
        if rect is None:
            RenderClear(self.renderer)
        else:
            RenderFillRect(self.renderer, c.byref(Rect(*map(int, rect))))

    def rounded(self, color, rect, radius=22):
        x, y, w, h = rect
        radius = min(radius, w // 2, h // 2)
        self.fill(color, (x, y + radius, w, h - radius * 2))
        for row in range(radius):
            edge = radius - isqrt(radius * radius - (radius - row) ** 2)
            self.fill(color, (x + edge, y + row, w - edge * 2, 1))
            self.fill(color, (x + edge, y + h - 1 - row, w - edge * 2, 1))

    def line(self, color, start, end):
        self._require_renderer()
        SetRenderDrawColor(self.renderer, *color, 255)
        RenderDrawLine(self.renderer, *map(round, (*start, *end)))

    def gradient(self, start, end, rect):
        x, y, w, h = rect
        for index in range(32):
            color = tuple(a + (b - a) * index // 31 for a, b in zip(start, end))
            top = index * h // 32
            self.fill(color, (x, y + top, w, (index + 1) * h // 32 - top))

    def game_cover(self, key, data, rect):
        self._require_renderer()
        key = "cover", key
        if key not in self.textures:
            memory = c.create_string_buffer(data)
            source = RWFromConstMem(memory, len(data))
            surface = load_image(source, 1) if source else None
            if not surface:
                return
            texture = CreateTextureFromSurface(self.renderer, surface)
            FreeSurface(surface)
            if not texture:
                return
            w, h = Int(), Int()
            QueryTexture(texture, None, None, c.byref(w), c.byref(h))
            self.textures[key] = texture, w.value, h.value
            if len(self.textures) > 80:
                _, (old, _, _) = self.textures.popitem(last=False)
                DestroyTexture(old)
        self.textures.move_to_end(key)
        texture, w, h = self.textures[key]
        width, height = rect[2:]
        crop_w = min(w, h * width // height)
        crop_h = min(h, w * height // width)
        crop = Rect((w - crop_w) // 2, (h - crop_h) // 2, crop_w, crop_h)
        RenderCopy(self.renderer, texture, c.byref(crop), c.byref(Rect(*rect)))

    def text(self, label, x, y, size=28, color=(247, 242, 250), width=0, bold=False):
        self._require_renderer()
        if not label:
            return
        key = label, size, color, width, bold
        if key not in self.textures:
            surface = RenderUTF8_Blended_Wrapped(self.font(size, bold), label.encode(), Color(*color, 255), width)
            if not surface:
                return
            texture = CreateTextureFromSurface(self.renderer, surface)
            FreeSurface(surface)
            if not texture:
                return
            w, h = Int(), Int()
            QueryTexture(texture, None, None, c.byref(w), c.byref(h))
            self.textures[key] = texture, w.value, h.value
            if len(self.textures) > 80:
                _, (old, _, _) = self.textures.popitem(last=False)
                DestroyTexture(old)
        self.textures.move_to_end(key)
        texture, w, h = self.textures[key]
        RenderCopy(self.renderer, texture, None, c.byref(Rect(int(x), int(y), w, h)))

    def font(self, size, bold=False):
        self._require_renderer()
        key = size, bold
        if key not in self.fonts:
            font = OpenFont(BOLD if bold else FONT, size)
            if not font:
                raise RuntimeError("Could not open the stock DejaVu font.")
            self.fonts[key] = font
        return self.fonts[key]

    def wrap(self, label, size, width, bold=False):
        font = self.font(size, bold)
        measured = Int()
        lines = []
        for paragraph in label.split("\n"):
            rest = paragraph
            while rest:
                SizeUTF8(font, rest.encode(), c.byref(measured), None)
                if measured.value <= width:
                    break
                left, right = 1, len(rest)
                while left < right:
                    middle = (left + right + 1) // 2
                    SizeUTF8(font, rest[:middle].encode(), c.byref(measured), None)
                    if measured.value <= width:
                        left = middle
                    else:
                        right = middle - 1
                cut = rest.rfind(" ", 0, left + 1)
                end = cut if cut > 0 else left
                lines.append(rest[:end])
                rest = rest[end:].lstrip(" ")
            lines.append(rest)
        return lines

    def text_width(self, label, size, bold=False):
        measured = Int()
        SizeUTF8(self.font(size, bold), label.encode(), c.byref(measured), None)
        return measured.value

    def request_capture(self, timeout=2.0):
        """Request the next ordinary frame, without drawing or waking a panel.

        A worker can wait on the future and encode its RendererFrame to PNG.
        No cached image is substituted if rendering is paused or hidden.
        """
        self._require_renderer()
        return self._capture_requests.request(timeout)

    def _read_frame(self, sequence):
        width, height = Int(), Int()
        if GetRendererOutputSize(self.renderer, c.byref(width), c.byref(height)) < 0:
            raise CaptureUnavailable("SDL output dimensions: " + GetError().decode(errors="replace"))
        pitch = width.value * 4
        size = rgba_buffer_size(width.value, height.value, pitch)
        pixels = (c.c_uint8 * size)()
        monotonic_ns, wall_ns = time.monotonic_ns(), time.time_ns()
        if RenderReadPixels(self.renderer, None, RGBA32, pixels, pitch) < 0:
            raise CaptureUnavailable("SDL renderer readback: " + GetError().decode(errors="replace"))
        return RendererFrame.from_rgba(width.value, height.value, bytes(pixels), pitch=pitch,
                                       frame_sequence=sequence, captured_monotonic_ns=monotonic_ns,
                                       captured_wall_ns=wall_ns)

    def _retire_renderer(self, message, requests=()):
        self._render_error = message
        self._capture_requests.fail(requests,CaptureUnavailable(message))
        self._capture_requests.close()
        raise CaptureUnavailable(message)

    def present(self):
        self._require_renderer()
        if threading.get_ident() != self._render_thread:
            raise RuntimeError("SDL present must run on the screen's rendering thread")
        # A hidden/minimized window has no newly presented surface. Leave its
        # requests pending for a real visible draw (or their existing deadline).
        if GetWindowFlags(self.window) & (0x8 | 0x40):
            return
        if self._logical_target:
            if SetRenderTarget(self.renderer,None) < 0:
                self._retire_renderer("Could not present the maker surface")
            SetRenderDrawColor(self.renderer,0,0,0,255)
            RenderClear(self.renderer)
            if RenderCopy(self.renderer,self._logical_target,None,None) < 0:
                self._retire_renderer("Could not scale the maker surface")
        requests = self._capture_requests.take()
        frame = None
        if requests:
            try:
                # SDL's backbuffer is undefined after RenderPresent. Read the
                # complete output here, after drawing and before presenting.
                frame = self._read_frame(self._frame_sequence + 1)
            except Exception as error:
                self._capture_requests.fail(requests, CaptureUnavailable(str(error)))
        try:
            RenderPresent(self.renderer)
        except Exception as error:
            self._capture_requests.fail(requests, CaptureUnavailable(str(error)))
            raise
        finally:
            if self._logical_target and SetRenderTarget(self.renderer,self._logical_target) < 0:
                self._retire_renderer("The maker renderer lost its drawing surface",requests)
        self._frame_sequence += 1
        if frame is not None:
            self._capture_requests.resolve(requests, frame)

    def close(self):
        if self._closed:
            return
        if threading.get_ident() != self._render_thread:
            raise RuntimeError("SDL close must run on the screen's rendering thread")
        self._closed = True
        self.release_resources()
        DestroyWindow(self.window)
