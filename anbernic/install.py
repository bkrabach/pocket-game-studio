#!/usr/bin/env python3
"""Install the two-screen studio on supported stock Anbernic Linux firmware."""
import argparse
from accounts import ensure_group_member
import ctypes
import fcntl
import grp
import hashlib
import json
import os
from pathlib import Path
import platform
import pwd
import shutil
import subprocess
import sys
import tarfile
import tempfile
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
MOUNT = Path('/mnt/pocket-game-studio')
USER = 'pgstudio'
PACKAGES = {
    'codex-package': ('https://github.com/openai/codex/releases/download/rust-v0.171.0/codex-package-aarch64-unknown-linux-musl.tar.gz',
                      'd8c43bee6cf11b01eb18b95f4d7961092bc40228180808859e70dabb7784c1c9', None),
    'node': ('https://nodejs.org/dist/v22.22.0/node-v22.22.0-linux-arm64.tar.xz',
             '1bf1eb9ee63ffc4e5d324c0b9b62cf4a289f44332dfef9607cea1a0d9596ba6f', 'node-v22.22.0-linux-arm64/bin/node'),
    'adapter': ('https://github.com/microsoft/amplifier-constellation-instance/releases/download/v0.22.17/codex-app-server-adapter.pyz',
                '4f6d40779767cb4aee2b101ea537b48007b38b05a5826637274901dfd43a792c', None),
}


def digest(path):
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def preflight(card, size):
    if os.geteuid() or platform.machine() != 'aarch64' or not Path('/sys/class/anbernic_misc/tpctrl').exists():
        raise RuntimeError('Run this installer from Apps on an Anbernic RG DS Plus with stock Linux firmware.')
    if sys.version_info < (3, 11):
        raise RuntimeError('This firmware needs Python 3.11 or newer.')
    import PIL, lzma, ssl
    if int(PIL.__version__.split('.')[0]) < 10:
        raise RuntimeError('This firmware needs Pillow 10 or newer.')
    for library in ('libSDL2-2.0.so.0', 'libSDL2_ttf-2.0.so.0', 'libSDL2_image-2.0.so.0'):
        ctypes.CDLL(library)
    for command in ('mke2fs', 'mount', 'adduser', 'addgroup', 'su', 'chromium', 'wayland-info', 'amixer'):
        if not shutil.which(command):
            raise RuntimeError('Required firmware component is missing: ' + command)
    if not (card / 'Roms/APPS').is_dir() or not os.path.ismount(card):
        raise RuntimeError('Choose the mounted game card containing Roms/APPS.')
    if not 1536 <= size <= 3584:
        raise RuntimeError('Choose 1536–3584 MiB; FAT32 image files must remain below 4 GiB.')


def verify_volume_source(image, mountinfo=Path('/proc/self/mountinfo'), sysroot=Path('/sys/class/block')):
    for line in mountinfo.read_text().splitlines():
        fields, _, filesystem = line.partition(' - ')
        values = fields.split()
        mounted = values[4].replace('\\040', ' ').replace('\\011', '\t').replace('\\134', '\\') if len(values) > 4 else ''
        if mounted != str(MOUNT.resolve()): continue
        source = filesystem.split()[1] if len(filesystem.split()) > 1 else ''
        device = Path(source).name
        if not device.startswith('loop') or not device[4:].isdigit(): break
        backing = (sysroot / device / 'loop/backing_file').read_text().strip()
        if Path('/' + backing.lstrip('/')).resolve() == image.resolve(): return
        break
    raise RuntimeError('The studio mount is not backed by the selected card image; no installation files were changed.')


