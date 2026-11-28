"""Pocket Game Studio preview commands and isolated Codex setup."""
import argparse
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import threading


def environment(home):
    env = os.environ.copy()
    env.update(PGS_HOME=str(home), PGS_CODEX_ROOT=str(home / 'providers/codex'),
               POCKET_AGENT_HOME=str(home / 'data/agent'),
               POCKET_STUDIO_HOME=str(home / 'data/studio'),
               POCKET_PLAY_SOCKET=str(home / 'data/studio/play.sock'),
               POCKET_NATIVE_SDK_ROOT=str(Path(__file__).parent / 'studio/native-sdk'),
               POCKET_HANDHELD_MODULES=str(Path(__file__).parent / 'studio/handheld'),
               CODEX_HOME=str(home / 'providers/codex/private/.codex'),
               PYTHONDONTWRITEBYTECODE='1')
    return env


def codex_binary(home):
    configured = home / 'providers/codex/codex'
    if configured.is_file():
        return str(configured)
    found = shutil.which('codex')
    if not found:
        raise ValueError('Install the official Codex CLI, then put codex on PATH. See docs/installation.md.')
    configured.parent.mkdir(parents=True, exist_ok=True)
    configured.symlink_to(Path(found).resolve())
    return str(configured)


def models(home):
    env = environment(home)
    process = subprocess.Popen([codex_binary(home), 'app-server'], env=env,
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, text=True)
    events = queue.Queue()
    def read():
        for line in process.stdout:
            try:
                events.put(json.loads(line))
            except json.JSONDecodeError:
                continue
        events.put(None)
    thread = threading.Thread(target=read, daemon=True)
    thread.start()
    def request(identity, method, params):
        process.stdin.write(json.dumps({'id': identity, 'method': method, 'params': params}) + '\n')
        process.stdin.flush()
        while True:
            message = events.get(timeout=30)
            if message is None:
                raise ValueError('Codex stopped before completing discovery.')
            if message.get('id') == identity:
                if 'error' in message:
                    raise ValueError('Codex could not list models. Check your login and retry.')
                return message['result']
    try:
        request(1, 'initialize', {'clientInfo': {'name': 'pocket_game_studio', 'version': '0.1.0'},
                                  'capabilities': {'experimentalApi': True}})
        account = request(2, 'account/read', {'refreshToken': False}).get('account')
        if not account:
            raise ValueError('Sign in with pgs login before listing subscription models.')
        result = []
        cursor = None
        for number in range(3, 103):
            page = request(number, 'model/list', {'limit': 100, 'cursor': cursor, 'includeHidden': False})
            result.extend(page.get('data', []))
            cursor = page.get('nextCursor')
            if not cursor:
                break
        else:
            raise ValueError('Model discovery did not complete. Retry.')
        if not result:
            raise ValueError('No models were returned for this account. Retry after checking access.')
        return result
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        process.stdin.close()
        process.stdout.close()


def main():
    parser = argparse.ArgumentParser(description='Pocket Game Studio development preview')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('doctor')
    commands.add_parser('login')
    commands.add_parser('models')
    choose = commands.add_parser('configure')
    choose.add_argument('--model', required=True)
    start = commands.add_parser('start')
    start.add_argument('--port', type=int, default=8765)
    args = parser.parse_args()
    home = Path(os.environ.get('PGS_HOME', Path.home() / '.local/share/pocket-game-studio')).resolve()
    env = environment(home)
    try:
        if args.command == 'doctor':
            print('Pocket Game Studio development preview')
            print('Python', sys.version.split()[0])
            print('Codex', 'available' if shutil.which('codex') or (home / 'providers/codex/codex').is_file() else 'missing — install the official CLI')
            print('Node', 'available' if shutil.which('node') else 'missing — Canvas playtests need Node 22+')
            print('Chromium', 'available' if env.get('POCKET_CHROMIUM') or shutil.which('chromium') else 'set POCKET_CHROMIUM to a Chrome/Chromium executable for Canvas checks')
            print('Studio data free MiB', shutil.disk_usage(home).free // (1024 * 1024))
            print('Agent model', 'configured' if (home / 'data/agent/engine/runtime.json').is_file() else 'run login, models, then configure')
        elif args.command == 'login':
            subprocess.run([codex_binary(home), 'login', '--device-auth'], env=env, check=True)
        elif args.command == 'models':
            for model in models(home):
                print(model['id'], '—', model.get('displayName', model['id']))
        elif args.command == 'configure':
            available = {model['id'] for model in models(home)}
            if args.model not in available:
                raise ValueError('That exact model ID was not returned by this account. Run pgs models and retry.')
            config = home / 'data/agent/engine/runtime.json'
            config.parent.mkdir(parents=True, exist_ok=True)
            temp = config.with_suffix('.pending')
            temp.write_text(json.dumps({'provider': {'kind': 'openai', 'auth': 'codex', 'model': args.model}}))
            temp.chmod(0o600)
            temp.replace(config)
            print('Saved model. Restart the studio after any active work finishes to apply setup changes.')
        else:
            chrome = env.get('POCKET_CHROMIUM') or shutil.which('chromium') or shutil.which('google-chrome')
            if chrome:
                env['POCKET_CHROMIUM'] = chrome
            script = Path(__file__).parent / 'studio/server.py'
            os.execve(sys.executable, [sys.executable, str(script), '--port', str(args.port)], env)
    except (OSError, ValueError, queue.Empty, subprocess.CalledProcessError) as error:
        parser.exit(1, (str(error) or 'The operation timed out. Check connectivity and retry.') + '\n')

if __name__ == '__main__':
    main()
