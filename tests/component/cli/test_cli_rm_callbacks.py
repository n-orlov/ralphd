"""PRD C.2: `ralphctl rm` takes a run's registrations and run file with it,
after the run directory, and a delete is never taken back.

The desk of `test_cli_start_on_event`: `ralphctl` runs in this process, docker
is a script, and a recorder stands for the start of the background process, so
that nothing but the command under test removes a file.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import types
from pathlib import Path

import pytest

from ralphd.cli import callbacks_process, callbacks_register, callbacks_store
from ralphd.cli import main as cli_main
from ralphd.cli.callbacks_reader import Position
from ralphd.cli.callbacks_schedule import Scheduler
from ralphd.cli.callbacks_store import Run
from tests.component.cli.test_cli_start_on_event import (  # noqa: F401
    Desk,
    desk,
    lock_is_held,
)
from tests.event_wait import wait_for_event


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
    """Whether `path` is the run directory, wherever it is."""
    return Path(path).name == "my-run" and Path(path).parent != desk.registry / "configs"


def callback_files(desk: Desk) -> dict[Path, bytes]:
    return {path: path.read_bytes()
            for folder in ("registrations", "runs")
            for path in (desk.store.root / folder).glob("*.json")}


def left_aside(desk: Desk) -> list[Path]:
    """Whatever a delete would have moved the run directory into."""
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


# -- the order: the run directory first, with no callbacks lock ---------------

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


def while_the_run_goes(desk: Desk, monkeypatch, *, before=None, after=None) -> None:
    """Call `before` and `after` around the removal of the run directory."""
    rmtree = shutil.rmtree

    def removes(path, *args, **kwargs):
        ours = is_the_run(desk, path)
        if ours and before:
            before()
        rmtree(path, *args, **kwargs)
        if ours and after:
            after()

    monkeypatch.setattr(cli_main.shutil, "rmtree", removes)


@pytest.mark.parametrize("registered", ["my-run", "other-run"])
def test_no_callbacks_lock_is_held_while_the_run_directory_goes(
        desk, monkeypatch, registered):
    seed(desk)
    seed(desk, "other-run")
    register(desk, registered)
    held = []
    while_the_run_goes(desk, monkeypatch, before=lambda: held.append(
        lock_is_held(desk.store.root / "registry.lock")))

    assert desk.cli("rm", "my-run", "--yes").returncode == 0

    assert held == [False]


def test_an_interrupted_removal_keeps_them(desk, monkeypatch):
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


# -- callbacks that cannot be removed: the run is deleted all the same --------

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


def repair(desk: Desk, path: Path) -> None:
    path.rmdir() if path.is_dir() else path.unlink()
    aside = desk.store.root / "registrations.kept"
    if aside.exists():
        aside.rename(path)


def said_left(result, path: Path) -> None:
    """The report: the run is deleted, what is left, why, and who removes it."""
    assert "my-run is deleted, but its callback registrations and run file" in result.stderr
    assert str(path) in result.stderr
    assert "the callback process removes what is left" in result.stderr


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("broken", [lock_unusable, run_file_unremovable,
                                    registrations_unreadable])
def test_callbacks_that_cannot_be_removed_do_not_keep_the_run(desk, broken, force):
    seed(desk)
    register(desk)
    argv = ("rm", "my-run", "--yes")
    if force:
        desk.mark("exited")
        argv += ("--force",)
    path = broken(desk)

    result = desk.cli("--json", *argv)

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"removed": "my-run", "stoppedContainer": force}
    said_left(result, path)
    assert not desk.rdir().exists()
    assert left_aside(desk) == []

    repair(desk, path)
    Scheduler(desk.store).look()

    assert kept(desk) == (0, False)


@pytest.mark.parametrize("failing", [0, 1, 2])
def test_one_look_of_the_process_removes_what_a_failed_removal_left(
        desk, monkeypatch, failing):
    """No check beforehand can tell this one: whichever file it is."""
    seed(desk)
    register(desk)
    register(desk, command="false")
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
    assert result.returncode == 0, result.stderr
    said_left(result, tried[-1])
    assert f"({tried[-1]}: Input/output error)" in result.stderr
    assert not desk.rdir().exists()
    assert not config.exists()
    assert tried[-1].exists()

    Scheduler(desk.store).look()

    assert kept(desk) == (0, False)


def test_a_run_file_without_a_registration_that_stays_is_removed_by_the_process(
        desk, monkeypatch):
    """Nothing makes such a file live, so `rm` starts the process itself, and
    its look finds it without a registration that leads to it."""
    seed(desk)
    with desk.store.registry() as reg:
        reg.write_run(desk.run(), {"launches": []})
    path = desk.store._run_path(desk.run(), "json")
    with monkeypatch.context() as patched:
        removals(desk, patched, lambda path: True)
        result = desk.cli("rm", "my-run", "--yes")

    assert result.returncode == 0, result.stderr
    said_left(result, path)
    assert len(desk.ensured) == 1
    assert kept(desk) == (0, True)

    Scheduler(desk.store).look()

    assert kept(desk) == (0, False)


# -- the process stays until it has removed what was left ---------------------

def serve(store) -> int:
    """The background process from its start to its end, without its docker
    threads and pauses."""
    lock = store.try_lock_process()
    assert lock is not None
    try:
        return callbacks_process.serve(
            store, lock, Scheduler(store),
            types.SimpleNamespace(follow=lambda registrations, idle: None), poll=0)
    finally:
        lock.release()


def orphan(desk: Desk) -> Path:
    """A run file that no registration leads to."""
    with desk.store.registry() as reg:
        reg.write_run(desk.run(), {"launches": []})
    return desk.store._run_path(desk.run(), "json")


@pytest.mark.parametrize("looks", [1, 3])
def test_the_process_stays_until_an_orphan_run_file_is_gone(desk, monkeypatch, looks):
    seed(desk)
    path = orphan(desk)
    tried = []

    def fails(removed):
        tried.append(removed)
        return len(tried) <= 1 + looks  # the `rm`, then the looks

    with monkeypatch.context() as patched:
        removals(desk, patched, fails)
        result = desk.cli("rm", "my-run", "--yes")
        assert result.returncode == 0, result.stderr
        said_left(result, path)

        assert serve(desk.store) == 0

    assert tried == [path] * (looks + 2)
    assert callback_files(desk) == {}
    log = (desk.store.root / "log").read_text()
    assert log.count("a deleted run's files stay") == 1, "not at every look"


@pytest.mark.parametrize("failing", ["run file", "registration"])
def test_the_process_stays_until_a_registered_runs_files_are_gone(
        desk, monkeypatch, failing):
    seed(desk)
    register(desk)
    tried = []

    def fails(path):
        if (path.parent.name == "runs") == (failing == "run file"):
            tried.append(path)
            return len(tried) <= 3
        return False

    with monkeypatch.context() as patched:
        removals(desk, patched, fails)
        assert desk.cli("rm", "my-run", "--yes").returncode == 0
        assert len(tried) == 1

        assert serve(desk.store) == 0

    assert len(tried) == 4
    assert callback_files(desk) == {}


@pytest.mark.parametrize("folder", ["registrations", "runs"])
def test_a_file_that_cannot_be_read_for_a_while_is_not_forgotten(
        desk, monkeypatch, folder):
    """Unread, it does not say whose it is: `rm` reports it, and the process
    stays until it can tell."""
    seed(desk)
    if folder == "registrations":
        register(desk)
    else:
        orphan(desk)
    (path,) = desk.store.root.glob(f"{folder}/*.json")
    if folder == "registrations":
        desk.store._run_path(desk.run(), "json").unlink()
    read = Path.read_bytes
    failures = []

    def reads(self):
        # through the `rm`, the first look and its check before the exit
        if self == path and len(failures) < 6:
            failures.append(self)
            raise OSError(5, "Input/output error", str(self))
        return read(self)

    monkeypatch.setattr(Path, "read_bytes", reads)

    result = desk.cli("rm", "my-run", "--yes")

    assert result.returncode == 0, result.stderr
    said_left(result, path)
    assert path.exists() and 0 < len(failures) < 6
    assert serve(desk.store) == 0
    assert len(failures) == 6
    assert callback_files(desk) == {}


@pytest.mark.parametrize("registered", [True, False])
def test_a_file_that_stays_holds_no_other_deleted_run_back(
        desk, monkeypatch, registered):
    runs = [desk.run(name) for name in ("run-a", "run-b", "run-c")]
    for run in runs:
        seed(desk, run.run_id)
        if registered:
            register(desk, run.run_id)
        else:
            with desk.store.registry() as reg:
                reg.write_run(run, {"launches": []})
        shutil.rmtree(desk.rdir(run.run_id))
    stuck = desk.store._run_path(desk.store.runs_with_files()[0], "json")
    with monkeypatch.context() as patched:
        removals(desk, patched, lambda path: path == stuck)
        Scheduler(desk.store).look()

    assert [desk.store._run_path(run, "json") for run in runs
            if kept(desk, run) != (0, False)] == [stuck]


def test_a_process_that_cannot_be_started_is_said_and_changes_no_exit_code(
        desk, monkeypatch):
    seed(desk)
    path = orphan(desk)

    def cannot(store):
        raise OSError(12, "no memory")

    monkeypatch.setattr(callbacks_process, "start_process", cannot)
    removals(desk, monkeypatch, lambda path: True)

    result = desk.cli("rm", "my-run", "--yes")

    assert result.returncode == 0, result.stderr
    said_left(result, path)
    assert "the callback process cannot be started: no memory" in result.stderr


# -- a start that uses the id again -------------------------------------------

@pytest.mark.parametrize("commands", [(), ("false",)])
@pytest.mark.parametrize("stays", ["everything", "registration"])
def test_a_start_that_uses_the_id_again_removes_what_was_left(
        desk, monkeypatch, commands, stays):
    """With a callback of its own or without one, and before the process looks."""
    seed(desk)
    register(desk, command=desk.noting())
    left = desk.store.registrations(desk.run())
    with monkeypatch.context() as patched:
        removals(desk, patched, lambda path: (
            stays == "everything" or path.parent.name == "registrations"))
        assert desk.cli("rm", "my-run", "--yes").returncode == 0
    assert desk.store.registrations(desk.run()) == left

    result = desk.start(*commands)

    assert result.returncode == 0, result.stderr
    assert [registration["command"]
            for registration in desk.store.registrations(desk.run())] == [*commands]
    assert kept(desk) == (len(commands), bool(commands))
    desk.append("plan_review.rejected")
    assert desk.deliver() == [], "the old callback is not called for the new run"


def test_a_start_removes_a_run_file_that_no_registration_leads_to(desk):
    path = orphan(desk)

    assert desk.start().returncode == 0

    assert not path.exists()


def test_a_start_into_an_empty_run_directory_removes_what_was_left(desk):
    """`start` takes an empty directory for no run. The process does not: it
    would leave the registration to the new run."""
    seed(desk)
    register(desk)
    shutil.rmtree(desk.rdir())
    desk.rdir().mkdir()

    assert desk.start().returncode == 0

    assert callback_files(desk) == {}


@pytest.mark.parametrize("commands", [(), ("false",)])
def test_a_start_that_cannot_remove_what_was_left_starts_nothing(
        desk, monkeypatch, commands):
    seed(desk)
    register(desk)
    shutil.rmtree(desk.rdir())
    before = callback_files(desk)
    (registration,) = desk.store.root.glob("registrations/*.json")
    with monkeypatch.context() as patched:
        removals(desk, patched, lambda path: True)
        result = desk.start(*commands)

    assert result.returncode == 1
    assert "callbacks left from a deleted run my-run cannot be removed" in result.stderr
    assert str(registration) in result.stderr
    assert not desk.calls("run")
    assert not desk.rdir().exists() and not desk.cdir().exists()
    assert callback_files(desk) == before

    assert desk.start().returncode == 0
    assert callback_files(desk) == {}


@pytest.mark.parametrize("chosen", [True, False])
def test_a_registration_that_cannot_be_read_stops_no_start(desk, monkeypatch, chosen):
    """Whose it is cannot be told, and the old run's is not called for the new one."""
    seed(desk)
    register(desk, command=desk.noting())
    shutil.rmtree(desk.rdir())
    (path,) = desk.store.root.glob("registrations/*.json")

    with monkeypatch.context() as patched:
        cannot_read(patched, path)
        result = desk.cli("--json", "start", "--prd", str(desk.prd), "--llm", "none",
                          *(("--run-id", "my-run") if chosen else ()))

    assert (result.returncode, result.stderr) == (0, "rubric: engine default\n")
    assert (json.loads(result.stdout)["runId"] == "my-run") is chosen
    assert path.exists()
    if chosen:
        desk.append("plan_review.rejected")
    assert desk.deliver() == []
    assert callback_files(desk) == {}


