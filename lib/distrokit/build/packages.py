"""Build the distribution repository (and the ISO's offline repository).

    python3 -m distrokit.build.packages render  --out build/pkgbuild
    python3 -m distrokit.build.packages lock    [--out build/pkgbuild]
    python3 -m distrokit.build.packages plan    [--out build/pkgbuild]
    python3 -m distrokit.build.packages build   --repo build/repo [--only PKGBASE...] [--force]

``render`` writes the distribution's PKGBUILDs (from packages/pkgbuild/*.in)
next to a reproducible source tarball. ``lock`` resolves every AUR package the
distribution needs, with its AUR dependencies, and pins each to an AUR git
commit in packages/aur.lock.json. ``build`` builds everything in dependency
order from the pinned commits into a pacman repository.

Which packages: see packages/repo.toml. A dependency is taken from a local
PKGBUILD first, then from the Arch/EndeavourOS repositories, then from the
AUR. Everything except ``render`` needs an Arch-based host (pacman, makepkg,
repo-add); ``build`` runs makepkg as an unprivileged user (``--user``) and
installs build dependencies with pacman, so it belongs in a throwaway
container or a clean chroot (``build.sh --container`` does this).
"""

from __future__ import annotations

import argparse
import fnmatch
import gzip
import hashlib
import heapq
import io
import json
import os
import pwd
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from .. import __version__, pacmanconf, paths, util
from ..branding import Branding, load as load_branding
from ..profiles import load_profiles, read_list, select_packages
from . import stage
from .editions import nano_live_packages

AUR = "https://aur.archlinux.org"
# Arch Linux's read-only GitHub mirror of the AUR's git data: one branch per
# package base with the same commits as the AUR, so a lock written from either
# is valid for both. Used when the AUR's git service cannot be reached;
# AUR_GIT_MIRROR="" turns it off.
AUR_MIRROR = os.environ.get("AUR_GIT_MIRROR", "https://github.com/archlinux/aur.git")
LOCK_FILE = "packages/aur.lock.json"
RETRY_DELAY = 2.0  # seconds before the first retry of a failed git fetch; doubles after


class FetchError(RuntimeError):
    """The AUR (or its mirror) could not be reached for what the build needs."""


# ---------------------------------------------------------------------------
# Package metadata
# ---------------------------------------------------------------------------


def dep_name(dep: str) -> str:
    """'python>=3.11' -> 'python'; 'foo: description' (optdepends) -> 'foo'."""
    return re.split(r"[<>=:]", dep.strip(), maxsplit=1)[0].strip()


@dataclass
class SrcInfo:
    pkgbase: str
    pkgnames: list[str] = field(default_factory=list)
    pkgver: str = "0"
    pkgrel: str = "1"
    epoch: str = ""
    arch: list[str] = field(default_factory=list)
    depends: list[str] = field(default_factory=list)
    makedepends: list[str] = field(default_factory=list)
    checkdepends: list[str] = field(default_factory=list)
    provides: list[str] = field(default_factory=list)
    validpgpkeys: list[str] = field(default_factory=list)

    @property
    def version(self) -> str:
        return (f"{self.epoch}:" if self.epoch else "") + f"{self.pkgver}-{self.pkgrel}"


def parse_srcinfo(text: str) -> SrcInfo:
    """Parse makepkg's .SRCINFO. Per-package and per-architecture (x86_64)
    dependencies are merged: the build needs all of them."""
    info: SrcInfo | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or " = " not in line:
            continue
        key, value = line.split(" = ", 1)
        if key == "pkgbase":
            info = SrcInfo(value)
            continue
        if info is None:
            raise ValueError(".SRCINFO does not start with pkgbase")
        base_key = key.removesuffix("_x86_64")
        if key == "pkgname":
            info.pkgnames.append(value)
        elif key in ("pkgver", "pkgrel", "epoch"):
            setattr(info, key, value)
        elif key == "arch":
            info.arch.append(value)
        elif base_key in ("depends", "makedepends", "checkdepends", "provides", "validpgpkeys"):
            lst = getattr(info, base_key)
            if value not in lst:
                lst.append(value)
    if info is None:
        raise ValueError("empty .SRCINFO")
    if not info.pkgnames:
        info.pkgnames = [info.pkgbase]
    return info


@dataclass
class Node:
    pkgbase: str
    origin: str  # local | aur
    info: SrcInfo
    path: str = ""  # local: PKGBUILD directory
    commit: str = ""  # aur: git commit

    def names(self) -> set[str]:
        return set(self.info.pkgnames) | {dep_name(p) for p in self.info.provides}

    def needs(self, check: bool = False) -> list[str]:
        deps = self.info.depends + self.info.makedepends + (self.info.checkdepends if check else [])
        own = self.names()
        return [d for d in dict.fromkeys(deps) if dep_name(d) not in own]


@dataclass
class Plan:
    nodes: dict[str, Node]
    order: list[str]
    unresolved: dict[str, list[str]] = field(default_factory=dict)
    excluded: list[str] = field(default_factory=list)
    from_repos: int = 0

    def describe(self) -> str:
        rows = [f"{i + 1:3d}. {base:<42} {self.nodes[base].origin:<5} {self.nodes[base].info.version}"
                for i, base in enumerate(self.order)]
        out = [f"{len(self.order)} packages to build ({self.from_repos} dependencies come from the repositories):",
               *rows]
        if self.excluded:
            out.append("Not built (licence): " + ", ".join(self.excluded))
        if self.unresolved:
            out.append("Not found anywhere:")
            out += [f"  {name} (needed by {', '.join(sorted(set(by)))})" for name, by in sorted(self.unresolved.items())]
        return "\n".join(out)


