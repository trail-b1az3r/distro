"""The installer: configuration, validation and the complete installation
plan on fixture machines (dry run), plus the configuration files it writes."""

import os
import shlex
import shutil
import socket
import stat
from pathlib import Path

import pytest

from distrokit import hardware, pacmanconf, util
from distrokit.branding import load as load_branding
from distrokit.installer import config as cfgmod
from distrokit.installer.steps import Installation, _config_with_gpgdir, _has_gpg_public_keyring, _ignore_gpg_runtime_sockets, _make_gpg_keyring_writable, dry_run_commands, summary
from distrokit.profiles import load_features, load_profiles

GiB = 2**30


def make_cfg(**over) -> cfgmod.InstallConfig:
    data = {
        "hostname": "box",
        "timezone": "Europe/Berlin",
        "user": {"username": "alex", "fullname": "Alex Doe", "password": "correct horse", "shell": "fish"},
        "disk": {"mode": "erase", "disk": "/dev/nvme0n1", "filesystem": "btrfs", "swap": "zram"},
    }
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(data.get(key), dict):
            data[key] = {**data[key], **value}
        else:
            data[key] = value
    return cfgmod.InstallConfig.from_dict(data)


def issues(cfg, uefi=True):
    found = cfgmod.validate(cfg, uefi=uefi, profiles=set(load_profiles()), features=load_features(),
                            disks={"/dev/nvme0n1": 1024 * GiB, "/dev/vda": 64 * GiB}, check_system=False)
    return {i.field for i in cfgmod.errors(found)}


def test_fish_is_default_login_shell_and_schema_lists_all_supported_shells():
    assert cfgmod.UserConfig().shell == "fish"
    from distrokit.installer import schema as schema_mod
    shell = schema_mod.schema()["$defs"]["UserConfig"]["properties"]["shell"]
    assert shell["default"] == "fish"
    assert shell["enum"] == ["bash", "fish", "zsh", "spire"]


def test_roundtrip_and_redaction():
    cfg = make_cfg(disk={"encrypt": True, "passphrase": "sesame-sesame"}, kernel_params=["console=ttyS0,115200"])
    again = cfgmod.InstallConfig.from_dict(cfg.to_dict())
    assert again == cfg
    red = cfg.to_dict(redact=True)
    assert red["user"]["password"] == "<redacted>" and red["disk"]["passphrase"] == "<redacted>"
    assert red["user"]["root_password"] == ""


def test_unknown_fields_are_rejected():
    with pytest.raises(ValueError, match="unknown DiskConfig fields: size"):
        cfgmod.InstallConfig.from_dict({"disk": {"size": 1}})


def test_rollback_backup_can_be_disabled(machine):
    _root, report = machine("rtx4080_desktop")
    default_cfg = make_cfg()
    assert default_cfg.backup is False
    default_install = Installation(default_cfg, report, runner=util.Runner(dry_run=True), online=True)
    assert "backup" not in {step.id for step in default_install.steps()}

    opted_in_cfg = make_cfg(backup=True)
    opted_in_install = Installation(opted_in_cfg, report, runner=util.Runner(dry_run=True), online=True)
    assert "backup" in {step.id for step in opted_in_install.steps()}
    assert cfgmod.InstallConfig.from_dict(default_cfg.to_dict()).backup is False
    assert cfgmod.InstallConfig.from_dict(opted_in_cfg.to_dict()).backup is True


@pytest.mark.parametrize("over, field", [
    ({"user": {"username": "Alex"}}, "user.username"),
    ({"user": {"username": "root"}}, "user.username"),
    ({"user": {"password": ""}}, "user.password"),
    ({"hostname": "-bad-"}, "hostname"),
    ({"disk": {"encrypt": True, "passphrase": "short"}}, "disk.passphrase"),
    ({"disk": {"swap": "zram", "hibernation": True}}, "disk.hibernation"),
    ({"bootloader": "grub", "secure_boot": "sbctl"}, "secure_boot"),
    ({"kernel_params": ["root=/dev/sda1"]}, "kernel_params"),
    ({"kernel_params": ["a b"]}, "kernel_params"),
    ({"profile": "gaming"}, "profile"),
    ({"kernels": ["windows"]}, "kernels"),
])
def test_validation_catches(over, field):
    assert field in issues(make_cfg(**over))


def test_bios_rules():
    assert "bootloader" in issues(make_cfg(bootloader="systemd-boot"), uefi=False)
    assert "secure_boot" in issues(make_cfg(secure_boot="sbctl"), uefi=False)
    assert not issues(make_cfg(bootloader="grub"), uefi=False)


