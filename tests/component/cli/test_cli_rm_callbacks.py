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
import shlex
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
                                "stateDir": elsewhere.state_dir, "run": "my-run",
                                "start": Position().to_json()})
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
    assert f"Remove {registration} and start again" in result.stderr
    assert not desk.calls("run")
    assert not desk.rdir().exists() and not desk.cdir().exists()
    assert not (desk.registry / "control" / "my-run").exists()
    assert callback_files(desk) == before

    assert desk.start().returncode == 0
    assert callback_files(desk) == {}


def image_to_build(desk, tmp_path: Path, recipe: str) -> tuple:
    """No image is cached: the `start` options of a run that has to build its
    job image, a base of its own first with `recipe`."""
    desk.mark("uncached")
    if recipe == "base image":
        return ("--base-image", "example.invalid/base:1")
    if recipe == "dockerfile":
        context = tmp_path / "recipe"
        context.mkdir()
        (context / "Dockerfile").write_text("FROM example.invalid/base:1\n")
        return ("--dockerfile", str(context / "Dockerfile"))
    return ()


@pytest.mark.parametrize("build", ["true", "exit 37"])
@pytest.mark.parametrize("recipe", ["own image", "base image", "dockerfile"])
def test_a_start_that_is_refused_looks_at_no_image_and_builds_none(
        desk, monkeypatch, tmp_path, recipe, build):
    """The same refusal whether the image would have built or not."""
    seed(desk)
    register(desk)
    shutil.rmtree(desk.rdir())
    (registration,) = desk.store.root.glob("registrations/*.json")
    more = image_to_build(desk, tmp_path, recipe)
    desk.hook("on-build", build)

    with monkeypatch.context() as patched:
        removals(desk, patched, lambda path: True)
        result = desk.start(more=more)

    assert result.returncode == 1
    assert "callbacks left from a deleted run my-run cannot be removed" in result.stderr
    assert f"Remove {registration} and start again" in result.stderr
    assert not desk.calls("image") and not desk.calls("build")
    assert not desk.calls("run")
    assert not desk.rdir().exists() and not desk.cdir().exists()
    assert not (desk.registry / "control" / "my-run").exists()


def test_a_start_for_a_run_that_is_there_removes_nothing(desk, tmp_path):
    seed(desk)
    register(desk)
    before = callback_files(desk)

    result = desk.start(more=image_to_build(desk, tmp_path, "own image"))

    assert result.returncode == 2 and "run my-run already exists" in result.stderr
    assert not desk.calls("build")
    assert callback_files(desk) == before


@pytest.mark.parametrize("recipe", ["own image", "base image", "dockerfile"])
def test_what_was_left_is_gone_before_an_image_is_built(desk, tmp_path, recipe):
    """Also for a `start` whose build then fails."""
    seed(desk)
    register(desk)
    shutil.rmtree(desk.rdir())
    more = image_to_build(desk, tmp_path, recipe)
    left = shlex.quote(str(desk.store.root))
    seen = shlex.quote(str(desk.dir / "left-at-build"))
    desk.hook("on-build", f"ls {left}/registrations {left}/runs > {seen}; exit 37")

    result = desk.start(more=more)

    assert result.returncode == 1 and "build failed (exit 37)" in result.stderr
    assert ".json" not in (desk.dir / "left-at-build").read_text()
    assert callback_files(desk) == {}
    assert not desk.rdir().exists() and not desk.cdir().exists()


@pytest.mark.parametrize("recipe", ["own image", "base image", "dockerfile"])
def test_an_unused_id_builds_its_image_and_starts(desk, tmp_path, recipe):
    seed(desk, "other-run")
    register(desk, "other-run")
    before = callback_files(desk)

    result = desk.start(more=image_to_build(desk, tmp_path, recipe))

    assert result.returncode == 0, result.stderr
    assert len(desk.calls("build")) == (2 if recipe == "dockerfile" else 1)
    assert len(desk.calls("run")) == 1
    assert callback_files(desk) == before


