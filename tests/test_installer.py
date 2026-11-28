import contextlib
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('installer', ROOT / 'install.py')
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / 'source'
        (self.source / 'studio').mkdir(parents=True)
        (self.source / 'launcher.py').write_text('print("ready")\n')
        (self.source / 'requirements.txt').write_text('')
        (self.source / 'studio/server.py').write_text('print("studio")\n')
        self.prefix = self.root / 'install with spaces'
        self.adapter = self.root / 'adapter.pyz'
        self.adapter.write_bytes(b'synthetic adapter fixture')
        for target, kwargs in [
            ('ROOT', {'new': self.source}),
            ('ADAPTER_SHA', {'new': hashlib.sha256(self.adapter.read_bytes()).hexdigest()}),
            ('venv.create', {'return_value': None}),
            ('subprocess.run', {'return_value': None}),
        ]:
            mock = patch('test_installer.installer.' + target, **kwargs)
            mock.start()
            self.addCleanup(mock.stop)

    def install(self):
        with contextlib.redirect_stdout(io.StringIO()):
            installer.install(self.prefix, self.adapter)

    def test_repeat_and_upgrade_preserve_data_and_prior_release(self):
        self.install()
        first = (self.prefix / 'current').resolve()
        save = self.prefix / 'data/studio/save.bin'
        save.write_bytes(b'player progress')
        self.install()
        self.assertEqual(first, (self.prefix / 'current').resolve())
        (self.source / 'studio/server.py').write_text('print("new studio")\n')
        self.install()
        self.assertNotEqual(first, (self.prefix / 'current').resolve())
        self.assertTrue(first.is_dir())
        self.assertEqual(save.read_bytes(), b'player progress')
        self.assertIn("'", (self.prefix / 'bin/pgs').read_text())

    def test_failed_first_download_is_retryable_and_never_activated(self):
        self.adapter.write_bytes(b'wrong bytes')
        with self.assertRaisesRegex(ValueError, 'checksum'):
            self.install()
        self.assertFalse((self.prefix / 'current').exists())
        self.adapter.write_bytes(b'synthetic adapter fixture')
        self.install()
        self.assertTrue((self.prefix / 'current').is_dir())

    def test_failed_upgrade_keeps_current_release_and_data(self):
        self.install()
        current = (self.prefix / 'current').resolve()
        (self.source / 'studio/server.py').write_text('print("new")\n')
        self.adapter.write_bytes(b'wrong bytes')
        with self.assertRaisesRegex(ValueError, 'checksum'):
            self.install()
        self.assertEqual(current, (self.prefix / 'current').resolve())

    def test_foreign_directory_is_refused(self):
        self.prefix.mkdir()
        (self.prefix / 'important.txt').write_text('keep')
        with self.assertRaisesRegex(ValueError, 'empty'):
            self.install()
        (self.prefix / 'installation.json').write_text(json.dumps({'product': 'another app'}))
        with self.assertRaisesRegex(ValueError, 'another application'):
            self.install()
        self.assertEqual((self.prefix / 'important.txt').read_text(), 'keep')

    def test_installed_source_tamper_does_not_activate(self):
        self.install()
        (self.prefix / 'current/studio/server.py').write_text('changed')
        with self.assertRaisesRegex(ValueError, 'changed'):
            self.install()
