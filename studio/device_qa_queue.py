"""Optional named device checks. Project-owned tests run through project_run."""
import threading

class DeviceQueue:
    def __init__(self, studio):
        self.reserved = threading.Event()
        with studio.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS team_device_qa (
                id TEXT PRIMARY KEY, version INTEGER NOT NULL, delivery TEXT NOT NULL,
                error TEXT, spec TEXT, report TEXT)""")

    def list(self, version=None):
        return []

    def result(self, job_id):
        raise ValueError("No named device check exists here. Read the project's command receipt instead.")

    def submit(self, *args, **kwargs):
        raise ValueError("No named device check pack is installed. Ask a playtester to use project tools.")

    def advance(self, active):
        return False