def plan(machine, name, cfg, online=True):
    _root, report = machine(name)
    runner = util.Runner(dry_run=True)
    inst = Installation(cfg, report, runner=runner, branding=load_branding(), online=online)
    return inst, dry_run_commands(inst)


def find(cmds, *words):
    return [c for c in cmds if all(w in c for w in words)]


def test_nmx_when_chosen(machine):
    cfg = make_cfg(features={"network_manager": "nmx"})
    _inst, cmds = plan(machine, "hybrid_gtx1080_laptop", cfg)
    for unit in ("nmx.service", "systemd-networkd.service", "systemd-resolved.service"):
        assert find(cmds, "systemctl enable", unit), unit
    assert not find(cmds, "systemctl enable", "NetworkManager.service")
    assert find(cmds, "ln -sf /run/systemd/resolve/stub-resolv.conf /etc/resolv.conf")


def test_network_manager_is_a_choice_in_the_installer():
    feature = load_features()["network_manager"]
    assert feature.kind == "choice" and feature.default == "networkmanager"
    assert set(feature.choices) == {"networkmanager", "nmx"}


def test_encrypted_btrfs_uefi_plan_on_hybrid_laptop(machine):
    b = load_branding()
    cfg = make_cfg(profile="ai", disk={"encrypt": True, "passphrase": "disk-secret-123"},
                   user={"root_password": ""}, kernel_params=["mem_sleep_default=deep"])
    inst, cmds = plan(machine, "hybrid_gtx1080_laptop", cfg)
    assert inst.bootloader == "systemd-boot" and inst.uefi
    # Disk: wiped, partitioned, LUKS2, Btrfs with subvolumes.
    assert find(cmds, "wipefs --all --force /dev/nvme0n1")
    assert find(cmds, "sfdisk --wipe always", "/dev/nvme0n1")
    assert find(cmds, "cryptsetup", "luksFormat")
    assert find(cmds, "mkfs.btrfs")
    assert len(find(cmds, "btrfs subvolume create")) >= 4
    # Secrets never appear on a command line.
    assert not any("disk-secret-123" in c or "correct horse" in c for c in cmds)
    # Packages: GTX 1080 (Pascal) gets the 580 legacy branch, Intel microcode,
    # laptop tools, the Vulkan llama.cpp build for the AI profile.
    pac = find(cmds, "pacstrap -G -C")[0]
    assert "-K" not in pac  # an empty target keyring cannot verify pacstrap's first package transaction
    assert not find(cmds, "systemctl start pacman-init.service")
    for pkg in ("base", "linux", "intel-ucode", f"{b.id}-core", f"{b.id}-desktop", "nvidia-580xx-dkms",
                "nvidia-prime", "linux-headers", "llama.cpp-vulkan", "zram-generator"):
        assert f" {pkg} " in f" {pac} ", pkg
    assert " nvidia-open " not in f" {pac} "
    # Boot: systemd-boot, initramfs with plymouth, entries.
    assert find(cmds, "arch-chroot", "bootctl", "install")
    assert find(cmds, "plymouth-set-default-theme", b.id)
    assert find(cmds, "arch-chroot", "mkinitcpio -P")
    # User: fish shell, groups, root locked because no root password was given.
    useradd = find(cmds, "useradd -m")[0]
    assert "-s /usr/bin/fish" in useradd and "wheel" in useradd and useradd.endswith("alex")
    assert find(cmds, "passwd --lock root")
    for unit in ("NetworkManager.service", "sddm.service", "systemd-boot-update.service", "bluetooth.service"):
        assert find(cmds, "systemctl enable", unit), unit
    assert not find(cmds, "systemctl enable", "nmx.service"), "nmx is opt-in"
    s = summary(inst)
    assert s["bootloader"] == "systemd-boot" and s["ai"]["hypernix"] is True
    assert any(line.startswith("ERASE") for line in s["destructive"])


def test_bios_ext4_grub_plan_in_vm(machine):
    cfg = make_cfg(disk={"disk": "/dev/vda", "filesystem": "ext4", "swap": "partition", "separate_home": True},
                   bootloader="grub", profile="minimal", user={"root_password": "toor-toor", "shell": "bash"})
    root, _report = machine("qemu_vm")
    shutil.rmtree(root / "sys/firmware/efi")  # the same VM booted with SeaBIOS
    report = hardware.detect(root)
    inst = Installation(cfg, report, runner=util.Runner(dry_run=True), branding=load_branding(), online=True)
    cmds = dry_run_commands(inst)
    assert inst.bootloader == "grub" and not inst.uefi
    assert find(cmds, "grub-install --target=i386-pc", "/dev/vda")
    assert not [c for c in cmds if c.startswith("cryptsetup")]
    assert find(cmds, "mkfs.ext4") and find(cmds, "mkswap")
    pac = find(cmds, "pacstrap")[0]
    assert "qemu-guest-agent" in pac and "grub" in pac and "nvidia" not in pac
    assert find(cmds, "systemctl enable qemu-guest-agent.service")
    assert not find(cmds, "passwd --lock root")
    assert "-s /bin/bash" in find(cmds, "useradd -m")[0]