def run_file_that_stays(desk, monkeypatch) -> Path:
    path = desk.store._run_path(desk.run(), "json")
    removals(desk, monkeypatch, lambda removed: removed == path)
    return path


def registrations_that_cannot_be_listed(desk, monkeypatch) -> Path:
    path = desk.store.root / "registrations"
    cannot_list(monkeypatch, path)
    return path


def a_registration_that_cannot_be_read(desk, monkeypatch) -> Path:
    (path,) = desk.store.root.glob("registrations/*.json")
    cannot_read(monkeypatch, path)
    return path


def a_run_file_of_a_newer_ralphctl(desk, monkeypatch) -> Path:
    path = desk.store._run_path(desk.run(), "json")
    path.write_text(json.dumps({**json.loads(path.read_text()), "schema": 2}))
    return path


def a_registry_lock_that_cannot_be_opened(desk, monkeypatch) -> Path:
    return lock_unusable(desk)


def a_lock_that_is_refused_without_a_path(desk, monkeypatch) -> Path:
    def refused(store):
        raise OSError(37, "No locks available")

    monkeypatch.setattr(callbacks_store.Store, "registry", refused)
    return desk.store._run_path(desk.run(), "json")


@pytest.mark.parametrize("in_the_way", [
    run_file_that_stays, registrations_that_cannot_be_listed,
    a_registration_that_cannot_be_read, a_run_file_of_a_newer_ralphctl,
    a_registry_lock_that_cannot_be_opened, a_lock_that_is_refused_without_a_path])
def test_a_start_that_is_refused_names_the_path_to_remove(
        desk, monkeypatch, in_the_way):
    """And once that is removed, the run starts."""
    seed(desk)
    register(desk, command=desk.noting())
    shutil.rmtree(desk.rdir())
    with monkeypatch.context() as patched:
        path = in_the_way(desk, patched)
        result = desk.start()

    assert result.returncode == 1
    assert "callbacks left from a deleted run my-run cannot be removed" in result.stderr
    assert f"Remove {path}" in result.stderr
    others = "(it holds the callbacks of other runs too)" in result.stderr
    assert others is (path.name == "registrations")
    assert not desk.calls("run")
    assert not desk.rdir().exists() and not desk.cdir().exists()
    assert not (desk.registry / "control" / "my-run").exists()

    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()
    assert desk.start().returncode == 0
    desk.append("plan_review.rejected")
    assert desk.deliver() == []


@pytest.mark.parametrize("chosen", [True, False])
def test_a_registration_that_cannot_be_read_stops_only_a_start_with_a_chosen_id(
        desk, monkeypatch, chosen):
    """It can be the old run's, and be read again later."""
    seed(desk)
    register(desk)
    shutil.rmtree(desk.rdir())
    (path,) = desk.store.root.glob("registrations/*.json")
    read = Path.read_bytes

    def reads(self):
        if self == path:
            raise OSError(5, "Input/output error", str(self))
        return read(self)

    with monkeypatch.context() as patched:
        patched.setattr(Path, "read_bytes", reads)
        result = desk.cli("--json", "start", "--prd", str(desk.prd), "--llm", "none",
                          *(("--run-id", "my-run") if chosen else ()))

    if chosen:
        assert result.returncode == 1 and str(path) in result.stderr
        assert not desk.calls("run") and not desk.rdir().exists()
    else:
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["runId"] != "my-run"
    assert path.exists()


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


@pytest.mark.parametrize("chosen", [True, False])
def test_a_start_that_cannot_look_at_the_run_file_goes_on(desk, monkeypatch, chosen):
    """Neither the run file nor the registrations can be looked at, so nothing
    tells whether the id has callbacks."""
    seed(desk)
    register(desk)
    shutil.rmtree(desk.rdir())
    before = callback_files(desk)
    with monkeypatch.context() as patched:
        cannot_list(patched, desk.store.root / "registrations")
        cannot_look_up(patched, desk.store.root / "runs")
        result = desk.cli("--json", "start", "--prd", str(desk.prd), "--llm", "none",
                          *(("--run-id", "my-run") if chosen else ()))

    assert (result.returncode, result.stderr) == (0, "rubric: engine default\n")
    assert (json.loads(result.stdout)["runId"] == "my-run") is chosen
    assert callback_files(desk) == before


