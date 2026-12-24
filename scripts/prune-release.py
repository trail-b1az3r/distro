#!/usr/bin/env python3
"""Delete the outdated packages of a pacman repository published as a GitHub release.

    prune-release.py RELEASE ASSETS_DIR [--max N] [--dry-run]

Run it before uploading ASSETS_DIR (made by scripts/publish-repo.sh), so that a full release gets room: GitHub allows
1000 files. It keeps the files about to be replaced, those the release's own database lists (installed systems still
download them until the new database is up), and the last version of a package that is no longer built. Files that are
not packages, such as the databases, are never deleted.

It deletes the oldest files first and at most N per run (300), as a workflow's token has 1000 API requests per hour.
Needs gh and python3.
"""

import argparse
import io
import json
import re
import subprocess
import sys
import tarfile
import time
from pathlib import Path

PACKAGE = re.compile(r"^(?P<name>.+)-[^-]+-[^-]+-[^-]+\.pkg\.tar(\.[a-z0-9]+)?(?P<sig>\.sig)?$")


def uploaded_name(name: str) -> str:
    """The name GitHub may give the file: it replaces some characters with a dot."""
    return re.sub(r"[^A-Za-z0-9._-]", ".", name)


def database_files(data: bytes) -> set[str]:
    """The package files a pacman database (.db.tar.gz) lists."""
    names = set()
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        for member in tar:
            if member.name.endswith("/desc"):
                lines = tar.extractfile(member).read().decode().splitlines()
                names.add(lines[lines.index("%FILENAME%") + 1])
    return names


def outdated(assets: list[dict], current: set[str]) -> list[dict]:
    """The assets (name, updated_at, id) to delete, oldest first; current holds the names to keep."""
    keep = {uploaded_name(n) for n in current}
    published = {m["name"] for n in keep if (m := PACKAGE.match(n))}
    found, last = [], {}
    for asset in sorted(assets, key=lambda a: (a["updated_at"], a["id"])):
        m = PACKAGE.match(uploaded_name(asset["name"]))
        if m and uploaded_name(asset["name"]) not in keep:
            found.append((m["name"], asset))
            if not m["sig"]:
                last[m["name"]] = uploaded_name(asset["name"])

    def is_last(name: str, asset: dict) -> bool:
        return name not in published and uploaded_name(asset["name"]).removesuffix(".sig") == last.get(name)

    return [asset for name, asset in found if not is_last(name, asset)]


def gh(*args: str) -> bytes:
    return subprocess.run(["gh", "api", *args], check=True, stdout=subprocess.PIPE).stdout


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("release")
    p.add_argument("assets_dir", type=Path)
    p.add_argument("--max", type=int, default=300)
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args(argv)
    repo = "repos/{owner}/{repo}/releases"
    release = json.loads(gh(f"{repo}/tags/{a.release}"))["id"]
    lines = gh("--paginate", f"{repo}/{release}/assets?per_page=100", "--jq", ".[] | {id, name, updated_at} | tojson")
    assets = [json.loads(line) for line in lines.splitlines()]
    keep = {f.name for f in a.assets_dir.iterdir()}
    if not any(PACKAGE.match(n) for n in keep):
        print(f"prune-release.py: no packages in {a.assets_dir}: refusing to delete anything", file=sys.stderr)
        return 1
    for asset in assets:
        if asset["name"] == f"{a.release}.db.tar.gz":
            keep |= database_files(gh("-H", "Accept: application/octet-stream", f"{repo}/assets/{asset['id']}"))
    old = outdated(assets, keep)
    for asset in old[:a.max]:
        print(f"{'would delete' if a.dry_run else 'deleting'} {asset['name']}")
        if not a.dry_run:
            gh("-X", "DELETE", f"{repo}/assets/{asset['id']}")
            time.sleep(0.2)
    print(f"[{a.release}]: {min(len(old), a.max)} of {len(old)} outdated package files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