def test_gpg_keyring_detection_accepts_modern_keybox_and_legacy_keyring(tmp_path):
    gpgdir = tmp_path / "gnupg"
    gpgdir.mkdir()
    assert not _has_gpg_public_keyring(gpgdir)

    # GnuPG 2.4 defaults to pubring.kbx; older databases use pubring.gpg.
    (gpgdir / "pubring.kbx").write_bytes(b"keybox")
    assert _has_gpg_public_keyring(gpgdir)
    (gpgdir / "pubring.kbx").unlink()
    (gpgdir / "pubring.gpg").write_bytes(b"legacy-keyring")
    assert _has_gpg_public_keyring(gpgdir)

    (gpgdir / "pubring.gpg").unlink()
    public_keys = gpgdir / "public-keys.d"
    public_keys.mkdir()
    (public_keys / "pubring.db").write_bytes(b"keyboxd")
    assert _has_gpg_public_keyring(gpgdir)


def test_live_pacman_config_uses_writable_keyring_copy(tmp_path):
    """The installer config points pacman at the writable runtime keyring."""
    config = "[options]\nSigLevel = Required DatabaseOptional\n\n[core]\n"
    gpgdir = tmp_path / "runtime-gnupg"
    updated = _config_with_gpgdir(config, gpgdir)
    assert f"GPGDir = {gpgdir}" in updated
    assert updated.startswith("[options]\nGPGDir = ")
    assert "[core]" in updated


def test_offline_pacstrap_populates_arch_and_endeavouros_keyrings(machine):
    cfg = make_cfg(profile="developer", offline=True)
    _root, report = machine("rtx4080_desktop")
    runner = util.Runner(dry_run=True)
    inst = Installation(cfg, report, runner=runner, online=False)
    inst.pacstrap()
    commands = [" ".join(command) for command in runner.recorded]
    pacstrap = next(command for command in commands if "pacstrap -G -C" in command)
    assert "pacstrap -K" not in pacstrap
    assert "archlinux-keyring" in pacstrap and "endeavouros-keyring" in pacstrap
    populate = next(i for i, command in enumerate(commands)
                    if "arch-chroot" in command and "pacman-key --populate archlinux endeavouros" in command)
    updatedb = next(i for i, command in enumerate(commands)
                    if "arch-chroot" in command and "pacman-key --updatedb" in command)
    assert commands.index(pacstrap) < populate < updatedb
    assert not any(command == "pacman-key --init" for command in commands)


def test_offline_install_queues_downloads_but_copies_local_model(machine, tmp_path):
    model = tmp_path / "tiny-model-Q4_K_M.gguf"
    model.write_bytes(b"GGUF" + b"\0" * 64)
    cfg = make_cfg(profile="ai", ai={"custom_model": {"source": "path", "path": str(model)}, "download": "now"})
    _root, report = machine("rtx4080_desktop")
    lines = []
    runner = util.Runner(dry_run=True, log=lines.append)
    inst = Installation(cfg, report, runner=runner, online=False)
    inst.user_setup()
    assert any("install custom model tiny-model-q4-k-m from path" in line for line in lines)
    assert not any("uv tool install" in line for line in lines)  # tools wait for the network