def prepare_volume(card, size):
    folder = card / '.pocket-game-studio'
    folder.mkdir(exist_ok=True)
    image = folder / 'studio.ext4'
    if not image.exists():
        if shutil.disk_usage(card).free < (size + 1024) * 1024**2:
            raise RuntimeError('The card needs space for the studio image plus a 1 GiB reserve. No games were removed.')
        print('Preparing the card volume. This can take several minutes; keep power connected.', flush=True)
        pending = folder / 'studio.ext4.pending'
        if pending.exists():
            raise RuntimeError('An incomplete install image exists. Rename it for recovery before retrying.')
        try:
            with pending.open('xb') as file:
                file.truncate(size * 1024**2)
                file.flush()
                os.fsync(file.fileno())
            subprocess.run(['mke2fs', '-q', '-t', 'ext4', '-F', str(pending)], check=True)
            pending.replace(image)
        except BaseException:
            pending.unlink(missing_ok=True)
            raise
    MOUNT.mkdir(exist_ok=True)
    if not os.path.ismount(MOUNT):
        if any(MOUNT.iterdir()):
            raise RuntimeError('The studio mount directory is not empty; refusing to cover existing files.')
        subprocess.run(['mount', '-o', 'loop,nodev,nosuid,noatime', str(image), str(MOUNT)], check=True)
    verify_volume_source(image)
    marker = MOUNT / 'installation.json'
    if marker.exists():
        if json.loads(marker.read_text()).get('product') != 'Pocket Game Studio':
            raise RuntimeError('This volume belongs to another application.')
    elif any(p.name != 'lost+found' for p in MOUNT.iterdir()):
        raise RuntimeError('The existing volume is not a Pocket Game Studio installation.')
    else:
        marker.write_text(json.dumps({'product': 'Pocket Game Studio', 'state': 'installing'}))
    return image


def fetch(name, cache):
    url, expected, member = PACKAGES[name]
    path = cache / (name + '.download')
    if not path.exists() or digest(path) != expected:
        temp = path.with_suffix('.pending')
        print('Downloading ' + name + ' from its official release…', flush=True)
        try:
            with urlopen(url, timeout=45) as response, temp.open('wb') as output:
                count = 0
                while chunk := response.read(1024**2):
                    count += len(chunk)
                    if count > 300 * 1024**2:
                        raise RuntimeError('Unexpectedly large dependency download.')
                    output.write(chunk)
            if digest(temp) != expected:
                raise RuntimeError('Dependency checksum mismatch: ' + name)
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
    return path, member


def install_binary(name, cache, destination):
    path, member = fetch(name, cache)
    temporary = destination.with_suffix('.pending')
    with tarfile.open(path) as archive:
        entry = archive.getmember(member)
        if not entry.isfile() or entry.size > 600 * 1024**2:
            raise RuntimeError('Invalid release binary.')
        with archive.extractfile(entry) as source, temporary.open('wb') as output:
            shutil.copyfileobj(source, output)
    temporary.chmod(0o755)
    temporary.replace(destination)


def install_codex_package(cache):
    destination = MOUNT / 'providers/codex/packages' / PACKAGES['codex-package'][1][:16]
    receipt = cache / 'codex-package.installed.json'
    saved = json.loads(receipt.read_text()) if receipt.exists() else {}
    valid = saved.get('release_sha256') == PACKAGES['codex-package'][1] and saved.get('files') and all(
        (destination / name).is_file() and digest(destination / name) == sha for name, sha in saved['files'].items())
    if not valid:
        if shutil.disk_usage(MOUNT).free < 900 * 1024**2:
            raise RuntimeError('The complete Codex package needs 900 MiB of installation headroom. No games were removed.')
        archive_path, _ = fetch('codex-package', cache)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=destination.parent) as scratch:
            stage = Path(scratch) / 'package'; stage.mkdir()
            manifest = extract_package(archive_path, stage)
            for required in ('bin/codex', 'bin/codex-code-mode-host', 'bin/codex-exec-server', 'codex-resources/bwrap', 'codex-path/rg'):
                if required not in manifest: raise RuntimeError('The official Codex package is incomplete.')
            if destination.exists(): shutil.rmtree(destination)
            stage.rename(destination)
        receipt.write_text(json.dumps({'release_sha256': PACKAGES['codex-package'][1], 'files': manifest}))
    destination.parent.chmod(0o755)
    destination.chmod(0o755)
    for directory in destination.rglob('*'):
        if directory.is_dir(): directory.chmod(0o755)
    for name, member in (('codex','bin/codex'), ('codex-code-mode-host','bin/codex-code-mode-host'),
                         ('codex-exec-server','bin/codex-exec-server'), ('bwrap','codex-resources/bwrap'), ('rg','codex-path/rg')):
        link = MOUNT / 'bin' / name
        temporary = link.with_suffix('.new'); temporary.unlink(missing_ok=True)
        temporary.symlink_to(destination / member); temporary.replace(link)
    owner = pwd.getpwnam(USER)
    def demote():
        os.initgroups(USER, owner.pw_gid); os.setgid(owner.pw_gid); os.setuid(owner.pw_uid)
    for name in ('codex', 'bwrap'):
        subprocess.run([str(MOUNT / 'bin' / name), '--version'], check=True, timeout=30,
                       preexec_fn=demote, cwd=MOUNT / 'data',
                       env={**os.environ, 'HOME': str(MOUNT / 'data'), 'CODEX_HOME': str(MOUNT / 'providers/codex/private/.codex')})


