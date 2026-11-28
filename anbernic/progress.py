#!/usr/bin/env python3
"""Two-screen installer progress with the same physical-input screen protection."""
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'studio/handheld'))
os.environ.update(XDG_RUNTIME_DIR='/var/run', WAYLAND_DISPLAY='wayland-0', SDL_VIDEODRIVER='wayland',
                  PULSE_SERVER='unix:/tmp/pulse-socket')
legacy = Path('/var/run/pocket-arcade-display/guardian.sock')
if legacy.exists(): os.environ['POCKET_DISPLAY_STATE'] = str(legacy.parent)
import sdl
from controls import GameInputs
from desktop_ui import open_surfaces
from launch_context import from_apps_menu
from screen_protection import DisplayProtection


def main():
    status = {'line': 'Checking your handheld and game card…', 'done': False, 'code': None}
    log = ROOT / 'install-result.txt'
    child = subprocess.Popen([sys.executable, '-u', str(ROOT / 'anbernic/install.py')],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    def read():
        with log.open('w') as output:
            for line in child.stdout:
                output.write(line); output.flush()
                status['line'] = line.strip() or status['line']
        child.stdout.close()
        status.update(code=child.wait(), done=True)
    threading.Thread(target=read, daemon=True).start()
    sdl.initialize()
    top, bottom = open_surfaces(sdl, desktop=False, single_display=False, attached=False)
    controls = GameInputs()
    guard = DisplayProtection(user_launch=from_apps_menu('Install Pocket Game Studio.sh'))
    last = 0
    try:
        while True:
            events = list(controls.read())
            physical = controls.physical_activity_at > last
            last = controls.physical_activity_at
            guard.tick(user_activity=physical)
            if guard.render_allowed():
                for screen in (top, bottom): screen.fill((20, 25, 40))
                top.text('POCKET GAME STUDIO', 48, 60, 42, (172, 251, 218), bold=True)
                top.text('Your studio is taking shape.', 48, 240, 54, width=920, bold=True)
                top.text('A development team in your handheld.', 48, 450, 32, width=920)
                bottom.text('INSTALLATION', 48, 40, 30, (255, 187, 153), bold=True)
                bottom.text(status['line'], 48, 155, 34, width=920)
                bottom.text('Your existing games and saves stay separate. Keep power connected and the game card inserted.', 48, 410, 29, width=920)
                bottom.text('Screens may sleep while installation continues. Press the D-pad to wake them.', 48, 560, 25, width=920)
                if status['done']:
                    bottom.text('Press A to open the studio.' if status['code'] == 0 else 'Press A to close. Details are in install-result.txt.', 48, 665, 26, (172, 251, 218), width=920)
                top.present(); bottom.present()
            if status['done'] and any(key == 'A' and down for key, down in events):
                return status['code']
            time.sleep(.1)
    finally:
        guard.close(); controls.close(); bottom.close(); top.close(); sdl.font_quit(); sdl.Quit()

if __name__ == '__main__': sys.exit(main())
