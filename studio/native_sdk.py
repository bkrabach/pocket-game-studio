"""Native host integration contract, independent of any particular game engine."""

import os
from pathlib import Path
import shutil


MODULES = ("session_bridge.py", "native_host.py", "frame_capture.py", "godot/host_pause.gd", "godot/viewport_capture.gd")
HANDHELD_MODULES = ("controls.py", "panel_touch.py", "input_ownership.py", "screen_protection.py", "screen_guardian_client.py",
                    "screen_hardware.py", "event_clock.py", "system_volume.py", "stock_volume.py",
                    "audio_ready.py", "engine_freeze.py", "native_capture.py", "native_frames.py", "renderer_frames.py",
                    "sdl.py", "desktop_ui.py", "maker_panel.py", "native_session.py", "browser_panel.py", "launch_context.py")


def command_tools():
    """Report executables the current Studio process can actually launch."""
    names = ("rg", "grep", "find", "python3", "git", "node", "ffmpeg", "convert")
    return {name: shutil.which(name) for name in names}


def authoring_engines():
    """Discover the project editor separately from each build's exported player."""
    default = "/mnt/sdcard/.pocket-game-studio/godot/godot"
    binary = os.environ.get("POCKET_GODOT_EDITOR") or (default if Path(default).is_file() else shutil.which("godot"))
    if not binary or not Path(binary).is_file() or not os.access(binary, os.X_OK):
        return {}
    return {"godot": {"executable": str(Path(binary).resolve()),
                      "test_args": ["--headless", "--audio-driver", "Dummy", "--path", ".", "--script", "res://<test>.gd"],
                      "usage": "Run the project test from its working folder with isolated save paths. An installed game's export binary can reject --path."}}