class CycleError(RuntimeError):
    pass


def resolve(wanted: Iterable[str], local: list[Node], in_repos: Callable[[list[str]], set[str]],
            aur_lookup: Callable[[list[str]], dict[str, Node]], *, exclude: Iterable[str] = (),
            check: bool = False) -> Plan:
    """Work out what to build and in which order.

    ``in_repos(names)`` returns the names the binary repositories satisfy;
    ``aur_lookup(names)`` returns {name: Node} for names the AUR provides.
    All local nodes are built; AUR nodes only when something needs them.
    """
    exclude = set(exclude)
    nodes: dict[str, Node] = {}
    provider: dict[str, str] = {}
    requested_by: dict[str, list[str]] = defaultdict(list)
    pending: deque[tuple[str, str]] = deque()
    unresolved: dict[str, list[str]] = {}
    excluded: list[str] = []
    repo_names: set[str] = set()

    def add(node: Node) -> None:
        nodes[node.pkgbase] = node
        for name in sorted(node.names()):
            provider.setdefault(name, node.pkgbase)
        for dep in node.needs(check):
            pending.append((dep, node.pkgbase))

    for node in local:
        add(node)
    for w in wanted:
        pending.append((w, "(requested)"))

    seen: set[str] = set()
    while pending:
        batch: list[str] = []
        while pending:
            raw, who = pending.popleft()
            name = dep_name(raw)
            requested_by[name].append(who)
            if name in seen or name in provider:
                continue
            seen.add(name)
            if name in exclude:
                excluded.append(name)
                continue
            batch.append(name)
        if not batch:
            break
        ok = in_repos(batch)
        repo_names |= ok
        rest = [n for n in batch if n not in ok]
        found = aur_lookup(rest) if rest else {}
        for name in rest:
            node = found.get(name)
            if node is None:
                unresolved[name] = requested_by[name]
                continue
            if node.pkgbase not in nodes:
                add(node)
            provider.setdefault(name, node.pkgbase)
    for name in unresolved:
        unresolved[name] = requested_by[name]

    # Edges: provider -> dependant.
    edges: dict[str, set[str]] = {b: set() for b in nodes}
    indeg: dict[str, int] = {b: 0 for b in nodes}
    for base, node in nodes.items():
        for dep in node.needs(check):
            p = provider.get(dep_name(dep))
            if p and p != base and base not in edges[p]:
                edges[p].add(base)
                indeg[base] += 1
    heap = [b for b, d in indeg.items() if d == 0]
    heapq.heapify(heap)
    order: list[str] = []
    while heap:
        b = heapq.heappop(heap)
        order.append(b)
        for nxt in sorted(edges[b]):
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                heapq.heappush(heap, nxt)
    if len(order) != len(nodes):
        stuck = sorted(b for b, d in indeg.items() if d > 0)
        raise CycleError("dependency cycle among: " + ", ".join(stuck))
    return Plan(nodes, order, unresolved, sorted(set(excluded)), len(repo_names))


# ---------------------------------------------------------------------------
# What the distribution needs
# ---------------------------------------------------------------------------


def load_manifest(root: Path | None = None) -> dict:
    with ((root or paths.DATA_ROOT) / "packages" / "repo.toml").open("rb") as fh:
        return tomllib.load(fh)


def wanted_packages(b: Branding, root: Path | None = None, *, edition: str = "standard",
                    profile: str = "standard") -> list[str]:
    """Package names the distribution repository must provide.

    Standard builds retain the complete repository. Nano builds resolve only
    the selected install profile plus the Nano live package set; dependency
    resolution still adds every required local/AUR dependency.
    """
    root = root or paths.DATA_ROOT
    if edition == "nano":
        names = list(select_packages(load_profiles(root)[profile], branding=b).packages)
        names += nano_live_packages(b, data_root=root)
        return list(dict.fromkeys(names))
    if edition != "standard":
        raise ValueError(f"unknown ISO edition {edition!r}")
    m = load_manifest(root)
    names: list[str] = []
    lists = sorted(p.stem for p in (root / "packages" / "lists").glob("*.list"))
    for pattern in m["aur"].get("lists", ["*"]):
        for lst in lists:
            if fnmatch.fnmatch(lst, pattern):
                names += read_list(lst, b)
    if m["aur"].get("gpu_stacks", True):
        with (root / "hardware" / "gpu" / "drivers.toml").open("rb") as fh:
            drivers = tomllib.load(fh)
        for stack in drivers.get("stack", {}).values():
            if stack.get("source") == "aur":
                names += stack.get("packages", []) + stack.get("packages_32bit", [])
    with (root / "ai" / "runtime" / "llama-server.toml").open("rb") as fh:
        llama = tomllib.load(fh)["packages"]
    names += [llama[k] for k in m["aur"].get("llama_backends", []) if k in llama]
    names += m["aur"].get("extra", [])
    return list(dict.fromkeys(names))


# ---------------------------------------------------------------------------
# Sources: local PKGBUILDs, the lock file, the AUR
# ---------------------------------------------------------------------------


