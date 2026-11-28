"""Check a new audio owner without blocking a game's input/render thread."""

from concurrent.futures import Future
from threading import Thread


class AudioReady:
    def __init__(self):
        self.pending = None
        self.volume = None

    def reset(self):
        # Retire only our wait. The volume owner keeps its transaction lock
        # until any mixer write actually finishes; a successor must wait for it.
        self.pending = self.volume = None

    def check(self, volume):
        if volume is None:
            raise RuntimeError("Device volume is unavailable. The game remains paused.")
        if self.pending is None or volume is not self.volume:
            future = Future()
            self.pending, self.volume = future, volume

            def wait():
                try:
                    future.set_result(volume.wait_ready(4))
                except Exception as error:
                    future.set_exception(error)

            Thread(target=wait, daemon=True, name="audio-ready").start()
            return False
        if not self.pending.done():
            return False
        future = self.pending
        self.reset()
        if not future.result() or not volume.ready:
            raise RuntimeError(volume.error or "Device volume is unavailable. The game remains paused.")
        return True
