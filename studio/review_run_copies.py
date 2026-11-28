"""Preview legacy run-copy reclamation and optionally apply an explicit offline manifest."""
import argparse
from contextlib import closing
import fcntl
import json
import os
from pathlib import Path
import sqlite3
from uuid import UUID

from native_history import discard_clean_run
from native_projects import build_identity


class Archive:
    def __init__(self, database, native):
        self.directory = native
        self.releases = {}
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            for v, man, launch, content in db.execute("SELECT version,manifest,launch,content_id FROM native_builds ORDER BY version DESC"):
                manifest = json.loads(man)
                if build_identity(manifest, json.loads(launch)) != content:
                    raise ValueError(f"Release identity mismatch in version {v}.")
                self.releases[v] = {"manifest": manifest, "content_id": content}

    def build(self, version):
        return self.releases.get(version)


def preview(archive):
    runs = archive.directory / "runs"
    matches = []
    for root in sorted(runs.iterdir()) if runs.is_dir() else []:
        if root.is_symlink() or not root.is_dir():
            continue
        try:
            if UUID(root.name).hex != root.name:
                continue
        except ValueError:
            continue
        files = [p for p in root.rglob("*") if not p.is_dir() and not p.is_symlink()]
        sizes = {str(p.relative_to(root)): p.stat().st_size for p in files}
        for version, b in archive.releases.items():
            if sizes != {k: info["bytes"] for k, info in b["manifest"].items()}:
                continue
            if discard_clean_run(archive, root.name, version, preview=True):
                matches.append({"launch_id": root.name, "version": version, "content_id": b["content_id"],
                                "logical_bytes": sum(sizes.values())})
                break
    return {"native_root": str(archive.directory.resolve()), "copies": matches}


def assert_inactive(root):
    if os.geteuid() != 0 or not Path("/proc/self/maps").is_file():
        raise ValueError("Apply requires an offline Linux host with full visibility of open files.")
    prefix = str(root.resolve())
    def check(path):
        target = path.removesuffix(" (deleted)")
        if target == prefix or target.startswith(prefix + "/"):
            raise ValueError("A process is still using " + prefix)
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            for path in (proc/"cwd",proc/"exe",proc/"root", *(proc/"fd").iterdir()):
                try:
                    check(os.readlink(path))
                except FileNotFoundError:
                    pass
            for line in (proc/"maps").read_text(errors="surrogateescape").splitlines():
                fields=line.split(maxsplit=5)
                if len(fields)==6:
                    check(fields[5])
        except (FileNotFoundError,ProcessLookupError):
            continue


def apply(archive, studio_directory, plan):
    if plan.get("native_root") != str(archive.directory.resolve()):
        raise ValueError("The reviewed manifest belongs to another library.")
    with (studio_directory / "studio.lock").open("r+") as owner:
        fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        removed=[]
        for item in plan["copies"]:
            launch=item["launch_id"]
            if UUID(launch).hex != launch:
                raise ValueError("Invalid launch identifier.")
            version=item["version"]
            if archive.build(version)["content_id"] != item["content_id"]:
                raise ValueError("The reviewed build changed.")
            root=archive.directory/"runs"/launch
            if not root.exists():
                continue
            assert_inactive(root)
            if not discard_clean_run(archive, launch, version):
                raise ValueError("The selected launch copy no longer matches the retained release.")
            removed.append(launch)
    return {"removed_launch_copies":removed}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--studio",type=Path,required=True)
    parser.add_argument("--native",type=Path,required=True)
    parser.add_argument("--apply-reviewed",type=Path)
    args=parser.parse_args()
    archive=Archive(args.studio/"studio.sqlite",args.native)
    result=(apply(archive,args.studio,json.loads(args.apply_reviewed.read_text()))
            if args.apply_reviewed else preview(archive))
    print(json.dumps(result,indent=2))


if __name__=="__main__":
    main()
