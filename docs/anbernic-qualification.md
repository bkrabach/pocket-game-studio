# Anbernic preview qualification

Checked on stock ARM64 Buildroot 2024.02 firmware on an Anbernic RG DS Plus, November 28, 2026. This is an application-install qualification on an existing device, not a factory-reset firmware test.

## Verified

- Created a new, isolated ext4 studio volume on the game card without formatting or modifying existing games. Downloaded and checksum-verified official Node, Codex, Codex code-mode host and Constellation adapter releases on the handheld.
- Ran the studio and its maker tools as the dedicated application account. Used a separate profile containing an existing device subscription login; no API credential was copied. The interactive first-time authorization flow still needs a separate fresh-account walkthrough.
- Through regular chat, generated an original Canvas game, tested it, inspected it, revised its controls, tested win/loss/restart behavior and published it to the new local library. All model-client, tool, build and game-test execution happened on the handheld. A development computer submitted the request and observed results; it did not build or serve the game. Internet access to the subscription service remains necessary.
- Captured and inspected both native studio screens for home, My games and agent settings under a bounded rendering lease with both backlights off.
- Launched the published game through the native My games path. The browser and game frame remained running, and the lower-screen menu opened. A subsequent explicit visible inspection captured gameplay on the upper screen and the menu on the lower screen. Input through the normal browser input bridge moved the player left and right and collected objects. Initial blank captures with outputs off were discarded. Physical button/touch verification of this new installation remains separate.
- Verified visible-inspection expiry and requesting-process exit both automatically blanked the physical displays.
- Started and stopped the new public display guardian independently; both outputs stayed off, both backlights were zero, and no protection error was reported. Restored the existing installation's guardian afterward.
- Stopped and restarted the new studio service. Its library and configured subscription remained available.
- Rechecked the original installation: all saved-file hashes and the complete build records matched their pre-install backups; its database integrity check passed.
- Passed 143 automated tests, including touchscreen event handling, feedback routing, volume handling, display protection, installer cache checks and account-group preservation.

## Remaining qualification

Complete physical controls and touch checks, walk through first-time device authorization from the installer UI, and test a full OS reboot. Broader firmware, hardware, engine and account combinations remain outside this preview's verified scope. The installer does not bundle a native game engine; Canvas is the qualified standalone build path. Native engine installation and export requirements remain project-specific.