def test_a_used_id_is_not_started_while_its_callbacks_cannot_be_listed(
        desk, monkeypatch):
    seed(desk)
    register(desk, command=desk.noting())
    shutil.rmtree(desk.rdir())
    before = callback_files(desk)
    with monkeypatch.context() as patched:
        cannot_list(patched, desk.store.root / "registrations")
        result = desk.start()

    assert result.returncode == 1 and "Permission denied" in result.stderr
    assert not desk.calls("run") and not desk.rdir().exists()
    assert callback_files(desk) == before

    assert desk.start().returncode == 0
    desk.append("plan_review.rejected")
    assert desk.deliver() == []
    assert callback_files(desk) == {}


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
        assert desk.start().returncode == 1
        assert not desk.calls("run")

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


@contextlib.contextmanager
def closed(path: Path):
    """No access to `path` by its mode. As root it does nothing."""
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


def said(result) -> tuple[int, dict, str]:
    """What a `start` says, without the time it was started at."""
    printed = json.loads(result.stdout)
    assert printed.pop("startedAt")
    return result.returncode, printed, result.stderr


@contextlib.contextmanager
def registrations_unlisted(desk, monkeypatch):
    with monkeypatch.context() as patched:
        cannot_list(patched, desk.store.root / "registrations")
        yield


@contextlib.contextmanager
def directory_of_mode_000(desk, monkeypatch):
    """By its mode, and by refusals that hold for root too."""
    with closed(desk.store.root), monkeypatch.context() as patched:
        cannot_look_up(patched, desk.store.root)
        cannot_list(patched, desk.store.root / "registrations")
        yield


@pytest.mark.parametrize("unread", [registrations_unlisted, directory_of_mode_000])
def test_a_start_of_an_unused_id_says_what_it_says_without_callbacks(
        desk, monkeypatch, unread):
    port = ("--port", "8123")
    without = desk.start(more=port)
    assert not desk.store.root.exists()
    for directory in (desk.rdir(), desk.cdir(), desk.registry / "control" / "my-run"):
        shutil.rmtree(directory)
    another_run_has_a_callback(desk)
    before = callback_files(desk)

    with unread(desk, monkeypatch):
        result = desk.start(more=port)

    assert said(result) == said(without)
    assert callback_files(desk) == before


def noted_at_the_registration(desk) -> None:
    seed(desk)
    register(desk, command=desk.noting())
    assert desk.registrations()[0]["start"]["first"]


def noted_by_a_call(desk) -> None:
    """Registered before the record had a line: the call that was made noted it."""
    assert desk.start(desk.noting()).returncode == 0
    assert desk.registrations()[0]["start"]["first"] is None
    desk.append("state", state="running")
    desk.append("plan_review.rejected")
    assert desk.deliver() == [("plan_rejected", "peer_plan_review")]


@pytest.mark.parametrize("noted", [noted_at_the_registration, noted_by_a_call])
def test_a_callback_with_a_noted_first_line_is_removed_and_not_called(
        desk, monkeypatch, noted):
    noted(desk)
    called = desk.deliver()
    shutil.rmtree(desk.rdir())
    with directory_of_mode_000(desk, monkeypatch):
        result = desk.start()

    assert (result.returncode, result.stderr) == (0, "rubric: engine default\n")
    assert len(desk.registrations()) == 1, "it survives the start"
    desk.append("plan_review.rejected")
    desk.append("state", state="succeeded")
    assert desk.deliver() == called
    assert callback_files(desk) == {}


def an_open_park(desk) -> None:
    seed(desk, state="running")
    desk.append("input.parked", kind="secret")
    register(desk, command=desk.noting())
    assert desk.registrations()[0]["park"]