def test_configuration_files_written_to_target(machine, tmp_path, monkeypatch):
    """configure_system for real, into a scratch target (chroot commands stubbed)."""
    b = load_branding()
    cfg = make_cfg(keyboard_layout="de", keyboard_variant="nodeadkeys", locale="de_DE.UTF-8",
                   user={"autologin": True}, disk={"encrypt": True, "passphrase": "disk-secret-123"},
                   kernel_params=["console=ttyS0,115200"])
    _root, report = machine("rtx4080_desktop")
    target = tmp_path / "target"
    (target / "etc").mkdir(parents=True)
    (target / "etc/locale.gen").write_text("#de_DE.UTF-8 UTF-8\n#en_US.UTF-8 UTF-8\n#fr_FR.UTF-8 UTF-8\n")
    chrooted = []
    inst = Installation(cfg, report, runner=util.Runner(), branding=b, target=target, online=True)
    monkeypatch.setattr(inst, "chroot", lambda cmd, **kw: chrooted.append(cmd) or util.Result(cmd, 0, "", ""))
    monkeypatch.setattr(pacmanconf, "distro_repo_published", lambda branding: True)
    monkeypatch.setattr(inst, "uuid", lambda dev: f"UUID-{Path(dev).name}")
    for v in inst.disk_plan.volumes:
        v.device = v.device or f"/dev/fake-{v.role}"
    inst.configure_system()

    etc = target / "etc"
    assert (etc / "locale.gen").read_text().splitlines()[:2] == ["de_DE.UTF-8 UTF-8", "en_US.UTF-8 UTF-8"]
    assert (etc / "locale.conf").read_text() == "LANG=de_DE.UTF-8\n"
    assert "KEYMAP=de-latin1-nodeadkeys" in (etc / "vconsole.conf").read_text() or "KEYMAP=de" in (etc / "vconsole.conf").read_text()
    assert 'Option "XkbVariant" "nodeadkeys"' in (etc / "X11/xorg.conf.d/00-keyboard.conf").read_text()
    assert (etc / "hostname").read_text() == "box\n"
    assert f"[{b.repo_name}]" in (etc / "pacman.conf").read_text()
    assert "sd-encrypt" in (etc / f"mkinitcpio.conf.d/10-{b.id}.conf").read_text()
    sudoers = etc / f"sudoers.d/10-{b.id}-wheel"
    assert stat.S_IMODE(sudoers.stat().st_mode) == 0o440
    assert "User=alex" in (etc / f"sddm.conf.d/20-{b.id}-autologin.conf").read_text()
    frags = etc / b.id / "cmdline.d"
    root = (frags / "00-root.conf").read_text()
    assert "rd.luks.name=UUID-" in root and "rootflags=subvol=@" in root
    assert (frags / "50-install.conf").read_text().strip().endswith("console=ttyS0,115200")
    assert ["locale-gen"] in chrooted
    assert ["ln", "-sf", "/usr/share/zoneinfo/Europe/Berlin", "/etc/localtime"] in chrooted


def test_missing_packages_come_from_aur_after_install(machine, monkeypatch):
    cfg = make_cfg()
    _root, report = machine("rtx4080_desktop")
    inst = Installation(cfg, report, runner=util.Runner(dry_run=True), online=True)
    monkeypatch.setattr(inst, "split_available", lambda pk, conf: ([p for p in pk if p != "some-aur-pkg"], ["some-aur-pkg"]))
    inst.cfg.extra_packages = ["some-aur-pkg"]
    inst.pacstrap()
    assert "some-aur-pkg" in inst.missing_packages
    monkeypatch.setattr(inst, "split_available", lambda pk, conf: ([], ["linux"]))
    with pytest.raises(Exception, match="essential packages are unavailable: linux"):
        inst.pacstrap()


def test_dry_run_commands_are_valid_shell(machine):
    _inst, cmds = plan(machine, "surface_pro7", make_cfg(disk={"mode": "free-space"}, surface_kernel=True))
    for c in cmds:
        shlex.split(c)
    assert find(cmds, "sfdisk --append")  # Windows is kept
    assert not find(cmds, "wipefs")


EXAMPLES = sorted((Path(__file__).resolve().parents[2] / "installer/examples").glob("*.json"))


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.stem)
def test_example_configs_are_valid(path, monkeypatch):
    import json

    data = json.loads(path.read_text())
    cfg = cfgmod.InstallConfig.from_dict(data)
    # Secrets are left empty in the examples and given through the environment.
    assert not cfg.user.password and not cfg.disk.passphrase
    cfg.user.password = "a-good-password"
    cfg.disk.passphrase = "a-good-passphrase"
    found = cfgmod.validate(cfg, uefi=cfg.bootloader != "grub", profiles=set(load_profiles()),
                            features=load_features(), disks={cfg.disk.disk: 512 * GiB}, check_system=False)
    assert not cfgmod.errors(found), found
    if cfg.ai.model:
        from distrokit.ai import models

        assert models.load_catalog().get(cfg.ai.model) is not None


def test_committed_schema_is_current():
    import json

    from distrokit.installer import schema

    committed = json.loads((Path(__file__).resolve().parents[2] / "installer/schema.json").read_text())
    assert committed == json.loads(json.dumps(schema.schema())), \
        "installer/schema.json is stale: python3 -m distrokit.installer.schema > installer/schema.json"
    assert set(committed["properties"]) == {f for f in cfgmod.InstallConfig.__dataclass_fields__}


