"""The distribution's command-line tool (installed as ``/usr/bin/<cli>``).

    <cli> system | hardware | gpu | surface | update | experiments | install |
          ai | model | doctor | repair | repair-gpu | reset-desktop | setup | installer | iso

Read-only commands never need root. Commands that change the system say
what they will do, ask for confirmation, and then re-run themselves through
sudo; nothing escalates silently.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import __version__, pacmanconf, paths, util
from .branding import load as load_branding

B = load_branding()
S = util.style


def _json(data) -> None:
    print(json.dumps(data, indent=2, default=str))


def _confirm_or_exit(plan_text: str, yes: bool, question: str = "Continue?") -> None:
    print(plan_text)
    if not util.confirm(question, default=False, assume_yes=yes):
        print("Nothing was changed.")
        raise SystemExit(1)


def _need_root(reason: str) -> None:
    util.escalate(reason)


# ---------------------------------------------------------------------------
# system / hardware
# ---------------------------------------------------------------------------


def cmd_system(a) -> int:
    from .system import info

    rows = info.gather(B)
    if a.json:
        _json(dict(rows))
    else:
        print(S.header(B.pretty_name))
        print(util.table(rows))
    return 0


def cmd_hardware(a) -> int:
    from . import hardware
    from .gpu import build_plan

    report = hardware.detect(a.root, live_label_prefix=B["ISO_LABEL_PREFIX"])
    if a.json:
        print(report.to_json())
        return 0
    print(S.header("Hardware Detected"))
    print(util.table(report.summary_rows()))
    plan = build_plan(report)
    print()
    print(S.header("Recommended Configuration"))
    for c in plan.choices:
        print(S.ok(c.to_dict()["label"]))
    if any(g.vendor in ("nvidia", "amd", "intel") for g in report.gpus):
        print(S.ok("Wayland"))
        print(S.ok("Hardware acceleration"))
    if plan.mode == "hybrid":
        print(S.ok("Hybrid graphics (PRIME render offload)"))
    if report.chassis.surface:
        print(S.ok("Surface Linux kernel"))
    if report.cpu.microcode_package:
        print(S.ok(f"CPU microcode ({report.cpu.microcode_package})"))
    if report.virt.is_virtual:
        print(S.ok(f"Virtual machine guest tools ({report.virt.kind})"))
    return 0


# ---------------------------------------------------------------------------
# gpu
# ---------------------------------------------------------------------------


def _parse_overrides(values: list[str]) -> dict[str, str]:
    out = {}
    for v in values or []:
        if "=" not in v:
            raise SystemExit(f"--driver expects SLOT=STACK, e.g. 0000:01:00.0=nouveau (got {v!r})")
        slot, stack = v.split("=", 1)
        out[slot] = stack
    return out


def cmd_gpu(a) -> int:
    from . import boot, hardware
    from .gpu import apply as gpu_apply
    from .gpu import status as gpu_status
    from .gpu.plan import build_plan

    root = Path(a.root)
    report = hardware.detect(root if str(root) != "/" else "/")
    if a.action == "status":
        statuses = gpu_status.gather(report, root, B)
        print(gpu_status.to_json(statuses) if a.json else gpu_status.render(statuses))
        return 0 if all(s.status == "Configured" for s in statuses) else 1
    state = gpu_apply.load_state(root, B) or {}
    previous = {c["slot"]: c["stack"] for c in state.get("plan", {}).get("choices", [])}
    overrides = {s: st for s, st in previous.items() if report.gpu(s)}
    if a.recommended:
        overrides = {}
    overrides.update(_parse_overrides(a.driver))
    kernels = [k.pkgbase for k in boot.installed_kernels(root)] or ["linux"]
    compute = a.compute if a.compute is not None else bool(state.get("plan", {}).get("compute_packages"))
    plan = build_plan(report, kernels=kernels, compute=compute, overrides=overrides, branding=B)
    if a.action in ("detect", "plan"):
        if a.json:
            _json({"gpus": [g.to_dict() for g in report.gpus], "topology": report.topology.to_dict(), "plan": plan.to_dict()})
            return 0
        print(S.header("GPU Detection"))
        for g in report.gpus:
            vram = f"{g.vram_gib:g} GB" + (" (estimated)" if g.vram_source == "estimate" else "") if g.vram_bytes else \
                ("shared" if g.kind == "integrated" else "unknown")
            print(util.table([("Vendor", g.vendor_name if g.vendor not in ("nvidia", "amd", "intel") else
                                {"nvidia": "NVIDIA", "amd": "AMD", "intel": "Intel"}[g.vendor]),
                              ("Model", g.model), ("Type", g.kind), ("Architecture", g.architecture),
                              ("VRAM", vram), ("PCI", f"{g.slot} [{g.pci_id}]"),
                              ("Driver now", g.driver_in_use or "none")]))
            print()
        print(S.header(f"Plan ({plan.mode})"))
        for line in plan.describe():
            print(S.info(line))
        print(util.table([("Install", " ".join(plan.all_packages) or "-"),
                          ("Kernel parameters", " ".join(plan.kernel_params) or "-"),
                          ("Environment", " ".join(f"{k}={v}" for k, v in plan.env.items()) or "-")]))
        return 0
    # configure
    installed = set()
    from . import pkg

    installed = set(pkg.installed_packages(root))
    add = [p for p in plan.all_packages if p not in installed]
    remove = [p for p in plan.conflicts if p in installed]
    text = [S.header("The GPU manager will:")] + [f"  • {line}" for line in plan.describe()]
    text.append(f"  • install: {', '.join(add) if add else 'nothing new'}")
    if remove:
        text.append(f"  • remove: {', '.join(remove)}")
    text.append(f"  • write /etc/modprobe.d, /etc/mkinitcpio.conf.d and /etc/{B.id}/gpu.env, rebuild the initramfs and boot entries")
    _confirm_or_exit("\n".join(text), a.yes)
    _need_root("configure graphics drivers")
    runner = util.Runner(log=print)
    result = gpu_apply.apply(plan, root=root, runner=runner, branding=B, user=os.environ.get("SUDO_USER"))
    print(S.ok("Graphics configured." + (" Reboot to load the new driver." if result["installed"] or result["removed"] else "")))
    return 0


# ---------------------------------------------------------------------------
# surface
# ---------------------------------------------------------------------------


def cmd_surface(a) -> int:
    from . import hardware, surface

    report = hardware.detect()
    info = surface.detect(report)
    state = util.read_json(B.system_paths().state / "surface.json", {}) or {}
    if a.action == "status":
        print(util.table([("Surface hardware", "yes" if info.detected else "no"),
                          ("Model", info.model or "-"),
                          ("Surface kernel", "enabled" if state.get("enabled") else "not installed")]))
        print(info.message)
        return 0
    if a.action == "enable":
        sp = surface.plan(info, True, secure_boot_mok=bool(a.secure_boot))
        _confirm_or_exit(S.header("Enable Surface support:") + "\n" + "\n".join(
            [f"  • add the {surface.config()['repository']['name']} repository (built from the linux-surface fork)",
             f"  • install {', '.join(sp.packages)}", "  • make linux-surface the default boot entry"] +
            [f"  note: {n}" for n in sp.notes]), a.yes)
        _need_root("install the Surface kernel")
        surface.apply(sp, runner=util.Runner(log=print), branding=B)
        print(S.ok("Surface kernel installed. Reboot to use it."))
        return 0
    _confirm_or_exit("Remove the Surface kernel and its packages; the standard kernel becomes the default.", a.yes)
    _need_root("remove the Surface kernel")
    removed = surface.disable(runner=util.Runner(log=print), branding=B)
    print(S.ok(f"Removed: {', '.join(removed) or 'nothing'}"))
    return 0


# ---------------------------------------------------------------------------
# update
# ---------------------------------------------------------------------------


def _apply_halcyon_desktop_update() -> None:
    """Use Halcyon's own selective updater before Frontline's package update."""
    username = os.environ.get("SUDO_USER") if os.geteuid() == 0 else ""
    if username:
        try:
            passwd = subprocess.run(["getent", "passwd", username], check=True, text=True,
                                    capture_output=True, timeout=5).stdout.strip()
            home_text = passwd.split(":")[5]
            home = Path(home_text)
        except (OSError, subprocess.SubprocessError, IndexError):
            print(S.warn("Could not locate the invoking user's home; skipping the Halcyon updater."))
            return
        command_prefix = ["sudo", "-u", username, "-H"]
    else:
        home = Path.home()
        command_prefix = []
    script = home / ".config/hypr/hyprland/halcyon/update"
    if not script.is_file():
        return
    # Halcyon's updater self-registers a source checkout for Frontline/manual
    # installs that never ran ./setup install.
    print(S.header("Updating Halcyon desktop files with Halcyon's updater"))
    result = util.Runner(log=print).run(
        [*command_prefix, "bash", str(script), "apply", "halcyon"],
        terminal=True, check=False,
    )
    if result.returncode:
        print(S.warn(f"Halcyon desktop update failed (exit {result.returncode}); continuing with Frontline packages."))


def cmd_update(a) -> int:
    from .system import autoupdate, update

    # A system not installed from the distribution's packages (or installed before automatic updates existed) has no
    # update timers yet: the first update run as root sets them up.
    if os.geteuid() == 0 and not autoupdate.timers_enabled(B) and autoupdate.read_mode(B) != "off":
        for line in autoupdate.enable(B):
            print(S.ok(line))

    if a.desktop_only:
        for line in update.apply_desktop(B, log=lambda m: None):
            print(S.ok(line))
        return 0
    if not a.check:
        _apply_halcyon_desktop_update()
    wanted = [s for s in ("packages", "aur", "flatpak", "desktop", "gpu", "ai")
              if not getattr(a, f"no_{s}", False)]
    print(S.header("Checking for updates…"))
    conf = Path("/etc/pacman.conf")
    if ("packages" in wanted and not a.check and conf.is_file()
            and pacmanconf.distro_repo_enabled(conf.read_text(), B) and pacmanconf.distro_repo_published(B) is False):
        # pacman syncs nothing while one repository is missing: turn it off
        # first (it comes back on with `repo auto` once it is published).
        print(S.warn(f"The {B.repo_name} repository is not published yet, so pacman cannot sync; "
                     "turning it off until it is."))
        repo_cmd = [B.cli, "repo", "off"]
        util.Runner(log=print).run(repo_cmd if os.geteuid() == 0 else ["sudo", *repo_cmd], terminal=True, check=False)
    news = update.arch_news(update.last_update_time())
    sources = update.check_all(B, wanted)
    total = 0
    for src in sources:
        if not src.available:
            if src.error:
                print(S.dim(f"  {src.label}: {src.error}"))
            continue
        if src.error:
            print(S.warn(f"{src.label}: {src.error}"))
            continue
        mark = S.ok if not src.count else S.info
        print(mark(f"{src.label}: {src.count or 'up to date'}"))
        if a.verbose or src.id not in ("packages", "aur"):
            for it in src.items[:30]:
                print(S.dim(f"    {it.name} {it.current} -> {it.new}".rstrip()))
        total += src.count
    if news:
        print()
        print(S.warn("Arch Linux news since your last update (read before updating):"))
        for n in news:
            print(f"    {n.title}\n      {n.link}")
    from . import experiments
    experimental_enabled = experiments.status(B) if "packages" in wanted else []
    if experimental_enabled:
        print(S.info("Experimental CI packages enabled: " + ", ".join(experimental_enabled)))
    if a.check:
        try:
            experimental_updates = experiments.check(B) if experimental_enabled else []
        except experiments.ExperimentError as exc:
            print(S.warn(f"Could not check experimental CI packages: {exc}"))
            experimental_updates = []
        if experimental_updates:
            print(S.info("Experimental CI updates: " + ", ".join(experimental_updates)))
        return 100 if total or experimental_updates else 0
    if not total and not experimental_enabled:
        print(S.ok("Everything is up to date."))
        return 0
    runner = util.Runner(log=print)
    by_id = {s.id: s for s in sources}
    if by_id.get("packages") and by_id["packages"].count:
        print(S.header("Updating system packages: sudo pacman -Syu"))
        update.apply_packages(runner, interactive=not a.yes)
    if by_id.get("aur") and by_id["aur"].count:
        print(S.header("Updating AUR packages: yay -Sua"))
        update.apply_aur(runner, interactive=not a.yes)
    if by_id.get("flatpak") and by_id["flatpak"].count:
        update.apply_flatpak(runner)
    if by_id.get("desktop") and by_id["desktop"].count:
        for line in update.apply_desktop(B):
            print(S.ok(line))
    if by_id.get("ai") and by_id["ai"].count:
        print(S.ok("Updated: " + ", ".join(update.apply_ai(runner, B))))
    if by_id.get("gpu") and by_id["gpu"].count:
        print(S.warn(f"Graphics configuration changed; run `sudo {B.cli} gpu configure` to review and apply."))
    if experimental_enabled:
        try:
            installed = experiments.apply(runner, B, interactive=not a.yes)
        except experiments.ExperimentError as exc:
            print(S.fail(f"Experimental package update failed: {exc}"))
            return 1
        if installed:
            print(S.ok("Installed experimental packages: " + ", ".join(installed)))
        else:
            print(S.ok("Experimental packages are already current."))
    print(S.ok("Update complete."))
    return 0


def cmd_experiments(a) -> int:
    from . import experiments

    try:
        if a.action == "status":
            config = experiments.read_config(B)
            print(f"{experiments.MAIN} (latest successful build of main): "
                  + (", ".join(config["components"]) or "off"))
            print(f"{experiments.EXTRA} (beta: latest successful build of a development branch): "
                  + (", ".join(config["extra"]) or "off"))
            if config["components"] or config["extra"]:
                print(f"Builds come from {B.get('DISTRO_HOME_URL')}'s CI; `{B.cli} update` installs them for the "
                      "enabled components' installed packages.")
            print("Components: " + ", ".join(experiments.COMPONENTS))
            return 0
        enabled = experiments.set_enabled(a.action, a.component, B, extra=a.extra)
    except experiments.ExperimentError as exc:
        print(S.fail(str(exc)), file=sys.stderr)
        return 1
    state = "enabled" if a.action == "enable" else "disabled"
    if a.action == "enable":
        sync = util.Runner(log=print).run(["pacman", "-Sy"], terminal=True)
        if sync.returncode:
            print(S.fail("The experimental source was enabled, but pacman could not refresh its databases."), file=sys.stderr)
            return sync.returncode
    source = experiments.EXTRA if a.extra else experiments.MAIN
    print(S.ok(f"{a.component} {state} from {source}." + (" Now enabled: " + ", ".join(enabled) if enabled else "")))
    if enabled:
        print(S.info(f"Run `sudo pacman -Syu` or `{B.cli} update` to install packages from the experimental source."))
    return 0


def cmd_auto_update(a) -> int:
    from .system import autoupdate

    if a.action == "status":
        for line in autoupdate.status(B):
            print(line)
        return 0
    if a.action == "mode":
        if not a.value:
            print(autoupdate.read_mode(B))
            return 0
        if os.geteuid() != 0:
            print(S.fail(f"Changing the mode needs root: sudo {B.cli} auto-update mode {a.value}"), file=sys.stderr)
            return 1
        path = autoupdate.write_mode(a.value, B)
        print(S.ok(f"Automatic updates: {a.value} ({path})"))
        # The timers may not exist yet on a system not installed from the distribution's packages.
        for line in (autoupdate.disable(B) if a.value == "off" else autoupdate.enable(B)):
            print(S.ok(line))
        return 0
    if a.action in ("enable", "disable"):
        if os.geteuid() != 0:
            print(S.fail(f"This needs root: sudo {B.cli} auto-update {a.action}"), file=sys.stderr)
            return 1
        for line in (autoupdate.enable(B) if a.action == "enable" else autoupdate.disable(B)):
            print(S.ok(line))
        return 0
    if a.action == "run":
        return autoupdate.run_user(B) if a.user else autoupdate.run_system(B)
    return 2


def cmd_repo(a) -> int:
    """The distribution repository in pacman.conf: status, or switch it on,
    off, or to match whether it is published (auto)."""
    name, server = B.repo_name, B.get("DISTRO_REPO_SERVER")
    conf = Path(a.root) / "etc/pacman.conf"
    if not server:
        print(S.info(f"This build has no {name} repository (DISTRO_REPO_SERVER is empty)."))
        return 0
    if not conf.is_file():
        print(S.fail(f"{conf} does not exist."))
        return 1
    text = conf.read_text()
    enabled = pacmanconf.distro_repo_enabled(text, B)
    published = pacmanconf.distro_repo_published(B)
    if a.action == "status":
        state = {True: "published", False: "not published", None: "could not be reached"}[published]
        print(f"[{name}] is {'on' if enabled else 'off'} in {conf}; {server}/{name}.db: {state}")
        if enabled and published is False:
            print(S.warn(f"pacman cannot sync while it is on: sudo {B.cli} repo off"))
        elif not enabled and published:
            print(S.info(f"It can be turned on: sudo {B.cli} repo on"))
        return 0
    want = {"on": True, "off": False, "auto": published}[a.action]
    if want is None:
        print(S.warn(f"{server} could not be reached, so [{name}] is left {'on' if enabled else 'off'}."))
        return 1
    if want and published is False and not a.force:
        print(S.fail(f"{server} has no {name}.db: with [{name}] on, pacman cannot sync. --force turns it on anyway."))
        return 1
    if want == enabled:
        print(S.ok(f"[{name}] is already {'on' if want else 'off'}."))
        return 0
    _need_root(f"turn the {name} repository {'on' if want else 'off'} in {conf}")
    conf.write_text(pacmanconf.set_distro_repo(conf.read_text(), want, B))
    print(S.ok(f"[{name}] is now {'on' if want else 'off'} in {conf}."))
    return 0


# ---------------------------------------------------------------------------
# install (features and tools by name)
# ---------------------------------------------------------------------------

FEATURE_ALIASES = {
    "apps": "apps", "browser": "browser", "office": "office", "onlyoffice": "office", "plasma": "plasma_fallback",
    "dev": "dev_basic", "devtools": "dev_basic", "compilers": "dev_full", "editor": "code_editor", "vscode": "code_editor",
    "snapshots": "snapshots", "firewall": "firewall", "podman": ("containers", "podman"), "docker": ("containers", "docker"),
}
AI_TOOLS = {"claude-code": "claude-code", "claude": "claude-code", "hermis": "hermis", "hermes": "hermis",
            "openclaw": "openclaw", "hypernix": "hypernix"}


def cmd_install(a) -> int:
    from .profiles import load_editors, load_features, read_list

    feats = load_features()
    names = a.names
    to_pacman: list[str] = []
    ai_tools: list[str] = []
    for name in names:
        key = name.lower()
        if key in AI_TOOLS:
            ai_tools.append(AI_TOOLS[key])
            continue
        alias = FEATURE_ALIASES.get(key)
        if alias:
            fid, value = alias if isinstance(alias, tuple) else (alias, True)
            feature = feats[fid]
            lists = feature.lists_for(value)
            for lst in lists:
                to_pacman += read_list(lst, B)
            if fid == "code_editor":
                to_pacman.append(load_editors()[B.get("CODE_EDITOR", "code")].package)
        else:
            to_pacman.append(name)
    rc = 0
    to_pacman = list(dict.fromkeys(to_pacman))
    if to_pacman:
        print(S.info("Installing with yay (repositories first, then the AUR): " + " ".join(to_pacman)))
        if os.geteuid() == 0:
            rc = subprocess.call(["pacman", "-S", "--needed", *to_pacman])
        elif util.which("yay"):
            rc = subprocess.call(["yay", "-S", "--needed", *to_pacman])
        else:
            rc = subprocess.call(["sudo", "pacman", "-S", "--needed", *to_pacman])
    # Per-user AI tools install as the user, after any system packages they need.
    for tool in dict.fromkeys(ai_tools):
        rc = cmd_ai(argparse.Namespace(action="install", tool=tool, backend="", yes=a.yes)) or rc
    return rc


# ---------------------------------------------------------------------------
# ai
# ---------------------------------------------------------------------------


def _backend():
    from . import hardware
    from .ai import backends
    from .gpu.plan import build_plan

    report = hardware.detect()
    plan = build_plan(report, branding=B)
    return report, plan, backends


def cmd_ai(a) -> int:
    from .ai import launcher, runtime, tools

    if a.action == "status":
        rows = []
        for e in launcher.entries(Path.home(), B):
            state = "installed" if e.installed else "not installed"
            if e.installed and not e.configured:
                state += ", needs setup"
            rows.append((e.name, state))
        rows.append(("Local model server", "running at " + runtime.endpoint() if runtime.is_running() else "stopped"))
        rows.append(("llama.cpp", runtime.installed_package() or "not installed"))
        print(S.header("AI"))
        print(util.table(rows))
        return 0
    if a.action == "backend":
        report, plan, backends = _backend()
        be = backends.select(report, plan)
        print(util.table([("Backend", be.description), ("GPU", be.gpu or "-"), ("PyTorch index", be.torch_index),
                          ("llama.cpp build", be.llama_package)] + [(k, v) for k, v in be.env.items()]))
        return 0
    if a.action == "launch":
        launcher.launch(a.tool)
        return 0
    if a.action == "update":
        from .system import update

        print(S.ok("Updated: " + (", ".join(update.apply_ai(util.Runner(log=print), B)) or "nothing installed")))
        return 0
    if a.action == "runtime":
        report, plan, backends = _backend()
        be = backends.select(report, plan, a.backend or "")
        package = {"cuda": "llama.cpp-cuda", "cuda_legacy": "llama.cpp-cuda", "rocm": "llama.cpp-hip"}.get(a.backend, be.llama_package) \
            if a.backend else be.llama_package
        print(S.info(f"Installing {package} (local model server, {be.description})"))
        return subprocess.call(["yay", "-S", "--needed", package] if util.which("yay") else ["sudo", "pacman", "-S", "--needed", package])
    if os.geteuid() == 0:
        print(S.fail(f"AI tools install into your home directory: run `{B.cli} ai {a.action} {a.tool}` without sudo."))
        return 1
    ctx = tools.UserContext.current(util.Runner(log=print))
    if a.tool == "hypernix":
        if a.action == "install":
            report, plan, backends = _backend()
            be = backends.select(report, plan, a.backend or "")
            print(S.info(f"Installing HyperNix with PyTorch for {be.description} ({be.torch_index})"))
            tools.install_hypernix(ctx, be.torch_index, be.env)
            _install_desktop_entry("hypernix")
            print(S.ok("HyperNix installed. Try: hypernix devices"))
        else:
            tools.remove_hypernix(ctx)
            print(S.ok("HyperNix removed."))
        return 0
    spec = tools.load_spec(a.tool)
    if a.action == "install":
        print(S.info(f"Installing {spec.name} ({spec.requirement}) for {ctx.user}"))
        try:
            tools.install_tool(spec, ctx)
        except tools.ToolError as exc:
            print(S.fail(str(exc)))
            return 1
        _install_desktop_entry(a.tool)
        note = " (first run starts its setup)" if spec.launch.get("setup") else ""
        print(S.ok(f"{spec.name} installed: run `{spec.commands[0]}`{note}"))
    else:
        tools.remove_tool(spec, ctx)
        entry = Path.home() / ".local/share/applications" / f"{B.id}-{a.tool}.desktop"
        entry.unlink(missing_ok=True)
        print(S.ok(f"{spec.name} removed."))
    return 0


def _install_desktop_entry(tool_id: str) -> None:
    src = paths.data("desktop", "overlay", "applications", "user", f"{tool_id}.desktop.in")
    if src.exists():
        dest = Path.home() / ".local/share/applications" / f"{B.id}-{tool_id}.desktop"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(B.render(src.read_text()))


def cmd_autocorrect(a) -> int:
    """Correct explicit/TTY/stdin text, or safely replace a GUI text selection."""
    from . import autocorrect

    try:
        if a.selection:
            return autocorrect.correct_selection()

        if a.text:
            source = " ".join(a.text)
        elif not sys.stdin.isatty():
            source = sys.stdin.read()
        else:
            print("Enter text to correct (one line):", file=sys.stderr)
            source = input()

        if not source.strip():
            print(S.warn("Nothing to correct."), file=sys.stderr)
            return 0

        corrected = autocorrect.correct_text(source)
        sys.stdout.write(corrected)
        if not corrected.endswith("\n"):
            sys.stdout.write("\n")
        return 0
    except (autocorrect.AutocorrectError, EOFError, KeyboardInterrupt) as exc:
        message = str(exc) if str(exc) else "Autocorrect cancelled."
        print(S.fail(message), file=sys.stderr)
        return 1


# ---------------------------------------------------------------------------
# docs: local document indexing and retrieval
# ---------------------------------------------------------------------------

def _docs_timer() -> str:
    return f"{B.id}-docs-index.timer"


def cmd_docs(a) -> int:
    """Index your documents locally and find things in them (docindex.py)."""
    from . import docindex

    app = B.id
    try:
        if a.action == "index":
            def progress(path):
                if not a.quiet:
                    print(S.dim(f"  {path}"), file=sys.stderr)
            stats = docindex.index(app, full=a.full, progress=progress)
            if not a.quiet:
                print(S.ok(f"{stats.added} added, {stats.updated} updated, {stats.removed} removed, "
                           f"{stats.unchanged} unchanged ({stats.seconds:.1f} s)"))
                if stats.unreadable:
                    print(S.info(f"{stats.unreadable} had no readable text (scans, or PDFs without pdftotext)"))
            return 0
        if a.action in ("search", "pick", "context", "ask"):
            query = " ".join(a.query).strip()
            if not query and a.action != "pick":
                raise docindex.DocIndexError(f"usage: {B.cli} docs {a.action} WORDS...")
            if a.action == "pick":
                return _docs_pick(docindex, app, query, a)
            if a.action == "search":
                hits = docindex.search(app, query, limit=a.limit, kind=a.kind, under=a.under,
                                       mark=(S.BOLD, S.RESET) if S.enabled and not a.json else ("", ""))
                if a.json:
                    print(json.dumps([h.__dict__ for h in hits], indent=2))
                    return 0
                if not hits:
                    print(S.warn(f"Nothing found for {query!r}."))
                    return 1
                for n, h in enumerate(hits, 1):
                    print(f"{S(str(n).rjust(2), S.CYAN)}  {S.header(h.title)}  {S.dim(h.path)}")
                    print("    " + " ".join(h.snippet.split()))
                return 0
            hits = docindex.search(app, query, limit=a.limit if a.limit != 20 else 6, kind=a.kind, under=a.under,
                                   passages=True, mark=("", ""))
            if not hits:
                print(S.warn(f"Nothing in your documents matches {query!r}."), file=sys.stderr)
                return 1
            if a.action == "context":
                if a.json:
                    print(json.dumps([{"path": h.path, "title": h.title, "passage": h.passage} for h in hits], indent=2))
                else:
                    for n, h in enumerate(hits, 1):
                        print(f"[{n}] {h.path}\n{h.passage}\n")
                return 0
            return _docs_ask(docindex, query, hits)
        if a.action == "status":
            info = docindex.status(app)
            if a.json:
                print(json.dumps(info, indent=2))
                return 0
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(info["last_index"])) if info["last_index"] else "never"
            print(f"{S.header('Indexed')}   {info['files']} documents, {info['passages']} passages "
                  f"({info['bytes'] // 1024} KiB), last {when}")
            print(f"{S.header('Folders')}   " + ", ".join(info["roots"] or ["none"]))
            if info["kinds"]:
                print(f"{S.header('Kinds')}     " + ", ".join(f"{k} {v}" for k, v in info["kinds"].items()))
            timer = subprocess.run(["systemctl", "--user", "is-enabled", _docs_timer()], capture_output=True, text=True,
                                   check=False).stdout.strip() if shutil.which("systemctl") else "unknown"
            print(f"{S.header('Updating')}  {'every 30 minutes' if timer in ('enabled', 'static') else 'off (docs on)'}")
            return 0
        if a.action in ("add", "remove"):
            if not a.query:
                raise docindex.DocIndexError(f"usage: {B.cli} docs {a.action} FOLDER...")
            config = docindex.load_config(app)
            for folder in a.query:
                folder = str(Path(os.path.expanduser(folder)).resolve())
                if a.action == "add" and folder not in config.roots:
                    if not Path(folder).is_dir():
                        raise docindex.DocIndexError(f"{folder} is not a folder")
                    config.roots.append(folder)
                elif a.action == "remove":
                    config.roots = [r for r in config.roots if str(Path(os.path.expanduser(r)).resolve()) != folder]
            docindex.save_config(app, config)
            print(S.ok("Indexed folders: " + (", ".join(config.roots) or "none")))
            print(S.info(f"{B.cli} docs index picks the change up now; the timer does within half an hour."))
            return 0
        if a.action in ("on", "off"):
            verb = ["unmask", "--now"] if a.action == "on" else ["mask", "--now"]
            subprocess.run(["systemctl", "--user", *verb, _docs_timer()], check=False)
            if a.action == "on":
                subprocess.run(["systemctl", "--user", "enable", "--now", _docs_timer()], check=False)
            print(S.ok(f"Document indexing {'on: every 30 minutes' if a.action == 'on' else 'off'}"))
            return 0
    except docindex.DocIndexError as exc:
        print(S.fail(str(exc)), file=sys.stderr)
        return 1
    return 2


def _docs_pick(docindex, app: str, query: str, a) -> int:
    """A menu of matching documents (Rofi or fuzzel); the chosen one opens in its app."""
    rofi = shutil.which("rofi")
    if not rofi and not shutil.which("fuzzel"):
        raise docindex.DocIndexError("rofi or fuzzel is needed for the picker; docs search works without")
    menu = ([rofi, "-dmenu", "-i", "-p", "Documents", "-format", "i"] if rofi
            else ["fuzzel", "--dmenu", "--index", "--prompt", "Documents  "])
    if not query:
        # Asked for first: what to look for (an empty list, so what is typed comes back).
        ask = [rofi, "-dmenu", "-p", "Search documents"] if rofi else ["fuzzel", "--dmenu", "--prompt", "Search documents  "]
        query = subprocess.run(ask, input="", capture_output=True, text=True, check=False).stdout.strip()
        if not query:
            return 0
    hits = docindex.search(app, query, limit=40, kind=a.kind, under=a.under, mark=("", ""))
    if not hits:
        subprocess.run(["notify-send", "Documents", f"Nothing found for {query}"], check=False)
        return 1
    lines = [f"{h.title} — {Path(h.path).parent.name}/{Path(h.path).name}   {h.snippet[:120]}".replace("\n", " ")
             for h in hits]
    chosen = subprocess.run(menu, input="\n".join(lines), capture_output=True, text=True, check=False).stdout.strip()
    if not chosen.isdigit() or int(chosen) >= len(hits):
        return 0
    subprocess.Popen(["xdg-open", hits[int(chosen)].path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    return 0


def _docs_ask(docindex, question: str, hits) -> int:
    """Answer from your documents with the local model; the passages it was given are listed as sources."""
    import urllib.error
    import urllib.request

    from .ai import runtime

    if not runtime.is_running():
        raise docindex.DocIndexError(f"the local model is not running: {B.cli} model serve "
                                     f"(or {B.cli} docs context to see the passages)")
    body = json.dumps({"messages": docindex.ask_messages(question, hits), "temperature": 0.2, "stream": False}).encode()
    request = urllib.request.Request(runtime.endpoint() + "/chat/completions", data=body,
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            answer = json.load(response)["choices"][0]["message"]["content"].strip()
    except (urllib.error.URLError, KeyError, IndexError, ValueError, TimeoutError) as exc:
        raise docindex.DocIndexError(f"the local model did not answer: {exc}") from exc
    print(answer)
    print()
    for n, h in enumerate(hits, 1):
        print(S.dim(f"[{n}] {h.path}"))
    return 0


# ---------------------------------------------------------------------------
# model
# ---------------------------------------------------------------------------


def _progress_printer(label: str):
    last = [0.0]

    def cb(done: int, total: int) -> None:
        import time

        now = time.time()
        if now - last[0] < 0.5 and done != total:
            return
        last[0] = now
        pct = f"{done / total * 100:5.1f}%" if total else ""
        sys.stderr.write(f"\r{label}: {util.human_bytes(done)} / {util.human_bytes(total)} {pct}   ")
        if done >= total:
            sys.stderr.write("\n")

    return cb


def cmd_model(a) -> int:
    from .ai import models, runtime

    catalog = models.load_catalog()
    reg = models.Registry(B.id)
    if a.action == "backend":
        if a.id is None:
            print(f"Selected inference runner: {runtime.runner_backend(B)}")
            print("Available: " + ", ".join(runtime.RUNNERS))
            return 0
        try:
            runtime.set_runner_backend(a.id, B)
        except ValueError as exc:
            print(S.fail(str(exc)))
            return 1
        print(S.ok(f"Inference runner set to {a.id}. Restart the local model service for the change to take effect."))
        return 0
    if a.action in ("list", "recommend"):
        report, plan, backends = _backend()
        be = backends.select(report, plan)
        rec = models.recommend(report, be.name if be.name != "cuda_legacy" else "cuda", catalog)
        if a.json:
            _json({"recommendation": rec.to_dict(), "installed": reg.load()})
            return 0
        print(S.header("AI Hardware Recommendations"))
        print(rec.headline)
        print("Recommended local models:")
        for line in rec.lines:
            print(f"- {line}")
        if a.action == "recommend":
            print(S.dim("Recommendations are advice; any model can be installed."))
            return 0
        installed = reg.load()
        print()
        for cat, meta in catalog.categories.items():
            print(S.header(meta["label"]))
            for f in (f for f in rec.fits if f.model.category == cat):
                m = f.model
                tag = {"gpu": "fits GPU", "offload": "GPU+RAM", "cpu": "CPU", "too-large": "too large"}[f.placement]
                mark = "●" if m.id in installed["models"] else " "
                default = " (default)" if installed["default"] == m.id else ""
                star = " ★" if rec.defaults.get(cat) == m.id else ""
                print(f" {mark} {m.id:<30} {util.human_bytes(m.download_bytes):>9}  {tag:<9} {m.name}{star}{default}")
        print(S.dim("★ suggested for this machine   ● installed"))
        return 0
    if a.action == "installed":
        data = reg.load()
        for mid, entry in data["models"].items():
            print(f"{'*' if data['default'] == mid else ' '} {mid:<30} {entry.get('path', entry.get('source', ''))}")
        return 0
    if a.action == "info":
        m = catalog.get(a.id)
        if m is None:
            print(S.fail(f"No catalogue model {a.id!r}"))
            return 1
        _json(m.to_dict())
        return 0
    if a.action == "install":
        m = catalog.get(a.id)
        if m is None:
            print(S.fail(f"No catalogue model {a.id!r}; see `{B.cli} model list`, or add your own with `{B.cli} model add`."))
            return 1
        ok, free = models.check_space(reg.models_dir, m.download_bytes)
        print(util.table([("Model", m.name), ("Download", util.human_bytes(m.download_bytes)),
                          ("Memory (8k context)", util.human_bytes(m.memory_bytes())),
                          ("Free space", util.human_bytes(free)), ("License", m.license)]))
        if not ok:
            print(S.fail("Not enough free space."))
            return 1
        if not util.confirm("Download it?", default=True, assume_yes=a.yes):
            return 1
        models.install_catalog_model(m, reg, _progress_printer(m.id), make_default=a.default)
        print(S.ok(f"{m.name} installed" + (" and set as default" if reg.load()["default"] == m.id else "")))
        return 0
    if a.action == "add":
        source = "huggingface" if a.hf else "url" if a.url else "path" if a.path else "hypernix" if a.hypernix else ""
        custom = models.CustomModel(source=source, repo=a.hf or "", file=a.file or "", url=a.url or "",
                                    path=a.path or "", hypernix_id=a.hypernix or "", name=a.name or "", context=a.context)
        errors = custom.validate()
        if errors:
            for e in errors:
                print(S.fail(e))
            return 1
        if source == "huggingface":
            info = models.hf_file_info(custom.repo, custom.file)
            print(S.info(f"{custom.file}: {util.human_bytes(info['size'])}"))
            if not util.confirm("Download it?", default=True, assume_yes=a.yes):
                return 1
        models.install_custom_model(custom, reg, _progress_printer(custom.id), make_default=a.default)
        print(S.ok(f"Added {custom.id}"))
        return 0
    if a.action == "remove":
        entry = reg.remove(a.id)
        if not entry:
            print(S.fail(f"{a.id} is not installed"))
            return 1
        p = Path(entry.get("path", ""))
        if p.is_file() and reg.models_dir in p.parents:
            p.unlink()
            if entry.get("mmproj"):
                Path(entry["mmproj"]).unlink(missing_ok=True)
        print(S.ok(f"Removed {a.id}"))
        return 0
    if a.action == "default":
        reg.set_default(a.id)
        print(S.ok(f"Default model: {a.id}"))
        return 0
    if a.action == "serve":
        if a.foreground:
            return runtime.serve_foreground(B)
        if a.stop:
            runtime.stop(B)
            print(S.ok("Stopped."))
            return 0
        if a.status:
            print("running at " + runtime.endpoint() if runtime.is_running() else "stopped")
            return 0
        res = runtime.start(B)
        print(S.ok(f"Serving the default model at {runtime.endpoint()}") if res.ok else S.fail(res.stderr.strip()))
        return 0 if res.ok else 1
    return 2


# ---------------------------------------------------------------------------
# doctor / repair / reset
# ---------------------------------------------------------------------------


def cmd_logs(a) -> int:
    """Diagnostic logs: kept locally; sent only when sharing is on."""
    from .system import logs

    repo = logs.log_repo(B)
    if a.action == "status":
        on = logs.sharing_enabled(B)
        print(f"Log sharing: {'on' if on else 'off'}"
              + (f" (to github.com/{repo})" if on and repo else "")
              + f". Saved logs: {logs.local_dir(B)}")
        if not repo:
            print(S.dim("No log repository is set (DISTRO_LOG_REPO), so logs cannot be sent."))
        return 0
    if a.action in ("on", "off"):
        _need_root(f"turn log sharing {a.action}")
        logs.set_sharing(a.action == "on", B)
        print(S.ok(f"Log sharing is {a.action}."
                   + (" Logs are only sent when you run `" + B.cli + " logs send`." if a.action == "on" else "")))
        return 0
    bundle = logs.save(B)
    print(S.ok(f"Saved {bundle} (it stays on this computer)."))
    if a.action == "send":
        try:
            where = logs.send(bundle, B)
        except RuntimeError as e:
            print(S.warn(str(e)))
            return 1
        print(S.ok(f"Sent: {where}"))
    return 0


def cmd_doctor(a) -> int:
    from .system import doctor

    doc = doctor.Doctor(a.root, B)
    results = doc.run()
    if a.json:
        _json([r.to_dict() for r in results])
    else:
        print(doctor.render(results, verbose=a.verbose))
    if a.report:
        path = doctor.write_report(results, Path.cwd(), B)
        print(S.ok(f"Report written to {path}. It stays on this computer; attach it to a bug report if you wish."))
    return 1 if any(r.status == "fail" and r.critical for r in results) else 0


def cmd_repair(a) -> int:
    from .system import doctor, repair

    root = Path(a.root)
    runner = util.Runner(log=print)
    plans = []
    what = a.what or "auto"
    if what == "auto":
        results = doctor.Doctor(root, B).run()
        failing = {r.name for r in results if r.status == "fail"}
        print(doctor.render(results))
        if not failing:
            print(S.ok("Nothing to repair."))
            return 0
        if "Package manager" in failing:
            plans.append(repair.packages_plan(root, runner, refresh=True, branding=B,
                                              distro_repo=pacmanconf.distro_repo_published(B)))
        if "Compositor" in failing:
            plans.append(repair.hyprland_plan(root))
        if "Bootloader" in failing or "Kernel" in failing:
            plans.append(repair.boot_plan(root, runner, B))
        if {"GPU", "Vulkan", "AI backend"} & failing:
            plans.append(repair.gpu_plan(root, runner, B, user=os.environ.get("SUDO_USER")))
        if "Desktop" in failing:
            print(S.warn(f"Desktop problems: run `{B.cli} reset-desktop` as your user."))
    elif what == "packages":
        plans.append(repair.packages_plan(root, runner, refresh=not a.no_update, branding=B,
                                          distro_repo=pacmanconf.distro_repo_published(B)))
    elif what == "boot":
        plans.append(repair.boot_plan(root, runner, B))
    elif what == "hyprland":
        plans.append(repair.hyprland_plan(root))
    elif what == "all":
        plans += [repair.packages_plan(root, runner, branding=B, distro_repo=pacmanconf.distro_repo_published(B)),
                  repair.hyprland_plan(root),
                  repair.boot_plan(root, runner, B),
                  repair.gpu_plan(root, runner, B, user=os.environ.get("SUDO_USER"))]
    if not plans:
        return 0
    _confirm_or_exit("\n\n".join(p.describe() for p in plans), a.yes, "Carry out these repairs?")
    _need_root("repair the system")
    errors = []
    for p in plans:
        errors += p.execute()
    if errors:
        for e in errors:
            print(S.fail(e))
        return 1
    print(S.ok("Repairs complete. Run the doctor again to confirm."))
    return 0


def cmd_repair_gpu(a) -> int:
    from .system import repair

    runner = util.Runner(log=print)
    plan = repair.gpu_plan(Path(a.root), runner, B, safe=a.safe, keep_overrides=not a.recommended,
                           user=os.environ.get("SUDO_USER"))
    _confirm_or_exit(plan.describe(), a.yes, "Apply this graphics configuration?")
    _need_root("repair graphics drivers")
    errors = plan.execute()
    if errors:
        print(S.fail("\n".join(errors)))
        return 1
    print(S.ok("Graphics drivers repaired. Reboot to load them."))
    return 0


def cmd_reset_desktop(a) -> int:
    from .system import repair

    if os.geteuid() == 0:
        print(S.fail("Run reset-desktop as the user whose desktop should be reset (without sudo)."))
        return 1
    plan = repair.desktop_plan(Path.home(), B)
    _confirm_or_exit(plan.describe(), a.yes, "Reset your desktop?")
    errors = plan.execute()
    if errors:
        print(S.fail("\n".join(errors)))
        return 1
    print(S.ok("Desktop reset. Log out and back in (or run `hyprctl reload`)."))
    return 0


def cmd_logout(a) -> int:
    from .system import logout

    action = a.when or "+1"
    try:
        if action == "stop":
            print(S.ok("Logout cancelled.") if logout.cancel() else "No logout was pending.")
            return 0
        if action == "status":
            at = logout.pending()
            print(f"Logout pending: {at}" if at else "No logout pending.")
            return 0
        seconds = logout.when(action)
        users = logout.target_users(a.all)
        targets = logout.sessions(users)
        if not targets:
            who = "anyone" if users is None else ", ".join(sorted(users))
            print(f"No graphical session of {who} to log out.")
            return 0
        if seconds == 0:
            # The terminal this was typed in ends with the session, and would take this process along.
            if not a.direct and logout.detach(B.cli, a.all, users):
                if not a.quiet:
                    print(S.ok("Logging out."))
                return 0
            failed = logout.end(targets)
            if failed:
                print(S.fail("Could not log out: " + "; ".join(failed)))
                return 1
            if not a.quiet:
                print(S.ok(f"Logged out {len(targets)} session{'s' if len(targets) != 1 else ''}."))
            return 0
        logout.schedule(seconds, B.cli, a.all, users)
        message = (f"Logging out {logout.describe(seconds)}. Save your work. "
                   f"Cancel with: {'sudo ' if os.geteuid() == 0 else ''}logout stop")
        logout.warn(targets, message)
        print(S.ok(message))
        return 0
    except logout.LogoutError as exc:
        print(S.fail(str(exc)))
        return 2


def cmd_rescue(a) -> int:
    from .system import repair

    if not repair.is_live_system(B):
        print(S.fail("rescue is for the live ISO: it mounts an installed system and repairs it from outside."))
        return 1
    _need_root("mount and repair an installed system")
    found = repair.find_installed(B)
    if not found:
        print(S.fail("No installed system found."))
        return 1
    for i, f in enumerate(found, 1):
        print(f"  {i}. {f['device']} ({f['fstype']}, {f['size']})")
    choice = found[int(a.index) - 1] if a.index else found[0]
    passphrase = ""
    if choice["encrypted"]:
        import getpass

        passphrase = getpass.getpass(f"Passphrase for {choice['device']}: ")
    runner = util.Runner(log=print)
    target = Path(f"/mnt/{B.id}-rescue")
    repair.mount_installed(repair.sanitize_device(choice["device"]), target, runner, passphrase)
    if a.shell:
        print(S.info(f"The installed system is mounted at {target}. Leave the shell with `exit` to unmount it."))
        try:
            subprocess.call(["arch-chroot", str(target)])
        finally:
            repair.unmount_installed(target, runner)
        return 0
    try:
        plans = [repair.packages_plan(target, runner, refresh=False, branding=B,
                                      distro_repo=pacmanconf.distro_repo_published(B)),
                 repair.boot_plan(target, runner, B)]
        _confirm_or_exit("\n\n".join(p.describe() for p in plans), a.yes, "Repair the installed system?")
        for p in plans:
            p.execute()
    finally:
        repair.unmount_installed(target, runner)
    print(S.ok("Done. Remove the installation medium and reboot."))
    return 0


# ---------------------------------------------------------------------------
# setup tasks, installer, iso, welcome
# ---------------------------------------------------------------------------


def cmd_setup(a) -> int:
    from .ai import tools
    from .tasks import TaskQueue

    queue = TaskQueue(B, Path.home())
    if a.action == "status":
        tasks = queue.load()
        if not tasks:
            print("No setup tasks.")
        for t in tasks:
            print(f"{t.status:<8} {t.label}" + (f"  ({t.error})" if t.error else ""))
        return 0
    pending = queue.pending()
    if not pending:
        return 0
    if a.background:
        from .installer.steps import is_online

        if not is_online():
            return 0
    runner = util.Runner(log=None if a.background else print)
    ctx = tools.UserContext.current(runner)
    failed = queue.run(ctx, log=(lambda m: None) if a.background else print,
                       progress=None if a.background else (lambda tid, d, t: _progress_printer(tid)(d, t)))
    for t in [t for t in queue.load() if t.status == "done" and t.kind == "tool"]:
        _install_desktop_entry(t.params["tool"])
    if any(t.kind == "hypernix" and t.status == "done" for t in queue.load()):
        _install_desktop_entry("hypernix")
    if a.background and util.which("notify-send"):
        msg = "Setup finished." if not failed else f"{len(failed)} setup task(s) failed; open Welcome to retry."
        subprocess.call(["notify-send", "-a", B.name, B.name, msg])
    return 1 if failed else 0


def cmd_installer(a) -> int:
    exe = Path(f"/usr/bin/{B.id}-installer")
    args = []
    if a.config:
        args += ["--config", a.config]
    if a.dry_run:
        args.append("--dry-run")
    if exe.exists():
        os.execv(str(exe), [str(exe), *args])
    from .installer import main as installer_main

    return installer_main.main(args)


def cmd_iso(a) -> int:
    if a.action == "info":
        info = Path(f"/etc/{B.id}/iso-build.json")
        if info.exists():
            print(info.read_text())
            return 0
        print("Not running from the live ISO.")
        return 1
    if not paths.is_source_checkout():
        print(S.fail(f"`{B.cli} iso {a.action}` works in a checkout of the distribution's source: "
                     f"git clone {B.get('DISTRO_GIT_URL')}"))
        return 1
    script = paths.DATA_ROOT / ("build.sh" if a.action == "build" else "tests/qemu/run.sh")
    return subprocess.call([str(script), *a.args])


def cmd_welcome(a) -> int:
    exe = f"{B.id}-welcome"
    if util.which(exe):
        os.execvp(exe, [exe])
    print(S.fail(f"{exe} is not installed (sudo pacman -S {B.id}-welcome)."))
    return 1


# ---------------------------------------------------------------------------
# parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog=B.cli, description=f"{B.pretty_name} system tool.")
    p.add_argument("--version", action="version", version=f"{B.cli} {__version__} ({B.pretty_name})")
    sub = p.add_subparsers(dest="command", metavar="<command>")

    s = sub.add_parser("system", help="what this system is and how it is set up")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_system)

    s = sub.add_parser("hardware", help="detected hardware and the recommended configuration")
    s.add_argument("--json", action="store_true")
    s.add_argument("--root", default="/", help=argparse.SUPPRESS)
    s.set_defaults(func=cmd_hardware)

    s = sub.add_parser("gpu", help="graphics drivers: detect, configure, status")
    s.add_argument("action", choices=["detect", "plan", "configure", "status"], nargs="?", default="status")
    s.add_argument("--driver", action="append", metavar="SLOT=STACK", help="override the driver for one GPU")
    s.add_argument("--recommended", action="store_true", help="drop earlier overrides and use the recommendation")
    s.add_argument("--compute", dest="compute", action="store_true", default=None, help="install CUDA/ROCm toolkits")
    s.add_argument("--no-compute", dest="compute", action="store_false")
    s.add_argument("--json", action="store_true")
    s.add_argument("-y", "--yes", action="store_true")
    s.add_argument("--root", default="/", help="configure a mounted system instead of this one")
    s.set_defaults(func=cmd_gpu)

    s = sub.add_parser("surface", help="Microsoft Surface kernel")
    s.add_argument("action", choices=["status", "enable", "disable"], nargs="?", default="status")
    s.add_argument("--secure-boot", action="store_true", help="also install the Secure Boot MOK key package")
    s.add_argument("-y", "--yes", action="store_true")
    s.set_defaults(func=cmd_surface)

    s = sub.add_parser("update", help="update packages, AUR, Flatpak, desktop and AI tools")
    s.add_argument("--check", action="store_true", help="only list updates (exit 100 if any)")
    s.add_argument("-y", "--yes", action="store_true", help="do not ask pacman/yay questions")
    s.add_argument("-v", "--verbose", action="store_true")
    s.add_argument("--desktop-only", action="store_true", help="only refresh the desktop configuration")
    for src in ("aur", "flatpak", "desktop", "gpu", "ai"):
        s.add_argument(f"--no-{src}", action="store_true")
    s.set_defaults(func=cmd_update)

    s = sub.add_parser("experiments", help="opt in to packages from successful CI builds")
    s.add_argument("action", choices=["status", "enable", "disable"], nargs="?", default="status")
    from .experiments import COMPONENTS as experiment_components
    s.add_argument("component", choices=["all", *experiment_components],
                   nargs="?", default="all", help="package component (default: all)")
    s.add_argument("--extra", "--beta", dest="extra", action="store_true",
                   help="from frontline-experiments-extra: beta builds of development branches")
    s.set_defaults(func=cmd_experiments)

    s = sub.add_parser("repo", help="the distribution's package repository in pacman.conf: status, on, off, auto")
    s.add_argument("action", nargs="?", default="status", choices=["status", "on", "off", "auto"],
                   help="auto: on when it is published, off when it is not")
    s.add_argument("--force", action="store_true", help="on: even when it is not published")
    s.add_argument("--root", default="/", help="a mounted system")
    s.set_defaults(func=cmd_repo)

    s = sub.add_parser("auto-update", help="automatic updates: notify (default), apply or off")
    s.add_argument("action", choices=["status", "mode", "enable", "disable", "run"], nargs="?", default="status")
    s.add_argument("value", nargs="?", choices=["notify", "apply", "off"], help="mode: the new mode")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--system", action="store_true", help="run: the system timer's part (root)")
    g.add_argument("--user", action="store_true", help="run: the user timer's part (notify, desktop)")
    s.set_defaults(func=cmd_auto_update)

    s = sub.add_parser("install", help="install features (office, docker, plasma, claude-code, ...) or packages")
    s.add_argument("names", nargs="+")
    s.add_argument("-y", "--yes", action="store_true")
    s.set_defaults(func=cmd_install)

    s = sub.add_parser("ai", help="AI assistants, HyperNix and Claude Code")
    s.add_argument("action", choices=["status", "install", "remove", "launch", "backend", "runtime", "update"],
                   nargs="?", default="status")
    s.add_argument("tool", nargs="?", choices=["hypernix", "hermis", "openclaw", "claude-code", "local-model"])
    s.add_argument("--backend", default="", help="override the acceleration backend (cuda, rocm, xpu, vulkan, cpu)")
    s.add_argument("-y", "--yes", action="store_true")
    s.set_defaults(func=cmd_ai)

    s = sub.add_parser("model", help="local AI models")
    s.add_argument("action", choices=["list", "recommend", "installed", "info", "install", "add", "remove", "default", "serve", "backend"],
                   nargs="?", default="list")
    s.add_argument("id", nargs="?")
    s.add_argument("--hf", metavar="OWNER/REPO", help="add: Hugging Face repository")
    s.add_argument("--file", help="add: GGUF file in the repository")
    s.add_argument("--url", help="add: https URL of a GGUF file")
    s.add_argument("--path", help="add: local GGUF file")
    s.add_argument("--hypernix", metavar="ID", help="add: HyperNix model identifier")
    s.add_argument("--name")
    s.add_argument("--context", type=int, default=8192)
    s.add_argument("--default", action="store_true", help="make it the default model")
    s.add_argument("--foreground", action="store_true", help="serve: run in the foreground (used by the service)")
    s.add_argument("--stop", action="store_true")
    s.add_argument("--status", action="store_true")
    s.add_argument("--json", action="store_true")
    s.add_argument("-y", "--yes", action="store_true")
    s.set_defaults(func=cmd_model)

    s = sub.add_parser("autocorrect", help="correct text from an argument, stdin, or the graphical selection")
    s.add_argument("text", nargs="*", help="text to correct; quote it to preserve spaces")
    s.add_argument("--selection", action="store_true",
                   help="replace selected text in a safe graphical app (never injects into terminals)")
    s.set_defaults(func=cmd_autocorrect)

    s = sub.add_parser("docs", help="your documents, indexed here: search, pick, ask the local model about them")
    s.add_argument("action", nargs="?", default="status",
                   choices=["status", "index", "search", "pick", "context", "ask", "add", "remove", "on", "off"])
    s.add_argument("query", nargs="*", help="words to look for (\"a phrase\", NOT word to leave one out), a question, or folders")
    s.add_argument("-n", "--limit", type=int, default=20, help="how many results (default 20; context and ask: 6)")
    s.add_argument("--kind", help="only this kind of file: pdf, docx, md...")
    s.add_argument("--in", dest="under", metavar="FOLDER", help="only documents under this folder")
    s.add_argument("--full", action="store_true", help="index: read every document again")
    s.add_argument("--quiet", action="store_true", help="index: print nothing (the timer)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_docs)

    s = sub.add_parser("logs", help="diagnostic logs: status, save (local), on/off sharing, send")
    s.add_argument("action", nargs="?", default="status", choices=["status", "save", "on", "off", "send"])
    s.set_defaults(func=cmd_logs)

    s = sub.add_parser("doctor", help="diagnose problems")
    s.add_argument("-v", "--verbose", action="store_true")
    s.add_argument("--json", action="store_true")
    s.add_argument("--report", action="store_true", help="also write a support bundle to the current directory")
    s.add_argument("--root", default="/", help=argparse.SUPPRESS)
    s.set_defaults(func=cmd_doctor)

    s = sub.add_parser("repair", help="fix packages, booting and drivers")
    s.add_argument("what", nargs="?", choices=["auto", "packages", "boot", "hyprland", "all"],
                   help="hyprland: move an old hyprland-plus build out of /usr/local so the packaged one starts")
    s.add_argument("--no-update", action="store_true", help="packages: do not run a full upgrade")
    s.add_argument("--root", default="/", help="repair a mounted system")
    s.add_argument("-y", "--yes", action="store_true")
    s.set_defaults(func=cmd_repair)

    s = sub.add_parser("repair-gpu", help="re-detect GPUs and reinstall the right drivers")
    s.add_argument("--safe", action="store_true", help="fall back to open-source drivers")
    s.add_argument("--recommended", action="store_true", help="ignore earlier manual driver choices")
    s.add_argument("--root", default="/")
    s.add_argument("-y", "--yes", action="store_true")
    s.set_defaults(func=cmd_repair_gpu)

    s = sub.add_parser("reset-desktop", help="restore the default desktop configuration (backs up yours)")
    s.add_argument("-y", "--yes", action="store_true")
    s.set_defaults(func=cmd_reset_desktop)

    s = sub.add_parser("logout", help="log out graphical sessions: now, +MINUTES, HH:MM (default: in 1 minute), stop")
    s.add_argument("when", nargs="?", help="now | +MINUTES | HH:MM | stop | status (default: +1, in 1 minute)")
    s.add_argument("--all", action="store_true", help="every user's graphical sessions (root)")
    s.add_argument("--quiet", action="store_true", help=argparse.SUPPRESS)
    s.add_argument("--direct", action="store_true", help=argparse.SUPPRESS)  # already outside the session
    s.set_defaults(func=cmd_logout)

    s = sub.add_parser("rescue", help="live ISO: mount an installed system and repair it")
    s.add_argument("index", nargs="?")
    s.add_argument("--shell", action="store_true", help="open a shell inside it instead of repairing")
    s.add_argument("-y", "--yes", action="store_true")
    s.set_defaults(func=cmd_rescue)

    s = sub.add_parser("setup", help="setup tasks that need the network (AI tools, models)")
    s.add_argument("action", choices=["status", "resume"], nargs="?", default="status")
    s.add_argument("--background", action="store_true")
    s.set_defaults(func=cmd_setup)

    s = sub.add_parser("installer", help="start the installer (graphical, or unattended with --config)")
    s.add_argument("--config")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(func=cmd_installer)

    s = sub.add_parser("iso", help="build or test the ISO (source checkout), or show live ISO info")
    s.add_argument("action", choices=["build", "test", "info"], nargs="?", default="info")
    s.add_argument("args", nargs=argparse.REMAINDER)
    s.set_defaults(func=cmd_iso)

    s = sub.add_parser("welcome", help="open the welcome wizard")
    s.set_defaults(func=cmd_welcome)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    argv = list(sys.argv[1:] if argv is None else argv)
    # `<id>-gpu detect` is `<cli> gpu detect`.
    prog = Path(sys.argv[0]).name
    if prog.endswith("-gpu"):
        argv = ["gpu", *argv]
    a = parser.parse_args(argv)
    if not getattr(a, "func", None):
        parser.print_help()
        return 0
    try:
        return int(a.func(a) or 0)
    except KeyboardInterrupt:
        print()
        return 130
    except util.CommandError as exc:
        print(S.fail(str(exc)), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
