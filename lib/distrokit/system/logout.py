"""`logout`: end graphical sessions now, at a time, or cancel that, like `shutdown`.

    logout                 log out in 1 minute (a warning goes to the session first)
    logout now             log out now
    logout +N | HH:MM      log out in N minutes, or at that time
    logout stop            cancel a pending logout
    logout status          what is pending

Only graphical sessions (Wayland or X11) end: SSH and text logins stay. With sudo it is the user who ran sudo, and
`--all` is every user's; without, your own. A pending logout is a systemd timer (a system one as root, a user one
otherwise), so it survives the terminal it was typed in.

Ending a session: its desktop is asked to exit, the way the power menu does it, so that the login manager sees the
session finish and shows the login screen. `loginctl terminate-session` alone kills the login manager's helper along
with the desktop, which left a text console that took no input. It is only used on a session that does not end by
itself. All of it runs outside the session, because the terminal goes first.
"""

from __future__ import annotations

import json
import os
import pwd
import re
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

UNIT = "frontline-logout"
GRAPHICAL = {"wayland", "x11", "mir"}
LOGIN_MANAGERS = ("sddm", "greetd")
EXIT_WAIT, KILL_WAIT, GREETER_WAIT = 15, 10, 20  # seconds


class LogoutError(RuntimeError):
    pass


@dataclass(frozen=True)
class Session:
    id: str
    user: str
    uid: int
    type: str


def when(spec: str, now: datetime | None = None) -> int:
    """Seconds from now for "now", "+N" (minutes) or "HH:MM" (today, or tomorrow when that has passed)."""
    now = now or datetime.now()
    if spec == "now":
        return 0
    m = re.fullmatch(r"\+?(\d{1,4})", spec)
    if m:
        return int(m.group(1)) * 60
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", spec)
    if m and int(m.group(1)) < 24 and int(m.group(2)) < 60:
        at = now.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
        if at <= now:
            at += timedelta(days=1)
        return int((at - now).total_seconds())
    raise LogoutError(f"not a time: {spec!r} (use now, +MINUTES or HH:MM)")


def target_users(all_users: bool) -> set[str] | None:
    """Whose sessions end: None for everyone's (--all, root only), else the user who ran sudo, or this user."""
    if all_users:
        if os.geteuid() != 0:
            raise LogoutError("logging out every user needs root: sudo logout --all")
        return None
    sudo_user = os.environ.get("SUDO_USER")
    if os.geteuid() == 0 and sudo_user and sudo_user != "root":
        return {sudo_user}
    return {pwd.getpwuid(os.geteuid()).pw_name}


def sessions(users: set[str] | None, run=subprocess.run) -> list[Session]:
    """The graphical sessions of these users (None: everyone's)."""
    out = run(["loginctl", "list-sessions", "--json=short"], capture_output=True, text=True, check=False)
    try:
        listed = json.loads(out.stdout or "[]")
    except ValueError:
        listed = []
    found = []
    for item in listed:
        sid, user = str(item.get("session", "")), str(item.get("user", ""))
        if not sid or (users is not None and user not in users):
            continue
        kind = run(["loginctl", "show-session", sid, "-p", "Type", "--value"], capture_output=True, text=True,
                   check=False).stdout.strip()
        if kind in GRAPHICAL:
            found.append(Session(sid, user, int(item.get("uid", -1)), kind))
    return found


def warn(targets: list[Session], message: str, run=subprocess.run) -> None:
    """A desktop notification in each session, and a line in each terminal (wall, as root)."""
    for s in targets:
        bus = f"unix:path=/run/user/{s.uid}/bus"
        cmd = ["notify-send", "-u", "critical", "-a", "Logout", "Logging out", message]
        if os.geteuid() == 0 and shutil.which("runuser"):
            cmd = ["runuser", "-u", s.user, "--", "env", f"DBUS_SESSION_BUS_ADDRESS={bus}", *cmd]
        if shutil.which("notify-send"):
            run(cmd, capture_output=True, check=False, timeout=10)
    if os.geteuid() == 0 and shutil.which("wall"):
        run(["wall", message], capture_output=True, check=False, timeout=10)


def _show(sid: str, prop: str, run=subprocess.run) -> str:
    return run(["loginctl", "show-session", sid, "-p", prop, "--value"], capture_output=True, text=True,
               check=False).stdout.strip()


def _wait(done, seconds: float) -> bool:
    """Whether done() came true within that time."""
    until = time.monotonic() + seconds
    while not done():
        if time.monotonic() >= until:
            return False
        time.sleep(0.25)
    return True


def _as_user(s: Session) -> list[str]:
    env = ["env", f"XDG_RUNTIME_DIR=/run/user/{s.uid}"]
    return ["runuser", "-u", s.user, "--", *env] if os.geteuid() == 0 else env


def _cgroup(pid: int) -> str:
    try:
        return open(f"/proc/{pid}/cgroup", encoding="utf-8").read()
    except OSError:
        return ""


def _exit_hyprland(s: Session, run=subprocess.run) -> bool:
    """Ask the session's Hyprland to exit; whether it said yes."""
    if not shutil.which("hyprctl"):
        return False
    try:
        out = run([*_as_user(s), "hyprctl", "instances", "-j"], capture_output=True, text=True, check=False, timeout=10)
        found = json.loads(out.stdout or "[]")
    except (ValueError, subprocess.SubprocessError):
        return False
    asked = False
    for item in found:
        # The user may have another Hyprland in another login session.
        scope = re.search(r"session-([^/]+)\.scope", _cgroup(int(item.get("pid", 0))))
        if scope and scope.group(1) != s.id:
            continue
        for how in ("hl.dsp.exit()", "exit"):  # the Lua config's form, then the older one
            try:
                out = run([*_as_user(s), "hyprctl", "--instance", str(item.get("instance", "")), "dispatch", how],
                          capture_output=True, text=True, check=False, timeout=10)
            except subprocess.SubprocessError:
                continue
            if out.returncode == 0 and (out.stdout or "").strip() == "ok":
                asked = True
                break
    return asked


