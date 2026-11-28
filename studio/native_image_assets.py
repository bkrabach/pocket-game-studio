"""Image-job compatibility for projects using the official Codex artwork path."""
class ImageAssets:
    def __init__(self, projects):
        self.projects = projects

    def preview(self, project_id, job):
        return {}

    def enqueue(self, *args, **kwargs):
        raise ValueError("Use the official Codex image tools, inspect the result and save the original with project_write.")
