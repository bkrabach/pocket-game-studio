"""A goal-bound model session. Original builds, captures and command receipts have distinct identities."""
from base64 import b64decode, b64encode
from contextlib import contextmanager
from copy import deepcopy
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import tempfile
import threading
from uuid import UUID, uuid4, uuid5

from codex_app_server import StudioCodex, ROOT
from game_team import ROLES, READ_ONLY
from native_authoring import TOOLS as PROJECT_TOOLS, image_preview
from studio_tools import REQUEST_ID, TEAM_TOOLS, recent_feedback, tool, validate_arguments
from device_checks import SUITES, check_spec, preview_check, run_check
from team_playtest import PrivatePlaytest

TEXT={"type":"string"}
TOOLS=[
    tool("team_context","Read the assigned game's title, build, goal, latest command receipts and related specialist reports.", {},True),
    tool("team_report","Read one same-build specialist report with its notes, inputs, captures and findings.",{"id":TEXT},True),
    tool("team_yield","Release this model when the Studio requests capacity for device QA. Finish any already-issued action first. The scheduler resumes this same goal after QA with the existing receipts.",{"checkpoint":TEXT}),
    tool("team_note","Record an observation and distinguish observations from hypotheses.",{"summary":TEXT}),
    tool("team_feedback","File an actionable finding in the game's real feedback queue. Include steps, expected and observed behavior. Supply a screenshot receipt when available.",{"summary":TEXT,"evidence_id":TEXT},optional=("evidence_id",)),
    tool("team_evidence","Inspect a retained capture from this exact version, including images.",{"id":TEXT},True),
    tool("team_finish","Deliver the result after verifying the goal, or explain the blocker and remaining work. Do not call completed for a partial goal.",{"state":{"type":"string","enum":["completed","blocked"]},"summary":TEXT}),
]
DEVICE_TOOLS = []

CANVAS_TOOL=tool("team_canvas_play","Play the selected published Canvas game with these keys and return the rendered screenshot as evidence.",
                 {"keys":{"type":"array","items":{"type":"string","enum":["ArrowLeft","ArrowRight","ArrowUp","ArrowDown","Enter","Escape","Space","r"]}}})
SOURCE_TOOL=tool("team_canvas_source","Read the selected published Canvas game script.",{},True)


