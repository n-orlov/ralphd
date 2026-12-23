"""PRD E.4: `ralphctl on-event install` and `uninstall`.

`systemctl`, `launchctl` and `loginctl` are scripts of the test, first on the
path or alone on it, so no real service manager is asked. The platform is set on
`callbacks_service`. The unit directory and the launch agents are under a home of
the test. The desk is that of `test_cli_start_on_event`.
"""

from __future__ import annotations

import json
import os
import plistlib
import shlex
import subprocess
from pathlib import Path

import pytest

from ralphd.cli import callbacks_process, callbacks_service
from tests.component.cli.test_cli_start_on_event import SECRET, Desk, desk  # noqa: F401
from tests.component.cli.test_cli_status_callbacks import register, seed
from tests.event_wait import wait_bound, wait_for_event

# the real one: the desk puts a recorder in its place
START_PROCESS = callbacks_process.start_process

UNIT = "ralphd-callbacks.service"
LABEL = "ralphd.callbacks"

SYSTEMCTL = """#!/bin/sh
D={dir}
printf '%s\\n' "systemctl $*" >> "$D/calls"
if [ -e "$D/no-user-manager" ]; then
  echo "Failed to connect to bus: No such file or directory" >&2; exit 1
fi
if [ -e "$D/fail-$2" ]; then echo "Failed to $2 unit" >&2; exit 1; fi
"""

LAUNCHCTL = """#!/bin/sh
D={dir}
printf '%s\\n' "launchctl $*" >> "$D/calls"
if [ -e "$D/unreachable" ]; then echo "Could not connect to launchd" >&2; exit 1; fi
case "$1" in
  list) [ -e "$D/loaded" ] || exit 113 ;;
  load) [ -e "$D/load-does-nothing" ] || : > "$D/loaded" ;;
  unload) [ -e "$D/unload-does-nothing" ] || /bin/rm -f "$D/loaded" ;;
esac
"""

LOGINCTL = """#!/bin/sh
printf '%s\\n' "loginctl $*" >> {dir}/calls
"""

SCRIPTS = {"systemctl": SYSTEMCTL, "launchctl": LAUNCHCTL, "loginctl": LOGINCTL}


class Services:
    """The service managers of one test."""

    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        self.monkeypatch = monkeypatch
        self.marks = tmp_path / "service-marks"
        self.marks.mkdir()
        self.bin = tmp_path / "service-bin"
        self.bin.mkdir()
        self.home = tmp_path / "home of the user"
        self.home.mkdir()
        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        for name, body in SCRIPTS.items():
            script = self.bin / name
            script.write_text(body.format(dir=shlex.quote(str(self.marks))))
            script.chmod(0o755)
        monkeypatch.setenv("PATH", f"{self.bin}{os.pathsep}{os.environ['PATH']}")
        self.platform("linux")

    def platform(self, name: str) -> None:
        self.monkeypatch.setattr(callbacks_service, "PLATFORM", name)

    def only(self, *names: str) -> None:
        """Leave nothing on the path but these scripts."""
        for name in SCRIPTS:
            if name not in names:
                (self.bin / name).unlink()
        self.monkeypatch.setenv("PATH", str(self.bin))

    def mark(self, name: str) -> None:
        (self.marks / name).touch()

    def unmark(self, name: str) -> None:
        (self.marks / name).unlink()

    def calls(self) -> list[str]:
        """The calls since the last time."""
        path = self.marks / "calls"
        if not path.exists():
            return []
        lines = path.read_text().splitlines()
        path.unlink()
        return lines

    @property
    def unit(self) -> Path:
        return self.home / ".config" / "systemd" / "user" / UNIT

    @property
    def agent(self) -> Path:
        return self.home / "Library" / "LaunchAgents" / f"{LABEL}.plist"

    def definitions(self) -> list[Path]:
        """Every file under the home."""
        return sorted(path for path in self.home.rglob("*") if path.is_file())


@pytest.fixture
def services(tmp_path, monkeypatch):
    return Services(tmp_path, monkeypatch)


def command_started(monkeypatch, desk: Desk) -> list[str]:
    """The command line `ralphctl` starts the process with."""
    seen: list[list[str]] = []
    with monkeypatch.context() as patch:
        patch.setattr(callbacks_process.subprocess, "Popen",
                      lambda argv, **kwargs: seen.append(argv))
        START_PROCESS(desk.store)
    return seen[0]


