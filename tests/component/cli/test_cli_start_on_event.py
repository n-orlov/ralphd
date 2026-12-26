"""PRD C.2: `ralphctl start --on-event` registers before the container exists.

`ralphctl` runs in this process, or as a real one where it has to die. Docker is
a script of the test that records its arguments and environment and does, at
`docker run`, what the test puts into `on-run`. Where a `ralphctl` could start
the background process, a recorder stands for the start, or the test holds the
process lock so that none is started.
"""

from __future__ import annotations

import fcntl
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from ralphd.cli import callbacks_process, callbacks_store
from ralphd.cli import main as cli_main
from ralphd.cli.callbacks_caller import make_call
from ralphd.cli.callbacks_launches import DockerWatch
from ralphd.cli.callbacks_schedule import Scheduler, standing
from ralphd.cli.callbacks_store import ENV_DIR, Run, Store
from tests.conftest import call_ralphctl_in_process, with_ralphd_importable
from tests.event_wait import wait_bound, wait_for_event

SECRET = "planted-secret-4711"
CONTAINER = "f" * 64

# `inspect` answers by the marks `running` and `exited`, else there is no such
# container. Every image is there, unless the mark `uncached` says none is.
# `build` does `on-build`, `run` does `on-run`, then `rm` does `on-rm`, if the
# test wrote one.
DOCKER = """#!/bin/sh
D={dir}
printf '%s\\n' "$*" >> "$D/calls"
printf '%s\\n' "$@" >> "$D/argv"
env >> "$D/env"
case "$1" in
  inspect)
    for name; do :; done
    if [ -e "$D/running" ]; then up=true
    elif [ -e "$D/exited" ]; then up=false
    else echo "Error response from daemon: No such object: $name" >&2; exit 1
    fi
    if [ "$2" = --type ]; then  # the owner check: this registry's own job container
      prefix=${{name%%-*}} run=${{name#*-}}
      printf '[{{"Id": "{container}", "State": {{"Running": %s}},' "$up"
      printf ' "Config": {{"Labels": {{"%s.run": "%s"}}}},' "$prefix" "$run"
      printf ' "HostConfig": {{"Binds": ["%s/runs/%s:/run/ralphd"]}}}}]\\n' "$RALPHD_REGISTRY" "$run"
    else echo $up
    fi ;;
  image)
    if [ -e "$D/uncached" ]; then exit 1; fi ;;
  build)
    if [ -e "$D/on-build" ]; then . "$D/on-build"; fi ;;
  run)
    if [ -e "$D/on-run" ]; then . "$D/on-run"; fi
    cidfile= before=  # a docker client writes the new id to `--cidfile`
    for a; do if [ "$before" = --cidfile ]; then cidfile=$a; fi; before=$a; done
    if [ -n "$cidfile" ]; then printf %s {container} > "$cidfile"; fi
    echo {container} ;;
  rm)
    if [ -e "$D/on-rm" ]; then . "$D/on-rm"; fi
    rm -f "$D/exited" ;;
esac
"""


