# Game host and observation

Draft for owner review. The host owner provides lifecycle, controls, audio, displays and observation. An engine adapter integrates those facilities with a game. The maker and playtester consume the same capabilities as the player-facing experience.

## Promises

1. Native games are free to choose an engine while meeting the host connection. The current connection is the version 1 local request/response protocol described by [native_sdk.py](../studio/native_sdk.py). Requests carry a request identity and current session identity. Status exposes project, immutable build, save, readiness, input owner, pause state, supported capabilities and real display surfaces. Operations include status, input, pause, resume, capture, screen mode, editor handoff and stop. Unsupported actions return a useful failure.
2. Process creation, simulation readiness and a displayed playable frame are distinct. The loading experience remains until presentation is ready. Every capture and mutation targets the current launch generation. An old session cannot manipulate its replacement.
3. Controls have one active owner. Opening the maker pauses gameplay and releases gameplay input before transferring ownership. Closing it resumes only a pause the maker owns. Continue admits a held movement direction immediately while consuming its confirmation action until released. Wake gestures and menu activation cannot leak into shots, jumps or unintended system actions. A documented hardware menu action provides pause, return to the maker and deliberate exit. Start or Select must not terminate a game accidentally. In dual-screen mode, the pause menu occupies the lower screen while the upper game view remains frozen.
4. Hardware volume works during games and maker use. Audio readiness and mixer work cannot block the render/input loop. Unattended tests are muted unless sound itself is being assessed. Returning from a test preserves the user's volume settings.
5. Display protection covers ordinary idle, lid closure, game failure and remote work. Ordinary remote activity cannot wake the physical panels. An explicit local display-inspection lease may wake them for at most 60 seconds with the lid open; the deadline cannot be extended by retries. Expiry or owner-process exit blanks them automatically. A bounded protected test can also render while they are dark. Physical takeover ends or yields the private test. If lid closure suspends networking, queued work checkpoints and reports that limitation when connectivity returns.
6. The agent can observe actual supported screens, game state and events, drive controls, and pause beyond the game's own pause menu. A literal freeze must prevent time catch-up from advancing gameplay when released. Captures identify build, save, session, source surface, capture time and age. A sprite sheet, engine viewport, compositor frame and physical-panel observation retain their distinct meanings.
7. Games declare their tested screen modes and performance target. Background creation yields enough resources to preserve foreground play. A game that fails its foreground target causes workload reduction or a visible queue, rather than a misleading claim that play and building are both healthy.

## Check

Cold-launch from My games, continue while holding a direction, open and close the maker, pause for a minute, adjust volume, idle, wake, switch screen modes and exit. Inspect both game state and visible controls. Attempt a capture with an old session ID and verify refusal. During protected QA, exercise physical takeover. Measure real-time frame delivery during a representative background build.

## Left open

Engine implementation, rendering resolution and artistic effects are game choices within their declared budget. Godot is the current a game engine. Desktop and other handheld support need their own device qualification.