def unit_fields(path: Path) -> dict[str, str]:
    lines = [line for line in path.read_text().splitlines()
             if "=" in line and not line.startswith("#")]
    fields = dict(line.split("=", 1) for line in lines)
    assert len(fields) == len(lines)
    return fields


def exec_start(fields: dict[str, str]) -> list[str]:
    assert fields["ExecStart"].startswith(":")
    return [word.replace("%%", "%") for word in shlex.split(fields["ExecStart"][1:])]


SYSTEMD_STARTS = [
    "systemctl --user show-environment", "systemctl --user daemon-reload",
    f"systemctl --user enable {UNIT}", f"systemctl --user start {UNIT}"]


def test_install_writes_enables_and_starts_the_user_service(desk, services, monkeypatch):
    result = desk.cli("on-event", "install")

    assert result.returncode == 0, result.stderr
    assert services.calls() == SYSTEMD_STARTS  # and nothing of loginctl
    assert services.definitions() == [services.unit]
    fields = unit_fields(services.unit)
    assert exec_start(fields) == command_started(monkeypatch, desk)
    assert fields["Restart"] == "on-failure"
    assert fields["WantedBy"] == "default.target"  # at login
    assert fields["KillMode"] == "process"
    assert not [name for name in fields if "Environment" in name]
    assert str(services.unit) in result.stdout
    assert "only with lingering enabled" in result.stdout

    again = desk.cli("--json", "on-event", "install")

    assert again.returncode == 0, again.stderr
    assert json.loads(again.stdout) == {
        "manager": "systemd", "installed": str(services.unit),
        "note": callbacks_service.LINGERING}
    assert services.calls() == SYSTEMD_STARTS
    assert services.definitions() == [services.unit]


def test_a_changed_definition_restarts_the_service(desk, services):
    assert desk.cli("on-event", "install").returncode == 0
    services.calls()
    services.unit.write_text("[Service]\nExecStart=/an/older/python\n")

    assert desk.cli("on-event", "install").returncode == 0

    assert services.calls()[-1] == f"systemctl --user restart {UNIT}"
    assert "/an/older/python" not in services.unit.read_text()


def test_the_unit_directory_follows_xdg_config_home(desk, services, monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))
    unit = tmp_path / "config-home" / "systemd" / "user" / UNIT

    assert desk.cli("on-event", "install").returncode == 0
    assert unit.is_file() and services.definitions() == []
    assert desk.cli("on-event", "uninstall").returncode == 0
    assert not unit.exists()


def test_install_writes_and_loads_the_launch_agent(desk, services, monkeypatch):
    services.platform("darwin")
    listed = f"launchctl list {LABEL}"
    load = f"launchctl load -w {services.agent}"

    result = desk.cli("on-event", "install")

    assert result.returncode == 0, result.stderr
    assert services.calls() == [listed, load, listed]
    assert services.definitions() == [services.agent]
    assert plistlib.loads(services.agent.read_bytes()) == {
        "Label": LABEL,
        "ProgramArguments": command_started(monkeypatch, desk),
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},  # only after a failure
    }
    assert "lingering" not in result.stdout

    again = desk.cli("--json", "on-event", "install")

    assert again.returncode == 0, again.stderr
    assert json.loads(again.stdout) == {"manager": "launchd",
                                        "installed": str(services.agent)}
    assert services.calls() == [listed]  # loaded already, and left to run

    services.agent.write_bytes(plistlib.dumps({"Label": LABEL}))
    assert desk.cli("on-event", "install").returncode == 0
    assert services.calls() == [
        listed, f"launchctl unload {services.agent}", listed, load, listed]


