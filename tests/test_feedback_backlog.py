import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from server import Studio


class FeedbackBacklogTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        with patch("game_team.GameTeam._start"):
            self.studio = Studio(Path(folder.name))
        self.addCleanup(self.studio.lock.close)
        self.addCleanup(self.studio.native.commands.close)
        self.addCleanup(self.studio.team.close)

    def test_auto_off_keeps_new_evidence_note_and_existing_priority_after_32_notes(self):
        notes = [{"id": str(uuid4()), "version": 1, "text": f"Observation {i}"} for i in range(32)]
        for note in notes:
            self.studio.submit("/feedback", note)
        self.assertIsNone(self.studio.claim())
        self.studio.submit("/priority", {"id": notes[13]["id"]})
        before = self.studio.state()["feedback"]
        new = {"id": str(uuid4()), "version": 1, "text": "Verified the new animation. ".ljust(489, "x")}
        receipt = self.studio.submit("/feedback", new)
        self.assertEqual(self.studio.submit("/feedback", new), receipt)
        with self.assertRaisesRegex(ValueError, "different request"):
            self.studio.submit("/feedback", {**new, "text": "Different observation"})
        state = self.studio.state()
        self.assertFalse(state["auto"])
        self.assertEqual(state["feedback"][:-1], before)
        self.assertEqual(state["feedback"][-1]["id"], new["id"])
        self.assertEqual(state["feedback"][-1]["text"], new["text"])
        self.assertEqual(state["feedback"][-1]["status"], "queued")
        self.assertEqual(state["feedback"][-1]["next"], 0)
        self.assertEqual(self.studio.claim()[1]["id"], notes[13]["id"])
        self.assertIsNone(self.studio.claim())
        self.studio.submit("/auto", {"enabled": True})
        with patch("server.time.time", return_value=state["builds"][0]["released"] + 100):
            self.assertEqual(self.studio.claim()[1]["id"], notes[0]["id"])

    def test_32_active_turns_remain_capped_and_still_accept_new_notes_and_exact_turn_retries(self):
        turns = [{"id": str(uuid4()), "text": f"Make {i}", "intent": "talk"} for i in range(32)]
        for turn in turns:
            self.studio.submit("/turn", turn)
        with self.studio.connect() as db:
            db.execute("UPDATE turns SET status='waiting' WHERE id=?", (turns[0]["id"],))
            db.execute("UPDATE turns SET status='working' WHERE id=?", (turns[1]["id"],))
        new = {"id": str(uuid4()), "text": "Another request", "intent": "build"}
        with self.assertRaisesRegex(ValueError, "queue is full"):
            self.studio.submit("/turn", new)
        self.assertEqual(self.studio.submit("/turn", turns[1])["id"], turns[1]["id"])
        note = {"id": str(uuid4()), "version": 1, "text": "Watch the enemy tell"}
        self.assertEqual(self.studio.submit("/feedback", note)["id"], note["id"])
        with self.studio.connect() as db:
            db.execute("UPDATE turns SET status='done' WHERE id=?", (turns[1]["id"],))
        self.assertEqual(self.studio.submit("/turn", new)["id"], new["id"])
