#!/usr/bin/env python3
"""Install an isolated source preview without touching existing game installations."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
from urllib.request import urlopen
import venv

ROOT = Path(__file__).resolve().parent
ADAPTER_URL = 'https://github.com/microsoft/amplifier-constellation-instance/releases/download/v0.22.17/codex-app-server-adapter.pyz'
ADAPTER_SHA = '4f6d40779767cb4aee2b101ea537b48007b38b05a5826637274901dfd43a792c'


def source_files():
    files = [ROOT / 'launcher.py', ROOT / 'requirements.txt']
    files.extend(p for p in (ROOT / 'studio').rglob('*') if p.is_file()
                 and p.suffix in {'.py', '.js', '.cjs', '.html', '.css', '.gd'}
                 and '__pycache__' not in p.parts)
    return sorted(files)


def install(prefix, adapter_file=None):
    if sys.version_info < (3, 11) or platform.system() not in {'Linux', 'Darwin'}:
        raise ValueError('This preview needs Python 3.11+ on Linux or macOS.')
    if prefix.exists() and any(prefix.iterdir()) and not (prefix / 'installation.json').is_file():
        raise ValueError('Choose an empty installation directory or an existing Pocket Game Studio preview.')
    marker = prefix / 'installation.json'
    if marker.exists() and json.loads(marker.read_text()).get('product') != 'Pocket Game Studio':
        raise ValueError('This directory belongs to another application.')
    os.umask(0o077)
    prefix.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(prefix).free < 200 * 1024 * 1024:
        raise ValueError('At least 200 MiB of free space is needed for installation.')
    # Record ownership before downloading so failed first installs are retryable.
    if not marker.exists():
        marker.write_text(json.dumps({'product': 'Pocket Game Studio', 'release': None}))
    files = source_files()
    manifest = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
    release = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()[:20]
    releases = prefix / 'releases'
    releases.mkdir(exist_ok=True)
    destination = releases / release
    if not destination.exists():
        with tempfile.TemporaryDirectory(prefix='install-', dir=releases) as scratch:
            stage = Path(scratch) / 'app'
            stage.mkdir()
            for src in files:
                target = stage / src.relative_to(ROOT)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, target)
            # Create the venv at its final path so console-script interpreters stay valid.
            stage.rename(destination)
        try:
            venv.create(destination / 'venv', with_pip=True)
            python = str(destination / 'venv/bin/python')
            uv = shutil.which('uv')
            command = ([uv, 'pip', 'install', '--python', python] if uv else
                       [python, '-m', 'pip', 'install', '--disable-pip-version-check', '--no-input'])
            subprocess.run(command + ['-r', str(destination / 'requirements.txt')], check=True)
            (destination / 'manifest.json').write_text(json.dumps(manifest, indent=2))
        except BaseException:
            shutil.rmtree(destination)
            raise
    if json.loads((destination / 'manifest.json').read_text()) != manifest:
        raise ValueError('Existing release does not match the requested source.')
    for name, expected in manifest.items():
        if hashlib.sha256((destination / name).read_bytes()).hexdigest() != expected:
            raise ValueError('An installed source file has changed. Use a new installation directory.')
    provider = prefix / 'providers/codex'
    shared = provider / 'shared'
    shared.mkdir(parents=True, exist_ok=True)
    if adapter_file:
        data = adapter_file.read_bytes()
    else:
        with urlopen(ADAPTER_URL, timeout=60) as response:
            data = response.read(4 * 1024 * 1024 + 1)
    if hashlib.sha256(data).hexdigest() != ADAPTER_SHA:
        raise ValueError('Shared adapter checksum mismatch. Installation was not activated.')
    temporary = shared / 'adapter.pending'
    temporary.write_bytes(data)
    temporary.replace(shared / 'codex-app-server-adapter.pyz')
    for name in ['data/agent', 'data/studio', 'providers/codex/private/.codex', 'bin']:
        (prefix / name).mkdir(parents=True, exist_ok=True)
    import shlex
    command = '#!/bin/sh\nset -eu\nexport PGS_HOME=' + shlex.quote(str(prefix)) + '\nexec ' + shlex.quote(str(prefix / 'current/venv/bin/python')) + ' ' + shlex.quote(str(prefix / 'current/launcher.py')) + ' "$@"\n'
    wrapper = prefix / 'bin/pgs.new'
    wrapper.write_text(command)
    wrapper.chmod(0o700)
    wrapper.replace(prefix / 'bin/pgs')
    link = prefix / 'current.new'
    link.unlink(missing_ok=True)
    link.symlink_to(Path('releases') / release)
    link.replace(prefix / 'current')
    (prefix / 'installation.json').write_text(json.dumps({'product': 'Pocket Game Studio', 'release': release}))
    print('Installed Pocket Game Studio development preview.')
    print('Run:', prefix / 'bin/pgs', 'doctor')
    print('Your game data stays in the separate data directory during future installs.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prefix', type=Path, default=Path.home() / '.local/share/pocket-game-studio')
    parser.add_argument('--adapter-file', type=Path, help='Use a downloaded official adapter, verified against its release hash.')
    args = parser.parse_args()
    try:
        install(args.prefix.expanduser().resolve(), args.adapter_file)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, str(error) + '\n')

if __name__ == '__main__':
    main()
