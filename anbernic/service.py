#!/usr/bin/env python3
"""Boot lifecycle for the card-backed studio; all maker tools run as its user."""
import argparse
from accounts import ensure_group_member
import fcntl
import grp
import json
import os
from pathlib import Path
import pwd
import signal
import subprocess
import sys
import time
from urllib.request import urlopen

HOME = Path('/mnt/pocket-game-studio')
STATE = Path('/run/pocket-game-studio')
ROOT = HOME / 'current'
USER = 'pgstudio'
PORT = 17672


def alive(name):
    try:
        record = json.loads((STATE / (name + '.json')).read_text())
        proc = Path('/proc') / str(record['pid'])
        fields = (proc / 'stat').read_text().rsplit(')', 1)[1].split()
        args = (proc / 'cmdline').read_bytes().split(b'\0')
        return record['pid'] if fields[0] != 'Z' and fields[19] == record['birth'] and os.fsencode(record['script']) in args else None
    except (OSError, ValueError, KeyError, IndexError):
        return None


def environment():
    sys.path.insert(0, str(ROOT))
    from launcher import environment as studio_environment
    env = studio_environment(HOME)
    env.update(HOME=str(HOME / 'data'), USER=USER, PATH=str(HOME / 'bin') + ':/usr/bin:/bin:/usr/sbin:/sbin',
               TMPDIR=str(HOME / 'data/tmp'), PGS_SERVICE_GROUP=USER,
               XDG_RUNTIME_DIR='/var/run', WAYLAND_DISPLAY='wayland-0', SDL_VIDEODRIVER='wayland',
               PULSE_SERVER='unix:/tmp/pulse-socket', POCKET_STUDIO_URL=f'http://127.0.0.1:{PORT}',
               POCKET_PLAY_SOCKET=str(HOME / 'data/studio/play.sock'), POCKET_CHROMIUM='/usr/bin/chromium')
    # Upgrade coexistence: use a running predecessor's protection service, never two LCD owners.
    legacy = Path('/var/run/pocket-arcade-display/guardian.sock')
    chosen = Path(os.environ.get('POCKET_DISPLAY_STATE', '/var/run/pocket-game-studio-display'))
    if 'POCKET_DISPLAY_STATE' not in os.environ and legacy.exists():
        chosen = legacy.parent
    env['POCKET_DISPLAY_STATE'] = str(chosen)
    return env


def drop_user():
    user = pwd.getpwnam(USER)
    os.initgroups(USER, user.pw_gid)
    os.setgid(user.pw_gid)
    os.setuid(user.pw_uid)
    os.umask(0o077)


def access(env):
    user = pwd.getpwnam(USER)
    socket = Path(env['POCKET_DISPLAY_STATE']) / 'guardian.sock'
    if socket.exists():
        group = grp.getgrgid(socket.stat().st_gid).gr_name
        if group != 'root': ensure_group_member(USER, group)
    wayland = Path('/var/run/wayland-0')
    if wayland.exists():
        gid = wayland.stat().st_gid
        if gid == 0:
            gid = grp.getgrnam('video').gr_gid
            os.chown(wayland, -1, gid)
        ensure_group_member(USER, grp.getgrgid(gid).gr_name)
        wayland.chmod(0o660)


def spawn(name, args, env):
    with (STATE / (name + '.log')).open('ab') as log:
        child = subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                 start_new_session=True, preexec_fn=drop_user)
    fields = Path(f'/proc/{child.pid}/stat').read_text().rsplit(')', 1)[1].split()
    (STATE / (name + '.json')).write_text(json.dumps({'pid': child.pid, 'birth': fields[19], 'script': args[1]}))
    return child


def start(env):
    guardian = Path(env['POCKET_DISPLAY_STATE']) / 'guardian.sock'
    if not guardian.exists():
        subprocess.run([sys.executable, str(ROOT / 'studio/handheld/screen_guardian_service.py'), 'start'], env=env, check=True)
    access(env)
    if not alive('studio'):
        spawn('studio', [sys.executable, str(ROOT / 'studio/server.py'), '--port', str(PORT)], env)
    for _ in range(60):
        try:
            with urlopen(f'http://127.0.0.1:{PORT}/api/state', timeout=1) as response:
                if response.status == 200: return
        except OSError:
            time.sleep(.25)
    raise RuntimeError('Studio did not become ready. See its local service log.')


def check_update():
    if (HOME / 'data/studio/play.sock').exists():
        raise RuntimeError('Close the native play session before updating; its save is preserved.')
    if alive('frontend'):
        raise RuntimeError('Exit the studio before updating. Your game and save stay intact.')
    if alive('studio'):
        with urlopen(f'http://127.0.0.1:{PORT}/api/state', timeout=3) as response:
            state = json.load(response)
        if any(t['status'] not in ('done', 'failed', 'cancelled') for t in state.get('turns', [])):
            raise RuntimeError('Finish or stop maker work before updating.')
        with urlopen(f'http://127.0.0.1:{PORT}/api/team', timeout=3) as response:
            goals = json.load(response)
        # Fail closed if a future response shape cannot be checked.
        rows = goals.get('goals', goals.get('tasks', [])) if isinstance(goals, dict) else goals
        if any(t['state'] not in ('completed', 'blocked', 'failed', 'cancelled', 'interrupted') for t in rows):
            raise RuntimeError('Finish or stop specialist work before updating.')
        stop()


def stop():
    for name in ('frontend', 'studio'):
        pid = alive(name)
        if pid:
            os.kill(pid, signal.SIGTERM)
            deadline = time.monotonic() + 8
            while alive(name) and time.monotonic() < deadline: time.sleep(.1)
            if alive(name): raise RuntimeError('Studio did not stop safely; finish work before retrying.')
    # Screen protection continues after app exit and service stop.


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('start', 'stop', 'open', 'check-update'))
    args = parser.parse_args()
    if os.geteuid(): parser.error('The Apps/boot launcher must run this service as root.')
    STATE.mkdir(mode=0o755, exist_ok=True)
    with (STATE / 'service.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if args.action == 'check-update': return check_update()
        if args.action == 'stop': return stop()
        env = environment()
        start(env)
        if args.action == 'start' or alive('frontend'): return
        touch = Path('/sys/class/anbernic_misc/tpctrl')
        previous = touch.read_text().strip()
        touch.write_text('0\n')
        child = spawn('frontend', [sys.executable, str(ROOT / 'studio/handheld/native.py'), '--studio',
                                  f'http://127.0.0.1:{PORT}', '--draft-file', str(HOME / 'data/studio/draft')], env)
    try:
        child.wait()
    finally:
        touch.write_text(previous + '\n')

if __name__ == '__main__': main()