def test_a_start_leaves_the_callbacks_of_other_runs(desk):
    seed(desk, "other-run")
    register(desk, "other-run")
    before = callback_files(desk)

    assert desk.start().returncode == 0

    assert callback_files(desk) == before


def test_an_unusable_lock_does_not_keep_a_run_without_callbacks(desk):
    seed(desk)
    seed(desk, "other-run")
    register(desk, "other-run")
    lock_unusable(desk)

    result = desk.cli("rm", "my-run", "--yes")

    assert (result.returncode, result.stderr) == (0, "")
    assert not desk.rdir().exists()
    assert kept(desk, desk.run("other-run")) == (1, True)


# -- an id without callbacks, while others cannot be read ---------------------

def cannot_list(monkeypatch, directory: Path) -> None:
    """Listing `directory` is refused, as by its mode, also for root."""
    for name in ("listdir", "scandir"):
        def refusing(path=".", call=getattr(os, name)):
            if str(path) == str(directory):
                raise PermissionError(13, "Permission denied", str(path))
            return call(path)
        monkeypatch.setattr(os, name, refusing)


def cannot_look_up(monkeypatch, directory: Path) -> None:
    """Nothing in `directory` can be looked at, as without its search bit."""
    lstat = os.lstat

    def refusing(path, *args, **kwargs):
        if str(path).startswith(f"{directory}/"):
            raise PermissionError(13, "Permission denied", str(path))
        return lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", refusing)


