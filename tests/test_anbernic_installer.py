import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'anbernic'))
from accounts import ensure_group_member
spec = importlib.util.spec_from_file_location('handheld_installer', ROOT / 'anbernic/install.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class HandheldInstallerTests(unittest.TestCase):
    def test_installer_modules_do_not_shadow_python_standard_library(self):
        names = {p.stem for p in (ROOT / "anbernic").glob("*.py")}
        self.assertFalse(names & sys.stdlib_module_names)

    def test_group_membership_is_idempotent_and_preserves_other_accounts(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'group'
            path.write_text('root:x:0:\naudio:x:44:player\nvideo:x:45:another\n')
            with patch('accounts.os.chown'):
                ensure_group_member('studio', 'audio', path)
                ensure_group_member('studio', 'audio', path)
            self.assertEqual(path.read_text(), 'root:x:0:\naudio:x:44:player,studio\nvideo:x:45:another\n')
            with self.assertRaises(RuntimeError): ensure_group_member('studio', 'missing', path)
            with self.assertRaises(ValueError): ensure_group_member('other,root', 'audio', path)

    def test_download_cache_requires_the_exact_release_bytes(self):
        import hashlib, io
        with tempfile.TemporaryDirectory() as folder:
            cache = Path(folder)
            fixture = b'verified fixture'
            package = ('https://example.invalid/release', hashlib.sha256(fixture).hexdigest(), None)
            with patch.dict(module.PACKAGES, {'fixture': package}), patch.object(module, 'urlopen', return_value=io.BytesIO(fixture)) as fetch:
                path, _ = module.fetch('fixture', cache)
                self.assertEqual(path.read_bytes(), fixture)
                module.fetch('fixture', cache)
                self.assertEqual(fetch.call_count, 1)
            path.write_bytes(b'corrupt')
            with patch.dict(module.PACKAGES, {'fixture': package}), patch.object(module, 'urlopen', return_value=io.BytesIO(b'wrong')):
                with self.assertRaisesRegex(RuntimeError, 'checksum'):
                    module.fetch('fixture', cache)
            self.assertFalse((cache / 'fixture.pending').exists())

    def test_foreign_volume_is_not_adopted(self):
        with tempfile.TemporaryDirectory() as folder:
            card = Path(folder) / 'card'
            target = Path(folder) / 'mount'
            (card / '.pocket-game-studio').mkdir(parents=True)
            (card / '.pocket-game-studio/studio.ext4').write_bytes(b'existing image')
            target.mkdir()
            private = target / 'player-save'
            private.write_text('keep')
            with patch.object(module, 'MOUNT', target), patch.object(os.path, 'ismount', return_value=True), patch.object(module, 'verify_volume_source'):
                with self.assertRaisesRegex(RuntimeError, 'not a Pocket'):
                    module.prepare_volume(card, 2048)
            self.assertEqual(private.read_text(), 'keep')

    def test_mount_must_match_selected_image(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); target = root / 'mounted'; target.mkdir()
            info = root / 'mountinfo'
            info.write_text(f'1 2 7:3 / {target.resolve()} rw - ext4 /dev/loop3 rw\n')
            block = root / 'sys/loop3/loop'; block.mkdir(parents=True)
            image = root / 'selected.ext4'
            (block / 'backing_file').write_text(str(image))
            with patch.object(module, 'MOUNT', target):
                module.verify_volume_source(image, info, root / 'sys')
                with self.assertRaisesRegex(RuntimeError, 'selected card'):
                    module.verify_volume_source(root / 'another.ext4', info, root / 'sys')

    def test_package_rejects_escape_and_links_and_keeps_helper_executable(self):
        import io,tarfile
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder); archive=root/'package.tar'; stage=root/'stage'; stage.mkdir()
            with tarfile.open(archive,'w') as out:
                entry=tarfile.TarInfo('codex-resources/bwrap');entry.mode=0o755;entry.size=6
                out.addfile(entry,io.BytesIO(b'helper'))
            files=module.extract_package(archive,stage)
            self.assertIn('codex-resources/bwrap',files)
            self.assertTrue((stage/'codex-resources/bwrap').stat().st_mode & 0o100)
            for name,kind in (('../escape',tarfile.REGTYPE),('link',tarfile.SYMTYPE)):
                with tarfile.open(archive,'w') as out:
                    entry=tarfile.TarInfo(name);entry.type=kind;entry.linkname='/outside';out.addfile(entry)
                with self.assertRaisesRegex(RuntimeError,'Invalid path'):
                    module.extract_package(archive,stage)
            self.assertFalse((root/'escape').exists())

    def test_unknown_guardian_record_never_executes(self):
        with tempfile.TemporaryDirectory() as folder:
            state=Path(folder);(state/'supervisor.identity.json').write_text(json.dumps({'script':'/unrelated/service.py'}))
            with patch.object(module.subprocess,'run') as run:
                with self.assertRaises(RuntimeError): module.retire_owned_guardian(state)
                run.assert_not_called()
