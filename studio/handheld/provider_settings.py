"""Native account setup using only the official Codex CLI and app server."""
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import threading
import time

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('pgs_launcher', ROOT / 'launcher.py')
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)
HOME = Path(os.environ.get('PGS_HOME', Path.home() / '.local/share/pocket-game-studio'))
LABELS = {'chatgpt': 'Codex subscription'}
_login = None
_result = {'state': 'failed'}
_lock = threading.Lock()


def profile():
    path = HOME / 'data/agent/engine/runtime.json'
    provider = json.loads(path.read_text()).get('provider', {}) if path.exists() else {}
    connected = (HOME / 'providers/codex/private/.codex/auth.json').is_file()
    return {'active': 'chatgpt' if provider.get('auth') == 'codex' else '',
            'model': provider.get('model', ''), 'chatgpt': connected,
            'copilot': False, 'copilot_installed': False}


def models(provider):
    if provider != 'chatgpt':
        raise RuntimeError('Choose an installed provider.')
    try:
        return [(row['id'], row.get('displayName', row['id']), False) for row in launcher.models(HOME)]
    except Exception as exc:
        raise RuntimeError('Could not load live models. Check Wi-Fi and sign-in, then Retry.') from exc


def activate(provider, model, requires_model_opt_in=False):
    if model not in {row[0] for row in models(provider)}:
        raise RuntimeError('That model is no longer available. Refresh the live list.')
    path = HOME / 'data/agent/engine/runtime.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.pending')
    temp.write_text(json.dumps({'provider': {'kind': 'openai', 'auth': 'codex', 'model': model}}))
    temp.chmod(0o600)
    temp.replace(path)
    return profile()


def cancel_chatgpt():
    global _login
    with _lock:
        process, _login = _login, None
    if process and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=4)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def login_status():
    with _lock:
        return dict(_result)


def start_chatgpt():
    global _login, _result
    cancel_chatgpt()
    env = launcher.environment(HOME)
    process = subprocess.Popen([launcher.codex_binary(HOME), 'login', '--device-auth'], env=env,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    with _lock:
        _login, _result = process, {'state': 'starting'}
    ready = threading.Event()
    def consume():
        global _result
        try:
            for line in process.stdout:
                line = re.sub(r'\x1b\[[0-9;]*m', '', line)
                code = re.search(r'\b[A-Z0-9]{4,5}-[A-Z0-9]{5}\b', line)
                if code:
                    with _lock:
                        if _login is process:
                            _result = {'state': 'pending', 'user_code': code.group(0)}
                    ready.set()
            result = process.wait()
            with _lock:
                if _login is process:
                    _result = {'state': 'connected' if result == 0 else 'failed'}
        finally:
            process.stdout.close()
            ready.set()
    threading.Thread(target=consume, daemon=True).start()
    if not ready.wait(35) or 'user_code' not in login_status():
        cancel_chatgpt()
        raise RuntimeError('Could not start sign-in. Check Wi-Fi and try again.')
    return login_status()