def cannot_read(monkeypatch, path: Path) -> None:
    read = Path.read_bytes

    def refusing(self):
        if self == path:
            raise OSError(5, "Input/output error", str(self))
        return read(self)

    monkeypatch.setattr(Path, "read_bytes", refusing)


def no_callback_yet(desk, monkeypatch):
    (desk.store.root / "registrations").mkdir(parents=True)
    cannot_list(monkeypatch, desk.store.root / "registrations")


def others_cannot_be_listed(desk, monkeypatch):
    cannot_list(monkeypatch, desk.store.root / "registrations")


def another_registration_cannot_be_read(desk, monkeypatch):
    (path,) = desk.store.root.glob("registrations/*.json")
    cannot_read(monkeypatch, path)


def another_run_file_cannot_be_read(desk, monkeypatch):
    (path,) = desk.store.root.glob("runs/*.json")
    cannot_read(monkeypatch, path)


def run_files_cannot_be_looked_up(desk, monkeypatch):
    cannot_look_up(monkeypatch, desk.store.root / "runs")


def the_registry_lock_is_unusable(desk, monkeypatch):
    lock_unusable(desk)


def another_run_has_a_callback(desk) -> None:
    seed(desk, "other-run")
    register(desk, "other-run")


@pytest.mark.parametrize("broken", [
    no_callback_yet, others_cannot_be_listed, another_registration_cannot_be_read,
    another_run_file_cannot_be_read, run_files_cannot_be_looked_up,
    the_registry_lock_is_unusable])
