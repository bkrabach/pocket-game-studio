import json
import os
from unittest.mock import patch
from pathlib import Path
import sys
import tempfile
import unittest
from uuid import uuid4

from native_authoring import NativeAuthor
from server import Studio


class NativeLaunchMetadataTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.studio = Studio(self.root / "studio")
        self.project = self.studio.native.create("Station", "Explore", "first-engine",
                                                [sys.executable, "game.py", "first"])
        self.write_game("first-source")

    def tearDown(self):
        self.studio.native.commands.close(cancel=True)
        self.studio.lock.close()
        self.temp.cleanup()

    def write_game(self, source):
        code = "import json,os,sys\nprint(json.dumps({'args':sys.argv[1:],'engine':os.environ['POCKET_ENGINE'],'save':os.environ['POCKET_SAVE_HOME'],'content_id':os.environ['POCKET_BUILD_CONTENT_ID'],'source':" + repr(source) + "}))\n"
        self.studio.native.write(self.project["id"], "game.py", code)

    def publish(self, item_id=None):
        return self.studio.native.publish(self.project["id"], "Release", {"summary": "Source fixtures only"},
                                          "turns" if item_id else None, item_id)

    def launch(self, build):
        receipt = self.studio.launch_native(build["version"])
        self.studio.native_player.wait(timeout=5)
        log = self.studio.native.directory / "runs" / (receipt["launch_id"] + ".log")
        self.assertEqual(self.studio.native_player.returncode, 0, log.read_text())
        return json.loads(log.read_text())

    def test_prepared_install_uses_exact_content_and_falls_back_for_an_unready_install(self):
        build = self.publish()
        installed_root = self.root / "installed"
        installed = installed_root / build["content_id"]
        installed.mkdir(parents=True)
        self.studio.native.materialize(build["version"], installed / "source")
        with patch.dict(os.environ, {"POCKET_INSTALLED_BUILDS": str(installed_root)}):
            (installed / "source.ready").write_text("different")
            first = self.studio.prepare_native(build["version"])
            self.assertNotEqual(self.studio.native_prepared[first["launch_id"]]["directory"], installed / "source")
            self.studio.cancel_native_launch(first["launch_id"])
            (installed / "source.ready").write_text(build["content_id"])
            second = self.studio.prepare_native(build["version"])
            self.assertEqual(self.studio.native_prepared[second["launch_id"]]["directory"], installed / "source")
            self.studio.launch_native(build["version"], second["launch_id"])
            self.studio.native_player.wait(timeout=5)
            self.assertEqual(self.studio.native_player.returncode, 0)
            log = self.studio.native.directory / "runs" / (second["launch_id"] + ".log")
            self.assertEqual(json.loads(log.read_text())["content_id"], build["content_id"])

    def test_old_and_new_releases_launch_their_own_files_arguments_and_engine_with_shared_save(self):
        first = self.publish()
        self.studio.native.configure(self.project["id"], "second-engine", [sys.executable, "game.py", "second", ""])
        self.write_game("second-source")
        second = self.publish()
        self.studio.native.configure(self.project["id"], "unpublished-engine", ["not-an-executable"])
        self.write_game("unpublished-source")
        actual_first, actual_second, actual_again = self.launch(first), self.launch(second), self.launch(first)
        self.assertEqual(actual_first, actual_again)
        self.assertEqual(actual_first["args"], ["first"])
        self.assertEqual(actual_first["engine"], "first-engine")
        self.assertEqual(actual_first["source"], "first-source")
        self.assertEqual(actual_second["args"], ["second", ""])
        self.assertEqual(actual_second["engine"], "second-engine")
        self.assertEqual(actual_second["source"], "second-source")
        self.assertEqual(actual_first["save"], actual_second["save"])
        self.assertEqual(actual_first["content_id"], first["content_id"])
        self.assertEqual(actual_second["content_id"], second["content_id"])
        self.assertNotEqual(first["content_id"], second["content_id"])
        item_id = str(uuid4())
        self.studio.submit("/turn", {"id": item_id, "text": "Review old release", "intent": "edit", "version": first["version"]})
        author = NativeAuthor(self.studio, "turns", {"id": item_id, "target_version": first["version"]}, lambda *a, **k: None)
        opened = author.call("project_open", {"version": first["version"]})
        self.assertEqual(opened["selected_build"]["launch"]["engine"], "first-engine")
        self.assertEqual(opened["project"]["engine"], "unpublished-engine")
        self.assertIn("unpublished-source", author.call("project_read", {"path": "game.py", "offset": 0, "length": 4000})["content"])
        self.assertEqual(len(self.studio.state()["builds"]), 3)

    def test_same_turn_configuration_change_publishes_new_identity_even_without_file_changes(self):
        identity = str(uuid4())
        self.studio.submit("/turn", {"id": identity, "text": "Create station", "intent": "build"})
        first = self.publish(identity)
        self.assertEqual(self.publish(identity)["version"], first["version"])
        self.studio.native.configure(self.project["id"], "another-engine", [sys.executable, "game.py", "different"])
        second = self.publish(identity)
        self.assertNotEqual(first["version"], second["version"])
        self.assertNotEqual(first["content_id"], second["content_id"])
        self.assertEqual(self.publish(identity)["version"], second["version"])

    def test_old_database_snapshots_last_known_arguments_once_and_discloses_provenance(self):
        first = self.publish()
        self.studio.native.configure(self.project["id"], "last-known-engine", [sys.executable, "game.py", "last-known"])
        self.studio.native.commands.close()
        self.studio.lock.close()
        with self.studio.connect() as db:
            db.executescript("""ALTER TABLE native_builds RENAME TO new_native_builds;
                CREATE TABLE native_builds(version INTEGER PRIMARY KEY REFERENCES builds(version),
                    project_id TEXT NOT NULL REFERENCES native_projects(id),manifest TEXT NOT NULL,qualification TEXT NOT NULL);
                INSERT INTO native_builds SELECT version,project_id,manifest,qualification FROM new_native_builds;
                DROP TABLE new_native_builds;""")
        self.studio = Studio(self.root / "studio")
        migrated = self.studio.native.build(first["version"])
        self.assertEqual(migrated["launch"]["origin"], "legacy_project_configuration")
        self.assertEqual(migrated["launch"]["engine"], "first-engine")
        self.assertEqual(migrated["launch"]["entrypoint"], [sys.executable, "game.py", "last-known"])
        self.studio.native.configure(self.project["id"], "later-engine", ["different-program"])
        self.studio.native.commands.close()
        self.studio.lock.close()
        self.studio = Studio(self.root / "studio")
        self.assertEqual(self.studio.native.build(first["version"]), migrated)
        self.assertEqual(self.launch(first)["args"], ["last-known"])

    def test_changed_stored_launch_metadata_fails_integrity_before_launch(self):
        first = self.publish()
        with self.studio.connect() as db:
            db.execute("UPDATE native_builds SET launch=? WHERE version=?",
                       (json.dumps({"engine": "tampered", "entrypoint": ["other"], "origin": "published"}), first["version"]))
        with self.assertRaisesRegex(RuntimeError, "integrity check"):
            self.studio.prepare_native(first["version"])
        self.assertIsNone(self.studio.native_player)


if __name__ == "__main__": unittest.main()
