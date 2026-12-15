"""Deploy the desktop (the dots repository plus the distribution layer) into a
user's home directory.

This follows the file-copy step of the dots' own installer
(``sdata/subcmd-install/3.files-legacy.sh``) so the result is what upstream
expects, with three differences that make it safe to run unattended and on
updates:

* it never needs a TTY, sudo or network;
* files the user changed since the last deployment are backed up before they
  are replaced, and files the user created are never deleted;
* a manifest of deployed files (``~/.local/state/<id>/desktop-manifest.json``)
  lets updates and ``reset-desktop`` know exactly what the desktop owns.

Upstream's rule stays: ``~/.config/hypr/custom`` belongs to the user and is
only created, never overwritten (except by an explicit reset, which backs it
up first).
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .. import paths, util
from ..branding import Branding, load as load_branding

# fastfetch: the distribution ships its own (/etc/xdg/fastfetch/config.jsonc, its logo and colours). Halcyon's
# ~/.config/fastfetch would take its place, so it is not deployed, and copies deployed before are pruned.
MISC_EXCLUDE = {"quickshell", "fish", "hypr", "fontconfig", "fastfetch"}
# Halcyon's own updater pulls the dots repository into the home directory. Here
# the desktop is pinned and updated with the distribution's packages, so its
# units are not deployed (Hyprland's attempt to enable the timer then does
# nothing).
NOT_DEPLOYED = {".config/systemd/user/halcyon-update.service", ".config/systemd/user/halcyon-update.timer"}
# User timers upstream's installer enables (sdata/subcmd-install/6.auto-theme.sh).
USER_TIMERS = ("halcyon-auto-theme.timer",)
# Upstream's icon was renamed with Halcyon 2.0; the old name is kept for older pins.
SHARED_ICONS = ("halcyon.svg", "halcyon-hyper.svg", "illogical-impulse.svg")
ENTRY_ANCHOR = 'require("hyprland.halcyon")'


def dots_dir() -> Path:
    return paths.data("desktop", "dots")


def overlay_dir() -> Path:
    return paths.data("desktop", "overlay")


def branding_wallpapers_dir() -> Path:
    return paths.data("branding", "generated", "wallpapers")


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


@dataclass
class UserSettings:
    """Choices made in the installer that end up in the user's own files."""

    keyboard_layout: str = "us"
    keyboard_variant: str = ""
    monitors: list[dict[str, Any]] = field(default_factory=list)  # {connector, scale}
    apps: dict[str, str] = field(default_factory=dict)  # variables.lua: terminal, browser, ...


@dataclass
class DeployReport:
    written: list[str] = field(default_factory=list)
    backed_up: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    backup_dir: str = ""