def test_a_load_that_loads_nothing_is_an_error(desk, services):
    services.platform("darwin")
    services.mark("load-does-nothing")

    result = desk.cli("on-event", "install")

    assert result.returncode == 1
    assert "launchctl did not load" in result.stderr


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_uninstall_removes_what_install_wrote(desk, services, platform):
    services.platform(platform)

    nothing = desk.cli("on-event", "uninstall")
    assert (nothing.returncode, nothing.stdout) == (0, "nothing to uninstall\n")
    assert services.calls() == []

    assert desk.cli("on-event", "install").returncode == 0
    written = services.definitions()
    services.calls()

    removed = desk.cli("--json", "on-event", "uninstall")

    assert removed.returncode == 0, removed.stderr
    assert json.loads(removed.stdout) == {"removed": [str(written[0])]}
    assert services.definitions() == []
    if platform == "linux":
        assert services.calls() == [
            "systemctl --user show-environment",
            f"systemctl --user disable --now {UNIT}",
            "systemctl --user daemon-reload"]
    else:
        assert services.calls() == [
            f"launchctl list {LABEL}", f"launchctl unload -w {services.agent}",
            f"launchctl list {LABEL}"]
        assert not (services.marks / "loaded").exists()

    again = desk.cli("--json", "on-event", "uninstall")
    assert (again.returncode, json.loads(again.stdout)) == (0, {"removed": []})
    assert services.calls() == []


@pytest.mark.parametrize("platform, scripts, user_manager", [
    ("linux", (), True),
    ("linux", ("systemctl", "launchctl", "loginctl"), False),
    ("darwin", ("systemctl", "loginctl"), True),
], ids=["linux-bare", "linux-no-user-manager", "darwin-no-launchctl"])
def test_neither_service_manager(desk, services, platform, scripts, user_manager):
    services.platform(platform)
    services.only(*scripts)
    if not user_manager:
        services.mark("no-user-manager")

    result = desk.cli("on-event", "install")

    assert result.returncode == 1
    assert "callbacks continue with the next `ralphctl` command" in result.stderr
    assert services.definitions() == []
    for _ in range(2):
        assert desk.cli("on-event", "uninstall").returncode == 0
    assert all(call == "systemctl --user show-environment" for call in services.calls())


def test_uninstall_keeps_the_file_it_cannot_disable(desk, services):
    assert desk.cli("on-event", "install").returncode == 0
    services.mark("no-user-manager")

    result = desk.cli("on-event", "uninstall")

    assert result.returncode == 1
    assert "cannot be reached" in result.stderr
    assert services.definitions() == [services.unit]


@pytest.mark.parametrize("mark, said", [
    ("unreachable", "Could not connect to launchd"),
    ("unload-does-nothing", "launchctl did not unload"),
])
def test_a_launch_agent_that_stays_loaded_is_not_uninstalled(
        desk, services, monkeypatch, mark, said):
    """Only launchd's own "not found" says that the agent is not loaded."""
    monkeypatch.setattr(callbacks_service, "UNLOAD_S", 0.0)
    services.platform("darwin")
    assert desk.cli("on-event", "install").returncode == 0
    services.mark(mark)

    for _ in range(2):
        result = desk.cli("on-event", "uninstall")
        assert result.returncode == 1 and result.stdout == ""
        assert said in result.stderr
        assert services.definitions() == [services.agent]
        assert (services.marks / "loaded").exists()

    services.unmark(mark)
    assert desk.cli("on-event", "uninstall").returncode == 0
    assert services.definitions() == [] and not (services.marks / "loaded").exists()


def test_an_agent_launchd_does_not_have_is_uninstalled(desk, services):
    services.platform("darwin")
    assert desk.cli("on-event", "install").returncode == 0
    services.unmark("loaded")
    services.calls()

    assert desk.cli("on-event", "uninstall").returncode == 0
    assert services.calls() == [f"launchctl list {LABEL}"]
    assert services.definitions() == []


def test_install_writes_nothing_when_launchd_does_not_answer(desk, services):
    services.platform("darwin")
    services.mark("unreachable")

    result = desk.cli("on-event", "install")

    assert result.returncode == 1
    assert "Could not connect to launchd" in result.stderr
    assert services.definitions() == []


@pytest.mark.parametrize("platform, mark, change", [
    ("linux", "fail-daemon-reload", f"systemctl --user restart {UNIT}"),
    ("darwin", "unload-does-nothing", "launchctl unload "),
], ids=["systemd", "launchd"])
def test_a_repeat_after_a_failed_change_makes_the_change(
        desk, services, monkeypatch, platform, mark, change):
    monkeypatch.setattr(callbacks_service, "UNLOAD_S", 0.0)
    services.platform(platform)
    assert desk.cli("on-event", "install").returncode == 0
    definition = services.definitions()[0]
    current = definition.read_bytes()
    definition.write_bytes(b"an older definition")
    services.mark(mark)

    assert desk.cli("on-event", "install").returncode == 1
    assert definition.read_bytes() == b"an older definition"
    services.unmark(mark)
    services.calls()

    assert desk.cli("on-event", "install").returncode == 0
    assert [call for call in services.calls() if call.startswith(change)]
    assert definition.read_bytes() == current