def an_ending_in_the_run_file(desk) -> None:
    seed(desk, state="running")
    register(desk, command=desk.noting())
    assert desk.watch() == "container_died"


def an_ending_found_during_the_new_run(desk) -> None:
    seed(desk, state="running")
    register(desk, command=desk.noting())


@pytest.mark.parametrize("waiting", [
    an_open_park, an_ending_in_the_run_file, an_ending_found_during_the_new_run])
def test_what_waited_for_a_deleted_run_is_not_called_before_the_new_first_line(
        desk, monkeypatch, waiting):
    """The delete cannot remove the registration, and the new run's record has
    no line yet."""
    waiting(desk)
    with monkeypatch.context() as patched:
        removals(desk, patched, lambda path: path.parent.name == "registrations")
        assert desk.cli("rm", "my-run", "--yes").returncode == 0
    with directory_of_mode_000(desk, monkeypatch):
        assert desk.start().returncode == 0
    assert desk.watch() == "container_died", "of the container it knows"

    record = desk.rdir() / "events.jsonl"
    assert not record.exists()
    assert desk.deliver() == []
    record.write_text('{"id": 1, "ty')
    assert desk.deliver() == []
    assert len(desk.registrations()) == 1

    record.unlink()
    desk.append("plan_review.rejected")
    assert desk.deliver() == []
    assert callback_files(desk) == {}


def test_a_callback_that_nothing_tells_from_the_new_runs_can_be_removed(
        desk, monkeypatch):
    """The stated limit: no first line of the old record was noted."""
    assert desk.start(desk.noting()).returncode == 0
    [left] = desk.registrations()
    shutil.rmtree(desk.rdir())
    with directory_of_mode_000(desk, monkeypatch):
        assert desk.start().returncode == 0
    desk.append("state", state="running")

    listed = json.loads(desk.cli("--json", "on-event", "my-run").stdout)
    assert left["id"] in json.dumps(listed)
    assert desk.cli("on-event", "my-run", "--remove", left["id"]).returncode == 0

    desk.append("plan_review.rejected")
    assert desk.deliver() == []
    assert callback_files(desk) == {}
    assert desk.rdir().exists()


def test_the_first_launch_of_a_used_id_is_the_new_runs(desk, monkeypatch):
    """The run file of the old one can be read only once the start is past the
    look for what was left, and a registration of it cannot be read."""
    assert desk.start(desk.noting()).returncode == 0
    shutil.rmtree(desk.rdir())
    [old] = desk.launches()
    (path,) = desk.store.root.glob("registrations/*.json")
    monkeypatch.setattr(callbacks_register, "forget_previous", lambda *args: None)
    with monkeypatch.context() as patched:
        cannot_read(patched, path)
        assert desk.start(desk.noting("new-calls")).returncode == 0

    [launch] = desk.launches()
    assert launch["id"] != old["id"]


# -- no identity of a run ------------------------------------------------------

def test_a_registration_does_not_need_the_control_token(desk, monkeypatch):
    """The right to read the run directory is enough, also while the record is
    empty and there is no `host.json`."""
    assert desk.start().returncode == 0
    (desk.rdir() / "host.json").unlink()
    token = desk.registry / "control" / "my-run" / ".control-token"
    with closed(token), monkeypatch.context() as patched:
        cannot_read(patched, token)
        register(desk, command=desk.noting())
        desk.append("plan_review.rejected")
        assert desk.deliver() == [("plan_rejected", "peer_plan_review")]


def test_neither_a_registration_nor_host_json_identifies_the_run(desk):
    assert desk.start(desk.noting()).returncode == 0
    desk.mark("exited")
    for command in ("start", "resume"):
        if command == "resume":
            assert desk.cli("resume", "my-run").returncode == 0
        [registration] = desk.registrations()
        assert set(registration) == {"schema", "id", "command", "stateDir", "run",
                                     "createdAt", "env", "start", "park"}
        host = json.loads((desk.rdir() / "host.json").read_text())
        assert "incarnation" not in host and "recordOffset" in host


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