class Deployer:
    def __init__(self, home: Path, branding: Branding | None = None, *, dots: Path | None = None,
                 overlay: Path | None = None, wallpapers: Path | None = None,
                 log: Callable[[str], None] | None = None, visible_home: Path | None = None):
        """``home`` is where files are written; ``visible_home`` is the path
        the user will see (differs during installation, e.g. /mnt/home/x)."""
        self.home = Path(home)
        self.visible_home = Path(visible_home or home)
        self.branding = branding or load_branding()
        self.dots = Path(dots or dots_dir())
        self.overlay = Path(overlay or overlay_dir())
        self.wallpapers = Path(wallpapers or branding_wallpapers_dir())
        self.log = log or (lambda _m: None)
        self.state = self.home / ".local" / "state" / self.branding.id
        self.manifest_path = self.state / "desktop-manifest.json"
        self.config = self.home / ".config"
        self.report = DeployReport()
        self._manifest: dict[str, str] = {}
        self._new_manifest: dict[str, str] = {}
        self._backup_root: Path | None = None
        # Deploy-time changes to the user's copy of upstream files (never to
        # upstream itself), keyed by path relative to home.
        self._transforms: dict[str, Callable[[bytes], bytes]] = {
            ".config/quickshell/Hal/services/FirstRunExperience.qml": self._greeting,
            ".config/systemd/user/halcyon-uwu-agent.service": self._halcyon_uwu_agent_unit,
        }
        # Files whose content comes from the distribution instead of upstream.
        self._overrides: dict[str, Path] = {}

    # -- helpers --------------------------------------------------------------
    def _rel(self, target: Path) -> str:
        return str(target.relative_to(self.home))

    def _backup(self, target: Path) -> None:
        if self._rel(target) in self.report.backed_up:
            return
        if self._backup_root is None:
            self._backup_root = self.state / "desktop-backups" / time.strftime("%Y%m%d-%H%M%S")
            self.report.backup_dir = str(self.visible_home / self._backup_root.relative_to(self.home))
        dest = self._backup_root / self._rel(target)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(target, dest)
        self.report.backed_up.append(self._rel(target))

    def _install(self, src: Path, target: Path, *, content: bytes | None = None, overwrite: bool = True) -> None:
        rel = self._rel(target)
        if rel in NOT_DEPLOYED:
            return
        if content is None and rel in self._overrides:
            src = self._overrides[rel]
        data = content if content is not None else src.read_bytes()
        if content is None and rel in self._transforms:
            data = self._transforms[rel](data)
        new_hash = hashlib.sha256(data).hexdigest()
        if target.is_symlink():
            target.unlink()
        if target.exists():
            if not overwrite:
                self.report.kept.append(rel)
                self._new_manifest[rel] = self._manifest.get(rel, _sha(target))
                return
            current = _sha(target)
            if current == new_hash:
                self._new_manifest[rel] = new_hash
                return
            # The user changed a file we deployed (or a file we never deployed
            # is in the way): keep a copy before replacing it. A file written
            # earlier in this same run is ours and needs no backup.
            if self._manifest.get(rel) != current and self._new_manifest.get(rel) != current:
                self._backup(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        if src is not None and src.exists() and os.access(src, os.X_OK) and content is None:
            target.chmod(0o755)
        self._new_manifest[rel] = new_hash
        self.report.written.append(rel)

    def _sync_dir(self, src: Path, dest: Path, exclude: set[str] | None = None, overwrite: bool = True) -> None:
        exclude = exclude or set()
        for path in sorted(src.rglob("*")):
            rel_parts = path.relative_to(src).parts
            if rel_parts[0] in exclude or ".git" in rel_parts:
                continue
            if path.is_dir():
                continue
            target = dest / path.relative_to(src)
            if path.is_symlink():
                link = os.readlink(path)
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.is_symlink() or target.exists():
                    if target.is_symlink() and os.readlink(target) == link:
                        continue
                    if not overwrite:
                        continue
                    if target.is_file() and not target.is_symlink():
                        self._backup(target)
                    target.unlink()
                os.symlink(link, target)
                continue
            self._install(path, target, overwrite=overwrite)

    def _prune(self) -> None:
        """Delete files we deployed last time that upstream no longer ships,
        unless the user changed them. Files the user created are untouched."""
        for rel, old_hash in self._manifest.items():
            if rel in self._new_manifest:
                continue
            target = self.home / rel
            if not target.is_file():
                continue
            if _sha(target) != old_hash:
                self._backup(target)
            target.unlink()
            self.report.removed.append(rel)

    # -- steps ----------------------------------------------------------------
    def deploy(self, settings: UserSettings | None = None, *, first: bool | None = None) -> DeployReport:
        cfg_src = self.dots / "dots" / ".config"
        if not cfg_src.is_dir():
            raise FileNotFoundError(f"desktop configuration not found at {cfg_src} (is the dots submodule checked out?)")
        self._manifest = util.read_json(self.manifest_path, {}) or {}
        first = (not self.manifest_path.exists()) if first is None else first
        self._plan_overrides()

        # Miscellaneous app configs (kitty, foot, fuzzel, Kvantum, matugen, ...)
        for item in sorted(cfg_src.iterdir()):
            if item.name in MISC_EXCLUDE:
                continue
            if item.is_dir():
                self._sync_dir(item, self.config / item.name)
            else:
                self._install(item, self.config / item.name)
        konsole = self.dots / "dots" / ".local" / "share" / "konsole"
        if konsole.is_dir():
            self._sync_dir(konsole, self.home / ".local" / "share" / "konsole")

        # Quickshell (the bar, sidebars, overview...), Fish, fontconfig.
        self._sync_dir(cfg_src / "quickshell", self.config / "quickshell")
        self._sync_dir(cfg_src / "fish", self.config / "fish", exclude={"conf.d"})
        self._sync_dir(cfg_src / "fontconfig", self.config / "fontconfig")

        # Hyprland: upstream defaults, entry point with our layer, lock/idle.
        hypr_src = cfg_src / "hypr"
        hypr = self.config / "hypr"
        self._sync_dir(hypr_src / "hyprland", hypr / "hyprland")
        old_conf = hypr / "hyprland.conf"
        if old_conf.exists() and not old_conf.is_symlink():
            old_conf.rename(hypr / "hyprland.conf.old")  # as upstream: the Lua config replaces it
        self._install(hypr_src / "hyprland.lua", hypr / "hyprland.lua",
                      content=self.entry_point((hypr_src / "hyprland.lua").read_text()).encode())
        for name in ("hyprlock.conf", "hypridle.conf"):
            self._install(hypr_src / name, hypr / name, overwrite=True)
        hyprlock_dir = hypr_src / "hyprlock"
        if hyprlock_dir.is_dir():
            self._sync_dir(hyprlock_dir, hypr / "hyprlock")
        custom_exists = (hypr / "custom").exists()
        self._sync_dir(hypr_src / "custom", hypr / "custom", overwrite=False)
        layer_src = self.overlay / "hypr" / "init.lua.in"
        self._install(layer_src, hypr / self.branding.id / "init.lua",
                      content=self.branding.render(layer_src.read_text()).encode())

        icons_src = self.dots / "dots" / ".local" / "share" / "icons"
        icons = self.home / ".local" / "share" / "icons"
        for name in SHARED_ICONS:
            if (icons_src / name).is_file():
                self._install(icons_src / name, icons / name)
        # Halcyon cursors (XCursor and hyprcursor; the aliases are symlinks).
        if (icons_src / "Halcyon-Cursors").is_dir():
            self._sync_dir(icons_src / "Halcyon-Cursors", icons / "Halcyon-Cursors")

        # Wallpapers into the folder the wallpaper picker opens; the
        # distribution's own wallpaper becomes the first-run default.
        walls = self.home / "Pictures" / "Wallpapers"
        for src_dir in (self.dots / "wallpapers", self.wallpapers):
            if src_dir.is_dir():
                for wp in sorted(src_dir.iterdir()):
                    if wp.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
                        self._install(wp, walls / wp.name, overwrite=False)
        self._customise_shell()

        # Upstream's own bookkeeping, so its `./setup uninstall` keeps working.
        ii = self.config / "illogical-impulse"
        ii.mkdir(parents=True, exist_ok=True)
        (ii / "installed_true").touch()
        listing = sorted(str(self.visible_home / rel) for rel in self._new_manifest)
        (ii / "installed_listfile").write_text("\n".join(listing) + "\n")

        # ydotool is a user service upstream enables for the on-screen keyboard.
        wants = self.config / "systemd" / "user" / "default.target.wants"
        wants.mkdir(parents=True, exist_ok=True)
        link = wants / "ydotool.service"
        if not link.exists() and not link.is_symlink():
            os.symlink("/usr/lib/systemd/user/ydotool.service", link)
        timers = self.config / "systemd" / "user" / "timers.target.wants"
        for timer in USER_TIMERS:
            unit = self.config / "systemd" / "user" / timer
            link = timers / timer
            if unit.is_file() and not link.exists() and not link.is_symlink():
                timers.mkdir(parents=True, exist_ok=True)
                os.symlink(f"{self.visible_home}/.config/systemd/user/{timer}", link)

        if settings is not None and (first or not custom_exists):
            self.write_user_settings(settings)

        self._prune()
        util.write_json(self.manifest_path, self._new_manifest)
        return self.report

    def entry_point(self, upstream: str) -> str:
        """Upstream's hyprland.lua with the distribution layer inserted after
        Halcyon and before ~/.config/hypr/custom."""
        block = (
            f"\n-- {self.branding.pretty_name} layer (see ~/.config/hypr/{self.branding.id}/init.lua) --\n"
            f'if is_file_exists(HOME .. "/.config/hypr/{self.branding.id}/init.lua") then\n'
            f'    require("{self.branding.id}.init")\n'
            "end\n"
        )
        if ENTRY_ANCHOR in upstream:
            return upstream.replace(ENTRY_ANCHOR, ENTRY_ANCHOR + "\n" + block, 1)
        marker = "-- Custom configurations --"
        if marker in upstream:
            return upstream.replace(marker, block.lstrip("\n") + "\n" + marker, 1)
        return upstream.rstrip("\n") + "\n" + block

    def _customise_shell(self) -> None:
        """The distribution's wallpaper becomes the shell's first-run default
        (in the user's copy; upstream's file is untouched). It is applied as
        an override while syncing, so redeploying does not rewrite it."""
        qs = self.config / "quickshell" / "ii"
        target = qs / "assets" / "images" / "default_wallpaper.png"
        src = self._overrides.get(self._rel(target))
        if src is not None and target.parent.is_dir() and self._rel(target) not in self._new_manifest:
            self._install(src, target)  # upstream stopped shipping the file

    def _plan_overrides(self) -> None:
        default_wp = sorted(self.wallpapers.glob("*-default.png")) if self.wallpapers.is_dir() else []
        if default_wp:
            target = self.config / "quickshell" / "ii" / "assets" / "images" / "default_wallpaper.png"
            self._overrides[self._rel(target)] = default_wp[0]

    def _greeting(self, data: bytes) -> bytes:
        text = data.decode("utf-8")
        text = re.sub(r'(property string firstRunNotifSummary: )"[^"]*"',
                      lambda m: f'{m.group(1)}"Welcome to {self.branding.pretty_name}"', text)
        return text.encode("utf-8")

    def _halcyon_uwu_agent_unit(self, data: bytes) -> bytes:
        """Keep Halcyon's password agent startable from its own Hyprland hook.

        Halcyon already starts this user unit from init.lua after importing the
        compositor environment. Its extra hyprctl version ExecCondition can
        race the Hyprland control socket at login and make systemd skip the
        agent, leaving NetworkManager without a Wi-Fi password provider.
        """
        text = data.decode("utf-8")
        if "halcyon_uwu.py" not in text or "ExecStart=" not in text:
            return data
        lines = text.splitlines(keepends=True)
        cleaned = []
        for line in lines:
            if line.startswith("# Only inside a running Hyprland") or line.startswith("ExecCondition="):
                continue
            cleaned.append(line)
        return "".join(cleaned).encode("utf-8")

    def write_user_settings(self, s: UserSettings) -> None:
        custom = self.config / "hypr" / "custom"
        custom.mkdir(parents=True, exist_ok=True)
        head = f"-- Written by the {self.branding.name} installer. This file is yours: edit it freely.\n"
        general = head + (
            "-- Keyboard layout chosen during installation.\n"
            "hl.config({\n    input = {\n"
            f'        kb_layout = "{_lua_str(s.keyboard_layout)}",\n'
            f'        kb_variant = "{_lua_str(s.keyboard_variant)}"\n'
            "    }\n})\n"
        )
        if s.monitors:
            general += "\n-- Displays found during installation, with a scale suited to their pixel density.\n"
            general += "-- `hyprctl monitors` lists names; change `scale` to taste (1, 1.25, 1.5, 2...).\n"
            for m in s.monitors:
                general += (
                    f'hl.monitor({{ output = "{_lua_str(m["connector"])}", mode = "preferred", '
                    f'position = "auto", scale = {float(m["scale"]):g} }})\n'
                )
        variables = head + "-- Default applications for the keybinds (Super+Enter, Super+E, ...).\n"
        for key in ("terminal", "fileManager", "browser", "codeEditor", "officeSoftware", "textEditor",
                    "volumeMixer", "taskManager"):
            if s.apps.get(key):
                variables += f'{key} = "{_lua_str(s.apps[key])}"\n'
        for name, content in (("general.lua", general), ("variables.lua", variables)):
            target = custom / name
            if target.exists() and target.read_text().strip() and head not in target.read_text():
                upstream = self.dots / "dots" / ".config" / "hypr" / "custom" / name
                if not (upstream.exists() and upstream.read_text() == target.read_text()):
                    self._backup(target)
            target.write_text(content)
            self.report.written.append(self._rel(target))
            self._new_manifest[self._rel(target)] = hashlib.sha256(content.encode()).hexdigest()

    # -- reset ----------------------------------------------------------------
    def reset(self, settings: UserSettings | None = None) -> DeployReport:
        """Back up everything the desktop owns (and custom/), then deploy fresh."""
        manifest = util.read_json(self.manifest_path, {}) or {}
        for rel, deployed_hash in manifest.items():
            target = self.home / rel
            if target.is_file() and not target.is_symlink() and _sha(target) != deployed_hash:
                self._backup(target)
        custom = self.config / "hypr" / "custom"
        if custom.is_dir():
            for f in custom.rglob("*"):
                if f.is_file():
                    self._backup(f)
            shutil.rmtree(custom)
        if self.manifest_path.exists():
            self.manifest_path.unlink()
        backup_root = self._backup_root
        report = self.deploy(settings, first=True)
        self._backup_root = backup_root
        return report


def _lua_str(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _first_installed_launcher(installed: set[str], candidates: tuple[tuple[str, str], ...]) -> str:
    """Build a launch_first_available command from installed distro packages.

    The dots own the launcher and its fallback semantics; the distro only
    supplies the candidates it actually has. This avoids duplicate installs.
    """
    import shlex

    commands = [command for package, command in candidates if package in installed]
    if not commands:
        return ""
    helper = "~/.config/hypr/hyprland/scripts/launch_first_available.sh"
    return helper + " " + " ".join(shlex.quote(command) for command in commands)


def default_apps(installed: set[str], editor_command: str = "") -> dict[str, str]:
    """Unify dots app roles with the distro's installed tools and applications.

    Candidate order is the preference order. Only packages present in the
    installed-package inventory are emitted; when a role has no match, the
    upstream launcher's cross-distro candidates remain in control. TUI-only
    replacements are used only when an installed terminal can host them.
    """
    candidates = {
        "terminal": (
            ("alacritty", "alacritty"), ("konsole", "konsole"), ("foot", "foot"),
            ("kitty", "kitty -1"), ("wezterm", "wezterm"), ("gnome-console", "kgx"),
            ("xterm", "xterm"),
        ),
        "fileManager": (
            ("loaf", "loaf"), ("loaf-git", "loaf"), ("dolphin", "dolphin"),
            ("nautilus", "nautilus"), ("nemo", "nemo"), ("thunar", "thunar"),
        ),
        "browser": (
            ("oynix-bin", "oynix"), ("oynix", "oynix"), ("firefox", "firefox"), ("zen-browser-bin", "zen-browser"),
            ("librewolf", "librewolf"), ("brave-bin", "brave"),
            ("chromium", "chromium"), ("microsoft-edge-stable-bin", "microsoft-edge-stable"),
        ),
        "officeSoftware": (
            ("onlyoffice-bin", "onlyoffice-desktopeditors"),
            ("libreoffice-fresh", "libreoffice"), ("libreoffice-still", "libreoffice"),
            ("wps-office", "wps"),
        ),
        "textEditor": (
            ("kate", "kate"), ("gnome-text-editor", "gnome-text-editor"),
            ("mousepad", "mousepad"), ("emacs", "emacs"),
        ),
        "volumeMixer": (
            ("pavucontrol-qt", "pavucontrol-qt"), ("pavucontrol", "pavucontrol"),
        ),
        "taskManager": (
            ("plasma-systemmonitor", "plasma-systemmonitor --page-name Processes"),
            ("gnome-system-monitor", "gnome-system-monitor"),
        ),
    }
    apps = {}
    for role, choices in candidates.items():
        command = _first_installed_launcher(installed, choices)
        if command:
            apps[role] = command

    # If the distro has a terminal and a TUI monitor but no graphical monitor,
    # wrap btop/htop in the terminal it actually installed.
    if "taskManager" not in apps:
        import shlex

        terminal = next((command for package, command in candidates["terminal"] if package in installed), "")
        monitor = next((command for package, command in (("btop", "btop"), ("htop", "htop"))
                        if package in installed), "")
        if terminal and monitor:
            helper = "~/.config/hypr/hyprland/scripts/launch_first_available.sh"
            apps["taskManager"] = helper + " " + shlex.quote(f"{terminal} -e {monitor}")

    # TUI applications are valid replacements too, but only when a terminal
    # is available. Never emit a bare TUI command into a graphical keybind.
    if "fileManager" not in apps and "yazi" in installed:
        import shlex

        terminal = next((command for package, command in candidates["terminal"] if package in installed), "")
        if terminal:
            helper = "~/.config/hypr/hyprland/scripts/launch_first_available.sh"
            apps["fileManager"] = helper + " " + shlex.quote(f"{terminal} -e yazi")

    if "textEditor" not in apps:
        import shlex

        terminal = next((command for package, command in candidates["terminal"] if package in installed), "")
        editor = next((command for package, command in (("micro", "micro"), ("neovim", "nvim"))
                       if package in installed), "")
        if terminal and editor:
            helper = "~/.config/hypr/hyprland/scripts/launch_first_available.sh"
            apps["textEditor"] = helper + " " + shlex.quote(f"{terminal} -e {editor}")

    # CODE_EDITOR is selected by distro configuration and installed as a feature,
    # so it is authoritative rather than a package-name guess.
    if editor_command:
        apps["codeEditor"] = editor_command
    return apps