def test_a_start_of_an_id_without_callbacks_is_not_held_up_by_the_others(
        desk, monkeypatch, broken):
    if broken is not no_callback_yet:
        another_run_has_a_callback(desk)
    before = callback_files(desk)
    with monkeypatch.context() as patched:
        broken(desk, patched)
        result = desk.start()

    # what a `start` says with no callback anywhere
    assert (result.returncode, result.stderr) == (0, "rubric: engine default\n")
    assert json.loads(result.stdout)["runId"] == "my-run"
    assert len(desk.calls("run")) == 1
    assert callback_files(desk) == before


@pytest.mark.parametrize("command", ["resume", "rm"])
def test_resume_and_rm_of_a_run_without_callbacks_say_nothing_of_the_others(
        desk, monkeypatch, command):
    assert desk.start().returncode == 0
    desk.append("state", state="succeeded")
    desk.mark("exited")
    another_run_has_a_callback(desk)
    before = callback_files(desk)

    with monkeypatch.context() as patched:
        others_cannot_be_listed(desk, patched)
        result = desk.cli(*(("resume", "my-run") if command == "resume" else
                            ("rm", "my-run", "--yes", "--force")))

    assert result.returncode == 0, result.stderr
    assert "callback" not in result.stderr
    assert callback_files(desk) == before


@contextlib.contextmanager
def closed(path: Path):
    """No access to `path` by its mode. As root it does nothing, and what is
    asserted holds all the same."""
    mode = path.stat().st_mode
    path.chmod(0)
    try:
        yield
    finally:
        path.chmod(mode)


@pytest.mark.parametrize("others", [True, False])
@pytest.mark.parametrize("folder", [".", "registrations", "runs"])
def test_a_start_of_an_id_without_callbacks_with_a_closed_directory(
        desk, folder, others):
    (desk.store.root / "registrations").mkdir(parents=True)
    (desk.store.root / "runs").mkdir()
    if others:
        another_run_has_a_callback(desk)
    before = callback_files(desk)

    with closed(desk.store.root / folder):
        result = desk.start()

    assert (result.returncode, result.stderr) == (0, "rubric: engine default\n")
    assert "callbacks" not in json.loads(result.stdout)
    assert len(desk.calls("run")) == 1
    assert callback_files(desk) == before


# -- a used id whose old callbacks a start could not see ----------------------

@contextlib.contextmanager
def registration_unreadable(desk, monkeypatch):
    (path,) = desk.store.root.glob("registrations/*.json")
    with monkeypatch.context() as patched:
        cannot_read(patched, path)
        yield


@contextlib.contextmanager
def registrations_unlisted(desk, monkeypatch):
    with monkeypatch.context() as patched:
        cannot_list(patched, desk.store.root / "registrations")
        yield


@contextlib.contextmanager
def nothing_told(desk, monkeypatch):
    with monkeypatch.context() as patched:
        cannot_list(patched, desk.store.root / "registrations")
        cannot_look_up(patched, desk.store.root / "runs")
        yield


@contextlib.contextmanager
def directory_closed(desk, monkeypatch):
    with closed(desk.store.root):
        yield


def left_of_a_start(desk):
    """Never called, and with no line of the record known: only the run itself
    can be told from the next one."""
    assert desk.start(desk.noting()).returncode == 0