def git_output(args: list[str], cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def source_version(src: Path) -> tuple[str, int]:
    """(pkgver, SOURCE_DATE_EPOCH) of this checkout: <version>.r<commits>.g<hash>."""
    try:
        count = git_output(["rev-list", "--count", "HEAD"], src)
        short = git_output(["rev-parse", "--short=7", "HEAD"], src)
        epoch = int(git_output(["log", "-1", "--format=%ct"], src))
        return f"{__version__}.r{count}.g{short}", epoch
    except (OSError, subprocess.CalledProcessError, ValueError):
        return __version__, int(os.environ.get("SOURCE_DATE_EPOCH", "0"))


def tracked_files(src: Path) -> list[str]:
    try:
        out = git_output(["ls-files", "-z", "--recurse-submodules"], src)
        return sorted(f for f in out.split("\0") if f and (src / f).is_file())
    except (OSError, subprocess.CalledProcessError):
        skip = {".git", "build", "dist", "out", "work", "__pycache__", "checksums", "metadata"}
        return sorted(p.relative_to(src).as_posix() for p in src.rglob("*")
                      if p.is_file() and not skip & set(p.relative_to(src).parts))


def source_tarball(src: Path, dest: Path, prefix: str, epoch: int) -> Path:
    """A byte-for-byte reproducible .tar.gz of the tracked files (dots
    included) plus desktop/VERSION."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        def add_bytes(name: str, data: bytes, mode: int) -> None:
            ti = tarfile.TarInfo(f"{prefix}/{name}")
            ti.size, ti.mtime, ti.mode = len(data), epoch, mode
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = ""
            tar.addfile(ti, io.BytesIO(data))

        files = tracked_files(src)
        for rel in files:
            path = src / rel
            if path.is_symlink():
                ti = tarfile.TarInfo(f"{prefix}/{rel}")
                ti.type, ti.linkname, ti.mtime, ti.mode = tarfile.SYMTYPE, os.readlink(path), epoch, 0o777
                ti.uid = ti.gid = 0
                ti.uname = ti.gname = ""
                tar.addfile(ti)
                continue
            add_bytes(rel, path.read_bytes(), 0o755 if os.access(path, os.X_OK) else 0o644)
        if "desktop/VERSION" not in files:
            add_bytes("desktop/VERSION", (stage.desktop_version(src) + "\n").encode(), 0o644)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=9) as gz:
        gz.write(buf.getvalue())
    return dest


def legacy_replaces(text: str, b: Branding) -> str:
    """Make every ``<id>-x`` package replace (and conflict with) ``<legacy>-x`` for the distribution's former IDs
    (``DISTRO_LEGACY_IDS``), so ``pacman -Syu`` on a system that had them swaps them for the renamed ones."""
    olds = [o for o in b.get("DISTRO_LEGACY_IDS").split() if o and o != b.id]
    if not olds:
        return text
    prefix = f"{b.id}-"

    def names(pkg: str) -> str:
        return " ".join(f"{o}-{pkg[len(prefix):]}" for o in olds)

    # In a split PKGBUILD: at the end of each package_<id>-x() function, after its own conflicts=/replaces=.
    lines, out_lines, current = text.split("\n"), [], None
    for line in lines:
        m = re.match(r"^package_([A-Za-z0-9@._+-]+)\(\) \{\s*$", line)
        if m and m.group(1).startswith(prefix):
            current = m.group(1)
        elif current and line == "}":
            out_lines += [f"  replaces+=({names(current)})", f"  conflicts+=({names(current)})"]
            current = None
        out_lines.append(line)
    out = "\n".join(out_lines)
    single = re.search(r"(?m)^pkgname=([A-Za-z0-9@._+-]+)$", out)
    if single and single.group(1).startswith(prefix):
        # At the end, so the template's own replaces=/conflicts= (set earlier) are added to, not overwritten.
        out = (out.rstrip("\n") + f"\n\n# The distribution's former name (distro.conf DISTRO_LEGACY_IDS).\n"
               f"replaces+=({names(single.group(1))})\nconflicts+=({names(single.group(1))})\n")
    return out


def render(out: Path, b: Branding | None = None, src: Path | None = None) -> list[Path]:
    """Render the distribution's PKGBUILD templates into ``out/<dir>/``."""
    b = b or load_branding()
    src = src or paths.DATA_ROOT
    pkgver, epoch = source_version(src)
    rendered = []
    for tdir in load_manifest(src)["local"].get("templates", []):
        tsrc = src / "packages" / "pkgbuild" / tdir
        target = out / tdir
        if target.exists():
            shutil.rmtree(target)
        target.mkdir(parents=True)
        extra = {"PKGVER": pkgver, "SOURCE_DATE_EPOCH": str(epoch)}
        # Templates built from the distribution's own source get its tarball.
        if tdir == "distro" or "@SOURCE_SHA256@" in (tsrc / "PKGBUILD.in").read_text():
            tarball = source_tarball(src, target / f"{b.id}-{pkgver}.tar.gz", f"{b.id}-{pkgver}", epoch)
            extra["SOURCE_SHA256"] = hashlib.sha256(tarball.read_bytes()).hexdigest()
        for f in sorted(tsrc.iterdir()):
            name = b.render(f.name.removesuffix(".in"))
            if f.suffix == ".in":
                rendered_text = b.render(f.read_text(), extra)
                if name == "PKGBUILD":
                    rendered_text = legacy_replaces(rendered_text, b)
                (target / name).write_text(rendered_text)
            else:
                shutil.copyfile(f, target / name)
        rendered.append(target)
    return rendered


def printsrcinfo(pkgdir: Path, user: str = "") -> SrcInfo:
    cached = pkgdir / ".SRCINFO"
    if cached.is_file() and cached.stat().st_mtime >= (pkgdir / "PKGBUILD").stat().st_mtime:
        return parse_srcinfo(cached.read_text())
    # makepkg refuses directories the build user cannot write to (exit 11),
    # and the checkout and rendered PKGBUILDs belong to root: work on a
    # private copy the build user owns.
    as_user = bool(user) and os.geteuid() == 0
    with tempfile.TemporaryDirectory(prefix="srcinfo-") as tmp:
        work = Path(tmp) / pkgdir.name
        shutil.copytree(pkgdir, work, ignore=shutil.ignore_patterns(".git", "src", "pkg", "*.pkg.tar.*", "*.tar.gz"))
        cmd = ["makepkg", "--printsrcinfo"]
        pw = pwd.getpwnam(user) if as_user else None
        for path in (Path(tmp), *Path(tmp).rglob("*")):
            if path.is_symlink():
                continue
            # copytree keeps the source's modes; a read-only checkout must not
            # make the copy read-only.
            path.chmod(path.stat().st_mode | (0o700 if path.is_dir() else 0o600))
            if pw:
                os.chown(path, pw.pw_uid, pw.pw_gid)
        if as_user:
            cmd = ["runuser", "-u", user, "--", *cmd]
        res = subprocess.run(cmd, cwd=work, capture_output=True, text=True)
    if res.returncode != 0:
        raise util.CommandError(cmd, res.returncode, f"{pkgdir}: {res.stderr or res.stdout}")
    return parse_srcinfo(res.stdout)


def local_nodes(out: Path, src: Path | None = None, user: str = "") -> list[Node]:
    src = src or paths.DATA_ROOT
    m = load_manifest(src)
    dirs = [out / t for t in m["local"].get("templates", [])]
    for pattern in m["local"].get("dirs", []):
        dirs += sorted(p for p in src.glob(pattern) if (p / "PKGBUILD").is_file())
    nodes = []
    for d in dirs:
        info = printsrcinfo(d, user)
        nodes.append(Node(info.pkgbase, "local", info, path=str(d)))
    return nodes


def _rpc(path: str, params: list[tuple[str, str]] | None = None) -> dict:
    url = f"{AUR}/rpc/v5/{path}" + ("?" + urllib.parse.urlencode(params) if params else "")
    try:
        with urllib.request.urlopen(url, timeout=30) as resp:  # noqa: S310 - fixed https host
            data = json.load(resp)
    except (urllib.error.URLError, TimeoutError, ValueError) as e:  # ValueError: not JSON (an error page)
        raise FetchError(f"the AUR web API gave no usable answer ({url}): {getattr(e, 'reason', e)}. "
                         "Check the network connection and https://status.archlinux.org, then try again.") from e
    if data.get("type") == "error":
        raise FetchError(f"the AUR web API refused {url}: {data.get('error')}")
    return data


def _node_from_rpc(r: dict) -> Node:
    info = SrcInfo(r["PackageBase"], [r["Name"]], *r["Version"].rsplit("-", 1))
    if ":" in info.pkgver:
        info.epoch, info.pkgver = info.pkgver.split(":", 1)
    info.depends = r.get("Depends", [])
    info.makedepends = r.get("MakeDepends", [])
    info.checkdepends = r.get("CheckDepends", [])
    info.provides = r.get("Provides", [])
    return Node(info.pkgbase, "aur", info)


def aur_rpc_lookup(names: list[str]) -> dict[str, Node]:
    """Look names up on the AUR, by package name and then by provides."""
    found: dict[str, Node] = {}
    for i in range(0, len(names), 100):
        chunk = names[i:i + 100]
        for r in _rpc("info", [("arg[]", n) for n in chunk])["results"]:
            found[r["Name"]] = _node_from_rpc(r)
    for name in [n for n in names if n not in found]:
        hits = [r for r in _rpc(f"search/{urllib.parse.quote(name)}", [("by", "provides")])["results"]
                if r.get("Name") != name]
        if not hits:
            continue
        # The most used provider, deterministic on ties.
        best = sorted(hits, key=lambda r: (-r.get("NumVotes", 0), r["Name"]))[0]
        info = _rpc("info", [("arg[]", best["Name"])])["results"]
        if info:
            found[name] = _node_from_rpc(info[0])
    return found


def _git(*args: str) -> str:
    cmd = ["git", *args]
    res = subprocess.run(cmd, capture_output=True, text=True, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    if res.returncode != 0:
        raise util.CommandError(cmd, res.returncode, res.stderr or res.stdout)
    return res.stdout


_failing_hosts: set[str] = set()  # git hosts that already failed in this run: tried once, not retried


def _git_network(url: str, *args: str) -> str:
    """A git command that talks to ``url``, retried with backoff (network hiccups)."""
    host = urllib.parse.urlsplit(url).netloc
    for attempt in range(0 if host in _failing_hosts else 2):
        try:
            return _git(*args)
        except util.CommandError:
            time.sleep(RETRY_DELAY * 2**attempt)
    try:
        return _git(*args)
    except util.CommandError:
        _failing_hosts.add(host)
        raise


def _git_error(e: util.CommandError) -> str:
    lines = [ln.strip() for ln in e.output.strip().splitlines() if ln.strip()]
    return lines[-1] if lines else f"git exited with status {e.returncode}"


def aur_git_sources(pkgbase: str) -> list[tuple[str, str]]:
    """Where the git history of an AUR package base lives, as (url, ref) pairs:
    the AUR, then its mirror."""
    sources = [(f"{AUR}/{pkgbase}.git", "HEAD")]
    if AUR_MIRROR:
        sources.append((AUR_MIRROR, f"refs/heads/{pkgbase}"))
    return sources


def _fetch_failed(pkgbase: str, errors: list[str], missing: str = "") -> FetchError:
    hint = ("Check the network connection and https://status.archlinux.org, then run the build again."
            if not missing else
            f"Commit {missing} is gone: the package's history was rewritten or it left the AUR (or the mirror "
            "has not caught up yet). Pin current commits with scripts/build-packages.sh --update-lock.")
    return FetchError(f"could not fetch the AUR package {pkgbase}:\n" + "\n".join(f"  {e}" for e in errors)
                      + "\n" + hint)


def aur_head(pkgbase: str) -> str:
    """The current commit of an AUR package base."""
    errors = []
    for url, ref in aur_git_sources(pkgbase):
        try:
            out = _git_network(url, "ls-remote", url, ref).split()
        except util.CommandError as e:
            errors.append(f"{url} ({ref}): {_git_error(e)}")
            continue
        if not out:
            raise FetchError(f"{pkgbase} is not on the AUR: {url} has no {ref}")
        return out[0]
    raise _fetch_failed(pkgbase, errors)


def _has_commit(repo: Path, commit: str) -> bool:
    return subprocess.run(["git", "-C", str(repo), "cat-file", "-e", f"{commit}^{{commit}}"],
                          capture_output=True).returncode == 0


def clone_aur(pkgbase: str, commit: str, workdir: Path) -> Path:
    """A checkout of ``pkgbase`` at ``commit``. The network is used only when
    the commit is not in the local clone yet: the AUR first, then its mirror."""
    dest = workdir / "aur" / pkgbase
    if not (dest / ".git").is_dir():
        dest.mkdir(parents=True, exist_ok=True)
        _git("init", "--quiet", str(dest))
    errors, missing = [], ""
    for url, ref in aur_git_sources(pkgbase):
        if _has_commit(dest, commit):
            break
        try:
            _git_network(url, "-C", str(dest), "fetch", "--quiet", "--no-tags", url, ref)
        except util.CommandError as e:
            errors.append(f"{url} ({ref}): {_git_error(e)}")
            continue
        if not _has_commit(dest, commit):
            errors.append(f"{url} ({ref}): has no commit {commit}")
            missing = commit
    if not _has_commit(dest, commit):
        raise _fetch_failed(pkgbase, errors, missing)
    _git("-C", str(dest), "checkout", "--quiet", "--force", "--detach", commit)
    _git("-C", str(dest), "clean", "-qfdx")
    return dest


def locked_lookup(lock: dict, workdir: Path) -> Callable[[list[str]], dict[str, Node]]:
    """AUR lookups answered from the pinned commits (reproducible builds)."""
    by_name: dict[str, Node] = {}
    for base, entry in sorted(lock.get("packages", {}).items()):
        d = clone_aur(base, entry["commit"], workdir)
        info = parse_srcinfo((d / ".SRCINFO").read_text())
        node = Node(base, "aur", info, path=str(d), commit=entry["commit"])
        for name in sorted(node.names()):
            by_name.setdefault(name, node)
        for name in entry.get("for", []):
            by_name.setdefault(name, node)

    def lookup(names: list[str]) -> dict[str, Node]:
        return {n: by_name[n] for n in names if n in by_name}

    return lookup


def pacman_lookup(conf: Path) -> Callable[[list[str]], set[str]]:
    """Which names the binary repositories satisfy (by name or provides)."""

    def check(names: list[str]) -> set[str]:
        res = subprocess.run(["pacman", "--config", str(conf), "-Spdd", "--noconfirm", "--print-format", "%n", *names],
                             capture_output=True, text=True)
        missing = set(re.findall(r"target not found: (\S+)", res.stderr + res.stdout))
        return {n for n in names if n not in missing}

    return check


def build_pacman_conf(b: Branding, repo: Path, archive_date: str = "", multilib: bool = True) -> str:
    """pacman.conf text for the build host and mkarchiso: the repository
    being built (``repo``) first. The section name must match the database
    repo-add writes there (``<repo_name>.db``), or pacman cannot sync it."""
    text = pacmanconf.render("build", b, archive_date=archive_date, multilib=multilib)
    local = f"[{b.repo_name}]\nSigLevel = Optional TrustAll\nServer = file://{repo.resolve()}\n\n"
    return text.replace("[endeavouros]", local + "[endeavouros]", 1)


def build_conf(b: Branding, repo: Path, workdir: Path, multilib: bool = True) -> Path:
    """pacman.conf for the build's own queries and downloads on the host,
    written to ``workdir``. Its databases live in ``<workdir>/pacman-db``:
    the host's are never refreshed (that would set up a partial upgrade)."""
    workdir = workdir.resolve()
    conf = workdir / "pacman-build.conf"
    text = build_pacman_conf(b, repo, os.environ.get("ARCHIVE_DATE", ""), multilib)
    (workdir / "pacman-db").mkdir(parents=True, exist_ok=True)
    conf.write_text(text.replace("[options]\n", f"[options]\nDBPath = {workdir / 'pacman-db'}/\n", 1))
    return conf


# ---------------------------------------------------------------------------
# Building
# ---------------------------------------------------------------------------


KEYSERVERS = ("hkps://keyserver.ubuntu.com", "hkps://keys.openpgp.org")
CHROOT_PACKAGES = ["base-devel", "git"]
CHROOT_USER = "builder"
CHROOT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/bin"


def _has_verify(pkgbuild: Path) -> bool:
    try:
        return re.search(r"(?m)^\s*verify\s*\(\s*\)", pkgbuild.read_text(errors="replace")) is not None
    except OSError:
        return False


class Builder:
    """Builds package bases with makepkg in a build chroot, ``<workdir>/chroot``.

    The chroot is made with pacstrap from the build configuration (which
    knows the repository being built). Each build brings it up to date,
    installs the package's dependencies there as root (so makepkg never needs
    sudo), and removes them again afterwards, so every package builds from
    the same base; the host's packages and pacman databases are never
    touched. The working directories, the repository and the host's package
    cache are bind-mounted into the chroot at their own paths, in a private
    mount namespace: nothing stays mounted when a command ends, even if it
    is killed. makepkg runs as ``builder`` with the uid of ``user`` (who owns
    the working directories); source signatures are checked against the
    build's own keyring, ``<workdir>/gnupg``."""

    def __init__(self, b: Branding, repo: Path, workdir: Path, conf: Path, user: str, runner: util.Runner,
                 sign_key: str = "", extra_makedepends: dict[str, list[str]] | None = None):
        self.b = b
        self.repo = repo.resolve()
        self.workdir = workdir.resolve()
        self.conf = conf.resolve()
        self.user = user
        self.runner = runner
        self.sign_key = sign_key
        # Build dependencies PKGBUILDs forget to declare (packages/repo.toml, [aur.makedepends]).
        self.extra_makedepends = extra_makedepends or {}
        self.db = self.repo / f"{b.repo_name}.db.tar.gz"
        self.root = self.workdir / "chroot"
        self.chroot_conf = self.workdir / "pacman-chroot.conf"
        self.gnupg = self.workdir / "gnupg"
        self.shared = [self.workdir / d for d in ("src", "out", "sources", "makepkg", "gnupg")] + [self.workdir.parent / "tools", self.repo]
        if Path("/var/cache/pacman/pkg").is_dir():  # the host's package cache, shared
            self.shared.append(Path("/var/cache/pacman/pkg"))
        pw = pwd.getpwnam(user) if user else None
        self.uid, self.gid = (pw.pw_uid, pw.pw_gid) if pw else (os.getuid(), os.getgid())
        self.base: set[str] | None = None

    # -- the chroot ---------------------------------------------------------

    def chroot(self, *cmd: str) -> list[str]:
        """``cmd`` as root in the chroot, with a clean environment."""
        root = str(self.root)
        mounts = [f"mount --bind {shlex.quote(root)} {shlex.quote(root)}"]
        for d in self.shared:
            inside = shlex.quote(root + str(d))
            mounts.append(f"mkdir -p {inside} && mount --bind {shlex.quote(str(d))} {inside}")
        script = " && ".join(mounts) + ' && exec arch-chroot "$0" "$@"'
        return ["unshare", "--mount", "--propagation", "private", "--", "sh", "-c", script, root,
                "env", "-i", f"PATH={CHROOT_PATH}", "LANG=C.UTF-8", *cmd]

    def as_builder(self, cwd: Path, *cmd: str) -> list[str]:
        return self.chroot("runuser", "-u", CHROOT_USER, "--", "sh", "-c", 'cd "$0" && exec "$@"', str(cwd), *cmd)

    def _query(self, cmd: list[str], ok: tuple[int, ...] = (0,)) -> str:
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode not in ok:
            raise util.CommandError(cmd, res.returncode, res.stderr or res.stdout)
        return res.stdout

    def _installed(self) -> set[str]:
        return set(self._query(self.chroot("pacman", "-Qq")).split())

    def prepare(self) -> None:
        self.repo.mkdir(parents=True, exist_ok=True)
        if not self.db.exists():
            self.runner.run(["repo-add", str(self.db)])
        for d in self.shared:
            d.mkdir(parents=True, exist_ok=True)
            if os.geteuid() == 0:
                os.chown(d, self.uid, self.gid)
        # Summit's PKGBUILD expects the forecast app at ../../../tools/halcyon-forecast
        # relative to its package workdir. Stage it and bind-mount it into the
        # build chroot instead of assuming the host checkout is visible there.
        forecast_source = paths.DATA_ROOT / "desktop" / "dots" / "tools" / "halcyon-forecast"
        forecast_target = self.workdir.parent / "tools" / "halcyon-forecast"
        if not forecast_source.is_dir():
            raise FileNotFoundError(f"Required local source is missing: {forecast_source}")
        if forecast_target.exists():
            shutil.rmtree(forecast_target)
        shutil.copytree(forecast_source, forecast_target)
        if os.geteuid() == 0:
            for item in [forecast_target, *forecast_target.rglob("*")]:
                if not item.is_symlink():
                    os.chown(item, self.uid, self.gid)
        self.gnupg.chmod(0o700)
        # The chroot's pacman.conf: the build configuration, with the chroot's own databases.
        text = "".join(ln for ln in self.conf.read_text().splitlines(keepends=True) if not ln.startswith("DBPath"))
        self.chroot_conf.write_text(text)
        if not (self.root / "etc" / "arch-release").exists():
            self.root.mkdir(parents=True, exist_ok=True)
            print(f"Creating the build chroot {self.root}")
            self.runner.run(["unshare", "--mount", "--propagation", "private", "--", "sh", "-c",
                             'mount --bind "$0" "$0" && exec pacstrap -C "$1" -c "$0" "${@:2}"',
                             str(self.root), str(self.chroot_conf), *CHROOT_PACKAGES])
        if self.runner.dry_run:
            return
        shutil.copyfile(self.chroot_conf, self.root / "etc" / "pacman.conf")
        # pacstrap leaves out /etc/hostname, which every installed system has (the installer writes it), and which
        # packages' own tests can rely on: spire's look for it.
        hostname = self.root / "etc" / "hostname"
        if not hostname.exists():
            hostname.write_text("buildhost\n")
        makepkg_conf = self.root / "etc" / "makepkg.conf.d"
        makepkg_conf.mkdir(exist_ok=True)
        shutil.copyfile(paths.DATA_ROOT / "packages" / "makepkg-downloads.conf", makepkg_conf / "downloads.conf")
        for name in ("mirrorlist", "endeavouros-mirrorlist"):
            if (Path("/etc/pacman.d") / name).is_file():
                shutil.copyfile(Path("/etc/pacman.d") / name, self.root / "etc" / "pacman.d" / name)
        uid, gid, user = self.uid, self.gid, CHROOT_USER
        self.runner.run(self.chroot("sh", "-c", f"getent group {gid} >/dev/null || groupadd -g {gid} {user}; "
                                    f"if id -u {user} >/dev/null 2>&1; then usermod -u {uid} -g {gid} {user}; "
                                    f"else useradd -m -u {uid} -g {gid} {user}; fi"))

    def refresh(self) -> None:
        """Bring the chroot up to date (it also sees packages built so far)
        and note what it holds before a build installs anything."""
        self.runner.run(self.chroot("pacman", "-Syu", "--noconfirm"))
        if not self.runner.dry_run:
            self.base = self._installed()

    def install_deps(self, node: Node) -> None:
        # Not the package base's own split packages (nvidia-580xx-settings needs
        # libxnvctrl-580xx, built alongside it); checks run for local packages only.
        deps = node.needs(check=node.origin != "aur")
        deps += [d for d in self.extra_makedepends.get(node.pkgbase, []) if d not in deps]
        if not deps:
            return
        missing = deps if self.runner.dry_run else self._query(self.chroot("pacman", "-T", *deps), ok=(0, 127)).split()
        if missing:
            self.runner.run(self.chroot("pacman", "-S", "--needed", "--noconfirm", "--asdeps", *missing))

    def reset(self) -> None:
        """Remove what the last build installed into the chroot."""
        if self.base is None or self.runner.dry_run:
            return
        extra = sorted(self._installed() - self.base)
        self.base = None
        if extra:
            self.runner.run(self.chroot("pacman", "-Rn", "--noconfirm", *extra))

    def import_keys(self, node: Node) -> None:
        """Fetch the keys a PKGBUILD's validpgpkeys names into the build keyring."""
        gpg = ["env", f"GNUPGHOME={self.gnupg}", "gpg", "--batch"]
        for key in node.info.validpgpkeys:
            if not self.runner.dry_run and subprocess.run(self.as_builder(self.gnupg, *gpg, "--list-keys", key),
                                                          capture_output=True).returncode == 0:
                continue
            for i, server in enumerate(KEYSERVERS):
                try:
                    self.runner.run(self.as_builder(self.gnupg, *gpg, "--keyserver", server, "--recv-keys", key))
                    break
                except util.CommandError as e:
                    if i == len(KEYSERVERS) - 1:
                        raise FetchError(f"{node.pkgbase}: could not fetch PGP key {key} (it verifies the "
                                         f"package's sources) from {', '.join(KEYSERVERS)}:\n  {_git_error(e)}") from e

    def cleanup(self) -> None:
        self.reset()

    # -- building -----------------------------------------------------------

    def built(self, node: Node) -> list[Path]:
        return sorted(p for name in node.info.pkgnames
                      for p in self.repo.glob(f"{name}-{node.info.version}-*.pkg.tar.*") if not p.name.endswith(".sig"))

    def build(self, node: Node, force: bool = False) -> list[Path]:
        if self.built(node) and not force:
            return []
        work = self.workdir / "src" / node.pkgbase
        out = self.workdir / "out" / node.pkgbase
        for d in (work, out):
            if d.exists():
                shutil.rmtree(d)
        shutil.copytree(Path(node.path), work, ignore=shutil.ignore_patterns(".git", "src", "pkg"))
        out.mkdir(parents=True)
        if os.geteuid() == 0:
            self.runner.run(["chown", "-R", f"{self.uid}:{self.gid}", str(work), str(out)])
        self.refresh()
        try:
            self.install_deps(node)
            self.import_keys(node)
            # makepkg runs a PKGBUILD's verify() in the PKGBUILD's directory,
            # and verify() functions (cosign, minisign...) open the downloaded
            # files there: such packages download into their own directory.
            srcdest = work if _has_verify(work / "PKGBUILD") else self.workdir / "sources"
            env = ["env", f"PKGDEST={out}", f"SRCDEST={srcdest}",
                   f"BUILDDIR={self.workdir / 'makepkg'}", f"GNUPGHOME={self.gnupg}",
                   f"MAKEFLAGS=-j{os.cpu_count() or 2}", f"CMAKE_BUILD_PARALLEL_LEVEL={os.cpu_count() or 2}"]
            if "SOURCE_DATE_EPOCH" in os.environ:
                env.append(f"SOURCE_DATE_EPOCH={os.environ['SOURCE_DATE_EPOCH']}")
            cmd = [*env, "makepkg", "--noconfirm", "--cleanbuild", "--clean", "--force", "--noprogressbar"]
            if node.origin == "aur":
                cmd.append("--nocheck")  # upstream test suites are not the distribution's to run
            self.runner.run(self.as_builder(work, *cmd))
        finally:
            self.reset()
        pkgs = sorted(p for p in out.glob("*.pkg.tar.*") if not p.name.endswith(".sig"))
        if not pkgs and not self.runner.dry_run:
            raise util.CommandError(cmd, 0, f"{node.pkgbase}: makepkg produced no packages")
        if self.sign_key:  # with the user's own keyring and agent, outside the chroot
            as_user = ["runuser", "-u", self.user, "--"] if self.user and os.geteuid() == 0 else []
            for p in pkgs:
                self.runner.run([*as_user, "gpg", "--batch", "--yes", "--detach-sign", "--no-armor",
                                 "--local-user", self.sign_key, str(p)])
        for p in sorted(out.iterdir()):
            shutil.copyfile(p, self.repo / p.name)
        add = ["repo-add", "--new", "--remove", "--prevent-downgrade"]
        if self.sign_key:
            add += ["--sign", "--key", self.sign_key]
        self.runner.run([*add, str(self.db), *[str(self.repo / p.name) for p in pkgs]])
        return [self.repo / p.name for p in pkgs]


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def write_lock(plan: Plan, path: Path, head: Callable[[str], str] | None = None) -> dict:
    """Pin every AUR package of ``plan`` to its current AUR git commit."""
    head = head or aur_head
    lock: dict = {"generated_by": f"distrokit {__version__}", "packages": {}}
    for base in plan.order:
        node = plan.nodes[base]
        if node.origin != "aur":
            continue
        wanted_for = sorted(n for n in node.names() if n not in node.info.pkgnames)
        lock["packages"][base] = {"version": node.info.version, "commit": head(base),
                                  **({"for": wanted_for} if wanted_for else {})}
    path.write_text(json.dumps(lock, indent=2, sort_keys=True) + "\n")
    print(f"wrote {path.name} ({len(lock['packages'])} AUR packages)")
    return lock


def _load_lock(src: Path) -> dict:
    path = src / LOCK_FILE
    return json.loads(path.read_text()) if path.is_file() else {"packages": {}}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="distrokit.build.packages", description=__doc__.splitlines()[0])
    p.add_argument("action", choices=["render", "lock", "plan", "build"])
    p.add_argument("--out", default="build/pkgbuild", help="where PKGBUILDs are rendered")
    p.add_argument("--work", default="build/packages", help="scratch directory")
    p.add_argument("--repo", default="build/repo", help="pacman repository to build into")
    p.add_argument("--user", default=os.environ.get("BUILD_USER", "builder"), help="unprivileged build user")
    p.add_argument("--only", nargs="*", default=[], help="build only these package bases")
    p.add_argument("--edition", choices=("standard", "nano"), default="standard",
                   help="package set to build (Nano builds only its live/profile dependency closure)")
    p.add_argument("--profile", default="standard", help="installation profile used by the Nano package set")
    p.add_argument("--force", action="store_true", help="rebuild packages already in the repository")
    p.add_argument("--no-multilib", action="store_true")
    p.add_argument("--sign", default=os.environ.get("GPGKEY", ""), help="GPG key to sign packages and the database")
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args(argv)
    b = load_branding()
    src = paths.DATA_ROOT
    out, work, repo = Path(a.out), Path(a.work), Path(a.repo)

    rendered = render(out, b, src)
    if a.action == "render":
        for r in rendered:
            print(r)
        return 0

    conf = build_conf(b, repo, work, multilib=not a.no_multilib)
    runner = util.Runner(log=print, dry_run=a.dry_run)
    exclude = load_manifest(src)["aur"].get("exclude", [])
    local = local_nodes(out, src, a.user)
    in_repos = pacman_lookup(conf)
    if not repo.joinpath(f"{b.repo_name}.db.tar.gz").exists():
        repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["repo-add", str(repo / f"{b.repo_name}.db.tar.gz")], check=True)
    subprocess.run(["pacman", "--config", str(conf), "-Sy"], check=False)

    if a.action == "lock" or not (src / LOCK_FILE).is_file():
        if a.action != "lock":
            print(f"No {LOCK_FILE} yet: resolving the AUR packages and pinning them to their current commits. "
                  "Commit the new file so later builds use exactly these versions.")
        plan = resolve(wanted_packages(b, src, edition=a.edition, profile=a.profile), local, in_repos, aur_rpc_lookup, exclude=exclude)
        print(plan.describe())
        write_lock(plan, src / LOCK_FILE)
        if a.action == "lock" or plan.unresolved:
            return 1 if plan.unresolved else 0

    lookup = locked_lookup(_load_lock(src), work)
    plan = resolve(wanted_packages(b, src, edition=a.edition, profile=a.profile), local, in_repos, lookup, exclude=exclude)
    print(plan.describe())
    if plan.unresolved:
        print(f"\nSome packages are neither in the repositories nor in {LOCK_FILE}. "
              "Run `scripts/build-packages.sh --update-lock` (or remove them from the package lists).")
        return 1
    if a.action == "plan":
        return 0

    builder = Builder(b, repo, work, conf, a.user, runner, a.sign, load_manifest(src)["aur"].get("makedepends", {}))
    builder.prepare()
    try:
        for base in plan.order:
            if a.only and base not in a.only:
                continue
            node = plan.nodes[base]
            made = builder.build(node, force=a.force)
            print(f"{base}: " + (", ".join(p.name for p in made) if made else "already built"))
    finally:
        builder.cleanup()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (FetchError, util.CommandError) as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)
