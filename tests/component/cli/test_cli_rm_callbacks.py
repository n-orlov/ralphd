"""PRD C.2: `ralphctl rm` takes a run's registrations and run file with it.

The desk of `test_cli_start_on_event`: `ralphctl` runs in this process, docker
is a script, and a recorder stands for the start of the background process, so
that nothing but the command under test removes a file.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import types
from pathlib import Path

import pytest

from ralphd.cli import callbacks_register, callbacks_store
from ralphd.cli import main as cli_main
from ralphd.cli.callbacks_reader import Position
from ralphd.cli.callbacks_schedule import Scheduler
from ralphd.cli.callbacks_store import Run
from tests.component.cli.test_cli_start_on_event import (  # noqa: F401
    Desk,
    desk,
    lock_is_held,
)


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    """The teardown gives the engine a second to shut down: none here."""
    monkeypatch.setattr(cli_main, "time", types.SimpleNamespace(
        **{**vars(cli_main.time), "sleep": lambda seconds: None}))


def seed(desk: Desk, run_id: str = "my-run", state: str = "succeeded") -> None:
    desk.rdir(run_id).mkdir(parents=True)
    (desk.rdir(run_id) / "status.json").write_text(
        json.dumps({"runId": run_id, "state": state, "schemaVersion": 1}))
    desk.append("state", run_id, state=state)


def register(desk: Desk, run_id: str = "my-run", command: str = "true") -> None:
    result = desk.cli("on-event", run_id, "--exec", command)
    assert result.returncode == 0, result.stderr


def is_the_run(desk: Desk, path) -> bool:
    """Whether `path` is the run directory, in its place or moved aside."""
    return Path(path).name == "my-run" and Path(path).parent != desk.registry / "configs"


def callback_files(desk: Desk) -> dict[Path, bytes]:
    return {path: path.read_bytes()
            for folder in ("registrations", "runs")
            for path in (desk.store.root / folder).glob("*.json")}


def left_aside(desk: Desk) -> list[Path]:
    return list(desk.registry.rglob(".deleting-*"))


def kept(desk: Desk, run: Run | None = None) -> tuple[int, bool]:
    """How many registrations the run has and whether it has a run file."""
    run = run or desk.run()
    return len(desk.store.registrations(run)), desk.store.run_file(run) is not None


# -- rm removes them, once the run is gone ------------------------------------

def test_rm_removes_the_runs_registrations_and_run_file(desk, tmp_path):
    seed(desk)
    seed(desk, "other-run")
    register(desk)
    register(desk, command="false")
    register(desk, "other-run")
    # the same run id in another state directory is another run
    elsewhere = Run.at(tmp_path / "elsewhere", "my-run")
    with desk.store.registry() as reg:
        reg.write_run(elsewhere, {"launches": []})
        reg.write_registration({"id": "cb-00000001", "command": "true",
                                "stateDir": elsewhere.state_dir, "run": "my-run"})
    assert kept(desk) == (2, True)

    result = desk.cli("--json", "rm", "my-run", "--yes")

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"removed": "my-run", "stoppedContainer": False}
    assert result.stderr == ""
    assert not desk.rdir().exists()
    assert kept(desk) == (0, False)
    assert kept(desk, desk.run("other-run")) == (1, True)
    assert kept(desk, elsewhere) == (1, True)


def test_rm_force_removes_them_with_the_container(desk):
    seed(desk)
    register(desk)
    desk.mark("exited")

    result = desk.cli("--json", "rm", "my-run", "--yes", "--force")

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["stoppedContainer"] is True
    assert kept(desk) == (0, False)


def test_a_run_file_left_without_a_registration_goes_too(desk):
    seed(desk)
    with desk.store.registry() as reg:
        reg.write_run(desk.run(), {"launches": []})

    assert desk.cli("rm", "my-run", "--yes").returncode == 0

    assert kept(desk) == (0, False)


# -- nothing goes while the run stays -----------------------------------------

@pytest.mark.parametrize("state, argv, rm_fails", [
    ("succeeded", ("rm", "my-run", "--yes"), False),            # container exists
    ("running", ("rm", "my-run", "--yes", "--force"), False),   # the job runs
    ("succeeded", ("rm", "my-run", "--yes", "--force"), True),  # docker refuses
])
def test_a_refused_rm_keeps_them(desk, state, argv, rm_fails):
    seed(desk, state=state)
    register(desk)
    desk.mark("exited")
    if rm_fails:
        desk.hook("on-rm", "echo 'device or resource busy' >&2; exit 1")

    result = desk.cli(*argv)

    assert result.returncode == 5, result.stderr
    assert desk.rdir().exists()
    assert kept(desk) == (1, True)


def test_they_stay_with_what_could_not_be_removed_of_the_run_directory(
        desk, monkeypatch):
    seed(desk)
    register(desk)
    register(desk, command="false")
    before = callback_files(desk)
    rmtree = shutil.rmtree

    def keeps_the_record(path, *args, **kwargs):
        if is_the_run(desk, path):
            (Path(path) / "status.json").unlink()
        else:
            rmtree(path, *args, **kwargs)

    monkeypatch.setattr(cli_main.shutil, "rmtree", keeps_the_record)

    assert desk.cli("rm", "my-run", "--yes").returncode == 0

    assert os.listdir(desk.rdir()) == ["events.jsonl"]
    assert callback_files(desk) == before
    assert left_aside(desk) == []


@pytest.mark.parametrize("state, argv", [
    ("succeeded", ("stop", "my-run")),
    ("running", ("abort", "my-run")),
    ("running", ("pause", "my-run")),
    ("running", ("repair", "my-run", "--set-state", "aborted")),
])
def test_stop_abort_pause_and_repair_touch_neither(desk, monkeypatch, state, argv):
    seed(desk, state=state)
    register(desk)
    files = [*desk.store.root.glob("registrations/*.json"),
             *desk.store.root.glob("runs/*.json")]
    before = {path: path.read_bytes() for path in files}
    assert len(before) == 2
    # the engine's API takes every request; docker knows no container
    monkeypatch.setattr(cli_main, "api", lambda *args, **kwargs: {})

    result = desk.cli(*argv)

    assert result.returncode == 0, result.stderr
    assert {path: path.read_bytes() for path in files} == before


# -- without callbacks --------------------------------------------------------

def test_rm_of_a_run_without_callbacks_creates_nothing(desk):
    seed(desk)

    result = desk.cli("rm", "my-run", "--yes")

    assert (result.returncode, result.stderr) == (0, "")
    assert not desk.store.root.exists()


# -- callbacks that cannot be removed: no run goes without its registrations --

def lock_unusable(desk: Desk):
    path = desk.store.root / "registry.lock"
    path.unlink()
    path.mkdir()
    return path


def run_file_unremovable(desk: Desk):
    path = desk.store._run_path(desk.run(), "json")
    path.unlink()
    path.mkdir()
    return path


def registrations_unreadable(desk: Desk):
    path = desk.store.root / "registrations"
    path.rename(desk.store.root / "registrations.kept")
    path.write_text("")
    return path


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("broken", [lock_unusable, run_file_unremovable,
                                    registrations_unreadable])
def test_a_run_whose_callbacks_cannot_be_removed_is_not_deleted(desk, broken, force):
    seed(desk)
    register(desk)
    registered = desk.store.registrations(desk.run())
    argv = ("rm", "my-run", "--yes")
    if force:
        desk.mark("exited")
        argv += ("--force",)
    path = broken(desk)

    result = desk.cli("--json", *argv)

    assert result.returncode == 5
    assert result.stdout == ""
    assert "could not remove my-run with its callbacks" in result.stderr
    assert str(path) in result.stderr
    assert "my-run was not deleted" in result.stderr
    assert (desk.rdir() / "events.jsonl").exists()
    assert not any(call.startswith("rm ") for call in desk.calls())

    # once it is repaired, the same command takes both
    path.rmdir() if path.is_dir() else path.unlink()
    aside = desk.store.root / "registrations.kept"
    if aside.exists():
        aside.rename(path)
    assert desk.store.registrations(desk.run()) == registered
    assert desk.cli(*argv).returncode == 0
    assert not desk.rdir().exists()
    assert kept(desk) == (0, False)


def test_a_directory_that_takes_no_removal_is_found_before_the_run_goes(
        desk, monkeypatch):
    seed(desk)
    register(desk)
    folder = desk.store.root / "registrations"
    # as os.access answers for a read-only file system, whoever asks
    monkeypatch.setattr(callbacks_store.os, "access",
                        lambda path, mode: path != folder)

    result = desk.cli("rm", "my-run", "--yes")

    assert result.returncode == 5
    assert f"({folder}: Permission denied) — my-run was not deleted" in result.stderr
    assert desk.rdir().exists()
    assert kept(desk) == (1, True)


def removals(desk: Desk, monkeypatch, fails=lambda path: False) -> list[bool]:
    """Records for each removal of a callback file whether the run directory was
    there, and lets those that `fails` picks fail."""
    unlink = os.unlink
    there = []

    def removes(path, *args, **kwargs):
        if str(path).endswith(".json") and str(path).startswith(str(desk.store.root)):
            there.append(desk.rdir().exists())
            if fails(Path(path)):
                raise OSError(5, "Input/output error", str(path))
        unlink(path, *args, **kwargs)

    monkeypatch.setattr(callbacks_store.os, "unlink", removes)
    return there


def test_they_go_once_the_run_directory_is_gone(desk, monkeypatch):
    seed(desk)
    register(desk)
    register(desk, command="false")
    there = removals(desk, monkeypatch)

    assert desk.cli("rm", "my-run", "--yes").returncode == 0

    assert there == [False] * 3
    assert kept(desk) == (0, False)
    assert left_aside(desk) == []


@pytest.mark.parametrize("failing", [0, 1, 2])
def test_a_removal_that_fails_once_the_run_is_gone_brings_both_back(
        desk, monkeypatch, failing):
    """No check beforehand can tell this one: whichever file it is, the run is
    not deleted without its callbacks, nor they without it."""
    seed(desk)
    register(desk)
    register(desk, command="false")
    before = callback_files(desk)
    record = {path.name: path.read_bytes() for path in desk.rdir().iterdir()}
    config = desk.registry / "configs" / "my-run"
    config.mkdir(parents=True)
    with monkeypatch.context() as patched:
        tried = []

        def fails(path):
            tried.append(path)
            return len(tried) == failing + 1

        there = removals(desk, patched, fails)
        result = desk.cli("--json", "rm", "my-run", "--yes")

    assert there == [False] * (failing + 1)
    assert result.returncode == 5
    assert result.stdout == ""
    assert (f"({tried[-1]}: Input/output error) — my-run was not deleted"
            in result.stderr)
    assert {p.name: p.read_bytes() for p in desk.rdir().iterdir()} == record
    assert config.exists()
    assert callback_files(desk) == before
    assert left_aside(desk) == []

    assert desk.cli("rm", "my-run", "--yes").returncode == 0
    assert not desk.rdir().exists()
    assert kept(desk) == (0, False)


def test_an_interrupted_removal_brings_both_back(desk, monkeypatch):
    seed(desk)
    register(desk)
    before = callback_files(desk)

    def interrupted(path, *args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli_main.shutil, "rmtree", interrupted)

    with pytest.raises(KeyboardInterrupt):
        desk.cli("rm", "my-run", "--yes")

    assert (desk.rdir() / "events.jsonl").exists()
    assert callback_files(desk) == before
    assert left_aside(desk) == []


@pytest.mark.parametrize("error, deleted", [(errno.EXDEV, True), (errno.EACCES, False)])
def test_a_run_directory_that_cannot_be_moved_to_the_state_directory(
        desk, monkeypatch, error, deleted):
    """`runs` can be another file system: then it is moved within it. One that
    cannot be moved at all could not be removed either."""
    seed(desk)
    register(desk)
    before = callback_files(desk)
    rename = os.rename

    def fails(source, target):
        if Path(source) == desk.rdir() and (
                not deleted or Path(target).parent.parent == desk.registry):
            raise OSError(error, os.strerror(error), str(source))
        rename(source, target)

    monkeypatch.setattr(callbacks_register.os, "rename", fails)

    result = desk.cli("rm", "my-run", "--yes")

    assert result.returncode == (0 if deleted else 5), result.stderr
    assert desk.rdir().exists() is not deleted
    assert callback_files(desk) == ({} if deleted else before)
    assert left_aside(desk) == []


# -- registering beside a removal ---------------------------------------------

def while_the_run_goes(desk: Desk, monkeypatch, then) -> None:
    rmtree = shutil.rmtree

    def removes(path, *args, **kwargs):
        rmtree(path, *args, **kwargs)
        if is_the_run(desk, path):
            then()

    monkeypatch.setattr(cli_main.shutil, "rmtree", removes)


@pytest.mark.parametrize("registered", ["my-run", "other-run"])
def test_no_one_registers_while_the_run_goes(desk, monkeypatch, registered):
    seed(desk)
    seed(desk, "other-run")
    register(desk, registered)
    held = []
    while_the_run_goes(desk, monkeypatch, lambda: held.append(
        lock_is_held(desk.store.root / "registry.lock")))

    assert desk.cli("rm", "my-run", "--yes").returncode == 0

    assert held == [True]


@pytest.mark.parametrize("goes", ["before the lock is had", "before the file is written"])
def test_a_run_deleted_while_a_callback_is_registered_gets_none(desk, monkeypatch, goes):
    seed(desk)
    name = "registry" if goes == "before the lock is had" else "registrations"
    original = getattr(callbacks_store.Store, name)

    def after_the_run_went(store, *args):
        shutil.rmtree(desk.rdir(), ignore_errors=True)
        return original(store, *args)

    with monkeypatch.context() as patched:
        patched.setattr(callbacks_store.Store, name, after_the_run_went)
        result = desk.cli("on-event", "my-run", "--exec", "true")

    assert result.returncode == 3
    assert result.stdout == ""
    assert "no such run" in result.stderr
    assert callback_files(desk) == {}


def register_directly(desk: Desk) -> None:
    with desk.store.registry() as reg:
        reg.write_run(desk.run(), {"launches": []})
        reg.write_registration({
            "id": "cb-00000001", "command": "true", "start": Position().to_json(),
            "stateDir": desk.run().state_dir, "run": "my-run"})
    assert kept(desk) == (1, True)


def test_a_first_registration_made_while_the_run_goes_does_not_outlive_it(
        desk, monkeypatch):
    seed(desk)

    while_the_run_goes(desk, monkeypatch, lambda: register_directly(desk))

    assert desk.cli("rm", "my-run", "--yes").returncode == 0

    assert kept(desk) == (0, False)


def test_one_that_cannot_be_removed_then_is_left_to_the_process(desk, monkeypatch):
    seed(desk)
    while_the_run_goes(desk, monkeypatch, lambda: register_directly(desk))
    with monkeypatch.context() as patched:
        removals(desk, patched, lambda path: True)
        result = desk.cli("rm", "my-run", "--yes")

    assert result.returncode == 5
    assert ("its directory is gone, and the callback process removes them"
            in result.stderr)

    Scheduler(desk.store).look()

    assert kept(desk) == (0, False)


def test_an_unusable_lock_does_not_keep_a_run_without_callbacks(desk):
    seed(desk)
    seed(desk, "other-run")
    register(desk, "other-run")
    lock_unusable(desk)

    result = desk.cli("rm", "my-run", "--yes")

    assert (result.returncode, result.stderr) == (0, "")
    assert not desk.rdir().exists()
    assert kept(desk, desk.run("other-run")) == (1, True)
