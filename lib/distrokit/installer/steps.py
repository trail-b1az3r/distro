"""The installation itself: an ordered list of steps built from an
:class:`InstallConfig` and the hardware report.

Every step goes through a :class:`~distrokit.util.Runner`, so a dry run
records the exact commands (the installer's summary and the tests use this)
and a real run streams their output to the live log.
"""

from __future__ import annotations

import json
import os
import pwd
import re
import shlex
import shutil
import socket
import stat
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .. import __version__, boot, pacmanconf, paths, pkg, surface, util
from ..ai import backends, tools
from ..branding import Branding, load as load_branding
from ..desktop import deploy as desktop_deploy
from ..gpu import apply as gpu_apply
from ..gpu.plan import build_plan
from ..hardware.report import HardwareReport
from ..profiles import load_editors, load_features, load_profiles, read_list, select_packages
from ..tasks import TaskQueue, queue_for_install
from . import backup, disks, localization
from .config import InstallConfig, resolve_bootloader

Event = Callable[[dict[str, Any]], None]


def _ignore_gpg_runtime_sockets(directory: str, names: list[str]) -> list[str]:
    """Exclude transient GnuPG agent sockets when cloning the seed keyring.

    The live ISO's /etc/pacman.d/gnupg may contain active Unix-domain
    sockets. They are runtime endpoints, not trust-database state, and cannot
    be copied into the installer's private writable keyring.
    """
    return [name for name in names if (Path(directory) / name).is_socket()]


def _has_gpg_public_keyring(gpgdir: Path) -> bool:
    """Recognize GnuPG's legacy keyring and modern keybox databases."""
    for name in ("pubring.gpg", "pubring.kbx"):
        path = gpgdir / name
        if path.is_file() and path.stat().st_size:
            return True
    # GnuPG can keep public keys in keyboxd's database instead of pubring.kbx.
    public_keys = gpgdir / "public-keys.d"
    return public_keys.is_dir() and any(
        path.is_file() and path.stat().st_size for path in public_keys.iterdir()
    )


