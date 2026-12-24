"""`logout` (`frontline logout`): graphical sessions end now, later, or not at all; text and SSH logins stay."""

import json
import subprocess
from datetime import datetime

import pytest

from distrokit.build import stage
from distrokit.system import logout


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    """Time passes by itself, and nothing reaches this machine's own processes."""
    clock = [0.0]
    monkeypatch.setattr(logout.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(logout.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    monkeypatch.setattr(logout.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(logout.os, "kill", lambda pid, sig: None)
    monkeypatch.setattr(logout, "_cgroup", lambda pid: f"0::/user.slice/session-{pid}.scope\n")


class Machine:
    """A session 2 of an SDDM login, and what ends it: "exit" (asked nicely), "terminate", "kill" or "never"."""

    def __init__(self, ends_on="exit", greeter=True, service="sddm", others=()):
        self.ends_on, self.greeter, self.service, self.others = ends_on, greeter, service, others
        self.alive, self.calls = True, []

    def __call__(self, cmd, **kwargs):
        self.calls.append(cmd)
        out = ""
        if "instances" in cmd:
            out = json.dumps([{"instance": "mine", "pid": 2}, {"instance": "other", "pid": 7}])
        elif "dispatch" in cmd:
            out = "ok"
            self._end("exit")
        elif "terminate-session" in cmd:
            self._end("terminate")
        elif "kill-session" in cmd:
            self._end("kill")
        elif "list-sessions" in cmd:
            out = json.dumps([{"session": s, "uid": 1001, "user": "guest"} for s in self.others])
        elif "show-seat" in cmd:
            out = "c9" if self.greeter and not self.alive else "2"
        elif "show-session" in cmd:
            sid, prop = cmd[2], cmd[4]
            if sid == "c9":
                out = {"State": "active", "Class": "greeter"}.get(prop, "")
            elif sid == "2":
                out = {"State": "active" if self.alive else "closing", "Service": self.service, "Seat": "seat0",
                       "Type": "wayland", "Class": "user"}.get(prop, "")
            else:
                out = {"State": "online", "Type": "wayland"}.get(prop, "")
        return subprocess.CompletedProcess(cmd, 0, out + "\n", "")

    def _end(self, how):
        if how == self.ends_on:
            self.alive = False

    def ran(self, word):
        return [c for c in self.calls if word in c]


MINE = [logout.Session("2", "mason", 1000, "wayland")]


def test_the_desktop_is_asked_to_exit_and_the_session_is_not_killed(monkeypatch):
    monkeypatch.setattr(logout.os, "geteuid", lambda: 0)
    m = Machine()
    assert logout.end(MINE, run=m) == []
    asked = m.ran("dispatch")
    assert len(asked) == 1 and "mine" in asked[0]  # not the user's Hyprland in another login session
    assert asked[0][:4] == ["runuser", "-u", "mason", "--"] and "XDG_RUNTIME_DIR=/run/user/1000" in asked[0]
    assert not m.ran("terminate-session") and not m.ran("restart")


def test_a_stuck_session_is_forced(monkeypatch):
    monkeypatch.setattr(logout.os, "geteuid", lambda: 0)
    m = Machine(ends_on="terminate")
    assert logout.end(MINE, run=m) == [] and m.ran("terminate-session") and not m.ran("kill-session")
    m = Machine(ends_on="kill")
    assert logout.end(MINE, run=m) == [] and m.ran("kill-session")
    m = Machine(ends_on="never")
    assert logout.end(MINE, run=m) == ["2 (mason): it did not end"]


def test_a_missing_login_screen_is_started_again(monkeypatch):
    monkeypatch.setattr(logout.os, "geteuid", lambda: 0)
    m = Machine(greeter=False)
    logout.end(MINE, run=m)
    assert ["systemctl", "restart", "display-manager.service"] in m.calls
    m = Machine(greeter=False, others=("5",))  # it would end the other user's session
    logout.end(MINE, run=m)
    assert not m.ran("restart")
    m = Machine(greeter=False, service="login")  # started from a text login: back to that
    logout.end(MINE, run=m)
    assert not m.ran("restart")


def test_logging_out_now_runs_outside_the_session(monkeypatch):
    monkeypatch.setattr(logout.os, "geteuid", lambda: 0)
    run = FakeRun()
    assert logout.detach("frontline", False, {"mason"}, run=run)
    unit = run.calls[-1]
    assert unit[0] == "systemd-run" and "--setenv=SUDO_USER=mason" in unit and "--user" not in unit
    assert unit[-4:] == ["logout", "now", "--direct", "--quiet"]


class FakeRun:
    def __init__(self, sessions=(), types=None, timer_active=False):
        self.sessions = list(sessions)
        self.types = types or {}
        self.timer_active = timer_active
        self.calls = []

    def __call__(self, cmd, **kwargs):
        self.calls.append(cmd)
        out, code = "", 0
        if cmd[:2] == ["loginctl", "list-sessions"]:
            out = json.dumps(self.sessions)
        elif cmd[:2] == ["loginctl", "show-session"]:
            out = (self.types.get(cmd[2], "") if "Type" in cmd else "") + "\n"
        elif "show" in cmd and any(str(c).endswith(".timer") for c in cmd):
            out = "ActiveState=active\nNextElapseUSecRealtime=Sat 2026-11-21 01:30:00\n" if self.timer_active \
                else "ActiveState=inactive\nNextElapseUSecRealtime=\n"
        return subprocess.CompletedProcess(cmd, code, out, "")


def test_when():
    now = datetime(2026, 11, 21, 22, 0)
    assert logout.when("now", now) == 0
    assert logout.when("+5", now) == 300 and logout.when("10", now) == 600
    assert logout.when("22:30", now) == 1800
    assert logout.when("21:00", now) == 23 * 3600  # passed today: tomorrow
    with pytest.raises(logout.LogoutError):
        logout.when("soon", now)


def test_only_graphical_sessions_of_the_user_end():
    run = FakeRun(
        sessions=[{"session": "2", "uid": 1000, "user": "mason"}, {"session": "3", "uid": 1000, "user": "mason"},
                  {"session": "4", "uid": 1001, "user": "guest"}],
        types={"2": "wayland", "3": "tty", "4": "wayland"},
    )
    found = logout.sessions({"mason"}, run=run)
    assert [s.id for s in found] == ["2"]  # the TTY login stays, and another user's session is not touched
    assert len(logout.sessions(None, run=run)) == 2  # --all: every user's graphical sessions


def test_sudo_logs_out_the_user_who_ran_it(monkeypatch):
    monkeypatch.setattr(logout.os, "geteuid", lambda: 0)
    monkeypatch.setenv("SUDO_USER", "mason")
    assert logout.target_users(False) == {"mason"}
    assert logout.target_users(True) is None


def test_all_needs_root(monkeypatch):
    monkeypatch.setattr(logout.os, "geteuid", lambda: 1000)
    with pytest.raises(logout.LogoutError):
        logout.target_users(True)


def test_schedule_and_stop(monkeypatch):
    monkeypatch.setattr(logout.os, "geteuid", lambda: 0)
    run = FakeRun()
    logout.schedule(60, "frontline", False, {"mason"}, run=run)
    timer = [c for c in run.calls if c[0] == "systemd-run"][0]
    assert "--unit=frontline-logout" in timer and "--on-active=60" in timer
    assert "--setenv=SUDO_USER=mason" in timer and timer[-4:] == ["logout", "now", "--direct", "--quiet"]
    assert logout.cancel(run=FakeRun(timer_active=True)) is True
    assert logout.cancel(run=FakeRun()) is False


def test_a_user_schedules_with_their_own_systemd(monkeypatch):
    monkeypatch.setattr(logout.os, "geteuid", lambda: 1000)
    run = FakeRun()
    logout.schedule(300, "frontline", False, {"mason"}, run=run)
    assert any(c[:2] == ["systemd-run", "--user"] for c in run.calls)


def test_the_logout_command_is_installed():
    source = (stage.__file__)
    text = open(source, encoding="utf-8").read()
    assert '"/usr/bin/logout"' in text and 'logout "$@"' in text