# -- a registration that is skipped keeps the run file ------------------------

def rewrite(desk: Desk, change, run: Run | None = None) -> Path:
    """Put `change` of what the newest registration of `run` holds in its place."""
    run = run or desk.run()
    newest = max(desk.store.registrations(run), key=lambda record: record["createdAt"])
    path = desk.store.root / "registrations" / f"{newest['id']}.json"
    path.write_text(change(json.loads(path.read_text())))
    return path


def newer(record: dict) -> str:
    return json.dumps({**record, "schema": 2})


SKIPPED = {
    "newer": newer,
    "newer that names no run": lambda record: json.dumps({"schema": 7}),
    "newer that names half a run": lambda record: json.dumps(
        {"schema": 2, "stateDir": record["stateDir"]}),
    "newer that names an empty run": lambda record: json.dumps(
        {**record, "schema": 3, "run": ""}),
    "newer whose run is no text": lambda record: json.dumps(
        {**record, "schema": 2, "run": 7}),
    "newer that names the id under another state directory": lambda record: json.dumps(
        {**record, "schema": 2, "stateDir": record["stateDir"] + "/elsewhere"}),
    "damaged": lambda record: "not json",
    "without a schema": lambda record: json.dumps({**record, "schema": None}),
    "of this schema that names no run": lambda record: json.dumps({"schema": 1}),
    "of this schema that names an empty run": lambda record: json.dumps(
        {"schema": 1, "stateDir": record["stateDir"], "run": ""}),
    "of this schema that names only the id": lambda record: json.dumps(
        {"schema": 1, "run": record["run"]}),
}


@pytest.mark.parametrize("change", SKIPPED.values(), ids=SKIPPED.keys())
def test_rm_keeps_the_run_file_while_a_registration_it_skips_is_left(desk, change):
    """And the look after that file is gone removes the run file."""
    seed(desk)
    register(desk)
    register(desk, command="false")
    path = rewrite(desk, change)
    content = path.read_bytes()
    marker = desk.store.run_file_path(desk.run())
    desk.mark("exited")

    result = desk.cli("rm", "my-run", "--yes", "--force")

    assert result.returncode == 0, result.stderr
    said_left(result, path)
    assert not desk.rdir().exists()
    assert desk.store.registrations(desk.run()) == []
    assert marker.is_file()
    Scheduler(desk.store).look()
    assert marker.is_file()
    assert path.read_bytes() == content
    if b'"schema": 1' not in content:
        # one of this schema is read as any other
        log = (desk.store.root / "log").read_text()
        assert f"registrations/{path.name} " in log

    path.unlink()
    Scheduler(desk.store).look()

    assert callback_files(desk) == {}


@pytest.mark.parametrize("by_id", [True, False])
def test_removing_the_registrations_keeps_the_run_file_of_a_newer_one(desk, by_id):
    seed(desk)
    register(desk)
    register(desk, command="false")
    path = rewrite(desk, newer)
    content = path.read_bytes()
    (mine,) = desk.store.registrations(desk.run())

    result = desk.cli("on-event", "my-run", "--remove",
                      *((mine["id"],) if by_id else ()))

    assert result.returncode == 0, result.stderr
    assert kept(desk) == (0, True)
    assert path.read_bytes() == content

    # once it is gone, the next removal of the last one takes the run file
    path.unlink()
    register(desk)
    (mine,) = desk.store.registrations(desk.run())
    assert desk.cli("on-event", "my-run", "--remove", mine["id"]).returncode == 0
    assert callback_files(desk) == {}


def test_a_newer_registration_under_another_kind_of_name_keeps_the_run_file(desk):
    """A newer ralphctl may name its files as this one does not."""
    seed(desk)
    register(desk)
    register(desk, command="false")
    path = rewrite(desk, newer)
    path = path.rename(path.with_name("registration-0123456789abcdef.json"))
    content = path.read_bytes()

    result = desk.cli("rm", "my-run", "--yes")

    assert result.returncode == 0, result.stderr
    said_left(result, path)
    assert desk.store.run_file_path(desk.run()).is_file()
    assert path.read_bytes() == content
    assert f"registrations/{path.name} has schema 2" in (
        desk.store.root / "log").read_text()

    path.unlink()
    Scheduler(desk.store).look()
    assert callback_files(desk) == {}


