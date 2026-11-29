#!/usr/bin/env python3
"""Build a source-only Apps installer from the reviewed, tracked repository."""
import hashlib
from pathlib import Path
import subprocess
import zipfile

ROOT = Path(__file__).resolve().parents[1]


def main():
    subprocess.run(['python3', str(ROOT / 'scripts/check_public_tree.py')], check=True)
    output = ROOT / 'dist'
    output.mkdir(exist_ok=True)
    archive = output / 'pocket-game-studio-anbernic.zip'
    names = subprocess.check_output(['git', '-C', str(ROOT), 'ls-files', '-z']).decode().split('\0')
    source_names = [name for name in names if name and not name.startswith(('.github/', 'tests/', 'site/')) and (ROOT / name).is_file()]
    source_id = hashlib.sha256(b''.join(name.encode() + b'\0' + (ROOT / name).read_bytes() for name in sorted(source_names))).hexdigest()[:12]
    package_folder = 'pocket-game-studio-' + source_id
    launcher = '#!/bin/sh\nset -eu\nbase=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)\npython3 "$base/pocket-game-studio/anbernic/progress.py"\nexec /etc/init.d/S99pocket-game-studio open\n'
    launcher = launcher.replace('pocket-game-studio/anbernic/', package_folder + '/anbernic/')
    with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as result:
        entry = zipfile.ZipInfo('Install Pocket Game Studio.sh')
        entry.external_attr = 0o100755 << 16
        result.writestr(entry, launcher)
        for name in names:
            if not name or name.startswith(('.github/', 'tests/', 'site/')): continue
            path = ROOT / name
            if path.is_file(): result.write(path, package_folder + '/' + name)
    checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
    archive.with_suffix('.zip.sha256').write_text(checksum + '  ' + archive.name + '\n')
    print(archive.name, checksum)

if __name__ == '__main__': main()
