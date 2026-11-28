"""Capability boundary for optional game-owned named checks."""
SUITES = {}

def run_check(*args, **kwargs):
    raise ValueError("This project has no installed named check pack. Use a natural-language playtester goal.")

def check_spec(*args, **kwargs):
    raise ValueError("No named device check is available.")

def preview_check(*args, **kwargs):
    raise ValueError("Use the project's retained image or evidence tool to inspect its output.")
