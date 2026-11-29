# Anbernic preview qualification

Checked on stock ARM64 Buildroot 2024.02 firmware on an Anbernic RG DS Plus, November 28, 2026. This is an application-install qualification on an existing device, not a factory-reset firmware test.

## Verified

- Created a new, isolated ext4 studio volume on the game card without formatting or modifying existing games. Downloaded and checksum-verified official Node, the complete Codex package and Constellation adapter releases on the handheld.
- Ran the studio and its maker tools as the dedicated application account. Repeated first-run setup in an empty profile through the native settings flow. The owner completed official device authorization on a separate device, live model discovery returned selectable models, and the native picker saved the chosen model. No API credential was used.
- Through regular chat, generated an original Canvas game, tested it, inspected it, revised its controls, tested win/loss/restart behavior and published it to the new local library. All model-client, tool, build and game-test execution happened on the handheld. A development computer submitted the request and observed results; it did not build or serve the game. Internet access to the subscription service remains necessary.
- Captured and inspected both native studio screens for home, My games and agent settings under a bounded rendering lease with both backlights off.
- Launched the published game through the native My games path. The browser and game frame remained running, and the lower-screen menu opened. A subsequent explicit visible inspection captured gameplay on the upper screen and the menu on the lower screen. Input through the normal browser input bridge moved the player left and right and collected objects. Initial blank captures with outputs off were discarded. The owner subsequently completed the physical checks described below.
- Verified visible-inspection expiry and requesting-process exit both automatically blanked the physical displays.
- Started and stopped the new public display guardian independently; both outputs stayed off, both backlights were zero, and no protection error was reported. Restored the existing installation's guardian afterward.
- Rebooted the full operating system. The studio started automatically, three library inventories and all original save hashes matched their pre-reboot records, and the newly authorized subscription still returned the saved model in its live list.
- Launched the freshly generated game after reboot, captured both screens, exercised movement through the normal game input bridge and opened the lower-screen menu, muted.
- Ran the packaged two-screen installer and reinstallation path. Its completion button was activated programmatically, not counted as a physical-control test. Verified that updating an immutable application release retires its old display guardian before activating the next one.
- Verified native workspace command execution and file write/read through the newly signed-in agent. The installer now retains the complete official Codex package, including its workspace helpers and third-party notices.
- Rechecked the original installation: all saved-file hashes and the complete build records matched their pre-install backups; its database integrity check passed.
- On November 28, 2026, the owner confirmed that A/start, D-pad movement, Start/Resume, the lower-screen Resume touch tap, Select, and Volume Down/Up all worked as expected on the updated installation. This is an owner-reported hands-on pass, separate from automated input-bridge checks; no additional mixer telemetry is claimed for that manual run.
- Passed 150 automated tests, including touchscreen event handling, feedback routing, volume handling, display protection, installer cache checks and account-group preservation.

## Installer acceptance

The requested installer checks are complete for the tested Anbernic RG DS Plus configuration: fresh login, standalone game creation and playback, full reboot and automatic startup, preservation of games and saves, and physical buttons/touch/volume. The earlier timed window with no physical input remains uncounted; the subsequent owner-confirmed test closes that check.

## Scope limits

Broader firmware, hardware, engine and account combinations remain outside this preview's verified scope. The installer does not bundle a native game engine; Canvas is the qualified standalone build path. Native engine installation and export requirements remain project-specific.

## Issues found and corrected

- Renamed a display helper that shadowed a Python standard-library module.
- Replaced individually selected Codex executables with the complete official package, and checked executable access as the application user.
- Moved disposable browser profiles to temporary memory when space permits, reducing observed startup time from roughly ten seconds on the card to roughly two seconds. Games and saves remain persistent.
- Bound updates to the selected card image and retired the exact recorded display-service release during application switches.
- Gave the first-run provider button controller focus, and versioned installer source directories so updates do not retain obsolete helper files in the new package.
