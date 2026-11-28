# Contributing

Read the vision and contracts before proposing behavior changes. Describe the player outcome, affected connections and how a check could reveal the failure. Keep product behavior, implementation status and future proposals distinguishable.

Use Python 3.11+ and an isolated environment. Install `requirements.txt`, then run:

```sh
python3 scripts/check_public_tree.py
PYTHONPATH=studio python3 -m unittest discover -s tests -v
python3 -m compileall -q studio launcher.py install.py
```

Use synthetic fixtures, temporary data and original redistributable artwork. Never copy a live installation, personal games, screenshots, credentials or raw model transcripts into a contribution. UI examples must identify themselves as illustrations when they are not actual product captures.

Game-specific behavior belongs in a game's project or an explicitly installed check pack. General host and agent changes need tests that exercise the public entry points and error recovery. Preserve exact source/asset identity in release evidence and keep user saves separate from tests.

A proposed extraction should explain which second use it serves and why its interface is stable enough to share. Routine code review does not expand release, billing or access authority.
