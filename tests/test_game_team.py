from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

from game_team import GameTeam, capacity, external_power
from game_team_worker import Specialist
from server import Studio


class SpecialistTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.studio = Studio(Path(self.temp.name))
        self.addCleanup(self.studio.lock.close)
        self.addCleanup(self.studio.native.commands.close)
        self.team = self.studio.team
        self.team.autostart = False
        self.addCleanup(self.team.close)
        self.sample = patch.object(self.studio.native.commands.monitor, "sample",
                                   return_value={"available_mib": 800, "foreground_active": False})
        self.sample.start()
        self.addCleanup(self.sample.stop)

    def make(self, role="playtester", version=1):
        return self.team.launch(version, role, "Run a scoped task")

    def native(self):
        proj = self.studio.native.create("Example", "A game", "Godot", ["game"])
        self.studio.native.write(proj["id"], "main.gd", "v1")
        build = self.studio.native.publish(proj["id"], "first", {"summary":"source only"})
        return proj["id"], build["version"]

    def test_resource_and_power_budget(self):
        self.assertEqual(capacity({"available_mib":850}, False),1)
        self.assertEqual(capacity({"available_mib":850}, True),2)
        self.assertEqual(capacity({"available_mib":180}, True),0)
        self.assertEqual(capacity({"foreground_active":True,"available_mib":850}, True),0)
        root = Path(self.temp.name)/"supplies"
        (root/"usb").mkdir(parents=True)
        (root/"usb/type").write_text("USB")
        (root/"usb/online").write_text("1")
        self.assertTrue(external_power(root))

    def test_duplicate_and_recovery(self):
        req = str(uuid4())
        job = self.team.launch(1,"art","Paint a prop",req)
        self.assertEqual(self.team.launch(1,"art","Paint a prop",req)["id"],job["id"])
        with self.assertRaises(ValueError):
            self.team.launch(1,"art","Another prop",req)
        self.team.note(req,"note","Saved the first prop")
        with self.studio.connect() as db:
            db.execute("update team_goals set state='running' where id=?",(req,))
        recovered = GameTeam(self.studio,autostart=False)
        self.addCleanup(recovered.close)
        self.assertEqual(recovered.get(req)["state"],"interrupted")
        self.assertEqual(recovered.get(req)["observations"][0]["summary"],"Saved the first prop")

    def test_two_workers_and_cancellation(self):
        def run(team,job,stop):
            stop.wait(4)
            return "completed","finished"
        self.team.runner=run
        a,b,c=self.make(),self.make("engine"),self.make("art")
        with patch("game_team.external_power",return_value=True):
            self.team.tick()
            self.team.tick()
            self.team.tick()
        self.assertEqual(self.team.get(c["id"])["state"],"queued")
        self.assertEqual(set(self.team.active),{a["id"],b["id"]})
        worker=self.team.active[b["id"]][0]
        self.team.cancel(b["id"])
        worker.join(3)
        self.assertEqual(self.team.get(b["id"])["state"],"cancelled")

    def test_block_false_qa_pass_and_edit_conflict(self):
        project, version = self.native()
        tester=Specialist(self.team,self.make(version=version),threading.Event())
        self.assertNotIn("project_run",tester.tools)
        self.assertNotIn("play_start",tester.tools)
        with self.assertRaisesRegex(ValueError,"capture"):
            tester.call("team_finish",{"state":"completed","summary":"Looks fine"})
        writer=Specialist(self.team,self.make("engine",version),threading.Event())
        self.assertEqual(writer.call("project_read",{"path":"main.gd","offset":0,"length":20})["content"],"v1")
        self.studio.native.write(project,"main.gd","lead changed this")
        with self.assertRaisesRegex(ValueError,"changed"):
            writer.call("project_write",{"path":"main.gd","encoding":"utf8","content":"worker edit"})
        # Read-only inspection sees immutable bytes from the requested version.
        self.assertEqual(tester.call("project_read",{"path":"main.gd","offset":0,"length":20})["content"],"v1")

    def test_finding_in_actual_game_queue(self):
        tester=Specialist(self.team,self.make(),threading.Event())
        a=tester.call("team_feedback",{"summary":"Inspect the unreadable sign"})
        b=tester.call("team_feedback",{"summary":"Inspect the unreadable sign"})
        self.assertEqual(a["feedback_id"],b["feedback_id"])
        with self.studio.connect() as db:
            self.assertEqual(db.execute("select count(*) from feedback where version=1").fetchone()[0],1)

    def test_team_context_keeps_priority_and_newest_open_findings_on_assigned_build(self):
        _, other = self.native()
        tester = Specialist(self.team, self.make(), threading.Event())
        with self.studio.connect() as db:
            db.executemany("INSERT INTO feedback(id,text,version,next,created,status,released) VALUES(?,?,?,?,?,?,?)",
                           [(f"note-{i}", f"Finding {i}", 1, i == 0, i, "needs detail", None) for i in range(35)]
                           + [("new", "Latest note", 1, 0, 40, "queued", None),
                              ("elsewhere", "Another build", other, 1, 41, "queued", None),
                              ("released", "Already shipped", 1, 1, 42, "released", 1),
                              ("preserved", "Published before interruption", 1, 0, 43, "working", 1)])
        notes = tester.call("team_context", {})["feedback"]
        self.assertEqual([n["id"] for n in notes], ["note-0", "new"] + [f"note-{i}" for i in range(34, 6, -1)])
        self.assertEqual(notes[1]["text"], "Latest note")

    def test_full_or_discharging_battery_does_not_grant_parallel_capacity(self):
        root = Path(self.temp.name)/"power"
        battery = root/"battery"
        battery.mkdir(parents=True)
        (battery/"type").write_text("Battery")
        for state in ["Discharging", "Full", "Unknown"]:
            (battery/"status").write_text(state)
            self.assertFalse(external_power(root))
        (battery/"status").write_text("Charging")
        self.assertTrue(external_power(root))
        usb = root/"usb"
        usb.mkdir()
        (usb/"type").write_text("USB")
        (usb/"online").write_text("0")
        self.assertFalse(external_power(root))
        (battery/"status").write_text("Full")
        (usb/"online").write_text("1")
        self.assertTrue(external_power(root))

    def test_private_input_capture_and_reloaded_evidence_for_completion(self):
        import hashlib, json, time
        project,version = self.native()
        tester = Specialist(self.team,self.make(version=version),threading.Event())
        sid,eid = str(uuid4()),str(uuid4())
        folder=self.studio.evidence.directory/eid
        folder.mkdir(parents=True)
        payload=b"playtest frame"
        (folder/"top.png").write_bytes(payload)
        image={"name":"top.png","kind":"top","mime_type":"image/png","sha256":hashlib.sha256(payload).hexdigest(),
               "captured_at":time.time()+5,"url":f"/api/evidence/{eid}/top.png","bytes":len(payload)}
        receipt={"version":version,"session_id":sid,"id":eid,"artifacts":[image]}
        with self.studio.connect() as db:
            db.execute("INSERT INTO play_evidence VALUES(?,?,?,?,?)",(eid,version,sid,json.dumps(receipt),time.time()))
        finish={"state":"completed","summary":"Reached the switch","checks":[{"criterion":"Find the switch","observed":"Switch is lit","evidence_id":eid}]}
        with patch.object(tester.play,"call",return_value=receipt):
            tester.call("team_play_capture",{})
            with self.assertRaisesRegex(ValueError,"after input"):
                tester.call("team_finish",finish)
            tester.call("team_play_input",{"buttons":1,"duration_ms":120})
            with self.assertRaisesRegex(ValueError,"after input"):
                tester.call("team_finish",finish)
            tester.call("team_play_capture",{})
        (folder/"top.png").write_bytes(b"corrupt")
        with self.assertRaisesRegex(RuntimeError,"integrity"):
            tester.call("team_finish",finish)
        (folder/"top.png").write_bytes(payload)
        self.assertTrue(tester.call("team_finish",finish)["saved"])

    def test_restart_reconciles_uncertain_edit_without_replay(self):
        import hashlib
        pid,version=self.native()
        identity=self.make("engine",version)["id"]
        data=lambda v:hashlib.sha256(v.encode()).hexdigest()
        self.team.note(identity,"edit_intent","Preparing file",operation=str(uuid4()),path="main.gd",project_id=pid,
                       previous_sha256=data("v1"),sha256=data("draft"))
        self.studio.native.write(pid,"main.gd","newer player change")
        with self.studio.connect() as db:
            db.execute("update team_goals set state='running' where id=?",(identity,))
        recovered=GameTeam(self.studio,autostart=False)
        self.addCleanup(recovered.close)
        receipt=recovered.get(identity)
        self.assertIn("current bytes differ",receipt["observations"][-1]["summary"])
        self.assertEqual(self.studio.native.read(pid,"main.gd")["content"],"newer player change")

    def test_qa_reads_peer_findings_and_records_duplicate(self):
        qa=Specialist(self.team,self.make("qa"),threading.Event())
        peer=Specialist(self.team,self.make(),threading.Event())
        original=peer.call("team_feedback",{"summary":"Ladder does not reach floor"})
        duplicate=peer.call("team_feedback",{"summary":"Missing ladder end"})
        reviewed=qa.call("team_report",{"id":peer.id})
        self.assertEqual(reviewed["observations"][-1]["feedback_id"],duplicate["feedback_id"])
        triage=qa.call("team_triage",{"feedback_id":duplicate["feedback_id"],"duplicate_of":original["feedback_id"],
                      "severity":"major","disposition":"duplicate","rationale":"Same known ladder"})
        self.assertEqual(triage["duplicate_of"],original["feedback_id"])

    def test_official_worker_keeps_one_thread_and_fresh_operations_across_rounds(self):
        import json
        from game_team_worker import run_goal
        home = Path(self.temp.name)/"provider"
        home.mkdir()
        (home/"engine").mkdir()
        (home/"engine/runtime.json").write_text(json.dumps({"provider":{"model":"selected-model","auth":"codex"}}))
        (home/"codex").touch()
        seen=[]
        class AdapterFixture:
            def __init__(self,model,tools,dispatch,track,request,op):
                self.tools=tools
                self.dispatch=dispatch
                seen.append((model,request,op))
            def prompt(self,text,replying):
                if len(seen)==1:
                    self.dispatch("team_note",{"summary":"The first pass recorded a source finding"})
                else:
                    self.dispatch("team_finish",{"state":"blocked","summary":"A separate build is needed to verify"})
                return "First pass finished"
        job=self.make("qa")
        with patch("agent.HOME",home), patch("game_team_worker.ROOT",home), patch("game_team_worker.StudioCodex",AdapterFixture):
            first=run_goal(self.team,job,threading.Event())
            self.assertEqual(first[0],"queued")
            second=run_goal(self.team,self.team.get(job["id"]),threading.Event())
            self.assertEqual(second[0],"blocked")
        self.assertEqual(seen[0][0:2],("selected-model",job["id"]))
        self.assertEqual(seen[0][0:2],seen[1][0:2])
        self.assertNotEqual(seen[0][2],seen[1][2])

    def test_active_command_preserves_lineage_writer_lease_while_worker_waits(self):
        self.team.runner=lambda *a: ("completed","done")
        pid,version=self.native()
        first=self.make("engine",version)
        second=self.make("gameplay",version)
        with self.studio.connect() as db:
            db.execute("UPDATE team_goals SET state='waiting' WHERE id=?",(first["id"],))
        record={"project_id":first["id"],"state":"waiting_resources"}
        with patch.object(self.studio.native.commands,"records",return_value=[record]), \
                patch("game_team.external_power",return_value=True):
            self.team.tick()
        self.assertEqual(self.team.get(second["id"])["state"],"queued")
        self.assertFalse(self.team.active)

    def test_round_reentry_rotates_behind_a_waiting_peer_with_settled_receipts(self):
        entered = threading.Event()
        def run(team,job,stop):
            entered.set()
            stop.wait(4)
            return "completed","done"
        self.team.runner=run
        older=self.make("engine")
        peer=self.make("level")
        with self.studio.connect() as db:
            db.execute("UPDATE team_goals SET state='waiting',steps=1,created=1,updated=10 WHERE id=?",(older["id"],))
            db.execute("UPDATE team_goals SET state='waiting',steps=1,created=2,updated=8 WHERE id=?",(peer["id"],))
        self.team.tick()
        self.assertTrue(entered.wait(1))
        self.assertIn(peer["id"],self.team.active)
        self.team.tick()
        self.assertEqual(self.team.get(older["id"])["activity"],"Waiting for the project’s current editor")
        self.assertEqual(self.team.get(older["id"])["steps"],1)

    def test_explicit_command_handoff_resumes_after_restart_without_replay(self):
        project,version=self.native()
        job=self.make("engine",version)
        self.studio.native.commands.monitor.sample=lambda:{"available_mib":120,"foreground_active":False}
        with self.studio.connect() as db:
            db.execute("UPDATE team_goals SET state='running',steps=1 WHERE id=?",(job["id"],))
        w=Specialist(self.team,self.team.get(job["id"]),threading.Event())
        cmd=w.call("project_run",{"command":"echo once","cwd":"."})
        self.assertTrue(w.call("project_wait",{"job_id":cmd["job_id"]})["resume_after_command"])
        with self.assertRaisesRegex(ValueError,"handoff"):
            w.call("project_run",{"command":"echo twice","cwd":"."})
        from project_jobs import locked_record
        with locked_record(self.studio.native.commands.directory/cmd["job_id"]) as record:
            record.update(state="failed",reason="Simulation error",exit_code=3)
        recovered=GameTeam(self.studio,autostart=False)
        self.addCleanup(recovered.close)
        self.assertEqual(recovered.get(job["id"])["state"],"waiting")
        with self.studio.connect() as db:
            db.execute("UPDATE team_goals SET state='running',steps=2 WHERE id=?",(job["id"],))
        self.assertFalse(recovered.has_handoff(job["id"]))
        with self.assertRaisesRegex(ValueError,"already resumed"):
            recovered.wait_for_command(job["id"],cmd["job_id"])
        self.assertEqual(len(self.studio.native.commands.records()),1)

    def test_restart_with_missing_handoff_receipt_is_interrupted(self):
        identity=self.make("engine")["id"]
        with self.studio.connect() as db:
            db.execute("UPDATE team_goals SET state='running',steps=1 WHERE id=?",(identity,))
            db.execute("INSERT INTO team_command_handoffs VALUES(?,?,1)",(identity,str(uuid4())))
        recovered=GameTeam(self.studio,autostart=False)
        self.addCleanup(recovered.close)
        self.assertEqual(recovered.get(identity)["state"],"interrupted")
