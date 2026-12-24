"""Rolling package repositories drop outdated files (scripts/prune-release.py): a GitHub release holds at most 1000."""

import importlib.util
import io
import json
import tarfile

from distrokit import paths

spec = importlib.util.spec_from_file_location("prune_release", paths.data("scripts", "prune-release.py"))
prune = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prune)


def pruned(current, *names):
    """names are in the order they were uploaded."""
    assets = [{"id": i, "name": n, "updated_at": f"2026-01-{i:02d}"} for i, n in enumerate(names, 1)]
    return [a["name"] for a in prune.outdated(assets, set(current))]


def test_older_versions_go_oldest_first_and_current_files_stay():
    new = "core-1-3-any.pkg.tar.zst"
    assert pruned([new, "r.db"], "core-1-1-any.pkg.tar.zst", "core-1-2-any.pkg.tar.zst",
                  "core-1-2-any.pkg.tar.zst.sig", new, new + ".sig", "r.db", "packages.json") == [
        "core-1-1-any.pkg.tar.zst", "core-1-2-any.pkg.tar.zst", "core-1-2-any.pkg.tar.zst.sig", new + ".sig"]


def test_a_package_no_longer_built_keeps_its_last_version():
    assert pruned(["core-1-3-any.pkg.tar.zst"], "old-core-1-1-any.pkg.tar.zst", "old-core-1-2-any.pkg.tar.zst",
                  "old-core-1-2-any.pkg.tar.zst.sig") == ["old-core-1-1-any.pkg.tar.zst"]


def test_a_debug_package_is_a_package_of_its_own():
    assert pruned(["core-2-1-any.pkg.tar.zst"], "core-debug-1-1-any.pkg.tar.zst") == []


def test_a_name_github_changed_is_still_the_current_file():
    assert pruned(["core-1+2-1-any.pkg.tar.zst"], "core-1.2-1-any.pkg.tar.zst", "core-1+2-1-any.pkg.tar.zst") == []


def test_files_the_live_database_lists_stay(tmp_path, monkeypatch):
    """The upload comes after: until then systems download what the old database names."""
    desc = b"%FILENAME%\ncore-1-2-any.pkg.tar.zst\n\n%NAME%\ncore\n"
    db = io.BytesIO()
    with tarfile.open(fileobj=db, mode="w:gz") as tar:
        info = tarfile.TarInfo("core-1-2/desc")
        info.size = len(desc)
        tar.addfile(info, io.BytesIO(desc))
    names = ["core-1-1-any.pkg.tar.zst", "core-1-2-any.pkg.tar.zst", "r.db.tar.gz", "core-1-2.5-any.pkg.tar.zst"]
    listing = "\n".join(json.dumps({"id": i, "name": n, "updated_at": "x"}) for i, n in enumerate(names, 1))
    deleted = []

    def gh(*args):
        if "DELETE" in args:
            deleted.append(args[-1])
        return b'{"id": 7}' if args[0].endswith("/tags/r") else db.getvalue() if "-H" in args else listing.encode()

    monkeypatch.setattr(prune, "gh", gh)
    monkeypatch.setattr(prune.time, "sleep", lambda s: None)
    (tmp_path / "core-1-3-any.pkg.tar.zst").touch()
    assert prune.main(["r", str(tmp_path)]) == 0
    assert [d.rsplit("/", 1)[1] for d in deleted] == ["1", "4"]
    deleted.clear()
    assert prune.main(["r", str(tmp_path), "--max", "1"]) == 0 and len(deleted) == 1
    (tmp_path / "core-1-3-any.pkg.tar.zst").unlink()
    assert prune.main(["r", str(tmp_path)]) == 1 and len(deleted) == 1   # nothing to publish: something is wrong
