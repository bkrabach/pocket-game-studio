"""Token-bound engine quiescence before process freeze and after continuation."""

import time
from uuid import uuid4


class EngineFreeze:
    def __init__(self, send, generation, *, clock=time.monotonic, timeout=3):
        self.send, self.generation, self.clock, self.timeout = send, generation, clock, timeout
        self.phase, self.token = None, None
        self.ack = None
        self.deadline, self.last_send = 0.0, None

    def observe(self, packet):
        value = packet.get("host_control") if isinstance(packet, dict) else None
        if (not isinstance(value, dict) or value.get("generation") != self.generation
                or value.get("token") != self.token or value.get("phase") != self.phase):
            return False
        if self.phase == "paused" and value.get("tree_paused") is not True:
            return False
        self.ack = value
        return True

    def check(self, phase):
        now = self.clock()
        if phase != self.phase:
            if phase == "paused" or self.token is None:
                self.token = uuid4().hex
            self.phase, self.ack = phase, None
            self.deadline, self.last_send = now + self.timeout, None
        if self.ack:
            return True
        if now >= self.deadline:
            raise RuntimeError("The game did not confirm a safe " + ("pause" if phase == "paused" else "resume") + ". It remains frozen; reopen the game to recover.")
        if self.last_send is None or now - self.last_send >= .2:
            self.send({"command": "host_pause" if phase == "paused" else "host_resume",
                       "generation": self.generation, "token": self.token})
            self.last_send = now
        return False

    def pause(self):
        return self.check("paused")

    def resume(self):
        return self.check("resumed")