def extract_package(archive_path, stage):
    manifest = {}; total = 0
    with tarfile.open(archive_path) as archive:
        for entry in archive:
            path = Path(entry.name)
            if path.is_absolute() or '..' in path.parts or not (entry.isdir() or entry.isfile()):
                raise RuntimeError('Invalid path or link in dependency package.')
            target = stage / path
            if entry.isdir(): target.mkdir(parents=True, exist_ok=True); continue
            total += entry.size
            if total > 700 * 1024**2: raise RuntimeError('Dependency package exceeds its extraction bound.')
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(entry) as source, target.open('xb') as output: shutil.copyfileobj(source, output)
            target.chmod(0o755 if entry.mode & 0o111 else 0o644)
            manifest[str(path)] = digest(target)
    return manifest


def retire_owned_guardian(state=Path('/var/run/pocket-game-studio-display')):
    record_path = state / 'supervisor.identity.json'
    if not record_path.exists(): return
    metadata = record_path.stat()
    if metadata.st_uid != 0 or metadata.st_mode & 0o022:
        raise RuntimeError('Display service identity is not owned privately by the installer.')
    record = json.loads(record_path.read_text())
    script = Path(record['script'])
    try: relative = script.relative_to(MOUNT / 'releases')
    except ValueError: raise RuntimeError('An unrelated display service owns the studio socket.')
    if len(relative.parts) != 4 or relative.parts[1:] != ('studio','handheld','screen_guardian_service.py') or script.resolve() != script:
        raise RuntimeError('Unexpected display service location.')
    for path in (script, *script.parents):
        stat = path.stat()
        if stat.st_uid != 0 or stat.st_mode & 0o022:
            raise RuntimeError('Display service source is not protected from application writes.')
        if path == MOUNT: break
    # Use the recorded immutable release, not the new current link. That service
    # checks the PID, birth time and exact command before stopping its own child.
    subprocess.run([sys.executable, str(script), 'stop'], check=True,
                   env={**os.environ, 'POCKET_DISPLAY_STATE': str(state)})


