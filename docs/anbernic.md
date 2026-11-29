# Install on Anbernic RG DS Plus

This installer targets the ARM64 **stock Linux / Buildroot 2024.02** firmware with Python 3.11, SDL2, Pillow 10+, Chromium, PulseAudio and the two 1024×768 displays. It checks those dependencies before installation. Other models, Android firmware and replacement firmware are not qualified.

## Prepare the handheld

Connect the handheld to Wi-Fi with internet access and external power. Leave the lid open during installation. In the stock settings, turn **Auto Lock off** so firmware sleep does not interrupt background builds. Pocket Game Studio supplies its own display-only idle protection: the screens turn off while work continues. Closing the lid may still suspend the stock OS.

The game card needs **at least 3 GiB free** for the default installation: a 2 GiB studio volume and a 1 GiB reserve. The installer creates `.pocket-game-studio/studio.ext4` on that card. The ext4 volume provides the permissions and symlinks required by development tools, even on a FAT32 card. It does not format the card or remove games to make space.

## Install from Apps

1. Download **pocket-game-studio-anbernic.zip** and its checksum from the [release page](https://github.com/bkrabach/pocket-game-studio/releases).
2. Extract the ZIP into the card’s `Roms/APPS` directory. Keep the included `pocket-game-studio-…` source folder next to `Install Pocket Game Studio.sh`.
3. On the handheld, open **Install Pocket Game Studio** from Apps. The installer displays progress. Preparing the card volume can take several minutes.
4. When installation completes, press **A** to open the studio. Future launches use **Pocket Game Studio** in Apps.
5. Open the menu with **Start**, select **Agent settings**, connect **Codex subscription**, and follow the official sign-in instructions. A phone can complete device authorization; a Mac is not required.
6. Choose a model from the signed-in account’s live list. Start **Make a game**, type an idea and send it.

The installer downloads checksum-verified official releases of Node.js, the complete Codex CLI package (including workspace-command and code-mode helpers) and the shared Constellation adapter. These tools run on the handheld. Subscription inference still needs internet access. No account or API credential is included in the download.

## Two-screen controls

The upper screen presents the game; the lower screen hosts the studio, library, conversation, keyboard and menus. D-pad moves focus and **A** activates the selected control. Touch works on the lower screen. **Start** opens the menu; **Select** shows or hides the builder during supported play. Native games implement their own gameplay controls and the host integration contract.

The library supports separate games, version browsing, rename, archive/restore and source history. Native project saves remain outside immutable builds. Voice capture is available only when transcription is explicitly configured; the default subscription setup supports typed conversation and does not silently select API billing.

## Updates, isolation and recovery

Re-run the installer from a newer source package after leaving play and finishing maker/team work. The installer refuses an update with active work. Application releases are separate from the library, credentials and saves. The current release changes only after source and dependency checks.

An existing Pocket Arcade installation is left separate. Its games are not imported, renamed or deleted by this installer. A running predecessor display guardian can be shared to avoid competing display owners. Private game migration is a separate operation, not part of a clean installation.

Downloaded archives are reclaimed after successful installation; installed binaries have checksum receipts. The default studio volume is fixed in size. Monitor free space, export wanted history and avoid large engine imports when the volume is nearly full. This installer does not automatically resize the image or remove older games.

A failed dependency download can be retried. If power fails while the initial image is being created, the installer reports the incomplete image rather than formatting an uncertain file. Preserve it for diagnosis or remove only that incomplete installation file before retrying. Errors are recorded in `install-result.txt` inside the included source folder.

Before manual recovery, stop maker work and make a consistent backup of the complete studio volume. Keep account data private. Removing the launcher alone does not remove games or uninstall the boot service.

## Developer entry points

The source entry point is `python3 anbernic/install.py`, run as root by the stock Apps launcher. `--card` selects a mounted game card with `Roms/APPS`; `--size-mib` accepts 1536–3584 MiB for a new volume. It never resizes an existing image. The mounted installation lives at `/mnt/pocket-game-studio`; the studio service binds to loopback port 17672. It uses the dedicated `pgstudio` account for maker tools and native UI. The display guardian alone owns privileged display and stock-volume operations.

The small boot hook mounts the studio image and starts services. It does not configure SSH, Tailscale, Slack or remote network access. Standard model-service authentication remains with the official client.

### Remote visual inspection

For an explicit local visual test, run `python3 anbernic/display_check.py --seconds 30 -- <inspection-command>` from the installed source as the studio account. The guardian wakes both screens only with the lid open and no competing display owner. It blanks them at the fixed deadline or if the requesting process exits; a retry does not extend the lease. Physical activity gives control back to the player. Ordinary builds and remote traffic never wake the screens. Existing predecessor guardians may need a coordinated replacement before they support this operation; never run two guardians against the same displays. This cannot wake an OS suspended by a closed lid.

Each installer ZIP uses its own content-versioned source folder, so extracting an update does not mix obsolete helper files with the new installer. Once an installation succeeds, older installer source folders may be removed from Apps; the installed studio volume and its data are separate.