def _stop_desktop(s: Session, run=subprocess.run) -> None:
    """Any other desktop: SIGTERM to what the login manager's helper (the session's leader) started, not to the helper."""
    leader = _show(s.id, "Leader", run)
    try:
        children = open(f"/proc/{leader}/task/{leader}/children", encoding="utf-8").read().split()
    except OSError:
        return
    for pid in children:
        try:
            os.kill(int(pid), signal.SIGTERM)
        except OSError:
            pass


def _ended(s: Session, run=subprocess.run) -> bool:
    return _show(s.id, "State", run) in ("", "closing")


def _login_screen(run=subprocess.run) -> bool:
    """Whether a login screen, or somebody's session, is up on the main seat."""
    out = run(["loginctl", "show-seat", "seat0", "-p", "ActiveSession", "--value"], capture_output=True, text=True,
              check=False).stdout.strip()
    return bool(out) and _show(out, "State", run) == "active" and \
        (_show(out, "Class", run) == "greeter" or _show(out, "Type", run) in GRAPHICAL)


def _end_one(s: Session, run=subprocess.run) -> str:
    """End one session, by force if it has to be; why it is still there, or ""."""
    if not _exit_hyprland(s, run):
        _stop_desktop(s, run)
    if _wait(lambda: _ended(s, run), EXIT_WAIT):
        return ""
    done = run(["loginctl", "terminate-session", s.id], capture_output=True, text=True, check=False)
    if _wait(lambda: _ended(s, run), KILL_WAIT):
        return ""
    run(["loginctl", "kill-session", "--signal=KILL", s.id], capture_output=True, check=False)
    if _wait(lambda: _ended(s, run), KILL_WAIT):
        return ""
    return (done.stderr or done.stdout).strip() or "it did not end"


def end(targets: list[Session], run=subprocess.run) -> list[str]:
    """End these sessions and bring the login screen back; returns the ones that could not be ended."""
    failed, login = [], False
    for s in targets:
        # A session started by hand from a text login goes back to that login, not to the login screen.
        login |= _show(s.id, "Service", run).startswith(LOGIN_MANAGERS) and _show(s.id, "Seat", run) == "seat0"
        if why := _end_one(s, run):
            failed.append(f"{s.id} ({s.user}): {why}")
    if login and os.geteuid() == 0 and not _wait(lambda: _login_screen(run), GREETER_WAIT) \
            and not [x for x in sessions(None, run) if not _ended(x, run)]:  # a restart would end these too
        run(["systemctl", "reset-failed", "display-manager.service"], capture_output=True, check=False)
        run(["systemctl", "restart", "display-manager.service"], capture_output=True, check=False)
    return failed


def _command(cli: str, all_users: bool, users: set[str] | None) -> tuple[list[str], list[str], list[str]]:
    """What a systemd unit runs to log out: (systemd-run, its --setenv options, the command)."""
    cmd = [shutil.which(cli) or f"/usr/bin/{cli}", "logout", "now", "--direct", "--quiet"]
    if all_users:
        cmd.append("--all")
    root = os.geteuid() == 0
    env = [f"--setenv=SUDO_USER={next(iter(users))}"] if root and users else []
    return (["systemd-run"] if root else ["systemd-run", "--user"]), env, cmd


def detach(cli: str, all_users: bool, users: set[str] | None, run=subprocess.run) -> bool:
    """Log out now from a unit of its own, which outlives the session; whether it started."""
    sd, env, cmd = _command(cli, all_users, users)
    try:
        return run([*sd, f"--unit={UNIT}-now", "--collect", *env, *cmd], capture_output=True, text=True,
                   check=False).returncode == 0
    except OSError:
        return False


def _systemctl() -> list[str]:
    return ["systemctl"] if os.geteuid() == 0 else ["systemctl", "--user"]


def pending(run=subprocess.run) -> str:
    """When the pending logout fires, or "" for none."""
    out = run([*_systemctl(), "show", f"{UNIT}.timer", "-p", "ActiveState", "-p", "NextElapseUSecRealtime"],
              capture_output=True, text=True, check=False).stdout
    props = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    if props.get("ActiveState") != "active":
        return ""
    return props.get("NextElapseUSecRealtime", "") or "pending"


def schedule(seconds: int, cli: str, all_users: bool, users: set[str] | None, run=subprocess.run) -> None:
    """A systemd timer that runs `<cli> logout now` then (replacing one already pending)."""
    cancel(run)
    sd, env, cmd = _command(cli, all_users, users)
    done = run([*sd, f"--unit={UNIT}", f"--on-active={seconds}", "--timer-property=AccuracySec=1s", *env, *cmd],
               capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise LogoutError("could not schedule the logout: " + (done.stderr or done.stdout).strip())


def cancel(run=subprocess.run) -> bool:
    """Cancel a pending logout; whether there was one."""
    was = bool(pending(run))
    run([*_systemctl(), "stop", f"{UNIT}.timer", f"{UNIT}.service"], capture_output=True, check=False)
    return was


def describe(seconds: int) -> str:
    if seconds < 90:
        return "in 1 minute" if seconds >= 30 else "now"
    minutes = round(seconds / 60)
    if minutes < 120:
        return f"in {minutes} minutes"
    return "at " + (datetime.now() + timedelta(seconds=seconds)).strftime("%H:%M")