def test_the_process_keeps_the_run_file_of_a_newer_registration(desk):
    """The directory went without `rm`, so the process cleans up."""
    seed(desk)
    register(desk)
    register(desk, command="false")
    path = rewrite(desk, newer)
    content = path.read_bytes()
    shutil.rmtree(desk.rdir())

    Scheduler(desk.store).look()

    assert kept(desk) == (0, True)
    assert path.read_bytes() == content
    assert f"registrations/{path.name} has schema 2" in (
        desk.store.root / "log").read_text()

    path.unlink()
    Scheduler(desk.store).look()
    assert callback_files(desk) == {}


@pytest.mark.parametrize("change", [
    newer,
    lambda record: json.dumps({"schema": 2, "run": record["run"]}),
    lambda record: json.dumps({**record, "schema": None}),
], ids=["newer", "newer that names only the id", "without a schema"])
def test_a_skipped_registration_of_another_run_keeps_no_run_file(desk, change):
    seed(desk)
    seed(desk, "other-run")
    register(desk)
    register(desk, "other-run")
    path = rewrite(desk, change, desk.run("other-run"))
    content = path.read_bytes()

    result = desk.cli("rm", "my-run", "--yes")

    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert not desk.store.run_file_path(desk.run()).exists()
    assert desk.store.run_file_path(desk.run("other-run")).is_file()
    assert path.read_bytes() == content


def without(key: str):
    return lambda record: {name: value for name, value in record.items() if name != key}


# of this schema and naming the run, but passed over by listing or by delivery
DAMAGED = {
    "command is no text": lambda record: {**record, "command": 42},
    "without an id": without("id"),
    "id of another file": lambda record: {**record, "id": "cb-00000000"},
    "without a start": without("start"),
    "start offset is no number": lambda record: {
        **record, "start": {**record["start"], "offset": "0"}},
    "start without endings": lambda record: {
        **record, "start": {"offset": 0, "line": None, "first": None}},
    "park is no object": lambda record: {**record, "park": "open"},
    "park without a time": lambda record: {
        **record, "park": {"id": "ev-1", "reason": None}},
    "state directory is no text": lambda record: {**record, "stateDir": None},
    "state directory is no path": lambda record: {
        **record, "stateDir": record["stateDir"] + "\0"},
    "state directory cannot be encoded": lambda record: {
        **record, "stateDir": "\ud800"},
    "command cannot be encoded": lambda record: {**record, "command": "\ud800"},
    "start offset is past any file": lambda record: {
        **record, "start": {**record["start"], "offset": 10**30}},
    "park time is no time": lambda record: {
        **record, "park": {"id": "ev-1", "time": "yesterday", "reason": None}},
    "park time has no zone": lambda record: {
        **record, "park": {"id": "ev-1", "time": "2026-01-01T00:00:00", "reason": None}},
}


@pytest.mark.parametrize("damage", ["park time is no time", "park time has no zone"])
def test_a_park_with_no_usable_time_does_not_stop_a_look(desk, damage):
    """Of a run that goes on, so that the park would be all that waits."""
    seed(desk, state="running")
    register(desk)
    rewrite(desk, lambda record: json.dumps(DAMAGED[damage](record)))
    started = []

    look = Scheduler(desk.store, start=started.append).look()

    assert (started, look.live) == ([], True)
    assert "cannot be read: ValueError" in (desk.store.root / "log").read_text()


def clean_up(desk: Desk, cleanup: str) -> None:
    """One of the three removals of the callbacks of `my-run`."""
    if cleanup == "the process":
        shutil.rmtree(desk.rdir())
        Scheduler(desk.store).look()
        return
    argv = ("rm", "my-run", "--yes") if cleanup == "rm" else (
        "on-event", "my-run", "--remove")
    result = desk.cli(*argv)
    assert result.returncode == 0, result.stderr


