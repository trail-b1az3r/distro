# Building the ISO

## Quick start

```bash
git clone --recursive https://github.com/trail-b1az3r/distro && cd distro

# Anywhere with Docker or Podman (recommended; nothing touches your system):
./build.sh --container

# On Arch Linux or EndeavourOS:
sudo scripts/bootstrap.sh --builder     # once: archiso, tools, EndeavourOS keyring
sudo ./build.sh --profile standard

# Compact Nano ISO for Frontline 26.10.0.1.3 (network-enabled installer):
sudo ./build.sh --edition nano --profile minimal --offline minimal

# LTS ISO: the standard edition on Arch's linux-lts kernel, live and installed:
sudo ./build.sh --edition lts
```

Output:

```
dist/Frontline-2026.09-x86_64.iso
checksums/Frontline-2026.09-x86_64.iso.sha256
checksums/Frontline-2026.09-x86_64.iso.b2sum
metadata/Frontline-2026.09-x86_64.json            build information (versions, commits, sizes)
metadata/Frontline-2026.09-x86_64.packages.txt    every package in the live system
metadata/Frontline-2026.09-x86_64.offline-repo.txt packages carried for installation
metadata/Frontline-2026.09-x86_64.aur.lock.json   the AUR commits used
```

Requirements: x86-64, about 30 GB free (60 GB with `--offline full`), 8 GB
RAM, internet access. A full build from scratch takes one to three hours,
mostly compiling AUR packages; later builds reuse `build/repo`.

## Options

