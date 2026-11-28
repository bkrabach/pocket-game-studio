"""Verify a stock Apps launch; remote/service execution is not human activity."""

import os
from pathlib import Path
import shlex


def from_apps_menu(app_script, *, next_file="/tmp/.next", procroot="/proc", parent_pid=None):
    try:
        if not isinstance(app_script, str) or Path(app_script).name != app_script:
            return False
        command = Path(next_file).read_text()
        if not any(Path(argument).name == app_script for argument in shlex.split(command)):
            return False
        pid = os.getppid() if parent_pid is None else parent_pid
        visited = set()
        while pid > 1 and pid not in visited and len(visited) < 64:
            visited.add(pid)
            process = Path(procroot) / str(pid)
            args = process.joinpath("cmdline").read_bytes().split(b"\0")
            if os.fsencode(next_file) in args:
                return True
            pid = int(process.joinpath("status").read_text().split("PPid:", 1)[1].splitlines()[0])
    except (OSError, IndexError, ValueError):
        pass
    return False
