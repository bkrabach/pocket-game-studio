#!/usr/bin/python3
"""Launch the official Codex binary with room for the playing handheld game."""
import os
import sys
from pathlib import Path

if __name__ == "__main__":
    if os.path.exists("/run/pocket-game-studio-game-power/previous.json"):
        # The subscription does model inference remotely. A single low-priority
        # core suffices for this local authoring client while the game is active.
        allowed = os.sched_getaffinity(0)
        if len(allowed) > 1:
            os.sched_setaffinity(0, {min(allowed)})
        os.setpriority(os.PRIO_PROCESS, 0, max(os.getpriority(os.PRIO_PROCESS, 0), 13))
    binary = str(Path(os.environ.get("PGS_CODEX_ROOT", Path.home() / ".local/share/pocket-game-studio/codex")) / "codex")
    os.execv(binary, [binary, *sys.argv[1:]])