def left_of_a_registration(desk):
    assert desk.start().returncode == 0
    register(desk, command=desk.noting())


def left_of_an_older_start(desk):
    """Which gave its run no control token."""
    desk.rdir().mkdir(parents=True)
    register(desk, command=desk.noting())


def left_with_a_first_line(desk):
    seed(desk)
    register(desk, command=desk.noting())


def control_token(desk) -> Path:
    return desk.registry / "control" / "my-run" / ".control-token"


def older_host_json(desk) -> None:
    """`host.json` as an older `start` wrote it, which noted no `incarnation`."""
    path = desk.rdir() / "host.json"
    host = json.loads(path.read_text())
    assert host.pop("incarnation")
    path.write_text(json.dumps(host))


@contextlib.contextmanager
def token_unreadable(desk):
    """As by its mode, also for root."""
    with closed(control_token(desk)), pytest.MonkeyPatch.context() as patched:
        cannot_read(patched, control_token(desk))
        yield


def left_with_the_token_unreadable(desk):
    assert desk.start().returncode == 0
    with token_unreadable(desk):
        register(desk, command=desk.noting())


def left_with_the_token_empty(desk):
    assert desk.start().returncode == 0
    control_token(desk).write_text("")
    register(desk, command=desk.noting())


def left_with_the_token_in_the_run_directory(desk):
    """Where an older `start` put it, and no `resume` has moved it yet."""
    assert desk.start().returncode == 0
    older_host_json(desk)
    control_token(desk).rename(desk.rdir() / ".control-token")
    register(desk, command=desk.noting())


def left_with_only_a_first_line_to_tell(desk):
    """Neither the token nor `host.json` told whose the registration is."""
    assert desk.start().returncode == 0
    older_host_json(desk)
    desk.append("state", state="running")
    with token_unreadable(desk):
        register(desk, command=desk.noting())
    assert desk.registrations()[0]["incarnation"] is None


USED = [left_of_a_start, left_of_a_registration, left_of_an_older_start,
        left_with_a_first_line, left_with_the_token_unreadable,
        left_with_the_token_empty, left_with_the_token_in_the_run_directory,
        left_with_only_a_first_line_to_tell]


@pytest.mark.parametrize("left", USED)
@pytest.mark.parametrize("unread", [registration_unreadable, registrations_unlisted,
                                    nothing_told, directory_closed])
def test_a_used_id_does_not_inherit_callbacks_that_could_not_be_read(
        desk, monkeypatch, left, unread):
    left(desk)
    shutil.rmtree(desk.rdir())
    with unread(desk, monkeypatch):
        result = desk.start()

    assert (result.returncode, result.stderr) == (0, "rubric: engine default\n")
    # beside an event of the new run, and the end of its container
    desk.append("plan_review.rejected")
    desk.append("state", state="succeeded")
    assert desk.deliver() == []
    assert callback_files(desk) == {}


@pytest.mark.parametrize("left", USED)
def test_callbacks_that_cannot_be_removed_either_are_not_inherited(
        desk, monkeypatch, left):
    """The process cannot remove them, however often it looks, and no command
    tells them as the new run's."""
    left(desk)
    shutil.rmtree(desk.rdir())
    with directory_closed(desk, monkeypatch), nothing_told(desk, monkeypatch):
        assert desk.start().returncode == 0
    desk.append("plan_review.rejected")
    with monkeypatch.context() as patched:
        removals(desk, patched, lambda path: True)
        assert desk.deliver() == desk.deliver() == []
        assert len(desk.registrations()) == 1
        assert json.loads(desk.cli("--json", "on-event", "my-run").stdout)[
            "callbacks"] == []
        assert "callbacks: " not in desk.cli("status", "my-run").stdout

    assert desk.deliver() == []
    assert callback_files(desk) == {}


@pytest.mark.parametrize("left", USED)
def test_no_callback_outlives_an_rm_that_cannot_clean_up_and_the_next_start(
        desk, monkeypatch, left):
    left(desk)
    with directory_closed(desk, monkeypatch), nothing_told(desk, monkeypatch):
        assert desk.cli("rm", "my-run", "--yes").returncode == 0
        assert desk.start().returncode == 0
    assert len(desk.registrations()) == 1

    # as soon as it can be read, also before the new run has a record
    assert json.loads(desk.cli("--json", "on-event", "my-run").stdout)[
        "callbacks"] == []
    assert desk.deliver() == []
    desk.append("plan_review.rejected")
    assert desk.deliver() == []
    assert callback_files(desk) == {}


def test_a_new_run_with_no_record_yet_gets_nothing_that_was_still_to_be_sent(
        desk, monkeypatch):
    """The old run is known by its first line alone, and its ending waits in the
    run file."""
    left_with_only_a_first_line_to_tell(desk)
    assert desk.watch() == "container_died"
    with directory_closed(desk, monkeypatch), nothing_told(desk, monkeypatch):
        assert desk.cli("rm", "my-run", "--yes").returncode == 0
        assert desk.start().returncode == 0

    assert desk.deliver() == []