| Option | Meaning |
|---|---|
| `--profile minimal\|standard\|developer\|ai` | the profile the installer preselects (and, with `--offline full`, carries) |
| `--desktop halcyon\|noctalia\|ml4w\|work\|hyde\|sekaipop\|macshell\|none\|frameshell\|paperrice` | the installed desktop choice; Noctalia is Halcyon running Noctalia Shell |
| `--shell fish\|zsh\|spire` | the installed login shell (Fish by default) |
| `--offline minimal` (default) | the ISO carries the distribution repository (our packages + AUR builds); everything else is downloaded while installing |
| `--offline full` | the ISO carries every package any installation needs (all GPU stacks, kernels, the profile's software): installs without a network; about twice the size |
| `--clean` | start from clean work directories |
| `--debug` | fast zstd compression, keep `build/iso-work`, print every command |
| `--container` | run everything in `archlinux:base-devel` with Docker (preferred) or Podman, as a rootful container: the build mounts file systems a rootless one cannot |
| `--skip-packages` | reuse `build/repo` as is |
| `--archive-date YYYY/MM/DD` | install Arch packages from that day's Arch Linux Archive snapshot |
| `--config FILE` | settings from a file ([example](../iso/build.env.example)) |
| `--dry-run` | print the build commands without running them (works on any Linux) |
| `--publish` | after a successful build, publish it: a GitHub release with the ISO, its checksums and metadata, a tag on the commit it was built from, and the package repository (see [release-process.md](release-process.md#from-your-own-build)) |
| `--py PYTHON` | the Python that runs the build: a version (`3.13`), a command or a path (a venv's `bin/python`). It also sees your own packages (`pip install --user`), and needs Pillow and NumPy. Not with `--container`, which uses the container's Python |
| `--user-packages DIR` | your own packages (`DIR/*.pkg.tar.zst`) go into the distribution repository and the ISO's offline repository, replacing any of the same name; install them with `pacman -S`, or name them in an unattended config's `extra_packages` |
| `--tag vVERSION[.N]` | the tag to publish as (implies `--publish`; default `v<version>`, or the next free `v<version>.N`) |

## What happens

1. **Artwork** (`distrokit.build.branding`): logo, icons, wallpapers, the
   Plymouth splash, GRUB and SDDM themes and the syslinux splash, all generated
   from `distro.conf` (Pillow/NumPy/librsvg).
2. **Distribution repository** (`distrokit.build.packages`, `build/repo`):
   * the distribution's PKGBUILDs are rendered from `packages/pkgbuild/*.in`
     with a reproducible source tarball of this repository;
   * the dots' `illogical-impulse-*` meta packages are taken as they are;
   * every package named in `packages/lists/*.list`, the GPU stacks and the
     llama.cpp builds is resolved: local PKGBUILD first, then the
     Arch/EndeavourOS repositories, then the AUR, recursively, and built in
     dependency order with `makepkg` as an unprivileged user.
   AUR packages are pinned to git commits in `packages/aur.lock.json`. The
   first build writes it; commit it. `scripts/build-packages.sh --update-lock`
   refreshes the pins (review the diff: it is code you will run as root).
   Packages are built in a build chroot (`build/packages/chroot`, made with
   `pacstrap`): each build installs its dependencies there and removes them
   afterwards, so the host's packages and pacman databases are never touched
   and nothing asks for a password halfway. Source signatures are checked
   against the build's own keyring in `build/packages/gnupg`.
   Pinned commits are fetched from the AUR, or from Arch Linux's GitHub mirror
   of it (`AUR_GIT_MIRROR`, the same commits) when the AUR's git service fails;
   a commit fetched once is reused from `build/packages/aur` without the network.
3. **Offline repository** (`build/offline-repo`): see `--offline`. makepkg's
   `-debug` packages stay out of it (they remain in `build/repo`).
4. **archiso profile** (`build/iso-profile`): archiso's `releng` profile with
   `iso/` laid over it — branded boot menus, the live session, NetworkManager
   instead of systemd-networkd, no root autologin or SSH, pacman configurations
   and build information. Standard uses `base`, `desktop`, `browser`, `live`;
   Nano uses `base`, `nano-desktop`, `live` and defaults to the existing Minimal install profile to keep its offline custom-package closure small. LXQt and MATE are only the live desktop sessions; the installer remains unchanged and installs the selected existing Frontline profile (whose desktop remains Halcyon). Nano's SDDM login manager exposes
   LXQt and MATE as the only installed live sessions; it does not install
   the Halcyon desktop meta-package or Plasma. Its live user starts in LXQt by
   default and can switch to MATE at the SDDM session chooser after logging out.
   Nano also enforces a strict final ISO size below 2,617,000,000 bytes and
   prints the measured byte/GB size plus remaining budget. A build at or above
   the limit fails and reports the largest ISO members. The Nano size budget
   applies only to the live ISO package set; installed-system profiles are not
   reduced.
   UEFI machines boot it with GRUB (`iso/grub`, themed), BIOS machines with
   syslinux.
5. **Prepare the live Pacman keyring** with `pacman-key --init`, `--populate archlinux endeavouros` and `--updatedb`; this happens while creating the ISO, so the trust database is already on the USB media.\n6. **mkarchiso**, then the ISO, checksums and metadata are moved into place.
   If any file on the ISO is over 4 GiB, the build prints a compatibility
   warning but still succeeds and publishes the valid ISO. Such an ISO must be
   written as a raw image (dd, Etcher, or Rufus DD mode), not with tools that
   copy its files to a FAT32 stick. Metadata records the compatibility flag
   and oversized file paths.

Build the repository alone with `scripts/build-packages.sh` (`--plan` shows
the order without building).

## Reproducibility

* `SOURCE_DATE_EPOCH` defaults to the commit time, and the source tarball,
  PKGBUILDs and archiso timestamps follow it.
* `--archive-date` pins Arch Linux packages (EndeavourOS's small repository
  is not archived; its keyring and mirror list are pinned by commit and SHA-256
  in `iso/sources.conf`).
* AUR packages are pinned in `packages/aur.lock.json`, the desktop by the
  `desktop/dots` submodule commit, the fonts by commit and checksum.
* For bit-for-bit rebuilds also pin the container image by digest
  (`BUILD_IMAGE` in `iso/sources.conf`).

## Signing

With `GPGKEY` set (or `--sign KEY`), packages, the repository database and the
ISO checksums are signed. Put the public key's ID in `DISTRO_REPO_KEY_ID` so
installed systems require signatures. See [release-process.md](release-process.md).

## Testing the ISO

```bash
tests/qemu/run.sh              # every scenario, newest ISO in dist/
tests/qemu/run.sh --scenario uefi-btrfs-encrypted --keep
```

See [testing.md](testing.md). To look around manually:

```bash
qemu-system-x86_64 -enable-kvm -m 4G -smp 2 -cdrom dist/*.iso \
  -drive if=pflash,format=raw,readonly=on,file=/usr/share/edk2/x64/OVMF_CODE.4m.fd \
  -drive file=disk.qcow2,if=virtio -vga virtio
```

## Troubleshooting builds

| Problem | Fix |
|---|---|
| `the host is not Arch-based` | use `--container` |
| a build dependency cannot be installed in the chroot | the repositories changed under a pinned package; `--clean` recreates the chroot, `scripts/build-packages.sh --update-lock` refreshes the pins |
| `could not fetch PGP key …` | the keyservers were unreachable; build again later. The key verifies a package's upstream sources |
| `permission denied while trying to connect to the docker API` | `build.sh` runs Docker through `sudo` when your user cannot reach its socket; to avoid the password prompt, join the `docker` group (`sudo usermod -aG docker $USER`, then log in again) or use rootless Podman. On Arch or EndeavourOS you do not need `--container` at all |
| Docker: `failed to set up container networking … operation not supported` | the kernel was updated and the running kernel's modules are gone: reboot. Container builds use the host's network, so this only affects older checkouts |
| `Not found anywhere: X` | a package in `packages/lists` does not exist (renamed or removed upstream): fix the list |
| an AUR package fails to build | pin an older commit in `aur.lock.json` or remove it from the lists; see `build/packages/src/<pkg>` |
| `could not fetch the AUR package X` | both the AUR and its mirror failed; the message shows git's error for each. Check the network and [status.archlinux.org](https://status.archlinux.org), then build again. "Commit … is gone": run `scripts/build-packages.sh --update-lock` |
| `Nano ISO exceeds the strict 2,617,000,000-byte limit` | review the largest ISO members in the error; reduce only Nano live packages or tune the Nano compression preset. Do not trim installed-system profiles. |
| FAT32 compatibility warning | the ISO is still valid; write it in raw-image mode (dd, Etcher, or Rufus DD mode), or reduce the live system/offline repository if file-copy USB creation is required |
| `No space left on device` | free space or point `--build-dir` elsewhere; `--clean` removes old work directories |
| mkarchiso: `umount: …/airootfs/proc: target is busy`, then `find: …/proc/…: Invalid argument` | something on the host (a file indexer, say) held the live system's `/proc`. mkarchiso now runs in a mount namespace of its own, and the next build unmounts whatever an earlier one left mounted under `build/` |
| mkarchiso: `must be run as root` | `sudo ./build.sh`, or `--container` |


## Default desktop and shell

The manual ISO workflow accepts `desktop` and `shell` inputs. Local builds use `./build.sh --desktop <halcyon|noctalia|ml4w|work|hyde|sekaipop|macshell|none|frameshell|paperrice> --shell <fish|zsh|spire>` or `ISO_DESKTOP` and `ISO_SHELL` in a build config. These are installer defaults and can still be changed during installation. Spire Shell is built from upstream source during an online installation and is not available for offline installs.


## Local Make ISO (`lmkiso`)

Run `sudo lmkiso` from a recursive Frontline source checkout. It wraps the existing `build.sh` pipeline. `-apkg` includes all cached pacman package archives; `-apkge` also includes AUR-helper caches and selects the full offline package closure. `--contain` builds in Docker/Podman; `-sy` updates packages inside that container before the build. `--de plasma|gnome|xfce|mate|lxqt|cinnamon|hyprland|niri|sway` adds that desktop's packages to the selected install profile; `--de PATH` instead seeds `/etc/skel/.config` from a Hyprland, niri or generic config tree. `-f` uses the stronger xz SquashFS preset, `-s` splits the completed ISO, `-c N` sets build parallelism, `-o PATH` chooses output, `-P ID` chooses an install profile, `-Pc FILE` loads custom JSON profiles, `-q` estimates package count, sizes and ETA, `-D NAME` changes the display name without changing package IDs, and `-ocl` prints a curl invocation for another PC. `-v`, `-p`, `--no-confirm`, `-h` and `-V` provide verbose, dry-run, noninteractive, help and version modes.

A custom `profiles.json` has `default` and `profiles` fields. Each profile defines `name`, `base` (`minimal`, `standard`, `developer` or `ai`), `packages` (additional package names), and optional `desktop`, `shell` and `de_config`. The build creates a temporary data overlay; tracked profiles are not modified.