class Desk:
    def __init__(self, tmp_path: Path, capsys) -> None:
        self.dir = tmp_path / "docker-marks"
        self.dir.mkdir()
        self.registry = tmp_path / "registry"
        self.registry.mkdir()
        self.prd = tmp_path / "prd.md"
        self.prd.write_text("# A PRD\n\nDo the thing.\n")
        self.store = Store(tmp_path / "callbacks")
        self.capsys = capsys
        self.ensured: list[Store] = []  # calls of `start_process`
        self.children: list[subprocess.Popen] = []
        script = self.dir / "docker"
        script.write_text(DOCKER.format(dir=shlex.quote(str(self.dir)),
                                        container=CONTAINER))
        script.chmod(0o755)

    # -- docker -----------------------------------------------------------

    def hook(self, name: str, body: str) -> None:
        (self.dir / name).write_text(body + "\n")

    def calls(self, command: str = "") -> list[str]:
        path = self.dir / "calls"
        lines = path.read_text().splitlines() if path.exists() else []
        return [line for line in lines if line.startswith(command)]

    def mark(self, name: str) -> None:
        (self.dir / name).touch()

    def marked(self, name: str) -> Path:
        return wait_for_event(
            lambda: (self.dir / name) if (self.dir / name).exists() else None,
            what=f"mark {name}")

    def hold(self, hook: str) -> str:
        """Make docker wait at `hook` until `release` is called."""
        here = shlex.quote(str(self.dir))
        self.hook(hook, f"touch {here}/held; "
                        f"while [ ! -e {here}/release ]; do sleep 0.02; done")
        return "held"

    def release(self) -> None:
        self.mark("release")

    # -- ralphctl ---------------------------------------------------------

    def environment(self) -> dict[str, str]:
        return with_ralphd_importable({
            **os.environ, ENV_DIR: str(self.store.root),
            "RALPHD_REGISTRY": str(self.registry),
            "RALPHD_DOCKER": str(self.dir / "docker")})

    def cli(self, *argv: str):
        result = call_ralphctl_in_process(list(argv), env=self.environment(),
                                          capsys=self.capsys)
        assert SECRET not in result.stdout + result.stderr
        return result

    def spawn(self, *argv: str) -> subprocess.Popen:
        """A `ralphctl` of its own process."""
        child = subprocess.Popen(
            [sys.executable, "-P", "-m", "ralphd.cli.main", *argv],
            env=self.environment(), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.children.append(child)
        return child

    def start(self, *commands: str, run_id: str = "my-run", more: tuple = ()):
        options = [part for command in commands for part in ("--on-event", command)]
        return self.cli("--json", "start", "--prd", str(self.prd), "--llm", "none",
                        "--run-id", run_id, *options, *more)

    # -- what is there ----------------------------------------------------

    def run(self, run_id: str = "my-run") -> Run:
        return Run.at(self.registry, run_id)

    def rdir(self, run_id: str = "my-run") -> Path:
        return self.registry / "runs" / run_id

    def cdir(self, run_id: str = "my-run") -> Path:
        return self.registry / "configs" / run_id

    def launches(self, run_id: str = "my-run") -> list[dict]:
        return self.store.run_file(self.run(run_id))["launches"]

    def registrations(self, run_id: str = "my-run") -> list[dict]:
        return self.store.registrations(self.run(run_id))

    def append(self, type_: str, run_id: str = "my-run", **fields) -> None:
        record = self.rdir(run_id) / "events.jsonl"
        number = len(record.read_text().splitlines()) + 1 if record.exists() else 1
        line = {"id": number, "ts": "2026-01-02T03:04:05Z", "type": type_, **fields}
        with record.open("a") as handle:
            handle.write(json.dumps(line) + "\n")

    def noting(self, name: str = "calls-made") -> str:
        """A command that notes what it reads."""
        return f"cat >> {shlex.quote(str(self.dir / name))}"

    def deliver(self, name: str = "calls-made") -> list[tuple[str, str | None]]:
        """Call whatever waits: the type and reason of each event called so far."""
        Scheduler(self.store, burst=0.0,
                  start=lambda call: make_call(self.store, call)).look()
        path = self.dir / name
        lines = path.read_text().splitlines() if path.exists() else []
        return [(event["type"], event.get("reason"))
                for line in lines for event in json.loads(line)["events"]]

    def watch(self, run_id: str = "my-run") -> str | None:
        """Two looks of the process at docker, far enough apart: the reason of
        the death they wrote."""
        watch = DockerWatch(self.store, gap=0.0)
        env = self.registrations(run_id)[0]["env"]
        watch.look(self.run(run_id), env)
        watch.look(self.run(run_id), env)
        return (self.launches(run_id)[-1].get("ending") or {}).get("reason")

    def stop(self) -> None:
        self.release()
        for child in self.children:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=wait_bound())


@pytest.fixture
def desk(tmp_path, monkeypatch, capsys):
    desk = Desk(tmp_path, capsys)
    monkeypatch.setattr(callbacks_process, "start_process", desk.ensured.append)
    yield desk
    desk.stop()


def lock_is_held(path: Path) -> bool:
    with path.open("rb") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


# -- registering at launch ----------------------------------------------------

def test_the_registration_and_the_launch_are_stored_before_docker_run(desk):
    held = desk.hold("on-run")
    child = desk.spawn("start", "--prd", str(desk.prd), "--llm", "none",
                       "--run-id", "my-run", "--on-event", desk.noting())
    with desk.store.try_lock_process():  # the child starts no process
        desk.marked(held)

        [registration] = desk.registrations()
        [launch] = desk.launches()
        assert registration["start"] == {"offset": 0, "line": None, "first": None,
                                         "endings": 0}
        assert registration["park"] is None
        assert launch["container"] is None and launch["offset"] == 0
        assert desk.store.launch_lock_held(desk.run())

        desk.release()
        _out, err = child.communicate(timeout=wait_bound())

    assert child.returncode == 0, err
    assert desk.launches()[0]["container"] == CONTAINER
    assert not desk.store.launch_lock_held(desk.run())


def test_each_option_registers_and_json_names_the_ids(desk):
    result = desk.start(f"true {SECRET}", f"false {SECRET}", f"true {SECRET}")

    assert result.returncode == 0, result.stderr
    printed = json.loads(result.stdout)
    stored = {r["command"]: r["id"] for r in desk.registrations()}
    assert printed["callbacks"] == [stored[f"true {SECRET}"], stored[f"false {SECRET}"]]
    assert printed["runId"] == "my-run" and "recordOffset" not in printed
    assert len(desk.launches()) == 1
    assert desk.ensured, "the process is seen to"


