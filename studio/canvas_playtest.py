"""Let the handheld give the foreground game first use of its graphics resources."""
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time

from play_session import PlaySession
from handheld.browser_storage import browser_scratch_root


def game_is_playing():
    if Path("/run/pocket-game-studio-game-power/previous.json").exists():
        return True
    session = PlaySession(timeout=.25)
    if not session.path.exists():
        return False
    try:
        state = session.request("status")
    except RuntimeError:
        return False
    telemetry = state.get("state") or []
    menu_open = (len(telemetry) > 18 and isinstance(telemetry[18], dict)
                 and telemetry[18].get("menu", {}).get("visible", False))
    return state.get("running", False) and not (state.get("paused") or state.get("editor_open") or menu_open)


def run_canvas_check(command, track):
    # Browser profiles are disposable. Card-backed TMPDIR makes Chromium startup
    # contend with build writes and can exceed its startup deadline. Keep this
    # small, bounded scratch job in firmware RAM when enough space is available.
    scratch = browser_scratch_root()

    while True:
        if game_is_playing():
            track("Draft ready · waiting for a pause to playtest")
            while game_is_playing():
                time.sleep(.35)
        track("Playtesting on the handheld")
        with tempfile.TemporaryDirectory(prefix="pocket-check-", dir=scratch) as profile:
            environment = dict(os.environ, TMPDIR=profile, POCKET_MANAGED_PLAYTEST="1")
            with subprocess.Popen(command, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  start_new_session=True, env=environment) as child:
                deadline = time.monotonic() + 34
                try:
                    while True:
                        try:
                            output, error = child.communicate(timeout=.25)
                            return subprocess.CompletedProcess(command, child.returncode, output, error)
                        except subprocess.TimeoutExpired:
                            if game_is_playing():
                                break
                            if time.monotonic() >= deadline:
                                raise
                finally:
                    # Node and its scratch browser share this dedicated group. A
                    # resumed game interrupts only validation; the draft stays live.
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    child.communicate()
