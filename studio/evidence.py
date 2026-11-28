"""Durable evidence tied to an exact native session and library build."""

from contextlib import contextmanager
import hashlib
import json
import mimetypes
import os
from pathlib import Path
import shutil
import stat
import time
from uuid import UUID, uuid4

from native_projects import digest

CHUNK_BYTES = 64 * 1024


def execution_origin():
    # Identify the executing host independently from the game or model's claims.
    from handheld.screen_guardian_client import SOCKET_PATH
    device=Path("/proc/device-tree/model")
    machine=os.uname().machine
    is_handheld = (os.uname().sysname == "Linux" and machine in ("aarch64","arm64")
                   and len(list(Path("/sys/class/backlight").glob("*/actual_brightness"))) >= 2
                   and Path(SOCKET_PATH).is_socket())
    return {"host":"rg_ds_plus" if is_handheld else "local_studio", "architecture":machine,
            "host_model":device.read_bytes().rstrip(b"\0").decode(errors="replace")[:120] if device.is_file() else ""}


class Evidence:
    def __init__(self, studio, directory, capture_root=None):
        self.studio = studio
        self.directory = Path(directory)
        self.capture_root = Path(capture_root or os.environ.get(
            "POCKET_CAPTURE_ROOT", "/var/lib/pocket-game-studio/run/captures")).resolve()

    def get(self, identity):
        identity = str(UUID(identity))
        with self.studio.connect() as db:
            row = db.execute("SELECT manifest FROM play_evidence WHERE id=?", (identity,)).fetchone()
        if not row:
            raise ValueError("That evidence receipt is unavailable.")
        return json.loads(row[0])

    @contextmanager
    def open_asset(self, identity, name, *, max_bytes=None):
        """Verify the original before opening an HTTP response and pin its file descriptor through delivery."""
        receipt = self.get(identity)
        artifact = next((x for x in receipt["artifacts"] if x["name"] == name), None)
        if not artifact:
            raise ValueError("That artifact is not in the evidence receipt.")
        declared = artifact.get("bytes")
        if max_bytes is not None and (type(declared) is not int or not 0 < declared <= max_bytes):
            raise ValueError("The retained artifact exceeds the preview byte budget.")
        blob = self.directory / "team-blobs" / artifact["sha256"]
        local = self.directory / receipt["id"] / name
        path = blob if artifact.get("storage") == "team-sha256" else local
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            fd = os.open(path, flags)
        except FileNotFoundError:
            # The capture may have been consolidated after reading its receipt.
            fd = os.open(blob, flags)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            size = info.st_size
            if not stat.S_ISREG(info.st_mode) or (declared is not None and size != declared):
                raise RuntimeError("The saved evidence failed its integrity check (file type or length mismatch).")
            checksum = hashlib.sha256()
            block_digests = bytearray()
            remaining = size
            while remaining:
                amount = min(remaining, CHUNK_BYTES)
                block = stream.read(amount)
                if len(block) != amount:
                    raise RuntimeError("The saved evidence changed while reading.")
                checksum.update(block)
                block_digests.extend(hashlib.sha256(block).digest())
                remaining -= len(block)
            if stream.read(1) or checksum.hexdigest() != artifact["sha256"]:
                raise RuntimeError("The saved evidence failed its integrity check.")
            stream.seek(0)

            def verified_blocks():
                # 32 bytes of checksums per 64 KiB of evidence. Even an in-place
                # write after header verification cannot leak an unverified block.
                for index, position in enumerate(range(0, size, CHUNK_BYTES)):
                    block = stream.read(min(CHUNK_BYTES, size - position))
                    start = index * checksum.digest_size
                    if hashlib.sha256(block).digest() != block_digests[start:start + checksum.digest_size]:
                        raise RuntimeError("The saved evidence changed while streaming.")
                    yield block

            yield verified_blocks(), size, artifact["mime_type"]

    def asset(self, identity, name, *, max_bytes=None):
        with self.open_asset(identity, name, max_bytes=max_bytes) as (blocks, _, mime):
            return b"".join(blocks), mime

    def capture(self, session_id, version, arguments=None, identity=None, *, candidate=None, provenance=None, expected_save_id=None):
        identity = str(UUID(identity)) if identity else str(uuid4())
        try:
            prior = self.get(identity)
        except ValueError:
            prior = None
        catalog_version = None if candidate else version
        if prior:
            if (prior["session_id"] != session_id or prior["version"] != catalog_version or prior.get("candidate")!=candidate
                    or (expected_save_id is not None and prior.get("save_id")!=expected_save_id)):
                raise ValueError("This capture receipt belongs to a different session or build.")
            return prior
        build = self.studio.native.build(version)
        if not build:
            raise ValueError("Choose the native build being played.")
        result = self.studio.play_session.request("capture", session_id, arguments, identity)
        runtime_id = "candidate-" + candidate["content_id"] if candidate else str(version)
        if expected_save_id is not None and result.get("save_id")!=expected_save_id:
            raise ValueError("This capture did not come from the assigned private save.")
        if (candidate and (candidate["baseline_version"]!=version or candidate["baseline_content_id"]!=build["content_id"]
                           or candidate["project_id"]!=build["project_id"] or result.get("session_id")!=session_id)):
            raise ValueError("Candidate capture belongs to another session, baseline or project.")
        if result.get("project_id") != build["project_id"] or str(result.get("build_id")) != runtime_id:
            raise ValueError("The running game does not match the selected build. Keep feedback attached to its actual build.")
        allowed_content = (candidate["content_id"],) if candidate else (None, build["content_id"])
        if result.get("build_content_id") not in allowed_content:
            raise ValueError("The running game's content identity does not match this immutable build.")
        target = self.directory / identity
        target.mkdir(parents=True, exist_ok=False)
        artifacts = []
        try:
            for index, item in enumerate(result.get("artifacts", [])):
                source = Path(item["path"]).resolve()
                if not source.is_relative_to(self.capture_root) or not source.is_file():
                    raise ValueError("The game returned an artifact outside its capture directory.")
                kind = item.get("kind", "attachment")
                extension = source.suffix.lower() or ".bin"
                name = f"{index:02d}{extension}"
                path = target / name
                with path.open("xb") as saved:
                    checksum = digest(source, copy_to=saved)
                    size = saved.tell()
                if item.get("sha256") and item["sha256"] != checksum:
                    raise RuntimeError("A game capture changed before it could be saved.")
                artifacts.append({"kind": kind, "name": name, "bytes": size, "sha256": checksum,
                                  "captured_at": item.get("captured_at"),
                                  "capture_metadata": item.get("capture_metadata", {}),
                                  "mime_type": item.get("mime_type") or mimetypes.guess_type(name)[0] or "application/octet-stream",
                                  "url": f"/api/evidence/{identity}/{name}"})
            receipt = {"id": identity, "version": catalog_version, "baseline_version":version, "candidate":candidate,
                       **(provenance or {"execution_origin":execution_origin(),"validation_source":"native_play_session"}), "project_id": build["project_id"],
                       "session_id": session_id, "save_id": result.get("save_id"),
                       "captured_at": result.get("captured_at", time.time()),
                       "capture_requested_at": result.get("capture_requested_at"),
                       "state_captured_at": result.get("state_captured_at"),
                       "panels_synchronized": result.get("panels_synchronized", False),
                       "state_is_pre_freeze_snapshot": result.get("state_is_pre_freeze_snapshot", False),
                       "capture_source": result.get("capture_source", "unspecified"),
                       "physical_panels_verified": result.get("physical_panels_verified", False),
                       "framebuffer_readback": result.get("framebuffer_readback", False),
                       "reused_capture": result.get("reused_capture", False),
                       "capture_age_ms": result.get("capture_age_ms"),
                       "receipt_age_ms": result.get("receipt_age_ms"),
                       "capture_age_basis": result.get("capture_age_basis"),
                       "reuse_reason": result.get("reuse_reason"),
                       "current_paused": result.get("current_paused", result.get("paused", False)),
                       "build_content_id": result.get("build_content_id"),
                       "paused": result.get("paused", False), "screen_mode": result.get("screen_mode"),
                       "surfaces": result.get("surfaces", ["top", "bottom"]),
                       "display_topology": result.get("display_topology", "dual_panel"),
                       "state": result.get("state", {}), "artifacts": artifacts}
            with self.studio.connect() as db:
                db.execute("INSERT INTO play_evidence VALUES (?,?,?,?,?)",
                           (identity, catalog_version, session_id, json.dumps(receipt), time.time()))
            return receipt
        except BaseException:
            shutil.rmtree(target)
            raise