def test_without_the_option_nothing_of_callbacks_is_made_or_printed(desk):
    result = desk.start()

    assert result.returncode == 0, result.stderr
    assert "callbacks" not in json.loads(result.stdout)
    assert not desk.store.root.exists() and not desk.ensured


def test_a_run_that_is_over_before_start_returns_is_still_called(desk):
    record = shlex.quote(str(desk.rdir() / "events.jsonl"))
    desk.hook("on-run", "".join(
        f"printf '%s\\n' {shlex.quote(json.dumps(line))} >> {record}; "
        for line in (
            {"id": 1, "ts": "2026-01-02T03:04:05Z", "type": "task",
             "taskId": "001", "newStatus": "failed"},
            {"id": 2, "ts": "2026-01-02T03:04:06Z", "type": "state",
             "state": "succeeded"})))

    result = desk.start(desk.noting())

    assert result.returncode == 0, result.stderr
    assert desk.ensured, "events wait, so the process is started"
    assert desk.deliver() == [("task_failed", None), ("run_ended", "succeeded")]


def test_no_detach_follows_without_the_launch_lock(desk, monkeypatch):
    seen = []
    monkeypatch.setattr(cli_main, "_follow_to_the_end",
                        lambda args, run_id: seen.append(
                            desk.store.launch_lock_held(desk.run())))
    monkeypatch.setattr(cli_main, "_no_detach_exit_code", lambda *a: 0)

    result = desk.start(f"true {SECRET}", more=("--no-detach",))

    assert result.returncode == 0, result.stderr
    assert seen == [False]


def test_a_process_that_cannot_be_started_changes_no_exit_code(desk, monkeypatch):
    def refuse(store):
        raise OSError(12, "Cannot allocate memory")

    monkeypatch.setattr(callbacks_process, "start_process", refuse)

    result = desk.start(f"true {SECRET}")

    assert result.returncode == 0
    assert "Cannot allocate memory" in result.stderr
    assert len(json.loads(result.stdout)["callbacks"]) == 1


# -- what fails ---------------------------------------------------------------

def test_a_failed_docker_run_removes_the_registration_with_the_run(desk):
    desk.hook("on-run", "echo no-such-image >&2; exit 125")

    result = desk.start(f"true {SECRET}", f"false {SECRET}")

    assert result.returncode == 1 and "no-such-image" in result.stderr
    assert not list(desk.registry.rglob("*my-run*")), "control directory included"
    assert desk.registrations() == []
    assert desk.store.run_file(desk.run()) is None
    assert not desk.store.launch_lock_held(desk.run())


@pytest.mark.parametrize("command", ["", f"# {SECRET}" + "x" * 8192],
                         ids=["empty", "overlong"])
def test_a_refused_command_creates_nothing(desk, command):
    result = desk.start(f"true {SECRET}", command)

    assert result.returncode == 2
    assert not desk.rdir().exists() and not desk.cdir().exists()
    assert not desk.store.root.exists() and not desk.calls("run")


@pytest.mark.parametrize("argv", [
    ("--on-event", "echo", SECRET),
    ("--on-event", "true", "--port", SECRET),
    ("--on-e=true", f"--token={SECRET}"),
    ("--on-event", "true", f"--={SECRET}"),
    (f"--on-event echo {SECRET}",),
    (f"--on-event=echo {SECRET}", "--iterations", SECRET),
    ("--", "--on-event", SECRET),
    # one that begins like the option counts as the value of another one too
    ("--port", f"--on-event echo {SECRET}"),
    ("--run-id", f"--on-ev={SECRET}", "--port", SECRET),
], ids=["unquoted", "bad-value", "unknown-option", "ambiguous-option",
        "quoted-with-the-option", "quoted-after-an-equals", "after-dashes",
        "quoted-as-a-value", "abbreviated-as-a-value"])
def test_no_refusal_quotes_a_part_of_a_command(desk, argv):
    result = desk.cli("start", "--prd", str(desk.prd), *argv)

    assert result.returncode == 2 and "not shown" in result.stderr
    assert not desk.calls("run")


@pytest.mark.parametrize("before", [
    ("--on-event", SECRET),
    (f"--on-event echo {SECRET}",),
    ("--token", SECRET),
], ids=["option", "quoted-with-the-option", "other-option"])
def test_the_option_before_start_is_refused_without_its_command(desk, before):
    result = desk.cli(*before, "start", "--prd", str(desk.prd),
                      "--on-event", "true")

    assert result.returncode == 2 and "not shown" in result.stderr
    assert not desk.calls("run")


