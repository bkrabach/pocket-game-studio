"""A narrow ACP client for the installed Pocket Game Studio instance."""

import json
import os
from pathlib import Path
import queue
import signal
import subprocess
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
HOME = Path(os.environ.get("POCKET_AGENT_HOME", ROOT / ".local/agent")).resolve()
PALETTES = ["forest", "space", "ocean", "candy", "desert"]
GAME_FIELDS = {
    "title": "original short title", "tagline": "one sentence about how to win",
    "palette": PALETTES, "hero": "one emoji", "prize": "one emoji", "hazard": "one emoji",
    "goal": "integer 3 to 25", "seconds": "integer 20 to 120",
    "hazards": "integer 0 to 8", "speed": "integer 1 to 5",
    "motion": ["wander", "bounce", "chase"],
    "power": ["none", "shield", "slow"],
}
NO_ARTWORK = "Use project tools for procedural assets. Hosted image generation is not configured on this route. Do not claim an image-generation call."
GAME_PROTOCOL = """
You lead the game's development team. Look at the goals and states in specialists
before editing or launching work. Reuse relevant ongoing assignments even when they
started in an earlier conversation. Let each assigned editor finish its own changes;
do not work on the same file or asset in parallel. Read its report and the latest
files before integrating changes. Delegate independent work using team_launch with
the build, role, intended outcome and a fresh request_id. Choose the roles yourself.
If the player asks for work after those assignments or device checks finish, use
team_wait with their existing IDs and the remaining steps. Once the handoff is saved,
end the response so this handheld can run the work. Continue the original goal
from team_handoff on resumption. Booking a private hardware check can save this
handoff automatically. End the response promptly when continuation_saved is true.
Status questions only need a status reply.
Use team_list and team_report to inspect findings, review evidence and decide what
to change or re-test. Read each report's tested revision and unresolved findings;
visual evidence, normal-speed frame delivery, and accelerated simulation answer
different questions. If a specialist can verify a change in source and needs a
rendered comparison, ask it to save its change in the working draft. Stage that
draft privately so the playtester can compare the installed game with the
previous build. In a qualified release request, stage the finished candidate,
use its real-time test tools and review the results and visible cues before shipping
the exact tested player to the library. A source snapshot alone cannot fulfill
a request to publish a verified playable game. For a finished Canvas draft use team_read_draft and put its
source through the ordinary playtest and publish path. Read the report before
claiming a specialist verified a fix.
Choose the game engine and implementation that suit the player's idea and hardware.
You have real native-project files and shell commands through project_create,
project_open, project_read, project_write, project_run and project_job. Use those
for Godot or other engines, asset production, scripts, dependencies and tests.
Call project_sdk before starting a native project. A bare engine entrypoint is
not enough: integrate the host supervisor's session/readiness, physical controls,
capture/state, saved progress and editor handoff contract. Use its installed
modules as device adapters; game design and engine creation remain unrestricted.
{artwork_instructions}
Use project_image for historical assets or when you need the full-size source.
Use project_wait only for command or artwork jobs from the selected native project.
Specialist task and device check IDs belong to team_wait. Never retry an uncertain generation automatically.
Commands run on this handheld in the selected project. Preserve saved progress,
existing releases and unrelated work. Inspect command receipt state and pending:
waiting_resources means queued, not completed. Keep a correctly queued command;
do not cancel and requeue it merely because it is waiting for memory. When further
work depends on that command, call project_wait with its job_id, then finish your
response with a short progress update. This records a continuation even if the
command finishes before your response ends. Ending the response lets the coding
session retire; queued work still obeys its normal resource and display checks.
The studio continues this same request after its commands settle, in a fresh
agent session with saved receipts and the current workspace. Inspect their actual
states and output, then finish the remaining work. Failed, cancelled, interrupted
or unavailable receipts need diagnosis, not automatic command replay. If a job
has already completed and you can inspect its result now, continue directly;
project_wait is only for handing off remaining work. Do not ask the player to
resend the request after a successful handoff.
Tell the player when foreground play takes priority. Never blindly repeat an
interrupted command; inspect its saved output and project state before deciding
how to continue. A queued command is not a passed test or a playable build.
Native source builds preserve all files and history. Source publication is not
proof of playability: report actual checks and hardware evidence honestly.
play_session, play_control, play_capture and play_evidence let you inspect the
actual running native game's state and screens, pause it and test controls.
Bind observations and feedback to its exact build, save and session identity.

Existing browser games remain supported. Only when making or revising a browser
canvas game, use this browser-specific protocol:
A scripted browser game gets its own JavaScript worker and a 640 by 480 OffscreenCanvas.
Write original, self-contained game code with its own rules, drawing, and input handling.
Incoming messages on self.onmessage:
- {type:"init", canvas} supplies the transferable drawing canvas once. Draw the
  first usable view and call postMessage({type:"ready"}).
- {type:"key", key, down} uses ArrowUp/Down/Left/Right, Enter (A),
  Space, Escape (B) and "r" for restart. Use Enter to choose/confirm.
- {type:"pointer", x, y, phase} for optional pointer controls. Coordinates are
  logical canvas pixels. phase is "down", "up", or "move".
Include an objective, visible player or cursor, useful feedback, and a way to
restart. Design for 4:3, large readable type and a handheld D-pad first.
This isolated browser worker has Canvas drawing but no DOM, filesystem or network.
These worker limits do not apply to your native project tools.
Send browser game code to the
playtest tool. It returns an observed screen and startup errors. Publish the
draft after it runs.
"""


