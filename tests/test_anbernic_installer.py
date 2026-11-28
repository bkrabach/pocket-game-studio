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
            with patch.object(module, 'MOUNT', target), patch.object(os.path, 'ismount', return_value=True):
                with self.assertRaisesRegex(RuntimeError, 'not a Pocket'):
                    module.prepare_volume(card, 2048)
            self.assertEqual(private.read_text(), 'keep')