@pytest.mark.parametrize("argv", [
    ("--on-event", SECRET, "--prd", "prd.md"),
    (f"--on-event echo {SECRET}", "--prd", "prd.md"),
    ("--on-event", "echo", "start", f"--token={SECRET}"),
    (SECRET, "--on-e", "true"),
], ids=["no-command", "no-command-quoted-together", "unquoted-before-start",
        "no-command-before-the-option"])
def test_a_start_that_is_not_the_first_word_hides_the_command_too(desk, argv):
    result = desk.cli(*argv)

    assert result.returncode == 2 and "not shown" in result.stderr
    assert not desk.calls("run")


@pytest.mark.parametrize("argv, refused", [
    (("start", "--port", "many"), "'many'"), (("strat",), "'strat'"),
    (("start", "--run-id", "on-event", "--bogus"), "arguments: --bogus"),
    (("start", "--run-id=--on-event", "--port", "many"), "'many'"),
    (("start", "--on-complete-cmd", "true", "--bogus"), "arguments: --bogus"),
    (("--bogus", "stautus", "my-run"), "'stautus'"),
    (("--bogus", "stop", "on-event"), "arguments: --bogus")])
def test_start_without_the_option_still_says_what_it_refuses(desk, argv, refused):
    result = desk.cli(*argv)

    assert result.returncode == 2 and refused in result.stderr


@pytest.mark.parametrize("broken", ["registrations", "runs"])
def test_a_registration_that_cannot_be_stored_stops_the_start(desk, broken):
    desk.store.root.mkdir()
    (desk.store.root / broken).write_text("in the way")

    result = desk.start(f"true {SECRET}")

    assert result.returncode == 1
    assert "cannot be stored" in result.stderr
    assert not desk.calls("run")
    assert not desk.rdir().exists() and not desk.cdir().exists()
    assert not (desk.registry / "control" / "my-run").exists()
    if broken == "registrations":
        assert not list(desk.store.root.glob("runs/*.json"))


def test_what_a_failed_start_cannot_take_out_is_left_to_the_process(
        desk, monkeypatch):
    desk.hook("on-run", "echo no-such-image >&2; exit 125")
    unlink = os.unlink

    def stays(path, *args, **kwargs):
        if (str(path).startswith(str(desk.store.root)) and str(path).endswith(".json")
                and os.path.exists(path)):
            raise OSError(5, "Input/output error", str(path))
        unlink(path, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(callbacks_store.os, "unlink", stays)
        result = desk.start(f"true {SECRET}")

    assert result.returncode == 1 and "no-such-image" in result.stderr
    assert "the callback process removes what is left" in result.stderr
    assert len(desk.ensured) == 1 and not desk.rdir().exists()

    Scheduler(desk.store).look()

    assert desk.registrations() == []
    assert desk.store.run_file(desk.run()) is None


# -- a CLI that dies ----------------------------------------------------------

def die_at_docker_run(desk, first: str = "") -> None:
    """A `start` whose docker kills it during `docker run`, after `first`."""
    desk.hook("on-run", f"{first}\nkill -KILL $PPID; exit 1")
    with desk.store.try_lock_process():
        child = desk.spawn("start", "--prd", str(desk.prd), "--llm", "none",
                           "--run-id", "my-run", "--on-event", desk.noting())
        child.communicate(timeout=wait_bound())
    assert child.returncode == -signal.SIGKILL


def test_a_cli_that_dies_after_the_registration_is_a_dead_container(desk):
    die_at_docker_run(desk)

    assert len(desk.registrations()) == 1
    assert desk.launches()[0]["container"] is None
    assert not desk.store.launch_lock_held(desk.run())
    assert standing(desk.store, desk.registrations()[0])[0]
    assert desk.watch() == "container_died"
    assert desk.deliver() == [("run_ended", "container_died")]


def test_a_cli_that_dies_before_the_container_id_is_asked_about_by_name(desk):
    die_at_docker_run(desk, f"touch {shlex.quote(str(desk.dir / 'running'))}")
    assert desk.launches()[0]["container"] is None

    assert desk.watch() is None, "the container runs"
    assert desk.calls("inspect")[-1].endswith(" ralphd-my-run")
    (desk.dir / "running").unlink()
    desk.mark("exited")
    assert desk.watch() == "container_died"


# -- the secret ---------------------------------------------------------------

def test_the_command_is_nowhere_in_the_state_or_in_docker_run(desk):
    result = desk.start(f"curl -H 'x: {SECRET}' example.invalid")

    assert result.returncode == 0, result.stderr
    assert desk.calls("run")
    for name in ("argv", "env"):
        assert SECRET not in (desk.dir / name).read_text()
    files = [path for path in desk.registry.rglob("*") if path.is_file()]
    assert files
    for path in files:
        assert SECRET.encode() not in path.read_bytes(), path
    shutil.rmtree(desk.store.root)  # the one place that holds it