def install(card, size):
    preflight(card, size)
    boot_target = Path("/etc/init.d/S99pocket-game-studio")
    app_target = card / "Roms/APPS/Pocket Game Studio.sh"
    for target, signature in ((boot_target, "current/anbernic/service.py"), (app_target, "S99pocket-game-studio")):
        if target.exists() and signature not in target.read_text():
            raise RuntimeError("An unrelated launcher already uses the requested name: " + target.name)
    image = prepare_volume(card, size)
    with (MOUNT / 'install.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if (MOUNT / 'current').exists():
            # Refuse changes while the old installation is doing useful work.
            subprocess.run([sys.executable, str(MOUNT / 'current/anbernic/service.py'), 'check-update'], check=True)
        try:
            pwd.getpwnam(USER)
        except KeyError:
            subprocess.run(['adduser', '-D', '-H', '-h', str(MOUNT / 'data'), '-s', '/bin/sh', USER], check=True)
        owner = pwd.getpwnam(USER)
        for group in ('audio', 'video', 'input'):
            try:
                grp.getgrnam(group)
            except KeyError:
                subprocess.run(['addgroup', group], check=True)
            ensure_group_member(USER, group)
        for name in ('bin', 'downloads', 'releases', 'data/agent', 'data/studio', 'data/tmp',
                     'providers/codex/private/.codex', 'providers/codex/shared'):
            (MOUNT / name).mkdir(parents=True, exist_ok=True)
        for name in ('bin', 'releases', 'providers', 'providers/codex', 'providers/codex/shared'):
            (MOUNT / name).chmod(0o755)
        for name in ('data', 'providers/codex/private'):
            subprocess.run(['chown', '-R', f'{USER}:{USER}', str(MOUNT / name)], check=True)
            (MOUNT / name).chmod(0o700)
        cache = MOUNT / 'downloads'
        for name in ('node',):
            destination = MOUNT / 'bin' / name
            receipt = cache / (name + '.installed.json')
            good = destination.is_file() and receipt.is_file() and json.loads(receipt.read_text()).get('sha256') == digest(destination) and json.loads(receipt.read_text()).get('release_sha256') == PACKAGES[name][1]
            if not good:
                install_binary(name, cache, destination)
                receipt.write_text(json.dumps({'sha256': digest(destination), 'release_sha256': PACKAGES[name][1]}))
            if name != 'codex-code-mode-host':
                subprocess.run([str(destination), '--version'], check=True, timeout=30)
        install_codex_package(cache)
        adapter_target = MOUNT / 'providers/codex/shared/codex-app-server-adapter.pyz'
        if not adapter_target.is_file() or digest(adapter_target) != PACKAGES['adapter'][1]:
            adapter, _ = fetch('adapter', cache)
            shutil.copyfile(adapter, adapter_target)
        adapter_target.chmod(0o644)
        binary = MOUNT / 'providers/codex/codex'
        if not binary.exists(): binary.symlink_to(MOUNT / 'bin/codex')
        files = [ROOT / 'launcher.py', ROOT / 'requirements.txt']
        files += [p for directory in ('studio', 'anbernic') for p in (ROOT / directory).rglob('*')
                  if p.is_file() and p.suffix in {'.py', '.html', '.css', '.js', '.cjs', '.gd', '.sh'} and '__pycache__' not in p.parts]
        manifest = {str(p.relative_to(ROOT)): digest(p) for p in sorted(files)}
        release = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()[:20]
        destination = MOUNT / 'releases' / release
        if not destination.exists():
            with tempfile.TemporaryDirectory(dir=MOUNT / 'releases') as scratch:
                stage = Path(scratch) / 'app'
                stage.mkdir()
                for source in files:
                    target = stage / source.relative_to(ROOT)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, target)
                (stage / 'manifest.json').write_text(json.dumps(manifest, indent=2))
                stage.rename(destination)
        for name, sha in manifest.items():
            if digest(destination / name) != sha:
                raise RuntimeError('Installed source failed its integrity check.')
        # Source and privileged guardian code remain root-owned; maker writes only data.
        for path in destination.rglob('*'):
            path.chmod(0o755 if path.is_dir() else 0o644)
        destination.chmod(0o755)
        retire_owned_guardian()
        pending = MOUNT / 'current.new'
        pending.unlink(missing_ok=True)
        pending.symlink_to(Path('releases') / release)
        pending.replace(MOUNT / 'current')
        (MOUNT / 'bin/pgs').write_text('#!/bin/sh\nexport PGS_HOME=/mnt/pocket-game-studio\nexec python3 /mnt/pocket-game-studio/current/launcher.py "$@"\n')
        (MOUNT / 'bin/pgs').chmod(0o755)
        config = {'product': 'Pocket Game Studio', 'release': release, 'image': str(image), 'user': USER, 'port': 17672}
        (MOUNT / 'installation.json').write_text(json.dumps(config, indent=2))
        # A tiny boot script mounts the card image before invoking the supervised services.
        import shlex
        boot = '#!/bin/sh\nset -eu\nmkdir -p /mnt/pocket-game-studio\nmountpoint -q /mnt/pocket-game-studio || mount -o loop,nodev,nosuid,noatime ' + shlex.quote(str(image)) + ' /mnt/pocket-game-studio\nexec python3 /mnt/pocket-game-studio/current/anbernic/service.py "${1:-start}"\n'
        target = Path('/etc/init.d/S99pocket-game-studio')
        if target.exists() and 'current/anbernic/service.py' not in target.read_text():
            raise RuntimeError('An unrelated boot hook already uses the requested name.')
        target.write_text(boot)
        target.chmod(0o755)
        app = card / 'Roms/APPS/Pocket Game Studio.sh'
        if app.exists() and 'S99pocket-game-studio' not in app.read_text():
            raise RuntimeError('An unrelated Apps launcher already uses this name.')
        app.write_text('#!/bin/sh\nexec /etc/init.d/S99pocket-game-studio open\n')
        app.chmod(0o755)
        # Downloads are reconstructible and verified; release and user data remain.
        for path in cache.glob('*.download'): path.unlink()
        subprocess.run([sys.executable, str(destination / 'anbernic/service.py'), 'start'], check=True)
        print('Pocket Game Studio installed. Open it from Apps, then choose Agent settings to sign in.', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--card', type=Path, default=Path('/mnt/sdcard'))
    parser.add_argument('--size-mib', type=int, default=2048)
    args = parser.parse_args()
    try:
        install(args.card.resolve(), args.size_mib)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, str(error) + '\n')

if __name__ == '__main__': main()
