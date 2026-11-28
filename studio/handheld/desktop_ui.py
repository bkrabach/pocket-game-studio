"""Desktop window/input policy; never controls display power or system volume."""
from pathlib import Path
import struct
import time


def handheld_device():
    return Path("/sys/class/anbernic_misc").is_dir()


def open_surfaces(sdl, *, desktop, single_display, attached):
    """Only allocate surfaces this frontend owns; unwind partial SDL creation."""
    top = bottom = None
    try:
        if single_display or attached:
            bottom = sdl.Screen(0 if single_display else 1, "Pocket Game Studio", hidden=attached,
                                fullscreen=not desktop, resizable=desktop,
                                size=(960,720) if desktop else (1024,768),
                                logical_size=(1024,768) if desktop else None)
            top = bottom
        else:
            top = sdl.Screen(0,"Pocket Game Studio Playtest")
            bottom = sdl.Screen(1,"Pocket Game Studio Studio")
        return top,bottom
    except BaseException:
        if bottom: bottom.close()
        if top and top is not bottom: top.close()
        raise


class DesktopDisplay:
    def __init__(self):
        self.suspended = self.closed = self.minimized = False
        self.last_user_activity = None

    def tick(self, now=None, **_):
        return not (self.closed or self.suspended or self.minimized)

    def render_allowed(self, now=None): return self.tick(now)
    def suspend(self): self.suspended = True
    def close(self): self.closed = True
    def resume(self, *, activity_at=None):
        self.suspended = False
        # This timestamp is informational only. There is no OS display wake.
        if activity_at is not None: self.last_user_activity = activity_at
        return self.tick()


class DesktopVolume:
    """The ordinary desktop mixer owns volume; no Pulse or device broker writes."""
    error = None
    ready = True
    checking = False
    def initialize(self): pass
    def wait_ready(self, timeout=None): return self.ready
    def close(self): self.ready = False


class DesktopTouch:
    fd = None
    physical_activity_at = 0
    contact_serial = tap_serial = 0
    def taps(self): return iter(())
    def close(self): pass


class DesktopPointer:
    """A release in a new window/layout must not activate an unseen control."""
    def __init__(self): self.contact = None
    def reset(self): self.contact = None
    def event(self, event, window_id, layout):
        kind = event[0]
        if kind in (0x401, 0x402) and event[2] == window_id and event[3] != 0xFFFFFFFF:
            if event[4] & 255 != 1: return None
            identity, point = ("mouse",event[3],event[4] & 255), (event[5], event[6])
            down = kind == 0x401
        elif kind in (0x700, 0x701) and event[11] == window_id:
            identity = ("touch",*event[2:6])
            x,y = struct.unpack("=ff",struct.pack("=II",event[6],event[7]))
            point, down = (x*1024,y*768), kind == 0x700
        else:
            return None
        if down:
            self.contact = identity, layout
        else:
            previous, self.contact = self.contact, None
            if previous == (identity, layout): return point
        return None


class DesktopInputs:
    BUTTONS = {0:"A",1:"B",2:"X",3:"Y",4:"select",5:"menu",6:"start",7:"L3",8:"R3",
               9:"L",10:"R",11:"ArrowUp",12:"ArrowDown",13:"ArrowLeft",14:"ArrowRight"}

    def __init__(self, sdl):
        self.sdl = sdl
        self.volume = DesktopVolume()
        self.held, self.pending, self.controllers = set(), [], {}
        self.physical_activity_at = 0.0
        self.axes = {}
        self.rearm = True
        self.open_controllers()

    def open_controllers(self):
        for index in range(self.sdl.NumJoysticks()):
            if index not in self.controllers and self.sdl.IsGameController(index):
                handle = self.sdl.GameControllerOpen(index)
                if handle: self.controllers[index] = handle

    def reset(self):
        self.held.clear()
        self.pending.clear()
        self.axes.clear()
        self.rearm = True

    def feed(self, event):
        kind = event[0]
        if kind == 0x653:
            self.open_controllers()
        elif kind == 0x654:
            for handle in self.controllers.values(): self.sdl.GameControllerClose(handle)
            self.controllers.clear()
            self.reset()
            self.open_controllers()
        elif kind in (0x651, 0x652):
            key = self.BUTTONS.get(event[3] & 255)
            if key:
                self.change(key, kind == 0x651)
        elif kind == 0x650 and (event[3] & 255) in (0,1):
            axis = event[3] & 255
            raw = event[4] & 65535
            value = raw-65536 if raw & 32768 else raw
            next_key = (("ArrowLeft", "ArrowRight") if axis == 0 else ("ArrowUp", "ArrowDown"))[value > 0] if abs(value) > 16000 else None
            old = self.axes.get(axis)
            if next_key != old:
                if old: self.change(old, False)
                if next_key: self.change(next_key, True)
                self.axes[axis] = next_key

    def change(self, key, down):
        if (key in self.held) == down: return
        (self.held.add if down else self.held.discard)(key)
        self.physical_activity_at = time.monotonic()
        self.pending.append((key, down))

    def read(self, **_):
        events, self.pending = self.pending, []
        if self.rearm:
            if not self.held: self.rearm = False
            return iter(())
        return iter(events)

    def pointer_vector(self): return (0,0)
    def close(self):
        self.reset()
        for handle in self.controllers.values(): self.sdl.GameControllerClose(handle)
        self.controllers.clear()
        self.volume.close()
