"""Transactional input-reader ownership across frontend/native handoffs."""

import os


def private_render_session():
    return bool(os.environ.get("POCKET_JOB_ID") and os.environ.get("POCKET_RENDER_LEASE_ID")
                and os.environ.get("SDL_AUDIODRIVER") == "dummy")


class PrivateControls:
    """In a silent agent session the owning Studio keeps the physical devices."""
    held = frozenset()
    physical_activity_at = 0.0
    changed_at = percent = 0
    ready = True
    error = None

    @property
    def volume(self):
        return self

    def wait_ready(self, timeout):
        return True

    def read(self):
        return ()

    def close(self):
        pass


class PrivateTouch:
    fd = None
    physical_activity_at = tap_serial = contact_serial = 0

    def taps(self):
        return ()

    def close(self):
        pass


class InputOwnership:
    """Acquire both devices transactionally; never publish a half-handoff."""
    def __init__(self, game_inputs, panel_touch, *, exclusive_touch=True):
        self.game_inputs_factory, self.touch_factory = game_inputs, panel_touch
        self.inputs = self.touch = None
        self.exclusive_touch = exclusive_touch

    def acquire(self):
        if self.inputs is not None and self.touch is not None:
            return
        # A prior failed retirement may leave a handle deliberately retained.
        # Finish that release before opening another exclusive reader.
        if self.inputs is not None or self.touch is not None:
            self.release()
        inputs = touch = None
        try:
            if private_render_session():
                self.inputs, self.touch = PrivateControls(), PrivateTouch()
                return
            inputs = self.game_inputs_factory()
            touch = self.touch_factory()
            if self.exclusive_touch and touch.fd is not None:
                touch.set_exclusive(True)
        except BaseException:
            self.inputs, self.touch = inputs, touch
            self.release()
            raise
        self.inputs, self.touch = inputs, touch

    def release(self):
        # GameInputs first retires its asynchronous volume writer. It can fail
        # while still owning physical descriptors; keep BOTH handles so the
        # current game can recover/retry rather than losing its input grabs.
        if self.inputs is not None:
            self.inputs.close()
            self.inputs = None
        if self.touch is not None:
            self.touch.close()
            self.touch = None