def test_dkms_packages_bring_headers_for_every_kernel(machine):
    cfg = make_cfg(kernels=["linux", "linux-lts"], extra_packages=["broadcom-wl-dkms"])
    _root, report = machine("rtx4080_desktop")
    inst = Installation(cfg, report, runner=util.Runner(dry_run=True), online=True)
    pk = inst.packages()
    assert "linux-headers" in pk and "linux-lts-headers" in pk


def test_an_lts_only_installation_has_no_standard_kernel(machine):
    cfg = make_cfg(kernels=["linux-lts"], profile="developer")
    _root, report = machine("rtx4080_desktop")
    inst = Installation(cfg, report, runner=util.Runner(dry_run=True), online=True)
    pk = inst.packages()
    assert {"linux-lts", "linux-lts-headers", "nvidia-open-dkms"} <= set(pk)
    assert not {"linux", "linux-headers", "nvidia-open"} & set(pk)


def test_unattended_installations_default_to_the_mediums_kernel(tmp_path, monkeypatch):
    import argparse
    import json

    from distrokit.installer import main as installer_main

    config = tmp_path / "install.json"
    seen = []
    monkeypatch.setattr(installer_main, "_hardware", lambda _root: None)
    monkeypatch.setattr(installer_main, "prepare", lambda cfg, *_a: (seen.append(cfg.kernels), (None, []))[1])
    args = argparse.Namespace(config=str(config), hardware_root="/", dry_run=True)
    for info, raw, expected in (({}, {}, ["linux"]), ({"kernel": "linux-lts"}, {}, ["linux-lts"]),
                                ({"kernel": "linux-lts"}, {"kernels": ["linux"]}, ["linux"])):
        config.write_text(json.dumps(raw))
        monkeypatch.setattr(cfgmod, "medium_info", lambda _b, info=info: info)
        installer_main.run_unattended(args)
        assert seen.pop() == expected


@pytest.mark.parametrize("name, over", [
    ("hybrid_gtx1080_laptop", {"profile": "ai", "disk": {"encrypt": True, "passphrase": "disk-secret-123"}}),
    ("surface_pro7", {"disk": {"mode": "free-space"}, "surface_kernel": True, "secure_boot": "sbctl"}),
    ("qemu_vm", {"disk": {"disk": "/dev/vda", "filesystem": "ext4"}, "bootloader": "grub"}),
])
def test_dry_run_writes_nothing(machine, tmp_path, monkeypatch, name, over):
    """The installer's summary page and --dry-run must never touch the disk:
    not the target, not /tmp (they run as an unprivileged user, too)."""
    import tempfile

    scratch = tmp_path / "tmp"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    _root, report = machine(name)
    target = tmp_path / "target"
    inst = Installation(make_cfg(**over), report, runner=util.Runner(dry_run=True), target=target, online=True)
    cmds = dry_run_commands(inst)
    assert cmds
    assert not target.exists(), sorted(str(p) for p in target.rglob("*"))
    assert list(scratch.iterdir()) == []


def test_gpg_keyring_copy_ignores_runtime_agent_sockets(tmp_path):
    """Live GnuPG agent sockets must not be copied into pacstrap's keyring."""
    regular = tmp_path / "pubring.gpg"
    regular.write_text("trust database")
    agent = tmp_path / "S.gpg-agent"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        server.bind(str(agent))
        ignored = _ignore_gpg_runtime_sockets(str(tmp_path), [regular.name, agent.name])
        assert ignored == [agent.name]
    finally:
        server.close()


def test_gpg_keyring_copy_restores_owner_write_permissions(tmp_path):
    """SquashFS source modes must not leave pubring.gpg read-only in /run."""
    gpgdir = tmp_path / "gnupg"
    gpgdir.mkdir(mode=0o700)
    pubring = gpgdir / "pubring.gpg"
    pubring.write_bytes(b"keyring")
    pubring.chmod(0o444)
    nested = gpgdir / "openpgp-revocs.d"
    nested.mkdir(mode=0o700)
    revocation = nested / "test.rev"
    revocation.write_text("revocation")
    revocation.chmod(0o444)
    nested.chmod(0o500)

    _make_gpg_keyring_writable(gpgdir, owner=(os.getuid(), os.getgid()))

    assert pubring.stat().st_mode & 0o200
    assert nested.stat().st_mode & 0o300 == 0o300
    assert revocation.stat().st_mode & 0o200
    assert gpgdir.stat().st_mode & 0o777 == 0o700