def noted_in_host_json(desk):
    pass


@pytest.mark.parametrize("told_by", [noted_in_host_json, older_host_json])
def test_a_run_whose_token_cannot_be_read_is_called_also_after_a_resume(
        desk, told_by):
    """The right to read the run directory is enough to register."""
    assert desk.start().returncode == 0
    told_by(desk)
    desk.append("state", state="running")
    with token_unreadable(desk):
        register(desk, command=desk.noting())
        desk.append("plan_review.rejected")
        assert desk.deliver() == [("plan_rejected", "peer_plan_review")]
    desk.mark("exited")

    assert desk.cli("resume", "my-run").returncode == 0
    host = json.loads((desk.rdir() / "host.json").read_text())
    assert host["incarnation"] not in ("", control_token(desk).read_text())
    desk.append("task", taskId="001", newStatus="failed")
    with token_unreadable(desk):
        assert ("task_failed", None) in desk.deliver()
    assert len(desk.registrations()) == 1


def test_a_run_that_nothing_tells_from_the_next_one_is_not_registered(desk):
    """Its callback could be called for another run. Once the record has a line
    it can be registered."""
    assert desk.start().returncode == 0
    older_host_json(desk)
    with token_unreadable(desk):
        result = desk.cli("on-event", "my-run", "--exec", desk.noting())
        assert result.returncode == 1
        assert "cannot be told from another" in result.stderr
        assert callback_files(desk) == {}

        desk.append("state", state="running")
        register(desk, command=desk.noting())


def test_no_command_prints_the_incarnation(desk):
    started = desk.start()
    desk.mark("exited")
    resumed = desk.cli("--json", "resume", "my-run")

    assert started.returncode == resumed.returncode == 0
    assert "incarnation" not in started.stdout + resumed.stdout


def test_the_new_runs_own_callback_is_called_beside_one_left(desk, monkeypatch):
    left_of_a_start(desk)
    shutil.rmtree(desk.rdir())
    with registration_unreadable(desk, monkeypatch):
        assert desk.start(desk.noting("new-calls")).returncode == 0
        [launch] = desk.launches()
        assert launch.get("ending") is None, "it is no launch of the old run"
    desk.append("plan_review.rejected")

    assert desk.deliver("new-calls") == [("plan_rejected", "peer_plan_review")]
    assert desk.deliver() == []
    assert kept(desk) == (1, True)


def test_the_first_launch_of_a_used_id_is_the_new_runs(desk, monkeypatch):
    """The run file of the old one can be read only once the start is past the
    look for what was left."""
    left_of_a_start(desk)
    shutil.rmtree(desk.rdir())
    [old] = desk.launches()
    monkeypatch.setattr(callbacks_register, "forget_previous", lambda *args: None)
    with registration_unreadable(desk, monkeypatch):
        assert desk.start(desk.noting("new-calls")).returncode == 0

    [launch] = desk.launches()
    assert launch["id"] != old["id"]


def test_an_old_ending_is_not_called_once_the_new_run_has_its_directory(
        desk, monkeypatch):
    """The process can look between any two steps of a start."""
    left_of_a_start(desk)
    assert desk.watch() == "container_died"
    shutil.rmtree(desk.rdir())
    monkeypatch.setattr(callbacks_register, "forget_previous", lambda *args: None)
    owned, looks = cli_main._ensure_run_dir_agent_owned, []

    def looked_at(directory):
        assert desk.rdir().is_dir()
        looks.append(desk.deliver())
        return owned(directory)

    monkeypatch.setattr(cli_main, "_ensure_run_dir_agent_owned", looked_at)
    assert desk.start().returncode == 0

    assert looks and not any(looks)
    assert callback_files(desk) == {}


def test_nothing_is_called_while_it_cannot_be_told_whose_the_id_is(desk):
    """Neither for the old run nor for the new one, and nothing is lost."""
    assert desk.start(desk.noting()).returncode == 0
    older_host_json(desk)
    desk.append("plan_review.rejected")
    token = desk.registry / "control" / "my-run" / ".control-token"
    aside = token.rename(token.with_name("aside"))
    token.mkdir()

    assert desk.deliver() == []
    assert len(desk.registrations()) == 1
    assert desk.cli("on-event", "my-run", "--exec", "true").returncode == 1

    token.rmdir()
    aside.rename(token)
    assert desk.deliver() == [("plan_rejected", "peer_plan_review")]