def canvas_play(studio,job,keys,track,*,draft=None):
    from canvas_playtest import run_canvas_check
    root=Path(__file__).resolve().parent
    nonce=uuid4().hex
    path="/"+uuid4().hex
    source=json.dumps(draft if draft is not None else studio.script(job["version"])).replace("<","\\u003c")
    markup=(root/"public/canvas.html").read_text().replace("@NONCE@",nonce).replace("@SCRIPT@",source).encode()
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path!=path:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type","text/html; charset=utf-8")
            self.send_header("Content-Security-Policy",f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; worker-src blob:; connect-src 'none'; sandbox allow-scripts")
            self.end_headers()
            self.wfile.write(markup)
        def log_message(self,*_):
            pass
    with ThreadingHTTPServer(("127.0.0.1",0),Handler) as server:
        thread=threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        try:
            check=run_canvas_check(["node",str(root/"playtest.cjs"),f"http://127.0.0.1:{server.server_port}{path}",json.dumps(keys)],track)
        finally:
            server.shutdown()
            thread.join()
    if check.returncode:
        raise ValueError("Canvas playtest failed: "+check.stderr[-400:])
    screenshot=b64decode(json.loads(check.stdout)["screenshot"],validate=True)
    h=hashlib.sha256(screenshot).hexdigest()
    if draft is not None:
        return {"screenshot":screenshot,"screenshot_sha256":h,"tested":True}
    identity=str(uuid4())
    store=studio.evidence.directory / identity
    store.mkdir(mode=0o700,parents=True,exist_ok=True)
    capture=store/"screen.png"
    if not capture.is_file():
        with tempfile.NamedTemporaryFile(dir=store,delete=False) as draft:
            draft.write(screenshot)
        os.replace(draft.name,capture)
    from evidence import execution_origin
    with studio.connect() as db:
        receipt={"id":identity,"version":job["version"],"session_id":identity,"capture_source":"studio_canvas_browser",
                 "execution_origin":execution_origin(),"validation_source":"studio_canvas_browser",
                 "physical_panels_verified":False,"artifacts":[{"name":"screen.png","kind":"screen","mime_type":"image/png",
                 "bytes":len(screenshot),"sha256":h,"url":f"/api/evidence/{identity}/screen.png"}]}
        db.execute("INSERT OR IGNORE INTO play_evidence VALUES (?,?,?,?,strftime('%s','now'))",(identity,job["version"],identity,json.dumps(receipt)))
    return {**receipt,"screenshot":screenshot}


class Specialist:
    def __init__(self,team,job,stop):
        self.team,self.studio,self.job,self.stop=team,team.studio,job,stop
        self.id=job["id"]
        self.native=self.studio.native
        self.build=self.native.build(job["version"])
        self.play=PrivatePlaytest(self.studio,job)
        self.writable=job["role"] not in READ_ONLY
        self.seen={}
        self.finish=None
        self.waiting=False
        self.yielded=False
        tools=deepcopy(TOOLS)
        self.campaign = None
        if job['role'] == 'playtester':
            finish = next((t for t in tools if t['name'] == 'team_finish'))
            finish['description'] += " For completed playtests supply checks for the goal's individual criteria, each with what happened and its post-input screenshot ID."
            finish['inputSchema']['properties']['checks'] = {'type': 'array', 'items': {'type': 'object', 'required': ['criterion', 'observed', 'evidence_id'], 'additionalProperties': False, 'properties': {'criterion': {'type': 'string', 'minLength': 1, 'maxLength': 400}, 'observed': {'type': 'string', 'minLength': 1, 'maxLength': 1200}, 'evidence_id': TEXT}}}
        if job["role"]=="qa":
            tools.append(tool("team_triage","Record disposition, severity and rationale for an existing finding on this build. Use duplicate_of for duplicates. Set next only to prioritize the queued item for the lead.",{
                "feedback_id":TEXT,"disposition":{"type":"string","enum":["confirmed","needs reproduction","duplicate","verified fixed"]},
                "severity":{"type":"string","enum":["cosmetic","minor","major","blocks progress"]},
                "rationale":TEXT,"duplicate_of":TEXT,"next":{"type":"boolean"}},optional=("duplicate_of","next")))
        if self.build:
            self.project=self.build["project_id"]
            names={"project_files","project_read","project_image","project_sdk"}
            if self.writable:
                names.update({"project_run","project_job","project_write","project_wait"})
            pass
            tools+=deepcopy([t for t in PROJECT_TOOLS if t["name"] in names])
            tools+=list(self.play.tools)
            tools+=deepcopy(DEVICE_TOOLS)
        else:
            tools.extend([SOURCE_TOOL,CANVAS_TOOL])
            if self.writable:
                tools.append(tool("team_canvas_draft","Validate revised Canvas source in the real Studio browser and retain the tested draft for the lead to publish.",{
                    "source":{"type":"string","minLength":1,"maxLength":192000},
                    "keys":CANVAS_TOOL["inputSchema"]["properties"]["keys"]}))
        self.tools={t["name"]:t for t in tools}
        if "project_stage_release" in self.tools:
            self.tools["project_stage_release"]["description"]=(
                "Privately package this assigned build's current working revision on the handheld. Pending work "
                "parks this specialist automatically. End the round, then read team_device_result with its job_id "
                "for the staged content_id and pck_sha256. Nothing is published.")
            self.tools["team_release_playthrough"]["description"]+=(
                " Use your assigned baseline version. This binds your goal to the exact player and automatically "
                "parks your model during all six tests. Return qualification_id and the verdict to the lead.")
        if "project_run" in self.tools:
            run = self.tools["project_run"]
            run["inputSchema"]["properties"]["timeout_seconds"]={"type":"integer","minimum":1,"maximum":1800}
            run["description"]="Run a CPU-only command written for your selected working project, with a measured memory cap. A job times out after 300 seconds unless timeout_seconds is supplied (up to 1800). Call project_wait with the pending job ID and end the round to release the worker. Inspect saved outcomes before retrying."
            run["description"]+=' Place temporary work under "$TMPDIR", e.g. mktemp -d "$TMPDIR/work.XXXXXX". This job owns up to 256 MiB of disk-backed scratch; it is reclaimed after exit. Leave permanent assets in the project. The handheld stores /tmp in RAM.'


    def track(self,label,**_):
        if self.stop.is_set():
            raise RuntimeError("The specialist was stopped.")
        self.team.activity(self.id,label)

    def play_note(self, kind, summary, **fields):
        if self.play.candidate:
            fields["play_target"] = self.play.candidate
            summary = self.play.target_label(self.play.candidate) + " · " + summary
        return self.team.note(self.id,kind,summary,**fields)

    def observed_target(self, receipt):
        if self.play.candidate:
            return receipt.get("version") is None and receipt.get("candidate")==self.play.candidate
        return receipt.get("version")==self.job["version"] and not receipt.get("candidate")

    def device_target(self, result):
        if self.play.candidate:
            return (result.get("source")=="installed_candidate"
                    and result.get("content_id")==self.play.candidate["content_id"])
        return True

    def assigned_check(self, identity):
        identity,spec=check_spec(self.studio,identity,self.job["version"])
        if not self.device_target(spec):
            raise ValueError("Choose a device check for the specialist's bound candidate.")
        return identity





    def verify_playtest(self, observations, checks):
        inputs={}
        captured={}
        for note in observations:
            if note["kind"]=="input":
                inputs.setdefault(note.get("session_id"),note["time"])
            if note["kind"]=="capture" and note.get("session_id") and note["session_id"] in inputs:
                captured[note["evidence_id"]]=note["session_id"]
        if not checks:
            raise ValueError("Play the goal and cite a post-input capture for each criterion, or report blocked.")
        for check in checks:
            eid=check["evidence_id"]
            if eid not in captured:
                raise ValueError("Choose a capture made after input in the same private session.")
            receipt=self.studio.evidence.get(eid)
            if not self.observed_target(receipt) or receipt["session_id"]!=captured[eid]:
                raise ValueError("Capture the current state of this build again.")
            image=next((i for i in receipt["artifacts"] if i["mime_type"].startswith("image/")),None)
            if not image:
                raise ValueError("The playtest needs a screen image.")
            if self.build and (image.get("captured_at") or 0) < inputs[receipt["session_id"]]:
                raise ValueError("The screen image predates private input. Capture the current gameplay.")
            self.studio.evidence.asset(eid,image["name"])  # verifies retained bytes
        for check in checks:
            self.play_note("criterion",check["observed"],criterion=check["criterion"],evidence_id=check["evidence_id"])

    def call(self,name,args):
        if self.yielded:
            raise ValueError("Your checkpoint is saved. End this model round.")
        if name=="team_yield":
            validate_arguments(args,self.tools[name]["inputSchema"])
            if not self.team.device_jobs.reserved.is_set():
                raise ValueError("There is no pending device QA reservation; continue your goal.")
            if self.finish or self.waiting:
                raise ValueError("The current handoff is already saved.")
            self.team.save_device_yield(self.id,args["checkpoint"])
            self.yielded=True
            return {"yielded":True,"next":"End the round. The Studio will resume this goal."}
        result=self._call(name,args)
        if self.team.device_jobs.reserved.is_set() and not self.finish and not self.waiting and not self.yielded:
            result={**result,"studio_capacity_request":"Device QA is waiting for memory. Preserve any already-issued effect, then call team_yield with a short checkpoint and end the round before starting new work."}
        return result

    def _call(self,name,args):
        if self.waiting:
            raise ValueError("The command handoff is saved. End this round to release the model.")
        if self.finish:
            raise ValueError("The goal has already been handed back.")
        if name not in self.tools:
            raise ValueError("Unknown specialist tool.")
        validate_arguments(args,self.tools[name]["inputSchema"])
        self.track(name.replace("_"," "))
        version=self.job["version"]
        if name=="team_context":
            from native_sdk import authoring_engines, command_tools
            state=self.studio.state()
            return {"job":self.job,"play_target":self.play.target,"game":next(b for b in state["builds"] if b["version"]==version),
                    "authoring_engines": authoring_engines() if self.build else {},
                    "command_tools": command_tools() if self.build else {},
                    "project":({"engine":self.build["launch"]["engine"],"content_id":self.build["content_id"]} if self.build else None),
                    "specialists":[{k:r[k] for k in ("id","role","state","result")} for r in self.team.list(version)[:12]],
                    "feedback":recent_feedback(state["feedback"], version, 30),
                    "commands":self.native.commands.summary(self.id),
                    "device_checks":[r for r in self.team.device_qa_list(version) if self.device_target(r)][:12] if self.build else []}
        if name=="team_device_result":
            return self.team.device_qa_result(self.assigned_check(args["id"]))
        if name=="team_device_preview":
            result=preview_check(self.studio,self.assigned_check(args["id"]),args["artifact"],
                                 version=version,frame=args.get("frame",0))
            raise ValueError("No game-specific campaign pack is installed.")
            return result
        if name=="team_device_check":
            candidate=args.get("candidate")
            source=args.get("source","published")
            if self.play.candidate:
                if source=="working" or (candidate is not None and candidate!=self.play.candidate["content_id"]):
                    raise ValueError("This goal is bound to a different test target.")
                candidate=self.play.candidate["content_id"]
            result=run_check(self.studio,version,args["suite"],args["request_id"],candidate,source)
            from project_jobs import TERMINAL
            if result["state"] not in TERMINAL:
                self.team.save_device_yield(self.id, "Read team_device_result "+result["job_id"]+
                                            " after the "+args["suite"]+" device test. Inspect its evidence before continuing.")
                self.yielded=True
                return {**result,"next":"End this round. The scheduler will resume your goal after the device test."}
            return result
        if name=="team_report":
            report=self.team.get(args["id"])
            if report["version"]!=version:
                raise ValueError("Choose a report on the assigned build.")
            return report
        if name=="team_triage":
            fid=str(UUID(args["feedback_id"]))
            duplicate=args.get("duplicate_of")
            if (args["disposition"]=="duplicate") != bool(duplicate) or duplicate==fid:
                raise ValueError("A duplicate needs a different original finding on this build.")
            with self.studio.connect() as db:
                for check in [fid]+([str(UUID(duplicate))] if duplicate else []):
                    if not db.execute("SELECT 1 FROM feedback WHERE id=? AND version=?", (check,version)).fetchone():
                        raise ValueError("Choose findings on the assigned build.")
            if args.get("next"):
                self.studio.submit("/priority",{"id":fid})
            return self.team.note(self.id,"triage",args["rationale"],feedback_id=fid,duplicate_of=duplicate,
                                  severity=args["severity"],disposition=args["disposition"])
        if name=="team_note":
            return self.play_note("note",args["summary"])
        if name=="team_feedback":
            summary=args["summary"].strip()
            if self.play.candidate:
                if args.get("evidence_id") and not self.observed_target(self.studio.evidence.get(args["evidence_id"])):
                    raise ValueError("Use a capture of this exact candidate.")
                return self.play_note("candidate_finding",summary,**({"evidence_id":args["evidence_id"]} if args.get("evidence_id") else {}))
            identity=str(uuid5(UUID(self.id),summary))
            params={"version":version,"id":identity,"text":summary}
            if args.get("evidence_id"):
                params["evidence_id"]=args["evidence_id"]
            self.studio.submit("/feedback",params)
            return self.team.note(self.id,"finding",summary,feedback_id=identity,**({"evidence_id":params["evidence_id"]} if "evidence_id" in params else {}))
        if name=="team_evidence":
            receipt=self.studio.evidence.get(args["id"])
            if receipt.get("capture_source")=="device_qa":
                if not self.build:
                    raise ValueError("Choose evidence for the assigned game.")
                result=self.team.device_qa_result(self.assigned_check(args["id"]))
                return {**result,"next":"Inspect a single listed image with team_device_preview using its exact name."}
            if not self.observed_target(receipt) and not (self.job["role"]=="qa" and receipt.get("candidate") and receipt.get("baseline_version")==version):
                raise ValueError("Choose evidence for the assigned build or reviewed candidate.")
            images=[]
            for item in receipt["artifacts"]:
                if item["mime_type"].startswith("image/"):
                    data,mime=self.studio.evidence.asset(receipt["id"],item["name"])
                    images+=image_preview({"images":[{"data":data,"mime_type":mime}]})["images"]
            return {**receipt,"images":images}
        if name=="team_finish":
            info=self.team.get(self.id)
            state=args["state"]
            if state=="completed" and self.job["role"]=="playtester":
                self.verify_playtest(info['observations'], args.get('checks') or [])
            if self.native.commands.pending(self.id):
                raise ValueError("A command is pending. End this round and the Studio will continue after its receipt settles.")
            self.finish=state,args["summary"].strip()[:8000]
            if not self.finish[1]:
                self.finish=None
                raise ValueError("Summarize the outcome.")
            if self.play.candidate:
                self.finish=(state,self.play.target_label(self.play.candidate)+" · "+self.finish[1])
            return {"saved":True}
        if name.startswith("team_play_") or name=="team_canvas_play":
            result=self.play.call(name,args) if name!="team_canvas_play" else canvas_play(self.studio,self.job,args["keys"],self.track)
            if name=="team_play_input" and args["buttons"] and args["duration_ms"]:
                self.play_note("input","Sent private game input",session_id=result["session_id"],
                               buttons=args["buttons"],duration_ms=args["duration_ms"])
            if name=="team_canvas_play" and args["keys"]:
                self.team.note(self.id,"input","Played Canvas key sequence",session_id=result["session_id"],keys=args["keys"])
            if name in ("team_play_capture","team_canvas_play"):
                self.play_note("capture","Captured the assigned game",evidence_id=result["id"],session_id=result["session_id"],
                               artifacts=[{k:item[k] for k in ("url","name","mime_type")} for item in result["artifacts"]])
            return result
        if name=="team_canvas_draft":
            result=canvas_play(self.studio,self.job,args["keys"],self.track,draft=args["source"])
            with self.studio.connect() as db:
                db.execute("""INSERT OR REPLACE INTO team_canvas_drafts VALUES(?,?,?,strftime('%s','now'))""",
                           (self.id,args["source"],result["screenshot_sha256"]))
            self.team.note(self.id,"draft","Validated a revised Canvas game; use team_read_draft to retrieve its source.",
                           screenshot_sha256=result["screenshot_sha256"])
            return result
        if name=="team_canvas_source":
            return {"source":self.studio.script(version),"version":version}
        if name=="project_sdk":
            import native_sdk
            return native_sdk.read(args["module"])
        if name=="project_files":
            if self.writable:
                return {"working_files":self.native.files(self.project)}
            manifest=self.play.candidate_source()[0] if self.play.candidate else self.build["manifest"]
            return {"files":list(manifest),"play_target":self.play.target}
        if name in {"project_read","project_image"} and not self.writable:
            manifest,root=self.play.candidate_source() if self.play.candidate else (self.build["manifest"],None)
            entry=manifest.get(args["path"])
            if entry is None:
                raise ValueError("This file is absent from the assigned version.")
            blob=root/args["path"] if root else self.native.directory/"blobs"/entry["sha256"]
            if name=="project_image":
                from native_images import read_image
                with tempfile.TemporaryDirectory() as tmp:
                    path=Path(tmp)/Path(args["path"]).name
                    # No hard links back to immutable source blobs.
                    import shutil
                    shutil.copyfile(blob,path)
                    return image_preview(read_image(tmp,path.name,project_id=self.project))
            size=args["length"]
            if not 0<size<=1024*1024 or args["offset"]<0:
                raise ValueError("Choose a nonnegative offset and up to 1 MiB per read.")
            with blob.open("rb") as f:
                f.seek(args["offset"])
                data=f.read(size)
            try:
                text,encoding=data.decode(),"utf8"
            except UnicodeDecodeError:
                text,encoding=b64encode(data).decode(),"base64"
            return {"content":text,"encoding":encoding,**entry}
        if name=="project_read":
            from native_projects import digest
            with self.native.lock:
                result=self.native.read(self.project,args["path"],args["offset"],args["length"])
                self.seen[args["path"]]=digest(self.native.path(self.project,args["path"]))
            return result
        if name=="project_image":
            return image_preview(self.native.image(self.project,args["path"]))
        if name=="project_write":
            target=args["path"]
            operation=str(uuid4())
            data=args["content"].encode() if args["encoding"]=="utf8" else b64decode(args["content"],validate=True)
            self.team.note(self.id,"edit_intent","Preparing "+target,operation=operation,project_id=self.project,path=target,
                           previous_sha256=self.seen.get(target),sha256=hashlib.sha256(data).hexdigest())
            try:
                result=self.native.write(self.project,target,args["content"],args["encoding"],expected_sha256=self.seen.get(target))
            except (OSError,ValueError) as exc:
                self.team.note(self.id,"edit_error",str(exc),operation=operation,path=target)
                raise
            self.seen[target]=result["sha256"]
            self.team.note(self.id,"edit","Updated "+target,operation=operation,path=target,sha256=result["sha256"])
            return result
        if name=="project_run":
            if args.get("render_seconds"):
                raise ValueError("Use the private playtest tools for rendering.")
            cwd=self.native.path(self.project,args["cwd"],directory=True)
            result=self.native.commands.enqueue_specialist(self.id,args["command"],cwd,args.get("timeout_seconds",300))
            if not result.get("already_queued"):
                self.team.note(self.id,"command","Queued a project command",job_id=result["job_id"])
            return result
        if name=="project_wait":
            result = self.team.wait_for_command(self.id,args["job_id"])
            self.waiting = True
            return result
        if name=="project_job":
            result=self.native.commands.get(self.id,args["job_id"],args["stop"])
            if not result["pending"]:
                self.team.note(self.id,"command",result["message"],job_id=result["job_id"],exit_code=result["exit_code"])
            return result
        raise ValueError("Unknown tool.")


def run_goal(team,job,stop):
    import agent
    config=json.loads((agent.HOME/"engine/runtime.json").read_text())["provider"]
    specialist=Specialist(team,job,stop)
    text=("You are a specialist in the Pocket Game Studio game development team. Your lead stays available to the player. "
          "Read team_context and the natural-language goal. Work through its criteria: plan a small test, observe, "
          "record evidence, change or file feedback, and verify. A tool request alone does not prove success. "
          "Use only the provided Studio tools for project files, commands, private saves, evidence and play. "
          "For reviewed unreleased native candidates start with team_play_start(candidate_content_id) using the exact approved hash in the goal. "
          "Candidate observations are separate from baseline play. For real-game QA, study the project's controls, use team_play_start/status/input/capture, visually inspect the returned frames, "
          "and attach exact evidence IDs to reproducible team_feedback findings. Never use player saves. "
          "For installed test suites, read team_context.device_checks before requesting another. Read team_device_result for the exact source and state; "
          "use team_device_preview for individual artifacts, including selected GIF frames. Distinguish sprite studies, headless logic and actual viewport proof. "
          "When a scripted route misses an objective, compare the script's target with the current level and try the player's route. "
          "Give the lead the command or device job ID and the revision so it can reproduce the finding. "
          "For an editor assignment that needs a rendered comparison, test your change with the available project checks, "
          "save the reversible working draft, and tell the lead which scene and behavior to compare after private staging. "
          "Record that rendered validation is pending until you have played the changed revision. "
          "Record uncertainty. For a pending project command, call project_wait with its ID, then end the round to release memory; Studio continues it. "
          "Editor roles can modify the working project; lead owns publication. Read each existing file before writing. "
          "End with team_finish when complete or blocked. An explicit blocker is preferable to a fabricated pass.\n"
          f"Role: {job['role']}. {ROLES.get(job['role'],'Use your assigned specialty.')}\nGoal:\n{job['goal']}\n"
          f"Prior work: {json.dumps(job['observations'][-16:])}. Prior round: {job['result']}")
    if job["steps"] > 1:
        results = team.studio.native.commands.recent_results(job["id"])
        if results:
            text += ("\nExisting command receipts, including work that finished while you were away. Inspect these results and "
                     "affected files before starting another action. Never repeat a write or command to recover context.\n" +
                     json.dumps(results))
    tools=list(specialist.tools.values())
    try:
        if config.get("auth")=="codex" and (ROOT/"codex").is_file():
            session=StudioCodex(config["model"],tools,specialist.call,specialist.track,job["id"],str(uuid4()))
            write=next((t for t in session.tools if t["name"]=="project_write"),None)
            if write:
                write["inputSchema"]["properties"]["encoding"]["enum"].append("generated_png")
                write["description"]+=" Copy a full-resolution Codex-generated PNG via encoding=generated_png and its exact output path."
            done=threading.Event()
            def cancel():
                while not done.wait(.25):
                    if stop.is_set() and hasattr(session,"adapter"):
                        session.adapter.request_cancel()
                        return
            watcher=threading.Thread(target=cancel,daemon=True)
            watcher.start()
            try:
                answer=session.prompt(text,lambda:None)
            finally:
                done.set()
                watcher.join(timeout=1)
        else:
            with runtime_tools(specialist) as connection:
                answer=agent.prompt(text,timeout=600,tools=connection,stop=stop)
        if specialist.yielded:
            return "queued","Resuming after device QA. Read the latest saved checkpoint and receipts."
        if specialist.finish:
            return specialist.finish
        progress=str(answer)[:5000]
        if specialist.waiting or team.studio.native.commands.pending(job["id"]):
            return "waiting", progress
        # An agent may end a turn while describing its next step. Re-enter
        # with durable observations. Stop charging when it cannot converge.
        if job["steps"]<4:
            return "queued",progress
        return "blocked","The specialist ended without a verified completion. "+progress
    except Exception:
        if specialist.yielded and not stop.is_set():
            return "queued","Checkpoint saved before the model stopped. Resume after device QA."
        if specialist.waiting and not stop.is_set():
            return "waiting", "The handoff was saved before the model stopped. Inspect the command receipt before continuing."
        raise
    finally:
        specialist.play.close()


@contextmanager
def runtime_tools(specialist):
    from server import Handler
    token=uuid4().hex+uuid4().hex
    class SpecialistHandler(Handler):
        def do_GET(self):
            self.reply(404,{"error":"No such resource."})
        def do_POST(self):
            if self.path != "/mcp":
                return self.reply(404,{"error":"No such resource."})
            if self.allowed():
                self.handle_tools()
        def log_message(self,*_):
            pass
    with ThreadingHTTPServer(("127.0.0.1",0),SpecialistHandler) as server:
        address=f"127.0.0.1:{server.server_port}"
        server.hosts={address}
        server.authorization=None
        server.tool_authorization=f"Bearer {token}".encode()
        server.tool_body_limit=1200000
        server.tool_list=list(specialist.tools.values())
        server.run_tool=specialist.call
        thread=threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        try:
            yield ({"name":"pocket_studio","type":"http","url":f"http://{address}/mcp","headers":[{"name":"Authorization","value":f"Bearer {token}"}]},set(specialist.tools))
        finally:
            server.shutdown()
            thread.join()