def read(module="", root=None):
    root = Path(root or os.environ.get("POCKET_NATIVE_SDK_ROOT", "/var/lib/pocket-game-studio/app/native-sdk"))
    handheld = Path(os.environ.get("POCKET_HANDHELD_MODULES", root.parent / "handheld"))
    paths = {name: root / name for name in MODULES}
    paths.update({"handheld/" + name: handheld / name for name in HANDHELD_MODULES})
    available = [name for name, path in paths.items() if path.is_file()]
    if module:
        if module not in available:
            raise ValueError("Choose an installed native host module from project_sdk's inventory.")
        return {"module": module, "source": paths[module].read_text(), "path": str(paths[module])}
    return {
        "status": "available" if any(name in available for name in MODULES) else "host_modules_not_installed",
        "modules": available, "module_root": str(root), "handheld_module_root": str(handheld),
        "authoring_engines": authoring_engines(), "command_tools": command_tools(),
        "imports": "At runtime prepend os.environ['POCKET_NATIVE_SDK_ROOT'] and "
                   "os.environ['POCKET_HANDHELD_MODULES'] to sys.path, then import the installed helpers. "
                   "For example: from session_bridge import PlaySession; from native_capture import capture_runner. "
                   "Pass capture_runner=capture_runner when constructing PlaySession so unprivileged capture "
                   "uses the configured broker. Capture may be unavailable while physical displays are Off; "
                   "report the failure or supply actual renderer frames, never an empty success.",
        "instruction": "Choose any engine and game design. Read the available host modules before creating a native "
                       "entrypoint. A bare Godot/custom engine process does not implement the studio play-session contract. "
                       "Supply a supervisor/adapter so readiness, controls, captures, pause and editor handoff work. "
                       "These are device integration helpers, not game templates.",
        "environment": {
            "POCKET_PROJECT_ID": "Exact project UUID supplied by Studio",
            "POCKET_BUILD_ID": "Exact immutable library version supplied by Studio",
            "POCKET_BUILD_CONTENT_ID": "Hash of stored project files and release launch metadata; external host engine binaries are separate dependencies",
            "POCKET_ENGINE": "Engine label frozen in this release's launch configuration",
            "POCKET_SAVE_HOME": "Stable per-project save directory; never place player saves inside an immutable run",
            "POCKET_LAUNCH_ID": "One native launch generation; never reuse for a different build",
            "POCKET_PLAY_SOCKET": "/var/lib/pocket-game-studio/run/play-session.sock by default; deployment may override",
            "POCKET_CAPTURE_ROOT": "Configured evidence storage on SD; do not fill the small system partition",
            "POCKET_NATIVE_SDK_ROOT": "Installed reusable supervisor module directory",
            "POCKET_HANDHELD_MODULES": "Installed controls, display protection, capture and audio helper directory",
            "POCKET_CAPTURE_SOCKET": "Optional fixed-operation capture broker; capture helper uses this when configured",
            "POCKET_PARENT_STUDIO": "1 means existing frontend can receive editor ownership; 0 needs an attach child",
            "POCKET_PARENT_STUDIO_PID": "When present, verify actual process identity and recover if that frontend exits",
            "POCKET_RENDER_LEASE_ID/PID/BIRTH/EXPIRES": "Only project_run(render_seconds=...) exports a confirmed guardian grant. DisplayProtection compares its exact identity and monotonic deadline with current guardian status; environment alone never permits rendering.",
        },
        "session_protocol": {
            "transport": "Unix stream socket, one JSON request and response per line, protocol=1",
            "request": {"protocol": 1, "id": "request UUID", "action": "status", "session_id": None, "arguments": {}},
            "success": {"protocol": 1, "id": "same request UUID", "ok": True, "result": "result object"},
            "error": {"protocol": 1, "id": "same request UUID", "ok": False,
                      "error": {"code": "stable code", "message": "plain-language explanation"}},
            "identity": "Generate a new session_id each launch; every mutation/capture rejects another session_id",
            "status": ["session_id", "project_id", "build_id", "save_id", "running", "ready", "capabilities", "state",
                       "state_captured_at", "screen_mode", "paused", "editor_open", "input_owner", "surfaces", "display_topology"],
            "actions": ["status", "capture", "pause", "resume", "input", "screen_mode", "stop", "editor/open", "editor/close"],
        },
        "requirements": [
            "Optional godot/host_pause.gd and godot/viewport_capture.gd are reusable engine-side adapters, not a game "
            "template. Copy their exact source into the project's own immutable build, or implement equivalent behavior "
            "for any engine. Read the source to wire the game reference, clear_host_inputs/capture_state hooks and UDP "
            "reply callback. The tested adapters retain GAME_HOST_CONTROL_PORT/GAME_HOST_GENERATION/GAME_STATE_PORT "
            "and GAME_CAPTURE_* environment names for compatibility; these names carry this launch's ports, exact "
            "identity and configured capture root, not a required game genre or project name. NativeFrames and "
            "EngineFreeze implement the corresponding Python-side protocol. Creating the nodes alone is not readiness, "
            "host pause or capture qualification; exercise their acknowledgements and inspect actual rendered output.",
            "Signal ready only after an actual game state/render is available; process creation is not readiness.",
            "Keep simulation_ready distinct from presentation_ready. A headless heartbeat does not prove a rendered frame. "
            "When a session reports explicit ready=false the frontend must retain its loading view.",
            "On the handheld use the shared physical GameInputs/PanelTouch and display guardian integration. Synthetic input, model work, "
            "HTTP timestamps and ordinary remote launches never authorize waking LCDs.",
            "Confirm GameInputs.volume.wait_ready() before starting audible engine playback. On editor return, "
            "use AudioReady on a worker and keep the engine frozen until the new audio owner is confirmed; "
            "never block the input/render thread waiting for mixer commands.",
            "Editor open deliberately pauses the engine, releases raw inputs, then acknowledges input_owner=editor. "
            "Editor close reclaims inputs and resumes only a pause originally owned by the editor.",
            "For a literal process freeze, coordinate an engine logical-pause acknowledgement before SIGSTOP. "
            "After SIGCONT, leave the game logically paused through recovered catch-up ticks, then acknowledge "
            "resume from the engine's end-of-process boundary. Raw SIGSTOP/SIGCONT alone can advance gameplay "
            "by the stopped interval. Idle/lid dark pauses ordinary gameplay; waking consumes its first gesture "
            "and leaves resuming explicit. Only a separately bounded offscreen QA render lease bypasses idle pause.",
            "Report actual player/room/combat/menu state and meaningful events so screenshots have context. "
            "Capture each declared surface with original timestamps and exact build/save/session identity. "
            "PlaySession supports surface_kinds=('top',) and display_topology='single_window' for a portable one-display "
            "engine. NativeFrames(screen=None) returns only its genuine engine viewport; never fabricate a second panel. "
            "Desktop UI uses desktop_ui helpers and the ordinary OS mixer/power policy, not handheld device brokers. "
            "Desktop window/activate is generation-bound and rejected while maker/host pause owns input. "
            "Portable rendering and lifecycle have local macOS qualification; Linux desktop and actual focused input "
            "remain separate acceptance. Windows process supervision and desktop microphone capture are not implemented by these helpers.",
            "NativeFrames can pair a genuine engine_viewport PNG with an on-demand host_renderer frame from "
            "Screen.request_capture. Read back on the render thread, encode on a worker, and retain each source's "
            "original timestamps and clock domain. Renderer images are not proof of physical-panel presentation. "
            "Capture before the process freeze while the game is logically paused; later editor feedback may reuse "
            "only that actual retained receipt, explicitly marked reused with its age. Never wake or SIGCONT just "
            "to obtain an image. A missing frame, expired deadline or absent render permission is unavailable, not success.",
            "Keep saves compatible or migrate them explicitly; keep all existing immutable versions and their history.",
            "Use project_configure to change the working engine or launch arguments, then publish a new build. "
            "Each release retains its own launch configuration; project_open reads the current workspace without reverting it. "
            "Older migrated builds disclose legacy_project_configuration because their original arguments were not recorded.",
            "Preserve Godot runtime import artifacts or publish an exported pack; missing .godot/imported assets can break a raw-project launch.",
            "Run heavy imports/builds through project_run's resource queue. Do not launch parallel imports through an independent helper.",
            "For real GPU testing without illuminating the panels, use project_run's optional render_seconds (maximum 120). "
            "It waits until no foreground game is running and both displays are protected Off, owns a nonrenewing guardian "
            "grant, and stops its command tree on expiry, physical takeover or measured memory pressure. Test saves, session "
            "socket and captures are isolated under that durable job. Read POCKET_SAVE_HOME/POCKET_PLAY_SOCKET/POCKET_CAPTURE_ROOT "
            "from the supplied environment; do not redirect tests into a player's save. Direct Linux engines also receive "
            "job-local XDG_DATA_HOME/CONFIG_HOME/CACHE_HOME; a game's own fixed save paths remain its responsibility. "
            "Render tests require 384+160 MiB initial headroom, keep 180 MiB available while running and bound the measured "
            "command tree to 420 MiB. Inspect generated preview images with project_image before publishing; it reports "
            "exact editable-file provenance, not verified engine or panel capture. A successful exit still needs actual "
            "frame/state inspection; a lease or headless test is not graphical qualification.",
        ],
        "asset_capabilities": {
            "workspace_files_commands": "Available: create/modify procedural, drawn, scripted, downloaded or compiled assets using project tools.",
            "dedicated_image_generation": "Not exposed by this SDK. Do not claim a provider image-generation call unless an installed tool and credential route have actually been discovered and tested.",
        },
        "hardware_notes": [
            "Qualify renderers on the actual target GPU. Inspect complete scenes with multiple textures, "
            "materials and UI layers; a successful startup or single primitive does not establish visual correctness."
        ],
    }
