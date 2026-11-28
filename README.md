# Pocket Game Studio

**Your own AI game development team. Describe it, build it, play it.**

Pocket Game Studio is an experimental studio for making games through conversation. Start with an idea, work with a maker and specialist agents, and keep improving a game as you play. It grew from work on the **Anbernic RG DS Plus** and aims to make a complete creative studio available on a handheld.

[Product page](https://bkrabach.github.io/pocket-game-studio/) · [Vision](docs/VISION.md) · [Contracts](contracts/README.md) · [Installation](docs/installation.md) · [Current capabilities](docs/status.md)

## What is here

- A local web studio with conversation, a versioned game library, feedback and background work.
- A maker that can use project files and command tools and delegate natural-language goals to specialists.
- Native project source/history, isolated command jobs, image inspection and release records.
- Integration with the official Codex app server through the Amplifier Constellation shared adapter.
- Reusable device integration source for input ownership, capture, pause, audio and display protection.

This **development preview** includes a portable web studio for macOS/Linux and a native two-screen experience for the Anbernic RG DS Plus. It includes a small generic controls playground. Bring your own account and create your own games. The Anbernic package adds the native two-screen launcher and a card-backed Apps installer; see [handheld setup](docs/anbernic.md). Game-specific test packs remain separate. The detailed [capability table](docs/status.md) distinguishes the preview from the intended product.

## Install on the handheld

Follow [Anbernic setup](docs/anbernic.md) to install from Apps, connect your account and create games without a development computer. The installer keeps an existing installation and its games separate.

## Install the portable preview

Requirements are Python 3.11 or newer with venv support, internet for the installation, and macOS or Linux. Assisted creation additionally needs the official Codex CLI and a compatible signed-in account. Canvas playtests need Node 22 or newer and Chrome/Chromium. The application executes generated code as the account running it. Use a dedicated OS account or isolated development environment for experimentation.

```sh
git clone https://github.com/bkrabach/pocket-game-studio.git
cd pocket-game-studio
python3 install.py
"$HOME/.local/share/pocket-game-studio/bin/pgs" doctor
"$HOME/.local/share/pocket-game-studio/bin/pgs" start
```

Open **http://127.0.0.1:8765**. Stop the foreground service with Ctrl+C. The library can open before account setup. Follow [installation and account setup](docs/installation.md) to enable the maker, choose a live model, set the browser executable and manage updates.

The installer uses a private application directory, a separate data directory and a checksum-verified shared adapter. It does not provision firmware, install system services or enroll a device in a network. Choose `--prefix` to place the preview on a suitable writable filesystem.

## The experience we are building

Families and hobbyists lead the product design. Describe the game, play it and tell the maker what should change. Advanced tools stay accessible behind the main experience. Once ongoing improvement is authorized, the team can publish verified updates to the local library with clear progress and rollback. An active play session keeps its current version.

As the team builds different games, it can extract useful mechanics, tools and assets into reusable pieces. Each piece keeps a clear purpose, dependencies and evidence. The agent remains free to create a new engine, rule or mechanic when an idea calls for one.

## How it fits together

The studio owns the project, visible conversation, work queue, game library and feedback. Specialist goals and command receipts survive model turns. Codex runs locally as an official app-server process and accesses the model service through the user's selected account. The shared adapter handles engine operations and original artwork receipts. The application adds game tools and context. Subscription features and network access depend on the selected account.

The Anbernic work informs the host contract and resource controls. Use the [Anbernic installer](docs/anbernic.md) for the native two-screen experience. The portable installer supplies the browser experience. Account features and native engine packages retain their own qualification requirements.

## Contributing

Start with [the vision](docs/VISION.md), [contracts](contracts/README.md) and [contributor guidance](CONTRIBUTING.md). Use synthetic fixtures and original or redistributable assets. Keep credentials, account data, game libraries, save files, recordings and local environment information out of contributions.

Run `python3 scripts/check_public_tree.py` and the tests described in [contributor guidance](CONTRIBUTING.md) before proposing a change. See [SECURITY.md](SECURITY.md) for reporting sensitive findings.

MIT-licensed project source. External engines, adapters, libraries and generated assets retain their own terms. See [third-party notices](THIRD_PARTY_NOTICES.md).
