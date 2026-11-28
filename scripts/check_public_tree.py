#!/usr/bin/env python3
"""Check published source for accidental local state and obvious credential material."""
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
SUFFIXES = {'.py', '.js', '.cjs', '.html', '.css', '.gd', '.md', '.txt', '.yml', '.yaml', '.sh'}
NAMES = {'.gitignore', 'LICENSE'}
PRIVATE_DIRS = {'.local', '.env', '.venv', 'venv', 'node_modules', 'data', 'secrets', 'reports', 'games'}
PATTERNS = [
    ('personal home path', re.compile(r'/(?:Users|home)/[A-Za-z0-9_.-]+/')),
    ('private network address', re.compile(r'\b(?:192\.168\.\d+\.\d+|10\.\d+\.\d+\.\d+|172\.(?:1[6-9]|2\d|3[01])\.\d+\.\d+)\b')),
    ('private key', re.compile(r'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----')),
    ('credential literal', re.compile(r'\b(?:sk-proj-|sk-live-|ghp_|github_pat_|xox[baprs]-)[A-Za-z0-9_-]{15,}')),
]


def violations(path, relative):
    if path.is_symlink():
        return ['symlink is outside the publication allowlist']
    if any(part in PRIVATE_DIRS for part in relative.parts):
        return ['private state directory']
    if path.suffix not in SUFFIXES and path.name not in NAMES:
        return ['file type is outside the publication allowlist']
    try:
        text = path.read_text(encoding='utf8')
    except UnicodeError:
        return ['non-text content']
    return [name for name, pattern in PATTERNS if pattern.search(text)]


def main():
    if (ROOT / '.git').exists():
        names = subprocess.check_output(['git', '-C', str(ROOT), 'ls-files', '-z']).decode().split('\0')
        files = [ROOT / name for name in names if name]
    else:
        files = [p for p in ROOT.rglob('*') if p.is_file() and '__pycache__' not in p.parts]
    errors = []
    for path in files:
        for reason in violations(path, path.relative_to(ROOT)):
            errors.append(f'{path.relative_to(ROOT)}: {reason}')
    if errors:
        print('\n'.join(errors))
        return 1
    print(f'Public source guard passed: {len(files)} files. Manual content review is still required.')
    return 0

if __name__ == '__main__':
    sys.exit(main())