def in_another_state_directory(desk: Desk, tmp_path: Path, change=dict) -> Path:
    """Move one of the run's two registrations to a run of the same id there."""
    (tmp_path / "elsewhere" / "runs" / "my-run").mkdir(parents=True)
    seed(desk)
    register(desk)
    register(desk, command="false")
    return rewrite(desk, lambda record: json.dumps(
        change({**record, "stateDir": str(tmp_path / "elsewhere")})))


@pytest.mark.parametrize("cleanup", ["rm", "--remove", "the process"])
@pytest.mark.parametrize("damage", DAMAGED.values(), ids=DAMAGED.keys())
def test_a_damaged_registration_of_the_id_elsewhere_keeps_the_run_file(
        desk, tmp_path, damage, cleanup):
    path = in_another_state_directory(desk, tmp_path, damage)
    content = path.read_bytes()
    marker = desk.store.run_file_path(desk.run())

    clean_up(desk, cleanup)

    assert desk.store.registrations(desk.run()) == []
    assert marker.is_file()
    assert path.read_bytes() == content

    path.unlink()
    Scheduler(desk.store).look()
    if cleanup == "--remove":  # the run is there: its next removal takes it
        clean_up(desk, cleanup)
    assert not marker.exists()


@pytest.mark.parametrize("cleanup", ["rm", "--remove", "the process"])
@pytest.mark.parametrize("park", [
    None, {"id": "ev-1", "time": "2026-01-01T00:00:00Z", "reason": None},
], ids=["no park", "with a park"])
def test_a_usable_registration_of_the_id_elsewhere_keeps_no_run_file(
        desk, tmp_path, park, cleanup):
    path = in_another_state_directory(
        desk, tmp_path, lambda record: {**record, "park": park})
    content = path.read_bytes()

    clean_up(desk, cleanup)

    assert not desk.store.run_file_path(desk.run()).exists()
    assert path.read_bytes() == content


NEWER_NAMES = ("cb-ffffffff.json", "registration-next.json")


@pytest.mark.parametrize("cleanup", ["rm", "--remove", "the process"])
@pytest.mark.parametrize("held_by", ["a damaged one", "one not read", "a newer one", "nothing"])
def test_a_removal_names_every_newer_file_whatever_holds_the_run_file(
        desk, monkeypatch, held_by, cleanup):
    """Also those that come after the one that holds it, those of another run
    and a newer run file."""
    seed(desk)
    register(desk)
    registrations = desk.store.root / "registrations"
    first = registrations / "cb-00000000.json"
    if held_by == "a damaged one":
        first.write_text(json.dumps({"schema": 1, "run": "my-run"}))
    elif held_by == "a newer one":
        first.write_text(json.dumps({"schema": 2, "run": "my-run"}))
    elif held_by == "one not read":
        first.write_text(json.dumps({"schema": 1, "run": "other-run"}))
        cannot_read(monkeypatch, first)
    newer_files = {registrations / name: json.dumps({"schema": 2, "run": run})
                   for name, run in zip(NEWER_NAMES, ("other-run", "another-run"),
                                        strict=True)}
    marker = desk.store.run_file_path(desk.run())
    if held_by != "nothing":
        newer_files[marker] = newer(json.loads(marker.read_text()))
    for path, content in newer_files.items():
        path.write_text(content)

    clean_up(desk, cleanup)

    assert desk.store.registrations(desk.run()) == []
    assert marker.exists() == (held_by != "nothing")
    log = (desk.store.root / "log").read_text()
    for path, content in newer_files.items():
        assert path.read_text() == content
        assert f"{path.relative_to(desk.store.root)} has schema 2" in log