@pytest.mark.parametrize("step", ["daemon-reload", "enable", "start"])
def test_a_failing_step_is_named_and_install_can_be_repeated(desk, services, step):
    services.mark(f"fail-{step}")

    result = desk.cli("on-event", "install")

    assert result.returncode == 1
    assert f"Failed to {step} unit" in result.stderr
    assert f"systemctl --user {step}" in result.stderr
    services.unmark(f"fail-{step}")
    assert desk.cli("on-event", "install").returncode == 0


def test_the_verbs_only_without_exec_and_remove(desk, services):
    for verb in ("install", "uninstall"):
        assert desk.cli("on-event", verb, "--exec", "true").returncode == 3  # a run id
        assert desk.cli("on-event", verb, "--remove").returncode == 3
    refused = desk.cli("on-event", "install", "--no-such-option")

    assert refused.returncode == 2 and "no-such-option" not in refused.stderr
    assert services.calls() == [] and services.definitions() == []


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_the_definition_runs_the_process(desk, services, platform):
    """With nothing registered it ends at once, which is no failure."""
    services.platform(platform)
    assert desk.cli("on-event", "install").returncode == 0
    argv = (exec_start(unit_fields(services.unit)) if platform == "linux" else
            plistlib.loads(services.agent.read_bytes())["ProgramArguments"])

    finished = subprocess.run(argv, env=desk.environment(), cwd="/",
                              stdin=subprocess.DEVNULL, timeout=wait_bound())

    assert finished.returncode == 0
    log = (desk.store.root / "log").read_text()
    assert "the process started" in log and "no registration is live" in log


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_a_secret_of_a_command_or_of_the_environment_is_nowhere(
        desk, services, monkeypatch, platform):
    services.platform(platform)
    monkeypatch.setenv("PLANTED_TOKEN", SECRET)
    seed(desk)
    register(desk, f"exit 7  # {SECRET}")
    said: list[str] = []

    def ralphctl(*argv: str, exit_code: int = 0) -> str:
        result = desk.cli(*argv)
        assert result.returncode == exit_code, result.stderr
        said.append(result.stdout + result.stderr)
        return result.stdout

    ralphctl("on-event", "install")
    ralphctl("--json", "on-event", "install")
    definition = services.definitions()[0].read_text()
    assert SECRET not in definition and "PLANTED_TOKEN" not in definition

    # the process of the definition makes the call, which fails
    argv = (exec_start(unit_fields(services.unit)) if platform == "linux" else
            plistlib.loads(services.agent.read_bytes())["ProgramArguments"])
    process = subprocess.Popen(argv, env=desk.environment(), cwd="/",
                               stdin=subprocess.DEVNULL, start_new_session=True)
    desk.children.append(process)
    command = f"exit 7  # {SECRET}"
    wait_for_event(lambda: (desk.store.inbox(command) or {}).get("failure"),
                   what="the failure of the call")
    with wait_for_event(lambda: desk.store.try_lock_inbox(command),
                        what="the end of the caller"):
        pass

    ralphctl("on-event")
    ralphctl("--json", "on-event", "my-run")
    text = ralphctl("status", "my-run")
    document = json.loads(ralphctl("--json", "status", "my-run"))
    assert [line for line in text.splitlines() if line.startswith("callbacks:")][0] \
        .startswith("callbacks: 1 registered, process running; failing: exit 7")
    assert document["callbacks"]["registered"] == 1
    assert document["callbacks"]["failing"][0]["last"] == "exit 7"
    process.kill()
    process.wait(timeout=wait_bound())
    assert "the process started" in (desk.store.root / "log").read_text()
    for log in desk.store.root.glob("log*"):
        assert SECRET not in log.read_text()

    services.mark("fail-disable")
    services.mark("loaded")
    if platform == "linux":
        ralphctl("on-event", "uninstall", exit_code=1)
        services.unmark("fail-disable")
    ralphctl("on-event", "uninstall")
    services.only()
    ralphctl("on-event", "install", exit_code=1)
    assert not [text for text in said if SECRET in text]
    assert services.definitions() == []
