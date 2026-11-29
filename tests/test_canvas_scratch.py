import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import canvas_playtest
from handheld import browser_storage

class CanvasScratchTests(unittest.TestCase):
    def test_disposable_profile_removed_after_real_child_completes(self):
        code = 'import os,json;from pathlib import Path;p=Path(os.environ["TMPDIR"]);(p/"browser-cache").write_text("scratch");print(json.dumps({"path":str(p),"managed":os.environ["POCKET_MANAGED_PLAYTEST"]}))'
        with patch.object(canvas_playtest,'game_is_playing',return_value=False):
            result=canvas_playtest.run_canvas_check([sys.executable,'-c',code],lambda *_:None)
        self.assertEqual(result.returncode,0,result.stderr)
        record=json.loads(result.stdout)
        self.assertEqual(record['managed'],'1')
        self.assertFalse(Path(record['path']).exists())
    def test_ram_scratch_only_on_supported_device_with_space(self):
        with patch.object(Path,'exists',return_value=True), patch.object(browser_storage.shutil,'disk_usage',return_value=SimpleNamespace(free=256*1024**2)):
            self.assertEqual(canvas_playtest.browser_scratch_root(),'/tmp')
        with patch.object(Path,'exists',return_value=True), patch.object(browser_storage.shutil,'disk_usage',return_value=SimpleNamespace(free=32*1024**2)):
            self.assertIsNone(canvas_playtest.browser_scratch_root())
        with patch.object(Path,'exists',return_value=False):
            self.assertIsNone(canvas_playtest.browser_scratch_root())
