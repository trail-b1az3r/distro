# Packages and updates

## Where packages come from

1. **Arch Linux** (`core`, `extra`, `multilib`) — almost everything.
2. **EndeavourOS** (`[endeavouros]`) — its keyring, mirror list and tools.
3. **The distribution repository** (`[frontline]`) — this distribution's own
   packages (`frontline-core`, `-desktop`, `-branding`, `-welcome`, `-installer`,
   `-ai`, the Google Sans Flex font, and `touchd-dkms` for Surface
   touchscreen and pen support, `surface-contrib` for the extras from the
   linux-surface fork: IPU3 cameras, speaker EQ, Pro 5 suspend) and prebuilt AUR packages the desktop and
   drivers need (the illogical-impulse meta packages, Quickshell, fonts,
   themes, the NVIDIA 580 legacy driver, llama.cpp). Built reproducibly from
   this repository (see [iso-building.md](iso-building.md)).
4. **The AUR** through `yay`, for anything else.

`pacman` stays the package manager; nothing replaces it.

```bash
sudo pacman -S firefox         # official repositories
yay -S some-aur-package        # AUR (review PKGBUILDs before building)
frontline install office docker   # features from the installer, by name
flatpak install flathub org.gimp.GIMP
```

## Updating

* **The updater** (Super + Shift + U, or *System Update*): shows what each
  source would update — packages, AUR, Flatpak, the desktop configuration,
  AI tools, GPU configuration — and Arch news posts that may need manual
  steps, then updates what you select.
* **The command line:**

```bash
frontline update             # everything, asking pacman/yay's usual questions
frontline update --check     # list only (exit code 100 when updates exist)
frontline update --no-aur --no-flatpak
sudo pacman -Syu          # still works exactly as on Arch
```

Tips: update regularly (at least monthly), read the Arch news the updater
shows, and keep a snapshot (Btrfs) before big updates — with snapper, one is
taken automatically before and after every pacman transaction (snap-pac).

The desktop configuration is updated separately from packages, only when the
pinned dots version or the distribution layer changes, and never touches
`~/.config/hypr/custom/`.

## Automatic updates

Every installed system checks for updates once a day. What happens next is
the mode, in `/etc/frontline/auto-update.conf`:

| Mode | What it does |
|---|---|
| `notify` (default) | A notification says what is waiting; clicking it opens the updater. Nothing is installed without you. |
| `apply` | Repository updates (Arch, EndeavourOS and the distribution's own, which carries the desktop) are installed unattended, then each user's desktop configuration is refreshed. AUR, Flatpak, GPU and AI updates still wait for you. |
| `off` | Nothing runs. |

```bash
frontline auto-update                 # the mode, the timers and the last run
sudo frontline auto-update mode apply # or notify, or off
sudo frontline auto-update enable     # set the timers up on any install (disable turns them off)
```

It works however the system was installed, not only from the installer or
the distribution's packages: `sudo frontline auto-update enable` writes any
missing timers to `/etc/systemd`, pointing at the `frontline` you ran (a
packaged one, or a source checkout), and turns them on. The first
`sudo frontline update` does the same on a system that has none yet, and
`sudo frontline auto-update disable` turns them off again.

An unattended install holds back, and notifies instead, when the computer is
on battery, when there is Arch Linux news since the last update (it often
announces a manual step), or when another pacman is running. Two timers do
the work: `frontline-auto-update.timer` (system, installs in apply mode) and
`frontline-update-notify.timer` (per user: checks, notifies, refreshes the
desktop). The installer enables both.

New Halcyon releases reach the distribution the same way: the *Halcyon
update* workflow (`.github/workflows/halcyon-bump.yml`) checks
[trail-b1az3r/dots](https://github.com/trail-b1az3r/dots/releases) every
week, moves the `desktop/dots` submodule to a new release, tests the desktop
deploy and packaging on it, and opens a pull request. It does nothing when
the submodule already includes that release. Once merged and released,
installed systems pick it up with the next update.

## Pacman hooks the distribution adds

| Hook | Does |
|---|---|
| `90-frontline-os-release.hook` | keeps `/usr/lib/os-release`, `/etc/issue` and `/etc/lsb-release` branded when `filesystem` or `lsb-release` are updated |
| `95-frontline-boot.hook` | regenerates boot entries after kernel or initramfs changes (removed kernels drop out of the menu; the GRUB theme is copied next to `grub.cfg`) |


## Desktop meta-packages and experiments

Every selectable profile has a pacman meta-package: `halcyon-desktop`, `ml4w-desktop`, `work-desktop`, `hyde-desktop`, `sekaipop-desktop`, `macshell-desktop`, `frameshell-desktop` and `paperrice-desktop`. Each depends on `frontline-desktop` plus the package list used by the installer. The same names are published in normal and experimental repositories. For example, `sudo frontline experiments enable ml4w-desktop` enables the latest successful CI build; add `--extra` to select the beta source.