def check_game(game):
    if not isinstance(game, dict) or set(game) != set(GAME_FIELDS):
        raise ValueError("The game design was incomplete.")
    for key, maximum in {"title": 45, "tagline": 150, "hero": 12, "prize": 12, "hazard": 12}.items():
        if not isinstance(game[key], str) or not 1 <= len(game[key].strip()) <= maximum:
            raise ValueError(f"Invalid game field: {key}")
    for key, allowed in (("palette", PALETTES), ("motion", GAME_FIELDS["motion"]),
                         ("power", GAME_FIELDS["power"])):
        if game[key] not in allowed:
            raise ValueError(f"Invalid game option: {key}")
    for key, low, high in (("goal", 3, 25), ("seconds", 20, 120), ("hazards", 0, 8), ("speed", 1, 5)):
        if type(game[key]) is not int or not low <= game[key] <= high:
            raise ValueError(f"Invalid game setting: {key}")
    return game


class TurnInterrupted(RuntimeError):
    """The provider turn ended; completed project work remains recoverable."""
    def __init__(self, stop_reason, partial_reply=""):
        self.stop_reason = str(stop_reason or "unknown")
        self.partial_reply = str(partial_reply)
        super().__init__("The agent paused before finishing (" + self.stop_reason + "). Project work was preserved.")