def test_a_removal_of_one_of_two_names_a_newer_file_of_another_kind_of_name(desk):
    seed(desk)
    register(desk)
    register(desk, command="false")
    other = desk.store.root / "registrations" / NEWER_NAMES[1]
    other.write_text(json.dumps({"schema": 2, "run": "my-run"}))
    mine, left = desk.store.registrations(desk.run())

    assert desk.cli("on-event", "my-run", "--remove", mine["id"]).returncode == 0

    assert desk.store.registrations(desk.run()) == [left]
    assert f"registrations/{other.name} has schema 2" in (
        desk.store.root / "log").read_text()


@pytest.mark.parametrize("schema", [1, 2])
def test_a_file_of_another_kind_of_name_is_no_registration(desk, monkeypatch, schema):
    """However usable what it holds is; nor is it a registration not read."""
    seed(desk)
    register(desk)
    (mine,) = desk.store.registrations()
    other = desk.store.root / "registrations" / NEWER_NAMES[1]
    other.write_text(json.dumps({**mine, "id": other.stem, "schema": schema}))

    assert desk.store.registrations() == [mine]
    cannot_read(monkeypatch, other)
    unread = []
    assert desk.store.registrations(unread=unread) == [mine]
    assert unread == []


def a_file_not_read(path: Path, monkeypatch) -> None:
    cannot_read(monkeypatch, path)


def a_newer_file(path: Path, monkeypatch) -> None:
    path.write_text(newer(json.loads(path.read_text())))


def a_damaged_file(path: Path, monkeypatch) -> None:
    path.write_text(json.dumps(without("start")(json.loads(path.read_text()))))


@pytest.mark.parametrize("directory_gone", [False, True])
@pytest.mark.parametrize("held_by", [a_file_not_read, a_newer_file, a_damaged_file])
def test_a_repeated_removal_takes_the_run_file_that_nothing_holds_any_more(
        desk, tmp_path, monkeypatch, held_by, directory_gone):
    """The registration that held it turns out to be another state directory's."""
    path = in_another_state_directory(desk, tmp_path)
    content = path.read_bytes()
    marker = desk.store.run_file_path(desk.run())
    (mine,) = desk.store.registrations(desk.run())
    if directory_gone:
        shutil.rmtree(desk.rdir())
    remove = ("--json", "on-event", "my-run", "--remove")
    with monkeypatch.context() as broken:
        held_by(path, broken)
        first = desk.cli(*remove)
        again = desk.cli(*remove)
        assert (first.returncode, again.returncode) == (0, 0), first.stderr + again.stderr
        assert json.loads(first.stdout) == {"removed": [mine["id"]]}
        assert json.loads(again.stdout) == {"removed": []}
        assert marker.is_file()
    path.write_bytes(content)

    result = desk.cli(*remove)

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"removed": []}
    assert callback_files(desk) == {path: content}


def test_a_repeated_removal_takes_the_run_file_that_the_first_could_not(
        desk, monkeypatch):
    seed(desk)
    register(desk)
    with monkeypatch.context() as broken:
        def refuse(self, run):
            raise PermissionError(13, "Permission denied")
        broken.setattr(callbacks_store.Registry, "remove_run", refuse)
        assert desk.cli("on-event", "my-run", "--remove").returncode == 1
        assert kept(desk) == (0, True)

    result = desk.cli("on-event", "my-run", "--remove")

    assert result.returncode == 0, result.stderr
    assert callback_files(desk) == {}


@pytest.mark.parametrize("commands", [(), ("false",)])
def test_a_start_is_refused_for_a_newer_registration_of_the_deleted_run(desk, commands):
    seed(desk)
    register(desk)
    path = rewrite(desk, newer)
    content = path.read_bytes()
    assert desk.cli("rm", "my-run", "--yes").returncode == 0

    result = desk.start(*commands)

    assert result.returncode == 1
    assert f"Remove {path} and start again" in result.stderr
    assert not desk.calls("run")
    assert not desk.rdir().exists() and not desk.cdir().exists()
    assert path.read_bytes() == content
    assert desk.store.run_file_path(desk.run()).is_file()

    path.unlink()
    assert desk.start().returncode == 0
    assert callback_files(desk) == {}