def _make_gpg_keyring_writable(gpgdir: Path, owner: tuple[int, int] | None = None) -> None:
    """Make the copied live keyring writable by pacman's configured user.

    Pacman 7's live config uses DownloadUser=alpm. Keep the temporary parent
    searchable by that account and make the private keyring tree owned by
    alpm; root can still administer it, while libalpm/GnuPG can update its
    trust database without relying on the SquashFS source modes.
    """
    if owner is None:
        try:
            account = pwd.getpwnam("alpm")
            uid, gid = account.pw_uid, account.pw_gid
        except KeyError:
            # Older pacman images may not define DownloadUser's account.
            uid, gid = os.getuid(), os.getgid()
    else:
        uid, gid = owner

    paths = [*gpgdir.rglob("*"), gpgdir]
    # Restore permissions before changing ownership, so nested read-only
    # directories remain traversable while the tree is being repaired.
    for path in paths:
        if path.is_symlink():
            continue
        mode = stat.S_IMODE(path.stat().st_mode)
        if path.is_dir():
            path.chmod(mode | stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
        elif path.is_file():
            path.chmod(mode | stat.S_IRUSR | stat.S_IWUSR)
    for path in paths:
        if not path.is_symlink():
            os.chown(path, uid, gid)
    gpgdir.chmod(0o700)

MKINITCPIO_HOOKS = "base systemd plymouth autodetect microcode modconf kms keyboard sd-vconsole block sd-encrypt filesystems fsck"
SYSTEM_SERVICES = ["bluetooth.service", "sddm.service", "fstrim.timer",
                   "systemd-timesyncd.service", "power-profiles-daemon.service", "paccache.timer"]
USER_GROUPS = ["wheel", "video", "audio", "input", "i2c"]
ZRAM_SYSCTL = "vm.swappiness = 180\nvm.watermark_boost_factor = 0\nvm.watermark_scale_factor = 125\nvm.page-cluster = 0\n"


class InstallError(RuntimeError):
    pass


@dataclass
class Step:
    id: str
    label: str
    func: Callable[[], None]
    weight: float = 1.0
    critical: bool = True
    destructive: bool = False


def _config_with_gpgdir(config_text: str, gpgdir: Path) -> str:
    """Override pacman's GPGDir while preserving the shipped repository config."""
    updated, count = re.subn(
        r"(?m)^\[options\]\s*$",
        lambda match: f"{match.group(0)}\nGPGDir = {gpgdir}",
        config_text,
        count=1,
    )
    if count != 1:
        raise InstallError("invalid pacman config: missing [options] section")
    return updated


def is_online(host: str = "geo.mirror.pkgbuild.com", port: int = 443, timeout: float = 4.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


# The desktop shells Halcyon can run (halcyon shell NAME).
HALCYON_SHELLS = ("halcyon", "glass", "summit", "macshell", "noctalia")

class Installation:
    def __init__(self, cfg: InstallConfig, report: HardwareReport, *, runner: util.Runner | None = None,
                 branding: Branding | None = None, target: Path | None = None, emit: Event | None = None,
                 online: bool | None = None):
        self.cfg = cfg
        self.hw = report
        self.runner = runner or util.Runner()
        self.branding = branding or load_branding()
        self.target = Path(target or f"/mnt/{self.branding.id}")
        self.emit = emit or (lambda _e: None)
        self.uefi = report.firmware.uefi
        self.bootloader = resolve_bootloader(cfg, self.uefi)
        self.online = (not cfg.offline) if online is None else (online and not cfg.offline)

        profiles = load_profiles()
        if cfg.profile not in profiles:
            raise InstallError(f"unknown profile {cfg.profile}")
        self.profile = profiles[cfg.profile]
        self.selection = select_packages(self.profile, cfg.features, filesystem=cfg.disk.filesystem,
                                         branding=self.branding)
        self.features = self.selection.features
        self.feature_defs = load_features()
        self.surface_info = surface.detect(report)
        self.surface_plan = surface.plan(self.surface_info, cfg.surface_kernel)
        kernels = list(dict.fromkeys(cfg.kernels + (["linux-surface"] if cfg.surface_kernel else [])))
        self.gpu_plan = build_plan(report, kernels=kernels, compute=bool(self.features.get("gpu_compute")),
                                   multilib=cfg.multilib, overrides=cfg.gpu_overrides, branding=self.branding)
        self.backend = backends.select(report, self.gpu_plan, cfg.ai.backend)
        disk = next((d for d in report.disks if d.path == cfg.disk.disk), None)
        self.disk_plan = disks.plan_disks(cfg, disk, uefi=self.uefi, ram_bytes=report.memory.total_bytes,
                                          all_disks=report.disks, required_bytes=int(self.profile.approx_size_gb * 2**30))
        self.state: dict[str, Any] = {"created_partitions": [], "opened": [], "mounted": False, "swap_on": [], "rollback_snapshot": None}
        self.missing_packages: list[str] = []
        self._temp_files: list[Path] = []
        self._temp_dirs: list[Path] = []
        self.warnings: list[str] = list(self.disk_plan.warnings)

    # -- helpers --------------------------------------------------------------
    def log(self, line: str) -> None:
        self.emit({"type": "log", "line": line})

    def run(self, cmd: list[str], **kw) -> util.Result:
        return self.runner.run(cmd, **kw)

    def chroot(self, cmd: list[str], **kw) -> util.Result:
        return boot.in_root(self.runner, self.target, cmd, **kw)

    def t(self, path: str) -> Path:
        return self.target / path.lstrip("/")

    def write(self, path: str, content: str, mode: int = 0o644) -> None:
        self.log(f"write {path}")
        if self.runner.dry_run:
            return
        util.atomic_write(self.t(path), content, mode)

    def uuid(self, device: str) -> str:
        if self.runner.dry_run:
            return f"UUID-OF-{device.rsplit('/', 1)[-1]}"
        out = self.runner.output(["blkid", "-s", "UUID", "-o", "value", device]).strip()
        if not out:
            raise InstallError(f"could not read the UUID of {device}")
        return out

    @property
    def user(self) -> str:
        return self.cfg.user.username

    @property
    def home(self) -> str:
        return f"/home/{self.user}"

    def pacman_conf(self, kind: str) -> Path:
        """Return a pacman config with a writable keyring for live installation.

        The ISO's seed keyring lives in the read-only SquashFS image. Pacman
        and GnuPG update trustdb files while checking package signatures, so
        using that directory directly makes pacstrap fail with "keyring is
        not writable". Copy the pre-populated trust database to /run and point
        the installer config at that writable copy.
        """
        shipped = Path(f"/etc/{self.branding.id}/pacman-{kind}.conf")
        if self.runner.dry_run:
            return shipped
        if shipped.is_file():
            config_text = shipped.read_text()
        else:
            config_text = pacmanconf.render(kind, self.branding, multilib=self.cfg.multilib,
                                            offline_repo=f"/var/cache/{self.branding.id}/repo")

        seed = Path("/etc/pacman.d/gnupg")
        if kind in ("live", "offline") and shipped.is_file() and seed.is_dir():
            runtime = Path(tempfile.mkdtemp(prefix=f"{self.branding.id}-pacman-", dir="/run"))
            # DownloadUser=alpm must be able to traverse to its private GPGDir.
            runtime.chmod(0o755)
            self._temp_dirs.append(runtime)
            gpgdir = runtime / "gnupg"
            shutil.copytree(seed, gpgdir, ignore=_ignore_gpg_runtime_sockets)
            _make_gpg_keyring_writable(gpgdir)
            config_text = _config_with_gpgdir(config_text, gpgdir)
            fd, name = tempfile.mkstemp(prefix=f"{self.branding.id}-pacman-{kind}-", suffix=".conf",
                                        dir=runtime)
            with os.fdopen(fd, "w") as fh:
                fh.write(config_text)
            self._temp_files.append(Path(name))
            return Path(name)

        if shipped.is_file():
            return shipped
        fd, name = tempfile.mkstemp(prefix=f"{self.branding.id}-pacman-{kind}-", suffix=".conf")
        with os.fdopen(fd, "w") as fh:
            fh.write(config_text)
        self._temp_files.append(Path(name))
        return Path(name)

    # -- package set ----------------------------------------------------------
    def packages(self) -> list[str]:
        pk = list(self.selection.packages)
        # Keyring packages must be present even when a custom/minimal profile omits the base list.
        # They are carried in the full offline repository, so this also works with no network.
        pk += ["archlinux-keyring", "endeavouros-keyring"]
        pk += self.cfg.kernels
        # spire-shell: spire's Zsharpend edition with its runtime, built into the distribution repository (so the
        # offline repository has it too), and listed in /etc/shells by its package.
        pk += {"zsh": ["zsh"], "spire": ["spire-shell"], "fish": ["fish"]}.get(self.cfg.user.shell, [])
        micro = self.hw.cpu.microcode_package
        if micro:
            pk.append(micro)
        # GPU: repo packages go into pacstrap; AUR ones too (the offline or
        # distribution repository carries them; missing ones are built later).
        pk += self.gpu_plan.packages + self.gpu_plan.compute_packages + self.gpu_plan.aur_packages
        if self.bootloader == "grub":
            pk += read_list("grub", self.branding)
        if self.cfg.secure_boot == "sbctl":
            pk.append("sbctl")
        if self.hw.virt.guest_list:
            pk += read_list(self.hw.virt.guest_list, self.branding)
        if self.hw.chassis.portable and not self.hw.virt.is_virtual:
            pk += read_list("laptop", self.branding)
            if self.hw.cpu.vendor == "intel":
                pk += read_list("intel-laptop", self.branding)
        for adapter in self.hw.network:
            pk += adapter.extra_packages
        if self.cfg.disk.swap == "zram":
            pk.append("zram-generator")
        wants_ai = self.features.get("hypernix") or self.features.get("assistant", "none") != "none" \
            or self.cfg.ai.model or self.cfg.ai.custom_model
        if wants_ai:
            pk.append(self.backend.llama_package)
        editors = load_editors()
        editor = editors.get(self.branding.get("CODE_EDITOR", "code"))
        if self.features.get("code_editor") and editor and not editor.redistributable:
            # Installed online with yay after the base system (licence).
            pk = [p for p in pk if p != editor.package]
            self.missing_packages.append(editor.package)
        if self.features.get("containers") == "docker":
            pass  # docker group handled in users()
        pk += self.cfg.extra_packages
        if any(p.endswith("-dkms") for p in pk):
            # DKMS modules (NVIDIA, Broadcom Wi-Fi...) build against every kernel's headers.
            pk += [f"{k}-headers" for k in self.cfg.kernels]
        if "linux" not in self.cfg.kernels and "linux-headers" in pk:
            # Development profiles list the standard kernel's headers: use the installed kernels' instead.
            pk = [p for p in pk if p != "linux-headers"] + [f"{k}-headers" for k in self.cfg.kernels]
        return list(dict.fromkeys(pk))

    # -- steps ----------------------------------------------------------------
    def steps(self) -> list[Step]:
        s = [Step("preflight", "Checking the system", self.preflight, 0.5)]
        if self.disk_plan.destructive and self.cfg.backup:
            s.append(Step("backup", "Creating and verifying rollback snapshot", self.backup_snapshot, 5))
        s += [
            Step("mirrors", "Choosing fast mirrors", self.rank_mirrors, 1, critical=False),
            Step("partition", "Partitioning", self.partition, 1, destructive=True),
            Step("format", "Creating file systems" + (" and encryption" if self._encrypting else ""), self.format, 2, destructive=True),
            Step("mount", "Mounting", self.mount, 0.5),
            Step("pacstrap", "Installing packages", self.pacstrap, 40),
            Step("fstab", "Writing the file system table", self.fstab, 0.5),
            Step("system", "Configuring language, time, keyboard and network", self.configure_system, 3),
            Step("users", "Creating your account", self.users, 1),
            Step("drivers", "Configuring graphics drivers", self.drivers, 3),
        ]
        if self.surface_plan.enabled:
            s.append(Step("surface", "Installing the Surface kernel", self.surface, 8, critical=False))
        s += [
            Step("bootloader", "Installing the boot loader", self.bootloader_step, 3),
            Step("initramfs", "Building the initial RAM disk", self.initramfs, 6),
            Step("desktop", "Setting up the desktop", self.desktop, 3),
            Step("services", "Enabling services", self.services, 1),
        ]
        if self.cfg.disk.filesystem == "btrfs" and self.features.get("snapshots"):
            s.append(Step("snapshots", "Configuring snapshots", self.snapshots, 1, critical=False))
        s.append(Step("aur", "Building remaining packages", self.aur_packages, 6, critical=False))
        s.append(Step("user-setup", "Installing AI tools and models", self.user_setup, 15, critical=False))
        s.append(Step("finish", "Finishing", self.finish, 1))
        return s

    @property
    def _encrypting(self) -> bool:
        return any(v.encrypt for v in self.disk_plan.volumes)

    # 1 -----------------------------------------------------------------------
    def preflight(self) -> None:
        if not self.runner.dry_run and os.geteuid() != 0:
            raise InstallError("The installer must run as root.")
        for tool in ("sfdisk", "pacstrap", "arch-chroot", "genfstab"):
            if not self.runner.dry_run and not util.which(tool):
                raise InstallError(f"Required tool '{tool}' is missing from the live system.")
        self.run(["timedatectl", "set-ntp", "true"], check=False)
        # The ISO build bakes a populated keyring into the read-only live
        # image. Do not start pacman-init.service here: this profile removes
        # that unit deliberately, and the keyring is prepared at build time.
        if self.disk_plan.mode == "manual":
            target_disks = [backup.physical_disk(v.device) for v in self.disk_plan.volumes if v.device]
        else:
            target_disks = [self.disk_plan.disk] if self.disk_plan.destructive and self.disk_plan.disk else []
        for target_disk in dict.fromkeys(target_disks):
            self._release_disk(target_disk)
        self.log(f"Network: {'online' if self.online else 'offline (offline repository only)'}")
        if not self.runner.dry_run:
            self.t("").mkdir(parents=True, exist_ok=True)

    def _release_disk(self, disk: str) -> None:
        """Stop anything the live system activated on the target disk."""
        if self.runner.dry_run:
            return
        data = json.loads(self.runner.output(["lsblk", "-J", "-p", "-o", "NAME,TYPE,MOUNTPOINTS,FSTYPE", disk]) or "{}")

        def walk(nodes):
            for n in nodes:
                yield n
                yield from walk(n.get("children") or [])

        nodes = list(walk(data.get("blockdevices", [])))
        mounted = [mount for node in nodes for mount in (node.get("mountpoints") or []) if mount]
        if mounted:
            raise InstallError(
                f"{disk} has mounted partitions ({', '.join(mounted)}); "
                "unmount them before creating a consistent rollback snapshot."
            )
        for n in nodes:
            if n.get("fstype") == "swap":
                self.run(["swapoff", n["name"]], check=False)
        for n in reversed(nodes):
            if n.get("type") == "crypt":
                self.run(["cryptsetup", "close", n["name"]], check=False)
            if n.get("type") == "lvm":
                self.run(["vgchange", "-an"], check=False)


    def backup_snapshot(self) -> None:
        """Back up the entire target disk before its partition table is changed."""
        if self.runner.dry_run:
            targets = ([v.device for v in self.disk_plan.volumes if v.device]
                       if self.disk_plan.mode == "manual" else [self.disk_plan.disk])
            self.log("verify a separate 256 GiB backup disk or sufficient RAM for " + ", ".join(targets))
            self.log(
                "create and verify a complete raw-disk rollback image, "
                "previous-system Pacman JSONL inventory, and optional visible-home copy"
            )
            return
        try:
            if self.disk_plan.mode == "manual":
                # Every selected manual volume can be modified by the install,
                # even when its format option is disabled (pacstrap writes into
                # the existing root filesystem).
                devices = [v.device for v in self.disk_plan.volumes if v.device]
                targets = list(dict.fromkeys(backup.physical_disk(device) for device in devices))
            else:
                targets = [self.disk_plan.disk]
            snapshots = backup.create_many(targets, self.branding.id, self.log)
        except backup.SnapshotError as exc:
            raise InstallError(f"cannot safely start a destructive install without a verified backup: {exc}") from exc
        self.state["rollback_snapshots"] = snapshots
        self.state["rollback_snapshot"] = snapshots[0] if len(snapshots) == 1 else None
        self.emit({"type": "backup-ready", "mode": "multiple" if len(snapshots) > 1 else snapshots[0]["mode"],
                   "path": str(Path(snapshots[0]["image"]).parent),
                   "size_bytes": sum(item["size_bytes"] for item in snapshots)})

    def rank_mirrors(self) -> None:
        if not self.online or not self.cfg.rank_mirrors or self.runner.dry_run:
            return
        if util.which("reflector"):
            self.run(["reflector", "--protocol", "https", "--latest", "20", "--age", "12", "--sort", "rate",
                      "--download-timeout", "4", "--save", "/etc/pacman.d/mirrorlist"], check=False)
        if util.which("eos-rankmirrors"):
            self.run(["eos-rankmirrors"], check=False)

    # 2 -----------------------------------------------------------------------
    def partition(self) -> None:
        plan = self.disk_plan
        if plan.mode == "manual":
            self.log("Manual partitioning: the partition table is not changed.")
            return
        if plan.mode == "erase":
            self.run(["wipefs", "--all", "--force", plan.disk])
            self.run(["sfdisk", "--wipe", "always", "--wipe-partitions", "always", plan.disk], input=plan.sfdisk_script)
        else:
            self.run(["sfdisk", "--append", "--wipe-partitions", "always", plan.disk], input=plan.sfdisk_script)
        self.state["created_partitions"] = [v.number for v in plan.new_volumes if v.number]
        self.run(["partprobe", plan.disk], check=False)
        self.run(["udevadm", "settle"], check=False)
        if not self.runner.dry_run:
            self._resolve_partitions()

    def _resolve_partitions(self) -> None:
        """Match new partitions to their device nodes by start sector."""
        data = json.loads(self.runner.output(["sfdisk", "--json", self.disk_plan.disk]))
        table = data["partitiontable"]["partitions"]
        for v in self.disk_plan.new_volumes:
            if v.start_bytes:
                hit = next((p for p in table if p["start"] == v.start_bytes // 512), None)
                if hit:
                    v.device = hit["node"]
        deadline = time.time() + 15
        while time.time() < deadline and not all(Path(v.device).exists() for v in self.disk_plan.new_volumes):
            time.sleep(0.5)
        missing = [v.device for v in self.disk_plan.new_volumes if not Path(v.device).exists()]
        if missing:
            raise InstallError(f"partition devices did not appear: {', '.join(missing)}")

    def format(self) -> None:
        for desc, cmd, stdin in disks.format_commands(self.disk_plan):
            self.log(desc)
            secret = self.cfg.disk.passphrase if stdin == "PASSPHRASE" else stdin
            self.run(cmd, input=secret)
            if cmd[:2] == ["cryptsetup", "open"]:
                self.state["opened"].append(cmd[-1])

    def mount(self) -> None:
        plan = self.disk_plan
        root = plan.volume("root")
        assert root is not None
        tgt = str(self.target)
        self.run(["mkdir", "-p", tgt])
        if root.fs == "btrfs" and root.format:
            self.run(["mount", root.fs_device, tgt])
            for sub, mp in disks.BTRFS_SUBVOLUMES:
                if mp == "/home" and plan.volume("home") is not None:
                    continue
                self.run(["btrfs", "subvolume", "create", f"{tgt}/{sub}"])
            if plan.swapfile_bytes:
                self.run(["btrfs", "subvolume", "create", f"{tgt}/@swap"])
            self.run(["umount", tgt])
        for dev, mp, fs, opts in disks.mount_table(plan):
            where = tgt if mp == "/" else f"{tgt}{mp}"
            self.run(["mkdir", "-p", where])
            self.run(["mount", "-t", fs, "-o", opts, dev, where])
        self.state["mounted"] = True
        if plan.swapfile_bytes:
            size_mib = plan.swapfile_bytes // 2**20
            if root.fs == "btrfs":
                self.run(["mkdir", "-p", f"{tgt}/swap"])
                self.run(["mount", "-o", "subvol=@swap,noatime", root.fs_device, f"{tgt}/swap"])
                self.run(["btrfs", "filesystem", "mkswapfile", "--size", f"{size_mib}m", f"{tgt}/swap/swapfile"])
            else:
                self.run(["mkdir", "-p", f"{tgt}/swap"])
                self.run(["dd", "if=/dev/zero", f"of={tgt}/swap/swapfile", "bs=1M", f"count={size_mib}", "status=none"])
                self.run(["chmod", "600", f"{tgt}/swap/swapfile"])
                self.run(["mkswap", f"{tgt}/swap/swapfile"])
            self.run(["swapon", f"{tgt}/swap/swapfile"])
            self.state["swap_on"].append(f"{tgt}/swap/swapfile")
        swap = plan.volume("swap")
        if swap is not None:
            self.run(["swapon", swap.fs_device])
            self.state["swap_on"].append(swap.fs_device)

    # 3 -----------------------------------------------------------------------
    def split_available(self, packages: list[str], conf: Path) -> tuple[list[str], list[str]]:
        """Which packages the configured repositories can provide."""
        if self.runner.dry_run:
            return packages, []
        self.run(["pacman", "--config", str(conf), "-Sy"], check=False)
        res = self.runner.run(["pacman", "--config", str(conf), "-Sp", "--print-format", "%n", *packages],
                              check=False, capture=True, mutating=False)
        missing = re.findall(r"target not found: (\S+)", res.stderr + res.stdout)
        return [p for p in packages if p not in missing], missing

    def pacstrap(self) -> None:
        # Use the live ISO's populated trust database for package verification.
        # pacstrap's default behavior copies that keyring into the target before
        # installing packages; -K would create an empty keyring and make the
        # first signed-package transaction fail before we can populate it.
        conf = self.pacman_conf("live" if self.online else "offline")
        wanted = self.packages()
        available, missing = self.split_available(wanted, conf)
        essential = {"base", "mkinitcpio", "sudo", "networkmanager", f"{self.branding.id}-core",
                     "archlinux-keyring", "endeavouros-keyring"}
        fatal = [p for p in missing if p in essential or p in self.cfg.kernels]
        if fatal:
            raise InstallError(f"essential packages are unavailable: {', '.join(fatal)}. "
                               "Connect to the internet or use a complete ISO.")
        if missing:
            self.log(f"Not in the repositories, will be built from the AUR after installation: {', '.join(missing)}")
            self.missing_packages += missing
        self.emit({"type": "packages", "count": len(available)})

        # pacstrap's -K creates an empty keyring, while its default keyring
        # copy preserves the read-only modes from the live SquashFS. Seed the
        # target explicitly: omit transient agent sockets and make the copied
        # trust database writable by the configured DownloadUser (alpm).
        target_gpgdir = self.t("/etc/pacman.d/gnupg")
        if not self.runner.dry_run:
            seed_gpgdir = Path("/etc/pacman.d/gnupg")
            if not _has_gpg_public_keyring(seed_gpgdir):
                raise InstallError("the live Pacman keyring is not initialized (no public key database found)")
            target_gpgdir.parent.mkdir(parents=True, exist_ok=True)
            if target_gpgdir.is_symlink() or target_gpgdir.is_file():
                target_gpgdir.unlink()
            elif target_gpgdir.exists():
                shutil.rmtree(target_gpgdir)
            shutil.copytree(seed_gpgdir, target_gpgdir, ignore=_ignore_gpg_runtime_sockets)
            _make_gpg_keyring_writable(target_gpgdir)

            # pacstrap's pacman -r must use the keyring inside the target,
            # not the temporary host GPGDir used by split_available().
            pacstrap_text = re.sub(r"(?m)^GPGDir\s*=.*(?:\n|$)", "", conf.read_text())
            fd, name = tempfile.mkstemp(prefix=f"{self.branding.id}-pacstrap-", suffix=".conf",
                                        dir=conf.parent)
            with os.fdopen(fd, "w") as fh:
                fh.write(pacstrap_text)
            pacstrap_conf = Path(name)
            self._temp_files.append(pacstrap_conf)
        else:
            pacstrap_conf = conf

        self.run(["pacstrap", "-G", "-C", str(pacstrap_conf), str(self.target), *available])
        # Apply the keyring packages' current Arch and EndeavourOS trust stores.
        self.chroot(["pacman-key", "--populate", "archlinux", "endeavouros"])
        self.chroot(["pacman-key", "--updatedb"])

    def fstab(self) -> None:
        tgt = str(self.target)
        if self.runner.dry_run:
            self.log("genfstab -U " + tgt)
            return
        out = self.runner.output(["genfstab", "-U", tgt])
        # subvolid= pins a subvolume by number, which breaks snapshot rollbacks.
        out = re.sub(r",subvolid=\d+", "", out)
        out = out.replace(f"{tgt}/swap/swapfile", "/swap/swapfile")
        util.atomic_write(self.t("/etc/fstab"), out)

    # 4 -----------------------------------------------------------------------
    def configure_system(self) -> None:
        c = self.cfg
        b = self.branding
        # Locale
        gen = self.t("/etc/locale.gen")
        wanted = {c.locale, "en_US.UTF-8"}
        if not self.runner.dry_run and gen.is_file():
            lines = gen.read_text().splitlines()
            out = []
            for line in lines:
                stripped = line.lstrip("#").strip()
                if stripped in {localization.locale_gen_line(w) for w in wanted}:
                    out.append(stripped)
                else:
                    out.append(line)
            util.atomic_write(gen, "\n".join(out) + "\n")
        else:
            self.write("/etc/locale.gen", "".join(localization.locale_gen_line(w) + "\n" for w in sorted(wanted)))
        self.chroot(["locale-gen"])
        self.write("/etc/locale.conf", f"LANG={c.locale}\n")
        # Time
        self.chroot(["ln", "-sf", f"/usr/share/zoneinfo/{c.timezone}", "/etc/localtime"])
        self.chroot(["hwclock", "--systohc"], check=False)
        # Keyboard: console, X11 (login screen) and Hyprland (desktop deploy).
        keymap = localization.console_keymap(c.keyboard_layout, c.keyboard_variant, self.target)
        self.write("/etc/vconsole.conf", f"KEYMAP={keymap}\n")
        variant = f'    Option "XkbVariant" "{c.keyboard_variant}"\n' if c.keyboard_variant else ""
        self.write("/etc/X11/xorg.conf.d/00-keyboard.conf",
                   'Section "InputClass"\n    Identifier "system-keyboard"\n    MatchIsKeyboard "on"\n'
                   f'    Option "XkbLayout" "{c.keyboard_layout}"\n{variant}EndSection\n')
        # Network identity
        self.write("/etc/hostname", c.hostname + "\n")
        self.write("/etc/hosts", "127.0.0.1\tlocalhost\n::1\tlocalhost\n"
                                 f"127.0.1.1\t{c.hostname}.localdomain\t{c.hostname}\n")
        # Package manager
        # The distribution repository only once it is published: pacman
        # refuses to sync at all while one repository's database is missing.
        published = pacmanconf.distro_repo_published(b) if not self.runner.dry_run else True
        self.write("/etc/pacman.conf", pacmanconf.render("target", b, multilib=c.multilib, distro_repo=bool(published)))
        # Initramfs: systemd-based, LUKS prompt inside the splash screen.
        self.write(f"/etc/mkinitcpio.conf.d/10-{b.id}.conf",
                   f"# {b.pretty_name}: systemd-based initramfs with Plymouth.\nHOOKS=({MKINITCPIO_HOOKS})\n")
        # sudo for the wheel group
        self.write(f"/etc/sudoers.d/10-{b.id}-wheel", "%wheel ALL=(ALL:ALL) ALL\n", 0o440)
        # Swap
        if c.disk.swap == "zram":
            self.write("/etc/systemd/zram-generator.conf",
                       "[zram0]\nzram-size = min(ram / 2, 8192)\ncompression-algorithm = zstd\nswap-priority = 100\n")
            self.write(f"/etc/sysctl.d/99-{b.id}-zram.conf", ZRAM_SYSCTL)
        # Displays for the desktop's i2c brightness control (ddcutil), as in the dots.
        self.write("/etc/modules-load.d/i2c-dev.conf", "i2c-dev\n")
        # Kernel command line
        boot.set_fragment("00-root", self._root_params(), self.target, b, "Root file system (installer)") \
            if not self.runner.dry_run else self.log("kernel parameters: " + " ".join(self._root_params()))
        if not self.runner.dry_run:
            boot.set_fragment("10-quiet", boot.QUIET_PARAMS, self.target, b, "Quiet boot with splash screen")
            resume = self._resume_params()
            if resume:
                boot.set_fragment("40-resume", resume, self.target, b, "Hibernation")
            if c.kernel_params:
                boot.set_fragment("50-install", c.kernel_params, self.target, b, "Chosen at installation")
        # Login screen
        self.write(f"/etc/sddm.conf.d/10-{b.id}.conf",
                   f"[General]\nNumlock=on\n\n[Theme]\nCurrent={b.id}\nCursorTheme=Bibata-Modern-Classic\n")
        if c.user.autologin:
            self.write(f"/etc/sddm.conf.d/20-{b.id}-autologin.conf",
                       f"[Autologin]\nUser={self.user}\nSession=hyprland.desktop\nRelogin=false\n")

    def _root_params(self) -> list[str]:
        plan = self.disk_plan
        root = plan.volume("root")
        assert root is not None
        params: list[str] = []
        for v in plan.volumes:
            if v.encrypt and v.role in ("root", "home", "swap"):
                params.append(f"rd.luks.name={self.uuid(v.device)}={v.mapper}")
        if root.encrypt:
            params.append(f"root=/dev/mapper/{root.mapper}")
        else:
            params.append(f"root=UUID={self.uuid(root.device)}")
        if root.fs == "btrfs":
            params.append("rootflags=subvol=@")
        params.append("rw")
        return params

    def _resume_params(self) -> list[str]:
        if not self.cfg.disk.hibernation:
            return []
        swap = self.disk_plan.volume("swap")
        if swap is not None:
            return [f"resume=/dev/mapper/{swap.mapper}"] if swap.encrypt else [f"resume=UUID={self.uuid(swap.device)}"]
        if self.disk_plan.swapfile_bytes:
            root = self.disk_plan.volume("root")
            assert root is not None
            dev = root.fs_device
            if root.fs == "btrfs":
                offset = self.runner.output(["btrfs", "inspect-internal", "map-swapfile", "-r", f"{self.target}/swap/swapfile"]).strip()
            else:
                out = self.runner.output(["filefrag", "-v", f"{self.target}/swap/swapfile"])
                m = re.search(r"^\s*0:\s+0\.\.\s*\d+:\s+(\d+)", out, re.MULTILINE)
                offset = m.group(1) if m else ""
            target = f"/dev/mapper/{root.mapper}" if root.encrypt else f"UUID={self.uuid(dev)}"
            return [f"resume={target}", f"resume_offset={offset}"] if offset else []
        return []

    def users(self) -> None:
        u = self.cfg.user
        self.chroot(["groupadd", "-f", "i2c"])
        groups = list(USER_GROUPS)
        if self.features.get("containers") == "docker":
            self.chroot(["groupadd", "-f", "docker"])
            groups.append("docker")
        shell = {"fish": "/usr/bin/fish", "zsh": "/usr/bin/zsh", "spire": "/usr/bin/spire"}.get(u.shell, "/bin/bash")
        cmd = ["useradd", "-m", "-U", "-G", ",".join(groups), "-s", shell]
        if u.fullname:
            cmd += ["-c", u.fullname]
        self.chroot(cmd + [u.username])
        self.chroot(["chpasswd"], input=f"{u.username}:{u.password}\n")
        if u.root_password:
            self.chroot(["chpasswd"], input=f"root:{u.root_password}\n")
        else:
            self.chroot(["passwd", "--lock", "root"])
        if self.features.get("containers") == "podman":
            # Rootless containers need subordinate ID ranges.
            self.chroot(["usermod", "--add-subuids", "100000-165535", "--add-subgids", "100000-165535", u.username],
                        check=False)

    # 5 -----------------------------------------------------------------------
    def drivers(self) -> None:
        gpu_apply.apply(self.gpu_plan, root=self.target, runner=self.runner, branding=self.branding,
                        install_packages=False, remove_conflicts=False, regenerate=False)
        for line in self.gpu_plan.describe():
            self.log(line)

    def surface(self) -> None:
        if not self.online:
            self.warnings.append("The Surface kernel needs the internet; run `{} surface enable` later.".format(self.branding.cli))
            return
        surface.apply(self.surface_plan, root=self.target, runner=self.runner, branding=self.branding, update_boot=False)

    def bootloader_step(self) -> None:
        plan = self.disk_plan
        boot_vol = plan.volume("xbootldr") or plan.volume("boot") or (plan.volume("esp") if plan.esp_mount == "/boot" else None)
        root = plan.volume("root")
        assert root is not None
        if boot_vol is not None:
            boot_uuid, prefix = self.uuid(boot_vol.device), "/"
        else:
            boot_uuid = self.uuid(root.fs_device)
            prefix = "/@/boot/" if root.fs == "btrfs" else "/boot/"
        # The first kernel chosen boots by default ("" is the boot loader's own order: linux first).
        preferred = self.cfg.kernels[0] if self.cfg.kernels[0] != "linux" else ""
        cfg = boot.BootConfig(
            bootloader=self.bootloader,
            firmware="uefi" if self.uefi else "bios",
            esp=plan.esp_mount if self.uefi else "/boot",
            boot_uuid=boot_uuid,
            boot_dir="/boot",
            kernel_prefix=prefix,
            bios_disk="" if self.uefi else (plan.disk or self._disk_of(root.device)),
            default_kernel="linux-surface" if self.surface_plan.enabled and self.online else preferred,
        )
        boot.install(self.target, cfg, self.runner, self.branding)
        if self.cfg.secure_boot == "sbctl" and self.uefi:
            self._secure_boot(cfg)

    def _disk_of(self, partition: str) -> str:
        return re.sub(r"p?\d+$", "", partition)

    def _secure_boot(self, cfg: boot.BootConfig) -> None:
        self.chroot(["sbctl", "create-keys"])
        if self.hw.firmware.setup_mode:
            # Keep Microsoft's keys: firmware option ROMs (GPUs) are signed with them.
            self.chroot(["sbctl", "enroll-keys", "--microsoft"])
        else:
            self.warnings.append("Secure Boot keys were created but not enrolled: the firmware is not in Setup Mode. "
                                 "Put it in Setup Mode and run `sudo sbctl enroll-keys --microsoft`.")
        for f in (f"{cfg.esp}/EFI/systemd/systemd-bootx64.efi", f"{cfg.esp}/EFI/BOOT/BOOTX64.EFI"):
            self.chroot(["sbctl", "sign", "-s", f], check=False)
        for k in self.cfg.kernels + (["linux-surface"] if self.surface_plan.enabled else []):
            self.chroot(["sbctl", "sign", "-s", f"/boot/vmlinuz-{k}"], check=False)

    def initramfs(self) -> None:
        self.chroot(["plymouth-set-default-theme", self.branding.id], check=False)
        self.chroot(["mkinitcpio", "-P"])
        if self.runner.dry_run:
            self.log("regenerate boot entries")
            return
        self.log(boot.update(self.target, self.runner, self.branding))

    # 6 -----------------------------------------------------------------------
    def desktop(self) -> None:
        installed = set(self.selection.packages)
        editors = load_editors()
        editor = editors.get(self.branding.get("CODE_EDITOR", "code"))
        primary = str(self.features.get("desktop_environment", "halcyon"))
        external = [name for name, enabled in (("ml4w", self.features.get("desktop_ml4w")), ("work", self.features.get("desktop_work")),
                    ("sekaipop", self.features.get("desktop_sekaipop")), ("hyde", self.features.get("desktop_hyde")),
                    ("macshell", self.features.get("desktop_macshell")), ("frameshell", self.features.get("desktop_frameshell")),
                    ("paperrice", self.features.get("desktop_paperrice"))) if enabled]
        if primary not in ("halcyon", "none", "noctalia"):
            external.insert(0, primary)
        external = list(dict.fromkeys(external))
        settings = desktop_deploy.UserSettings(
            keyboard_layout=self.cfg.keyboard_layout,
            keyboard_variant=self.cfg.keyboard_variant,
            monitors=[{"connector": d.connector, "scale": d.recommended_scale}
                      for d in self.hw.displays if d.recommended_scale != 1.0],
            apps=desktop_deploy.default_apps(installed, editor.command if editor and self.features.get("code_editor") else ""),
        )
        if self.runner.dry_run:
            self.log("desktop profile: " + primary + "; additional profiles: " + (", ".join(external) if external else "none"))
            if primary in ("halcyon", "noctalia"):
                self.log("deploy Halcyon dotfiles")
                self._halcyon_shell(primary)
            elif primary == "none":
                self.log("skip desktop dotfiles")
            else:
                self.log("deploy Halcyon bootstrap/fallback dotfiles")
            return
        # Install the post-setup profile manager even when no optional desktop
        # was selected in the ISO installer. Users can add profiles later.
        self._schedule_external_desktops(external)
        if primary not in ("halcyon", "none"):
            self.log("Desktop: " + primary + " selected; Halcyon is retained as a bootstrap/fallback session")
        if primary == "none":
            self.log("Desktop: none selected; leaving the user home without pre-deployed desktop dotfiles.")
        else:
            share = self.t(f"/usr/share/{self.branding.id}")
            dep = desktop_deploy.Deployer(
                self.t(self.home), self.branding, dots=share / "desktop" / "dots", overlay=share / "desktop" / "overlay",
                wallpapers=share / "branding" / "generated" / "wallpapers", log=self.log, visible_home=Path(self.home),
            )
            report = dep.deploy(settings, first=True)
            self.log(f"Desktop: {len(report.written)} files")
        # lmkiso places custom settings in the live ISO's shared data tree.
        # Copy them into the target user's home after the distro defaults so
        # the supplied DE/Hyprland/niri configuration takes precedence.
        custom_config = Path(f"/usr/share/{self.branding.id}/desktop/custom-config")
        if custom_config.is_dir():
            target_config = self.t(f"{self.home}/.config")
            target_config.mkdir(parents=True, exist_ok=True)
            shutil.copytree(custom_config, target_config, dirs_exist_ok=True)
            self.log("Desktop: applied custom lmkiso configuration")
        self.chroot(["chown", "-R", f"{self.user}:{self.user}", self.home])
        if primary != "none":
            self._halcyon_shell(primary)

    def _halcyon_shell(self, primary: str) -> None:
        """The desktop shell Halcyon runs (its bar, dock, launcher and lock screen): the installer's Halcyon shell
        choice, or Noctalia when Noctalia was chosen as the desktop. Halcyon's Hyprland config, keys and themes stay;
        the choice is the user's own (`halcyon shell`, Settings > Halcyon > Desktop shell) from then on."""
        shell = "noctalia" if primary == "noctalia" else str(self.features.get("halcyon_shell", "halcyon"))
        if shell not in HALCYON_SHELLS or shell == "halcyon":
            return
        if self.runner.dry_run:
            self.log("Halcyon shell: " + shell)
            return
        # As the user, in the new system: the packages are in already, so nothing is installed here.
        result = self.chroot(["runuser", "-u", self.user, "--", "env", f"HOME={self.home}",
                              "/usr/bin/distro-install-w-halcyon_desktop_shell-theme", shell, "--no-install"],
                             check=False)
        if getattr(result, "returncode", 0) != 0:
            self.warnings.append(f"Halcyon's {shell} shell was not set: run `halcyon shell {shell}` after logging in.")
        else:
            self.log("Halcyon shell: " + shell)

    def _schedule_external_desktops(self, selected: list[str]) -> None:
        """Run upstream setup interactively at first login, never silently as root."""
        config = self.t("/etc/distro-desktop-profiles.conf")
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(" ".join(selected) + "\n", encoding="utf-8")
        config.chmod(0o644)
        source = self.t(f"/usr/share/{self.branding.id}/desktop/profiles/install-selected.sh")
        if not source.is_file():
            self.warnings.append("External desktop setup helper is missing; profiles were not scheduled.")
            return
        # The desktop package installs both commands in /usr/bin (distro-install-desktop-profiles and
        # distro-desktop-session); a login entry must point at one SDDM can execute.
        session_source = self.t(f"/usr/share/{self.branding.id}/desktop/profiles/run-session.sh")
        if session_source.is_file():
            session_dir = self.t("/usr/share/wayland-sessions")
            session_dir.mkdir(parents=True, exist_ok=True)
            labels = {
                "ml4w": "ML4W",
                "work": "My Linux for Work",
                "sekaipop": "Sikai Pop",
                "hyde": "HyDE",
                "macshell": "MacShell",
                "frameshell": "Frameshell",
                "paperrice": "PaperRice",
            }
            for profile in selected:
                if profile not in labels:
                    continue
                entry = "\n".join((
                    "[Desktop Entry]",
                    "Name=" + labels[profile],
                    "Comment=Start Hyprland with the saved " + labels[profile] + " configuration",
                    "Exec=/usr/bin/distro-desktop-session " + profile,
                    "TryExec=Hyprland",
                    "DesktopNames=Hyprland",
                    "X-Frontline-Profile=" + profile,
                    "Type=Application",
                    "",
                ))
                (session_dir / (self.branding.id + "-" + profile + ".desktop")).write_text(entry, encoding="utf-8")
        if selected:
            # Launch the installer visibly in the user's first Halcyon session.
            # The helper runs as the user and asks for sudo only for system packages
            # and SDDM session registration; upstream setup is never run as root.
            autostart = self.t(f"{self.home}/.config/autostart")
            autostart.mkdir(parents=True, exist_ok=True)
            (autostart / "distro-desktop-profiles.desktop").write_text("\n".join((
                "[Desktop Entry]",
                "Type=Application",
                "Name=Install selected desktop environments",
                "Comment=Install the additional desktops selected in the ISO installer",
                "Exec=/usr/bin/distro-install-desktop-profiles",
                "Terminal=true",
                "X-GNOME-Autostart-enabled=true",
                "",
            )), encoding="utf-8")
            self.chroot(["chown", "-R", f"{self.user}:{self.user}", f"{self.home}/.config"], check=False)
        self.log("External desktop setup helper installed; selected profiles will be offered on first login.")

    def services(self) -> None:
        nmx = self.features.get("network_manager", "networkmanager") == "nmx"
        nm_assist = bool(self.features.get("networkmanager_assist")) and not nmx
        # The network: NetworkManager, or nmx (apps/nmx), whose addressing is systemd-networkd's and DNS
        # systemd-resolved's. The installer's choice; both are installed either way.
        units = (["nmx.service", "systemd-networkd.service", "systemd-resolved.service"] if nmx
                 else ["NetworkManager.service"]) + list(SYSTEM_SERVICES)
        if self.features.get("firewall"):
            units.append("nftables.service")
        if self.features.get("containers") == "docker":
            units.append("docker.socket")
        if self.hw.chassis.portable and self.hw.cpu.vendor == "intel" and not self.hw.virt.is_virtual:
            units.append("thermald.service")
        virt_units = {"kvm": ["qemu-guest-agent.service"], "qemu": ["qemu-guest-agent.service"],
                      "oracle": ["vboxservice.service"], "vmware": ["vmtoolsd.service"],
                      "microsoft": ["hv_kvp_daemon.service", "hv_vss_daemon.service"]}
        units += virt_units.get(self.hw.virt.kind, [])
        if self.bootloader == "grub" and self.cfg.disk.filesystem == "btrfs" and self.features.get("snapshots"):
            units.append("grub-btrfsd.service")
        if self.bootloader == "systemd-boot":
            units.append("systemd-boot-update.service")  # updates the boot manager after systemd upgrades
        # Automatic updates (system/autoupdate.py): the daily check notifies by default; installing unattended is
        # `auto-update mode apply`.
        units.append(f"{self.branding.id}-auto-update.timer")
        for unit in units:
            self.chroot(["systemctl", "enable", unit], check=False)
        if nm_assist:
            if self.runner.dry_run:
                self.log("would enable nmx-nm-assist.service for the installed user")
            else:
                wants = self.t(f"{self.home}/.config/systemd/user/default.target.wants")
                wants.mkdir(parents=True, exist_ok=True)
                link = wants / "nmx-nm-assist.service"
                if not link.exists():
                    link.symlink_to("/usr/lib/systemd/user/nmx-nm-assist.service")
                self.chroot(["chown", "-R", f"{self.user}:{self.user}", f"{self.home}/.config/systemd"], check=False)
                self.log("NetworkManager smart assist enabled for the installed user.")
        elif self.features.get("networkmanager_assist") and nmx:
            self.warnings.append("NetworkManager smart assist was skipped because nmx is the selected network manager.")
        if nmx:
            # DNS through systemd-resolved, which nmx's addressing (systemd-networkd) feeds.
            self.chroot(["ln", "-sf", "/run/systemd/resolve/stub-resolv.conf", "/etc/resolv.conf"], check=False)
        # The live system's Wi-Fi, kept either way (nmxd imports NetworkManager's saved connections on first start).
        live = Path("/etc/NetworkManager/system-connections")
        if live.is_dir() and not self.runner.dry_run:
            target = self.t("/etc/NetworkManager/system-connections")
            target.mkdir(parents=True, exist_ok=True)
            for conn in live.glob("*.nmconnection"):
                shutil.copy2(conn, target / conn.name)
                (target / conn.name).chmod(0o600)
        # Per-user units every account gets (the dots use ydotool for the OSK).
        self.chroot(["systemctl", "--global", "enable", "pipewire.socket", "pipewire-pulse.socket", "wireplumber.service",
                     f"{self.branding.id}-update-notify.timer"], check=False)

    def snapshots(self) -> None:
        self.chroot(["snapper", "--no-dbus", "-c", "root", "create-config", "/"])
        self.chroot(["sed", "-i",
                     "-e", 's/^TIMELINE_LIMIT_HOURLY=.*/TIMELINE_LIMIT_HOURLY="5"/',
                     "-e", 's/^TIMELINE_LIMIT_DAILY=.*/TIMELINE_LIMIT_DAILY="7"/',
                     "-e", 's/^TIMELINE_LIMIT_WEEKLY=.*/TIMELINE_LIMIT_WEEKLY="2"/',
                     "-e", 's/^TIMELINE_LIMIT_MONTHLY=.*/TIMELINE_LIMIT_MONTHLY="1"/',
                     "-e", 's/^TIMELINE_LIMIT_YEARLY=.*/TIMELINE_LIMIT_YEARLY="0"/',
                     "-e", 's/^ALLOW_GROUPS=.*/ALLOW_GROUPS="wheel"/',
                     "/etc/snapper/configs/root"])
        self.chroot(["systemctl", "enable", "snapper-timeline.timer", "snapper-cleanup.timer"], check=False)
        self.chroot(["snapper", "--no-dbus", "-c", "root", "create", "-d", "Fresh installation"], check=False)

    def aur_packages(self) -> None:
        if not self.missing_packages:
            return
        if not self.online:
            self.warnings.append("Offline: not installed: " + ", ".join(self.missing_packages))
            return
        pkg.aur_install(self.missing_packages, self.runner, self.target, self.user)

    def user_setup(self) -> None:
        if self.runner.dry_run:
            # The queue lives in a scratch directory, so a dry run records the
            # commands without touching the target.
            with tempfile.TemporaryDirectory(prefix=f"{self.branding.id}-dry-run-") as scratch:
                queue = TaskQueue(self.branding, Path(self.home), "/")
                queue.path = Path(scratch) / "tasks.json"
                self._user_setup(queue)
            return
        self._user_setup(TaskQueue(self.branding, Path(self.home), self.target))

    def _user_setup(self, queue: TaskQueue) -> None:
        feats = self.features
        dots_req = f"/usr/share/{self.branding.id}/desktop/dots/sdata/uv/requirements.txt"
        env = dict(self.backend.env)
        tasks = queue_for_install(
            queue,
            assistant=str(feats.get("assistant", "none")),
            hypernix=bool(feats.get("hypernix")),
            claude_code=bool(feats.get("claude_code")),
            backend_torch_index=self.backend.torch_index,
            backend_env=env,
            model=self.cfg.ai.model or None,
            custom_model=self.cfg.ai.custom_model,
            dots_requirements=dots_req,
        )
        if not tasks:
            return
        # A local model file lives on the installation medium: copy it now.
        local = [t.id for t in tasks if t.kind == "custom_model" and t.params["custom"].get("source") == "path"]
        if not self.online or self.cfg.ai.download == "first-boot":
            # Tools are small and quick; downloads wait for first boot when asked.
            only = [t.id for t in tasks if not t.id.startswith("model:")] if self.online else []
            only += local
            if not only:
                self.log("AI tools and models will be installed after the first login.")
                return
        else:
            only = [t.id for t in tasks]
        ctx = tools.UserContext(self.user, Path(self.home), self.target, self.runner, self.branding)
        failed = queue.run(ctx, self.log, lambda tid, done, total: self.emit(
            {"type": "download", "task": tid, "done": done, "total": total}), only=only)
        for t in failed:
            self.warnings.append(f"{t.label} could not be installed ({t.error}); it will be retried after the first login.")
        # Desktop entries for installed tools, visible only when installed.
        self._user_desktop_entries()

    def _user_desktop_entries(self) -> None:
        apps_dir = self.t(f"{self.home}/.local/share/applications")
        src = paths.data("desktop", "overlay", "applications", "user")
        if self.runner.dry_run or not src.is_dir():
            return
        home = self.t(self.home)
        for tmpl in src.glob("*.desktop.in"):
            tool_id = tmpl.name.removesuffix(".desktop.in")
            present = (home / ".local/bin" / ("hypernix" if tool_id == "hypernix" else
                                              {"hermis": "hermes", "openclaw": "openclaw", "claude-code": "claude"}[tool_id])).exists()
            if present:
                apps_dir.mkdir(parents=True, exist_ok=True)
                (apps_dir / f"{self.branding.id}-{tool_id}.desktop").write_text(self.branding.render(tmpl.read_text()))
        self.chroot(["chown", "-R", f"{self.user}:{self.user}", f"{self.home}/.local"], check=False)

    # 7 -----------------------------------------------------------------------
    def finish(self) -> None:
        sp = self.branding.system_paths(self.target)
        record = {
            "distribution": self.branding.pretty_name,
            "installer_version": __version__,
            "installed_at": int(time.time()),
            "config": self.cfg.to_dict(redact=True),
            "profile": self.profile.id,
            "features": self.features,
            "packages": self.packages(),
            "missing_packages": self.missing_packages,
            "gpu": self.gpu_plan.to_dict(),
            "ai_backend": self.backend.to_dict(),
            "surface": self.surface_plan.to_dict(),
            "disk": self.disk_plan.to_dict(),
            "warnings": self.warnings,
            "hardware_summary": self.hw.summary_rows(),
        }
        if self.runner.dry_run:
            self.log("write install record and hardware report")
            return
        util.write_json(sp.install_record, record)
        util.atomic_write(sp.hardware_report, self.hw.to_json() + "\n")
        util.write_json(self.t(f"/etc/{self.branding.id}/firstboot.json"), {"pending": True, "user": self.user})

    def cleanup(self, failed: bool = False) -> None:
        """Unmount everything and close encrypted volumes. On failure after
        creating partitions in free space, remove them again so the disk is
        as it was."""
        for sw in reversed(self.state.get("swap_on", [])):
            self.run(["swapoff", sw], check=False)
        if self.state.get("mounted") or failed:
            self.run(["umount", "-R", str(self.target)], check=False)
        for name in reversed(self.state.get("opened", [])):
            self.run(["cryptsetup", "close", name], check=False)
        if failed and self.disk_plan.mode == "free-space" and self.state.get("created_partitions"):
            nums = [str(n) for n in self.state["created_partitions"]]
            self.log(f"Removing the partitions this installation created ({', '.join(nums)}) to restore the free space.")
            self.run(["sfdisk", "--delete", self.disk_plan.disk, *nums], check=False)
            self.run(["partprobe", self.disk_plan.disk], check=False)
        self.run(["sync"], check=False)
        for tmp in self._temp_files:
            tmp.unlink(missing_ok=True)
        self._temp_files.clear()
        for tmpdir in self._temp_dirs:
            shutil.rmtree(tmpdir, ignore_errors=True)
        self._temp_dirs.clear()

    def install_log_copy(self, log_file: Path) -> None:
        if self.runner.dry_run or not log_file.exists():
            return
        dest = self.branding.system_paths(self.target).logs / "install.log"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(log_file.read_text())
        dest.chmod(0o600)


def summary(inst: Installation) -> dict[str, Any]:
    """What the installer's summary page shows."""
    feats = inst.features
    return {
        "disk": inst.disk_plan.to_dict(),
        "destructive": inst.disk_plan.summary,
        "warnings": inst.warnings,
        "bootloader": inst.bootloader,
        "firmware": "UEFI" if inst.uefi else "BIOS",
        "profile": inst.profile.name,
        "packages": len(inst.packages()),
        "gpu": inst.gpu_plan.describe(),
        "surface": inst.surface_plan.enabled,
        "ai": {
            "assistant": feats.get("assistant"),
            "hypernix": feats.get("hypernix"),
            "backend": inst.backend.description,
            "model": inst.cfg.ai.model,
            "download": inst.cfg.ai.download,
        },
        "user": inst.cfg.user.username,
        "hostname": inst.cfg.hostname,
        "locale": inst.cfg.locale,
        "timezone": inst.cfg.timezone,
        "keyboard": inst.cfg.keyboard_layout + (f" ({inst.cfg.keyboard_variant})" if inst.cfg.keyboard_variant else ""),
        "online": inst.online,
    }


def dry_run_commands(inst: Installation) -> list[str]:
    """Run every step in dry-run mode and return the shell-quoted commands."""
    assert inst.runner.dry_run
    for step in inst.steps():
        step.func()
    return [shlex.join(c) for c in inst.runner.recorded]