def test_a_registration_during_which_the_id_changes_hands_is_not_the_new_runs(
        desk, monkeypatch):
    assert desk.start().returncode == 0
    first_launch = callbacks_register.first_launch

    def another_run_meanwhile(run):
        launch = first_launch(run)
        shutil.rmtree(desk.rdir())
        assert desk.cli("start", "--prd", str(desk.prd), "--llm", "none",
                        "--run-id", "my-run").returncode == 0
        return launch

    # it looks before the registry lock is free, as when it cannot read
    monkeypatch.setattr(callbacks_register, "forget_previous", lambda *args: None)
    monkeypatch.setattr(callbacks_register, "first_launch", another_run_meanwhile)
    desk.cli("on-event", "my-run", "--exec", desk.noting())
    desk.append("plan_review.rejected")

    assert desk.deliver() == []
    assert callback_files(desk) == {}


def test_a_resumed_run_stays_the_one_registered_for(desk):
    """Also one whose control token `resume` moves out of the run directory."""
    assert desk.start().returncode == 0
    token = desk.registry / "control" / "my-run" / ".control-token"
    token.rename(desk.rdir() / ".control-token")
    register(desk, command=desk.noting())
    desk.mark("exited")

    assert desk.cli("resume", "my-run").returncode == 0
    assert token.exists()
    desk.append("plan_review.rejected")

    assert ("plan_rejected", "peer_plan_review") in desk.deliver()
    assert len(desk.registrations()) == 1


def test_a_registration_that_rm_cannot_read_is_not_inherited(desk, monkeypatch):
    seed(desk)
    register(desk, command=desk.noting())
    (path,) = desk.store.root.glob("registrations/*.json")
    with monkeypatch.context() as patched:
        cannot_read(patched, path)
        result = desk.cli("rm", "my-run", "--yes")
        assert result.returncode == 0
        said_left(result, path)
        assert kept(desk) == (0, True), "the run file stays with it"
        assert desk.start().returncode == 0

    desk.append("plan_review.rejected")
    assert desk.deliver() == []
    assert callback_files(desk) == {}


def test_a_removal_of_another_registration_keeps_what_a_start_looks_for(
        desk, monkeypatch):
    """`--remove` of the last registration that can be read, beside one that
    cannot: a later delete and start still find that one."""
    seed(desk)
    register(desk, command=desk.noting())
    (path,) = desk.store.root.glob("registrations/*.json")
    register(desk, command="false")
    (other,) = [entry["id"] for entry in desk.registrations()
                if entry["command"] == "false"]
    with monkeypatch.context() as patched:
        cannot_read(patched, path)
        assert desk.cli("on-event", "my-run", "--remove", other).returncode == 0
        assert kept(desk) == (0, True)
    shutil.rmtree(desk.rdir())

    assert desk.start().returncode == 0

    desk.append("plan_review.rejected")
    assert desk.deliver() == []
    assert callback_files(desk) == {}


@pytest.mark.parametrize("by", ["the process", "a refused registration"])
def test_the_run_file_outlives_a_registration_that_stays(desk, monkeypatch, by):
    seed(desk)
    run_gone = callbacks_register.run_gone

    def deleted_meanwhile(run):
        shutil.rmtree(desk.rdir(), ignore_errors=True)
        return run_gone(run)

    with monkeypatch.context() as patched:
        if by == "the process":
            register(desk)
            shutil.rmtree(desk.rdir())
        else:
            patched.setattr(callbacks_register, "run_gone", deleted_meanwhile)
        removals(desk, patched, lambda path: path.parent.name == "registrations")
        if by == "the process":
            Scheduler(desk.store).look()
        else:
            assert desk.cli("on-event", "my-run", "--exec", "true").returncode == 3
        assert kept(desk) == (1, True)

    Scheduler(desk.store).look()

    assert kept(desk) == (0, False)


# -- a delete beside a first registration, in either order --------------------

def register_now(desk: Desk) -> None:
    callbacks_register.register(desk.store, desk.run(), "true", os.environ)


def test_a_first_registration_made_before_the_directory_goes_does_not_outlive_it(
        desk, monkeypatch):
    seed(desk)
    stored = []
    while_the_run_goes(desk, monkeypatch, before=lambda: (
        register_now(desk), stored.append(kept(desk))))

    result = desk.cli("rm", "my-run", "--yes")

    assert (result.returncode, result.stderr) == (0, "")
    assert stored == [(1, True)]
    assert callback_files(desk) == {}


def test_a_first_registration_made_once_the_directory_is_gone_stores_nothing(
        desk, monkeypatch):
    seed(desk)
    refused = []

    def too_late():
        with pytest.raises(callbacks_store.RunGone):
            register_now(desk)
        refused.append(callback_files(desk))

    while_the_run_goes(desk, monkeypatch, after=too_late)

    result = desk.cli("rm", "my-run", "--yes")

    assert (result.returncode, result.stderr) == (0, "")
    assert refused == [{}]
    assert callback_files(desk) == {}


def gone(path: Path):
    return True if not path.exists() else None