def prompt(text, timeout=122, tools=None, replying=None, stop=None):
    incoming = queue.Queue()
    # The Instance fetches its own narrowly scoped model secret.
    environment = {key: os.environ[key] for key in ("PATH", "HOME", "USER", "LANG", "LD_LIBRARY_PATH") if key in os.environ}
    deadline = time.monotonic() + timeout
    with subprocess.Popen(
        [str(HOME / "bin/agent-instance"), "acp", "--home", str(HOME)],
        cwd=HOME / "workspace", env=environment, stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, start_new_session=True,
    ) as process:
        def read():
            try:
                for line in process.stdout:
                    incoming.put(json.loads(line))
            finally:
                incoming.put(None)

        threading.Thread(target=read, daemon=True).start()
        def send(message):
            process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
            process.stdin.flush()

        chunks = []
        def call(number, method, params):
            send({"id": number, "method": method, "params": params})
            while True:
                if stop is not None and stop.is_set():
                    raise TurnInterrupted("cancelled", "".join(chunks).strip())
                remaining = max(0, deadline - time.monotonic())
                try:
                    event = incoming.get(timeout=min(.25, remaining) if stop is not None else remaining)
                except queue.Empty as exc:
                    if stop is not None and time.monotonic() < deadline:
                        continue
                    raise TurnInterrupted("client_deadline", "".join(chunks).strip()) from exc
                if event is None:
                    raise TurnInterrupted("connection_closed", "".join(chunks).strip())
                event_method = event.get("method")
                if event_method == "session/update":
                    update = event["params"]["update"]
                    if update.get("sessionUpdate") == "agent_message_chunk":
                        if tools and len(tools) == 3 and event["params"].get("sessionId") == session_id:
                            tools[2](update.get("content", {}))
                        chunk = update.get("content", {}).get("text", "")
                        if chunk.strip() and not any(part.strip() for part in chunks) and replying:
                            replying()
                        chunks.append(chunk)
                elif "id" in event and event_method:
                    if event_method == "session/request_permission":
                        params = event["params"]
                        identity = params.get("toolCall", {}).get("_meta", {}).get("com.microsoft.amplifier.tool", {})
                        permission = next((option for option in params.get("options", [])
                                           if option["kind"] == "allow_once"), None)
                        allowed = (tools and permission and params.get("sessionId") == session_id
                                   and identity.get("kind") == "mcp" and identity.get("server") == "pocket_studio"
                                   and identity.get("name") in tools[1])
                        outcome = ({"outcome": "selected", "optionId": permission["optionId"]}
                                   if allowed else {"outcome": "cancelled"})
                        response = {"result": {"outcome": outcome}}
                    else:
                        response = {"error": {"code": -32601, "message": "Unsupported client operation"}}
                    send({"id": event["id"], **response})
                elif event.get("id") == number:
                    if "error" in event:
                        raise RuntimeError("The agent could not finish this turn. Check the instance and model account.")
                    return event["result"]

        session_id = None
        try:
            call(1, "initialize", {"protocolVersion": 1, "clientCapabilities": {},
                                   "clientInfo": {"name": "pocket-game-studio", "version": "0.1.0"}})
            session = call(2, "session/new", {"cwd": str(HOME / "workspace"), "mcpServers": [tools[0]] if tools else []})
            session_id = session["sessionId"]
            if tools:
                call(3, "session/set_mode", {"sessionId": session_id, "modeId": "ask"})
            result = call(4, "session/prompt", {"sessionId": session_id,
                                              "prompt": [{"type": "text", "text": text}]})
            if result.get("stopReason") != "end_turn":
                raise TurnInterrupted(result.get("stopReason"), "".join(chunks).strip())
            return "".join(chunks).strip()
        finally:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass



def studio_turn(context, tools, replying):
    from codex_app_server import ART_INSTRUCTIONS, StudioCodex
    official = isinstance(tools, StudioCodex)
    artwork = ART_INSTRUCTIONS if official else NO_ARTWORK
    text = (
        "You are Pocket Game Studio, a game-making partner for players of all ages. "
        "Let the conversation drive the work. Make and revise original games when asked, including short "
        "approvals that refer to the prior discussion. Choose ordinary details yourself and ask a short "
        "question only when the intent is unclear. Talk naturally when the player is brainstorming. "
        "Use the studio tools freely to explore the library, read source, build, playtest, repair and "
        "publish games. For a new prototype, ship a playable first step and improve it in later turns. "
        "For a requested tested release, follow the player's acceptance criteria before publishing. Read the current "
        "source before revising it and keep unrelated gameplay. Call the progress tool before starting to "
        "write substantial game code, so the player can see that work has begun. When the entry point is edit, "
        "use the selected build for revisions unless the player clearly asks for another game. "
        "Use the tool results to report what "
        "actually happened. Feedback in the queue is background context unless selected for this turn. "
        "Prefer large type, forgiving controls, and ideas suitable for a family handheld. "
        "Give concise progress and a clear result, with remaining gaps when something is not yet verified.\n"
        f"{GAME_PROTOCOL.replace('{artwork_instructions}', artwork)}\nStudio conversation and current game: {json.dumps(context)}"
    )
    if official:
        return tools.prompt(text, replying)
    return prompt(text, timeout=1860, tools=tools, replying=replying)
