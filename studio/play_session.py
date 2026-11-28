"""Client for a running game's local, generation-bound supervisor protocol."""

import json
import os
from pathlib import Path
import socket
from uuid import UUID, uuid4


class PlaySessionError(RuntimeError):
    def __init__(self, message, code="unavailable"):
        super().__init__(message)
        self.code = code


class PlaySession:
    ACTIONS = {"status", "capture", "pause", "resume", "input", "screen_mode", "stop", "evidence/list", "editor/open", "editor/close", "window/activate"}
    READ_ONLY = {"status", "evidence/list"}

    def __init__(self, path=None, timeout=8):
        self.path = Path(path or os.environ.get("POCKET_PLAY_SOCKET", "/var/lib/pocket-game-studio/run/play-session.sock"))
        self.timeout = timeout

    def request(self, action, session_id=None, arguments=None, request_id=None):
        if action not in self.ACTIONS:
            raise ValueError("Unknown play-session action.")
        if action not in self.READ_ONLY and not isinstance(session_id, str):
            raise ValueError("Read the current session before changing or capturing the game.")
        identity = str(UUID(request_id)) if request_id else str(uuid4())
        request = {"protocol": 1, "id": identity, "action": action,
                   "session_id": session_id, "arguments": arguments or {}}
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(max(self.timeout, 20) if action == "capture" else self.timeout)
                connection.connect(str(self.path))
                connection.sendall(json.dumps(request).encode() + b"\n")
                with connection.makefile("rb") as stream:
                    line = stream.readline(8 * 1024 * 1024 + 1)
                if not line.endswith(b"\n") or len(line) > 8 * 1024 * 1024:
                    raise PlaySessionError("The game supervisor returned an incomplete response.", "protocol")
                response = json.loads(line)
        except (OSError, ValueError) as exc:
            raise PlaySessionError("No responsive native play session is available.") from exc
        if response.get("protocol") != 1 or response.get("id") != identity:
            raise PlaySessionError("The game supervisor returned an unrelated response.", "protocol")
        if response.get("ok") is not True:
            error = response.get("error") or {}
            raise PlaySessionError(error.get("message", "The game action did not complete."), error.get("code", "failed"))
        result = response.get("result")
        if not isinstance(result, dict):
            raise PlaySessionError("The game supervisor returned an invalid result.", "protocol")
        if session_id and result.get("session_id") != session_id:
            raise PlaySessionError("The game changed. Inspect the current session before trying again.", "session_changed")
        return result
