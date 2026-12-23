"""PRD C.2: `ralphctl rm` takes a run's registrations and run file with it.

The desk of `test_cli_start_on_event`: `ralphctl` runs in this process, docker
is a script, and a recorder stands for the start of the background process, so
that nothing but the command under test removes a file.
"""

from __future__ import annotations

import json
import shutil
import types

import pytest

from ralphd.cli import callbacks_store
from ralphd.cli import main as cli_main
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


def test_they_stay_while_the_run_directory_could_not_be_removed(desk, monkeypatch):
    seed(desk)
    register(desk)
    rmtree = shutil.rmtree

    def keeps_the_run(path, *args, **kwargs):
        if path != desk.rdir():
            rmtree(path, *args, **kwargs)

    monkeypatch.setattr(cli_main.shutil, "rmtree", keeps_the_run)

    assert desk.cli("rm", "my-run", "--yes").returncode == 0

    assert desk.rdir().exists()
    assert kept(desk) == (1, True)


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
    assert "could not remove the callbacks of my-run" in result.stderr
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


def while_the_run_goes(desk: Desk, monkeypatch, then) -> None:
    rmtree = shutil.rmtree

    def removes(path, *args, **kwargs):
        rmtree(path, *args, **kwargs)
        if path == desk.rdir():
            then()

    monkeypatch.setattr(cli_main.shutil, "rmtree", removes)


def test_a_removal_that_fails_after_the_run_is_gone_is_no_success(desk, monkeypatch):
    seed(desk)
    register(desk)
    while_the_run_goes(desk, monkeypatch, lambda: run_file_unremovable(desk))

    result = desk.cli("--json", "rm", "my-run", "--yes")

    assert result.returncode == 5
    assert result.stdout == ""
    assert ("my-run was deleted; `ralphctl on-event my-run --remove` removes them"
            in result.stderr)
    desk.store._run_path(desk.run(), "json").rmdir()
    assert desk.cli("on-event", "my-run", "--remove").returncode == 0
    assert kept(desk) == (0, False)


def test_no_one_registers_while_the_run_goes(desk, monkeypatch):
    seed(desk)
    register(desk)
    held = []
    while_the_run_goes(desk, monkeypatch, lambda: held.append(
        lock_is_held(desk.store.root / "registry.lock")))

    assert desk.cli("rm", "my-run", "--yes").returncode == 0

    assert held == [True]


def test_a_first_registration_made_while_the_run_goes_does_not_outlive_it(
        desk, monkeypatch):
    seed(desk)

    def register_meanwhile():
        with desk.store.registry() as reg:
            reg.write_run(desk.run(), {"launches": []})
            reg.write_registration({
                "id": "cb-00000001", "command": "true",
                "stateDir": desk.run().state_dir, "run": "my-run"})
        assert kept(desk) == (1, True)

    while_the_run_goes(desk, monkeypatch, register_meanwhile)

    assert desk.cli("rm", "my-run", "--yes").returncode == 0

    assert kept(desk) == (0, False)
