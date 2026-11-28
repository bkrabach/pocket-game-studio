# Creation and play

Draft for owner review. The experience owner provides the player-facing behavior on the handheld and connected clients. The [vision](../docs/VISION.md) supplies the intended outcome.

## Promises

1. A player can create and revise games using voice or text. Recording appears where a submitted utterance has a defined destination and visible follow-through. Full messages are readable. A short reply such as “do it” refers to the existing proposal and chosen game.
2. The conversation retains the game's direction and priorities. Feedback can become a correction, an experiment or future work. Changing priority preserves useful unfinished work and exposes consequential tradeoffs. The maker explains what it is doing, what is waiting and what became playable.
3. My games supports recognizable tiles, rename, archive and restore, a new game, continuing saved progress, and resuming development. Archive preserves source, history and saves. Save deletion names the selected save and requires deliberate confirmation. The update and rollback behavior is governed by [Projects and releases](projects-and-releases.md).
4. Every ordinary action is reachable with controller navigation and has visible focus on entry. Touch and controller select the same actions. Prompts match the configured controls. Players can choose presets and customize supported device inputs. System volume and escape behavior follow [Game host](game-host.md).
5. In dual-screen play, the game may use both displays. Opening the maker gives the lower screen to creation and feedback, with clear pause and input ownership. In single-screen play, the top-screen game includes all required HUD, map and menus, and the lower screen can host the maker. The game remains usable on a future one-display host through its own menus.
6. Technical setup and potentially disruptive management actions sit behind the hardware-launched menu, with deliberate navigation. Ordinary play foregrounds the game. This placement makes disruptive actions deliberate. Family permissions require the explicit policy recorded in [review decisions](../docs/review.md).
7. A player can send voice or typed feedback with a screenshot, clip or state capture during play. The experience reports what was attached and associates it with the observed session. Missing captures are visible. Remote and local feedback follow the same selected project.

## Check

A new player creates a game by voice, reads a long response, switches to typing, accepts a proposal, plays, leaves feedback, changes a priority and resumes the same save after an update. Repeat with controller-only and touch-only navigation. Open the maker during dual-screen play, then use single-screen play and reach the map, pause and exit without the second display. Verify cancellation, recording failure and an unavailable agent leave a usable screen.

## Left open

Visual theme, labels beyond the named concepts, and precise menu layout remain experience design choices. Family identity, sharing policy and cross-device multiplayer are decisions in the review record. A specific game's control mapping is game design, subject to accessible remapping and truthful prompts.
