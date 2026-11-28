import gzip
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from uuid import uuid4
from server import Studio
import native_history as history


class NativeHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.studio = Studio(Path(self.tmp.name) / "studio")
        self.native = self.studio.native
        self.project = self.native.create("History", "history fixture", "custom", [shutil.which("true")])
        self.ident = self.project["id"]
        self.root = Path(self.project["workspace"])
        self.native.write(self.ident, "game", "original")
        (self.root / "game").chmod(0o755)
        self.native.write(self.ident, '.godot/imported/derived', 'texture')
        self.native.write(self.ident, 'assets/é\n".bin', 'AP8=', 'base64')
        self.first = self.publish()
        self.native.write(self.ident, "game", "later")
        self.later = self.publish()

    def publish(self):
        return self.native.publish(self.ident, "fixture", {"summary": "fixture only"})

    def tearDown(self):
        self.native.commands.close(cancel=True)
        self.studio.lock.close()
        self.tmp.cleanup()

    def test_restore_idempotent_and_preserves_edits_and_fork(self):
        self.native.write(self.ident, 'game', 'unpublished')
        req = str(uuid4())
        self.studio.submit('/turn', {'id': req, 'text': 'restore original', 'intent': 'edit', 'version': self.later['version']})
        result = history.restore_release(self.native, self.ident, self.first['version'], 'turns', req)
        self.assertEqual(result['content_id'], self.first['content_id'])
        self.assertEqual(history.restore_release(self.native, self.ident, self.first['version'], 'turns', req), result)
        with self.assertRaises(ValueError):
            history.restore_release(self.native, self.ident, self.later['version'], 'turns', req)
        self.assertEqual(self.native.build(result['version'])['project_id'],self.ident)
        self.assertEqual((self.root/'game').read_text(), 'unpublished')
        fork = history.fork_release(self.native, self.ident, self.first["version"], "Earlier branch", req)
        self.assertEqual((Path(fork["workspace"])/'game').read_text(), 'original')
        self.assertEqual(history.fork_release(self.native, self.ident, self.first["version"], "Earlier branch", req)["id"], fork["id"])

    @unittest.skipUnless(shutil.which('git'), 'Verify exported bytes with Git')
    def test_git_history_imports_with_original_bytes_and_modes(self):
        repo = Path(self.tmp.name)/'repo'
        subprocess.run(['git','init','-q',str(repo)], check=True)
        def git(*args, data=None):
            return subprocess.check_output(['git','-C',str(repo),*args], input=data)
        result = history.export_git_history(self.native, self.ident)
        git('fast-import','--quiet',data=gzip.decompress(Path(result['path']).read_bytes()))
        self.assertEqual(git('show','main:game'), b'later')
        self.assertEqual(git('show','main^:game'), b'original')
        self.assertEqual(git('show','main:assets/é\n".bin'), bytes((0,255)))
        tree=git('ls-tree','-rz','main^')
        self.assertIn(b'100755 blob',tree)
        self.assertNotIn(b'.godot', tree)

    def test_preserves_unknown_data_changes_and_unrecoverable_sources(self):
        def copy():
            ident = uuid4().hex
            root = self.native.directory / "runs" / ident
            self.native.materialize(self.first['version'],root)
            return ident,root
        ident,root=copy()
        (root/'save.dat').write_text('unique')
        self.assertFalse(history.discard_clean_run(self.native,ident,self.first['version']))
        self.assertTrue((root/'save.dat').exists())
        ident,root=copy()
        (root/'game').write_text('different')
        self.assertFalse(history.discard_clean_run(self.native,ident,self.first['version']))
        ident,root=copy()
        self.assertIsNone(history.discard_clean_run(self.native,ident,self.first['version'],lambda:False))
        blob=self.native.directory/'blobs'/self.native.build(self.first['version'])['manifest']['game']['sha256']
        blob.write_bytes(b'corrupt!')
        self.assertFalse(history.discard_clean_run(self.native,ident,self.first['version']))
        self.assertEqual((root/'game').read_text(), 'original')

    def test_real_launch_releases_temporary_copy(self):
        receipt=self.studio.launch_native(self.first['version'])
        root=self.native.directory/'runs'/receipt['launch_id']
        self.studio.native_player.wait(timeout=5)
        until=time.monotonic()+4
        while root.is_dir() and time.monotonic()<until:
            time.sleep(.03)
        self.assertFalse(root.exists())
        self.assertTrue((root.parent/(receipt['launch_id']+'.log')).is_file())
        self.assertTrue((self.root/'game').is_file())

    def test_offline_http_restore_and_authenticated_git_download(self):
        from http.server import ThreadingHTTPServer
        import threading
        from urllib.request import Request, urlopen
        from urllib.error import HTTPError
        from server import Handler
        class Quiet(Handler):
            def log_message(self, *args):
                pass
        with ThreadingHTTPServer(("127.0.0.1",0),Quiet) as server:
            addr=f"127.0.0.1:{server.server_port}"
            origin='http://'+addr
            token='Basic Zml4dHVyZQ=='
            server.studio,server.scheme=self.studio,'http'
            server.hosts,server.authorization,server.tool_authorization={addr},token.encode(),None
            thread=threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                def post(payload):
                    req=Request(origin+'/api/project',data=json.dumps(payload).encode(),headers={
                        "Origin":origin,"Content-Type":"application/json","Authorization":token})
                    with urlopen(req) as f:
                        return json.load(f)
                change={"action":"restore_build","id":str(uuid4()),"lineage":self.first["lineage"],
                        "version":self.first["version"],"expected_latest":self.later["version"]}
                restored=post(change)
                self.assertEqual(restored,post(change))
                self.assertEqual(self.native.build(restored["version"])["content_id"],self.first["content_id"])
                with self.assertRaises(HTTPError) as stale:
                    post(dict(change,id=str(uuid4())))
                self.assertEqual(stale.exception.code,400);stale.exception.close()
                with self.studio.connect() as db:
                    self.assertEqual(db.execute("select count(*) from turns").fetchone()[0],0)
                    self.assertEqual(db.execute("select count(*) from release_restores").fetchone()[0],1)
                export=post({"action":"export_git","version":restored["version"]})
                url=origin+export["download_url"]
                with self.assertRaises(HTTPError) as auth:
                    urlopen(url)
                self.assertEqual(auth.exception.code,401);auth.exception.close()
                with urlopen(Request(url,headers={"Authorization":token})) as resp:
                    self.assertEqual(resp.getheader('Content-Type'),'application/gzip')
                    data=resp.read()
                self.assertEqual(data,Path(export["path"]).read_bytes())
                if shutil.which('git'):
                    repo=self.root.parent/'git-import'
                    subprocess.run(['git','init','-q',str(repo)],check=True)
                    subprocess.run(['git','--git-dir',str(repo/'.git'),'fast-import','--quiet'],input=gzip.decompress(data),check=True)
                    self.assertEqual(subprocess.check_output(['git','-C',str(repo),'show','main:game']),b'original')
                    self.assertEqual(subprocess.check_output(['git','-C',str(repo),'show','main^:game']),b'later')
            finally:
                server.shutdown()
                thread.join(timeout=3)

    def test_offline_restore_of_canvas_keeps_lineage_and_script(self):
        with self.studio.connect() as db:
            for version, code in ((10,"shift()"),(11,"updated()")):
                db.execute("INSERT INTO builds(version,game,note,released,lineage,script) VALUES (?,?,?,?,?,?)",
                           (version,json.dumps({"format":"canvas","title":"Test"}),"game",time.time(),10,code))
        result=self.studio.submit('/project',{'action':'restore_build','id':str(uuid4()),'version':10,'expected_latest':11,'lineage':10})
        self.assertEqual(self.studio.script(result['version']),'shift()')
        self.assertEqual(self.studio.script(11),'updated()')

    def test_shutdown_waits_for_runtime_copy_writer_before_library_is_released(self):
        from threading import Event, Thread, current_thread
        from unittest.mock import patch
        original = self.studio.connect
        entered, release, closed = Event(), Event(), Event()
        def connect():
            if current_thread().name == "retire-game-copy":
                entered.set()
                if not release.wait(3):
                    raise RuntimeError("Retirement synchronization test timed out.")
            return original()
        def shutdown():
            self.native.commands.close()
            closed.set()
        with patch.object(self.studio,"connect",side_effect=connect):
            self.studio.launch_native(self.first["version"])
            self.studio.native_player.wait(timeout=3)
            self.assertTrue(entered.wait(3))
            closer=Thread(target=shutdown)
            closer.start()
            try:
                self.assertFalse(closed.wait(.2),"Library ownership released with a pending SQLite writer.")
            finally:
                release.set()
                closer.join(4)
            self.assertTrue(closed.is_set())

    def test_shutdown_releases_observer_without_stopping_live_game(self):
        from threading import Event
        from unittest.mock import Mock
        observed=Event()
        def still_playing():
            observed.set()
            return None
        player=Mock()
        player.poll.side_effect=still_playing
        ident=uuid4().hex
        root=self.native.directory/'runs'/ident
        self.native.materialize(self.first['version'],root)
        self.native.retirements.start(history.retire_run,self.studio,ident,self.first['version'],player)
        self.assertTrue(observed.wait(3))
        self.native.commands.close()
        self.assertEqual(self.native.retirements.workers,set())
        self.assertTrue((root/'game').exists())
        player.terminate.assert_not_called()
        player.kill.assert_not_called()
