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

from ralphd.cli import main as cli_main
from ralphd.cli.callbacks_store import Run
from tests.component.cli.test_cli_start_on_event import Desk, desk  # noqa: F401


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


def test_a_callbacks_directory_that_cannot_be_used_is_told_and_rm_succeeds(desk):
    seed(desk)
    register(desk)
    (desk.store.root / "registry.lock").unlink()
    (desk.store.root / "registry.lock").mkdir()

    result = desk.cli("rm", "my-run", "--yes")

    assert result.returncode == 0, result.stderr
    assert result.stdout == "removed my-run\n"
    assert "the callbacks of my-run cannot be removed" in result.stderr
    assert not desk.rdir().exists()