def test_an_rm_that_waits_for_a_registration_under_way_leaves_nothing(
        desk, monkeypatch):
    """A real `rm` removes the directory while the registration is stored and
    not yet checked, and then waits for the registry lock."""
    seed(desk)
    run_gone = callbacks_register.run_gone
    child = []

    def while_an_rm_deletes(run):
        child.append(desk.spawn("rm", "my-run", "--yes"))
        wait_for_event(lambda: gone(desk.rdir()), what="the run directory gone")
        return run_gone(run)

    with desk.store.try_lock_process():  # the child starts no process
        with monkeypatch.context() as patched:
            patched.setattr(callbacks_register, "run_gone", while_an_rm_deletes)
            result = desk.cli("on-event", "my-run", "--exec", "true")
        stderr = child[0].communicate(timeout=30)[1]

    assert result.returncode == 3, result.stderr
    assert "no such run" in result.stderr
    assert child[0].returncode == 0, stderr
    assert callback_files(desk) == {}


@pytest.mark.parametrize("goes", ["before the lock is had", "before the file is written"])
def test_a_run_deleted_while_a_callback_is_registered_gets_none(desk, monkeypatch, goes):
    seed(desk)
    name = "registry" if goes == "before the lock is had" else "registrations"
    original = getattr(callbacks_store.Store, name)
    deleted = []

    def after_the_run_went(store, *args):
        if not deleted:
            deleted.append(True)
            child = desk.spawn("rm", "my-run", "--yes")
            child.communicate(timeout=30)
            assert child.returncode == 0
        return original(store, *args)

    with desk.store.try_lock_process():  # the child starts no process
        with monkeypatch.context() as patched:
            patched.setattr(callbacks_store.Store, name, after_the_run_went)
            result = desk.cli("on-event", "my-run", "--exec", "true")

    assert result.returncode == 3, result.stderr
    assert result.stdout == ""
    assert "no such run" in result.stderr
    assert callback_files(desk) == {}


def test_a_refused_registration_that_cannot_be_taken_out_is_left_to_the_process(
        desk, monkeypatch):
    seed(desk)
    run_gone = callbacks_register.run_gone

    def deleted_meanwhile(run):
        shutil.rmtree(desk.rdir())
        return run_gone(run)

    with monkeypatch.context() as patched:
        patched.setattr(callbacks_register, "run_gone", deleted_meanwhile)
        removals(desk, patched, lambda path: True)
        result = desk.cli("on-event", "my-run", "--exec", "true")

    assert result.returncode == 3, result.stderr
    assert "no such run" in result.stderr
    assert kept(desk) == (1, True)
    (registration,) = desk.store.root.glob("registrations/*.json")
    said_left(result, registration)
    assert len(desk.ensured) == 1

    Scheduler(desk.store).look()

    assert kept(desk) == (0, False)


@pytest.mark.parametrize("failing", [1, 2])
def test_an_rm_that_is_over_leaves_a_refused_registration_to_the_process(
        desk, monkeypatch, failing):
    """The `rm` ends before the registration writes a file, so nobody but the
    process comes after a registration that cannot take one out again."""
    seed(desk)
    registry = callbacks_store.Store.registry
    tried, deleted = [], []

    def fails(path):
        tried.append(path)
        return len(tried) == failing

    def after_the_rm(store):
        if not deleted:
            deleted.append(desk.spawn("rm", "my-run", "--yes"))
            assert deleted[0].communicate(timeout=30)[1] == ""
        return registry(store)

    with monkeypatch.context() as patched:
        patched.setattr(callbacks_store.Store, "registry", after_the_rm)
        removals(desk, patched, fails)
        result = desk.cli("on-event", "my-run", "--exec", "true")

    assert deleted[0].returncode == 0
    assert result.returncode == 3, result.stderr
    assert "no such run" in result.stderr
    said_left(result, tried[-1])
    assert tried[-1].exists()
    assert len(desk.ensured) == 1

    assert serve(desk.store) == 0
    assert callback_files(desk) == {}


def test_a_registration_that_cannot_be_stored_leaves_nothing_of_a_deleted_run(
        desk, monkeypatch):
    """The run file is stored, the registration is not, and the run is gone."""
    seed(desk)

    def cannot(reg, record):
        shutil.rmtree(desk.rdir())
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patched:
        patched.setattr(callbacks_store.Registry, "write_registration", cannot)
        removals(desk, patched, lambda path: True)
        result = desk.cli("on-event", "my-run", "--exec", "true")

    assert result.returncode == 1, result.stderr
    assert "No space left on device" in result.stderr
    said_left(result, desk.store._run_path(desk.run(), "json"))
    assert kept(desk) == (0, True)
    assert len(desk.ensured) == 1

    assert serve(desk.store) == 0
    assert callback_files(desk) == {}
