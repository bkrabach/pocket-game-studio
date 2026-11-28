# Install the development preview

The installer supports a user-owned macOS or Linux installation with Python 3.11+ and venv. It has no firmware or boot-service setup. Windows and a fresh Anbernic firmware installation are not qualified installation targets for this preview.

## Install and open

Clone this repository and run `python3 install.py`. The default application directory is `$HOME/.local/share/pocket-game-studio`. For another location, pass `--prefix /path/to/your/studio`. Choose a filesystem that supports ordinary Unix permissions and symlinks, with room for the application and future game assets. Avoid putting a studio on a nearly full system partition.

The installer creates an isolated Python environment, installs Pillow and downloads the official Constellation adapter from its versioned release. It verifies the adapter's published SHA-256 before activation. For a pre-downloaded adapter use `--adapter-file /path/to/codex-app-server-adapter.pyz`. Python dependencies still require network access or an available pip cache.

```sh
"$HOME/.local/share/pocket-game-studio/bin/pgs" doctor
"$HOME/.local/share/pocket-game-studio/bin/pgs" start
```

Open **http://127.0.0.1:8765**. `pgs start --port 8766` selects another port. The server binds to loopback. It remains in the foreground until Ctrl+C. The controls playground and existing library can be opened before account setup.

## Connect the maker

Install the official Codex CLI using its supported instructions and put `codex` on PATH. One supported installation method is `npm install -g @openai/codex`. Pocket Game Studio uses a dedicated Codex profile. Its login is performed by the official CLI. [Official Codex installation](https://github.com/openai/codex#installing-and-running-codex)

```sh
"$HOME/.local/share/pocket-game-studio/bin/pgs" login
"$HOME/.local/share/pocket-game-studio/bin/pgs" models
"$HOME/.local/share/pocket-game-studio/bin/pgs" configure --model EXACT_ID_FROM_THE_LIST
```

Choose an exact ID returned by live discovery. Empty or failed discovery reports an error and can be retried with `pgs models`. Configuration checks the live list again. Discovery does not substitute bundled choices. Finish or stop active work before changing accounts or configuring a different model, then restart the studio.

The initial CLI setup uses the official Codex path. Alternate Constellation Runtime configuration remains an advanced integration in the source. The public installer does not configure API billing or another provider automatically. Hosted image generation depends on the signed-in account and installed Codex capabilities.

## Browser playtests and engines

Canvas games are tested using Node 22+ and Chrome or Chromium. Set the executable before starting the studio when automatic discovery cannot find it.

```sh
export POCKET_CHROMIUM='/path/to/chromium-or-chrome'
"$HOME/.local/share/pocket-game-studio/bin/pgs" start
```

Install Godot or another chosen engine separately for native projects. `POCKET_GODOT_EDITOR` can select its executable. The `project_sdk` tool describes the required host integration and reports available tools. A source release and a verified playable native package have different evidence requirements. Named private-game campaign packs are not part of the public distribution.

The existing voice endpoint requires a separately configured transcription credential. This installer enables typed creation and does not configure voice billing. Voice, in-app account setup and a complete handheld first-run flow remain work toward the [creation contract](../contracts/creation-and-play.md).

## Update, recover and remove

Stop the studio, update this repository and rerun the installer with the same prefix. Application releases are stored separately from `data`, and activation changes the `current` link. The installer checks existing release source before reuse. Keep a backup of the complete data directory before an upgrade until schema migrations have broader qualification. Older application files may be retained for diagnosis, but switching binaries is not a guaranteed database downgrade.

Stop the application to make a consistent backup. Protect the backup as private because it includes conversation, projects and account information. Game-level history and restore are available separately within the studio.

To remove the application, stop it and remove the chosen installation directory only after exporting or backing up wanted games and saves. There is no background system service to unregister in this preview.

## Anbernic RG DS Plus

The project began on this ARM64 Linux handheld. The repository includes reusable host integration source, and the product vision includes native controls, protected displays and two-screen play. Stock firmware, display ownership, audio services, filesystem space and engine compatibility need a device-specific installer and cold-start qualification. This preview does not apply the development unit's firmware configuration to another device.

The installer uses `uv` when available, otherwise Python’s `pip`. Both follow your package-index configuration. For an offline install, pre-cache the pinned dependency and pass `--adapter-file` with the official adapter archive; its release checksum is still verified.
