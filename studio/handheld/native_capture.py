"""Optional fixed-operation capture bridge; project code never runs as root."""

import json
import os
import socket
import subprocess

MAX_FRAME_BYTES = 16 * 1024 * 1024


def capture_runner(command, **kwargs):
    address = os.environ.get("POCKET_CAPTURE_SOCKET")
    if not address:
        return subprocess.run(command, **kwargs)
    if (not isinstance(command, list) or len(command) != 3 or command[:2] != ["/usr/bin/kmsgrab", "--connector"]
            or str(command[2]) not in ("177", "179")):
        raise ValueError("The capture bridge only supports the two handheld panels")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(6)
        connection.connect(address)
        connection.sendall((json.dumps({"protocol": 1, "connector": int(command[2])}) + "\n").encode())
        with connection.makefile("rb") as stream:
            header = stream.readline(4097)
            if not header.endswith(b"\n") or len(header) > 4096:
                raise RuntimeError("The capture bridge returned an invalid header")
            result = json.loads(header)
            if result.get("ok") is not True:
                raise RuntimeError(result.get("error", "Panel capture did not complete"))
            length = result.get("bytes")
            if type(length) is not int or not 1 <= length <= MAX_FRAME_BYTES:
                raise RuntimeError("The capture bridge returned an invalid frame size")
            data = stream.read(length)
            if len(data) != length:
                raise RuntimeError("The capture bridge returned an incomplete frame")
    return subprocess.CompletedProcess(command, 0, stdout=data, stderr=b"")
