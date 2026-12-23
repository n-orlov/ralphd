"""PRD C.2: the hub's delete takes a run's registrations and run file with it,
after the run directory, and a delete is never taken back.

The hub's own server over a temp registry and an in-process docker, as in
`test_hub_delete`. No `ralphctl` command runs, so no background process could
remove a file in the endpoint's place.
"""

from __future__ import annotations

import os
import shutil
import types
from pathlib import Path

import pytest

from ralphd.cli import callbacks_process, callbacks_store
from ralphd.cli import main as cli_main
from ralphd.cli.callbacks_register import register
from ralphd.cli.callbacks_schedule import Scheduler
from ralphd.cli.callbacks_store import ENV_DIR, Run, Store


@pytest.fixture
def started(monkeypatch) -> list[Store]:
    """Stands for the start of the background process: the calls of it."""
    calls: list[Store] = []
    monkeypatch.setattr(callbacks_process, "start_process", calls.append)
    return calls


@pytest.fixture
def store(tmp_path, monkeypatch, started) -> Store:
    monkeypatch.setenv(ENV_DIR, str(tmp_path / "callbacks"))
    return Store(tmp_path / "callbacks")


def seed(hub, store: Store, run_id: str, state: str = "succeeded") -> Run:
    hub.seed(run_id, state=state)
    run = Run.at(hub.registry, run_id)
    register(store, run, "true", os.environ)
    return run


def kept(store: Store, run: Run) -> tuple[int, bool]:
    """How many registrations the run has and whether it has a run file."""
    return len(store.registrations(run)), store.run_file(run) is not None


@pytest.mark.parametrize("container", [False, True])
def test_delete_removes_the_runs_registrations_and_run_file(make_hub, store, container):
    hub = make_hub(container=container)
    gone = seed(hub, store, "hub-done")
    other = seed(hub, store, "hub-other")
    register(store, gone, "false", os.environ)
    assert kept(store, gone) == (2, True)

    code, body = hub.delete("hub-done")

    assert code == 200, body
    assert body == {"removed": "hub-done", "stoppedContainer": container}
    assert kept(store, gone) == (0, False)
    assert kept(store, other) == (1, True)


def test_a_refused_delete_keeps_them(make_hub, store):
    hub = make_hub()
    run = seed(hub, store, "hub-running", state="running")

    code, body = hub.delete("hub-running")

    assert code == 409, body
    assert kept(store, run) == (1, True)


def test_a_container_that_cannot_be_removed_keeps_them(make_hub, store):
    hub = make_hub(container=True)
    run = seed(hub, store, "hub-stuck")
    hub.fake.rm_error = "device or resource busy"

    code, body = hub.delete("hub-stuck")

    assert code == 500, body
    assert hub.run_dir("hub-stuck").exists()
    assert kept(store, run) == (1, True)


def test_they_stay_while_the_run_directory_could_not_be_removed(make_hub, store,
                                                               monkeypatch):
    hub = make_hub()
    run = seed(hub, store, "hub-left")
    rmtree = shutil.rmtree

    def keeps_the_run(path, *args, **kwargs):
        if Path(path).name != "hub-left" or Path(path).parent.name == "configs":
            rmtree(path, *args, **kwargs)

    monkeypatch.setattr(cli_main.shutil, "rmtree", keeps_the_run)

    code, body = hub.delete("hub-left")

    assert code == 200, body
    assert (hub.run_dir("hub-left") / "status.json").exists()
    assert kept(store, run) == (1, True)


def test_a_delete_of_a_run_without_callbacks_creates_no_callbacks_directory(
        make_hub, store):
    hub = make_hub()
    hub.seed("hub-plain", state="succeeded")

    code, body = hub.delete("hub-plain")

    assert code == 200, body
    assert not hub.run_dir("hub-plain").exists()
    assert not store.root.exists()


def around_the_removal(monkeypatch, run_id: str, *, before=None, after=None) -> None:
    """Call `before` and `after` around the removal of the run directory."""
    rmtree = shutil.rmtree

    def removes(path, *args, **kwargs):
        ours = Path(path).name == run_id and Path(path).parent.name != "configs"
        if ours and before:
            before()
        rmtree(path, *args, **kwargs)
        if ours and after:
            after()

    monkeypatch.setattr(cli_main.shutil, "rmtree", removes)


def test_a_first_registration_made_before_the_directory_goes_does_not_outlive_it(
        make_hub, store, monkeypatch):
    hub = make_hub()
    hub.seed("hub-early", state="succeeded")
    run = Run.at(hub.registry, "hub-early")
    stored = []
    around_the_removal(monkeypatch, "hub-early", before=lambda: (
        register(store, run, "true", os.environ), stored.append(kept(store, run))))

    code, body = hub.delete("hub-early")

    assert code == 200, body
    assert stored == [(1, True)]
    assert kept(store, run) == (0, False)


def test_a_first_registration_made_once_the_directory_is_gone_stores_nothing(
        make_hub, store, monkeypatch):
    hub = make_hub()
    hub.seed("hub-late", state="succeeded")
    run = Run.at(hub.registry, "hub-late")
    refused = []

    def too_late():
        with pytest.raises(callbacks_store.RunGone):
            register(store, run, "true", os.environ)
        refused.append(kept(store, run))

    around_the_removal(monkeypatch, "hub-late", after=too_late)

    code, body = hub.delete("hub-late")

    assert code == 200, body
    assert refused == [(0, False)]
    assert kept(store, run) == (0, False)


def said_left(said: str, run_id: str, path: Path) -> None:
    """The hub's log: the run is deleted, what is left, why, and who removes it."""
    assert f"{run_id} is deleted, but its callback registrations and run file" in said
    assert str(path) in said
    assert "the callback process removes what is left" in said


@pytest.mark.parametrize("container", [False, True])
def test_callbacks_that_cannot_be_removed_do_not_keep_the_run(
        make_hub, store, started, capsys, container):
    hub = make_hub(container=container)
    run = seed(hub, store, "hub-locked")
    lock = store.root / "registry.lock"
    lock.unlink()
    lock.mkdir()
    capsys.readouterr()

    code, body = hub.delete("hub-locked")

    assert (code, body) == (200, {"removed": "hub-locked", "stoppedContainer": container})
    said_left(capsys.readouterr().err, "hub-locked", lock)
    assert not hub.run_dir("hub-locked").exists()
    assert kept(store, run) == (1, True)
    assert len(started) == 1

    lock.rmdir()
    Scheduler(store).look()

    assert kept(store, run) == (0, False)


def test_one_look_of_the_process_removes_what_a_failed_removal_left(
        make_hub, store, monkeypatch, capsys):
    hub = make_hub()
    run = seed(hub, store, "hub-half")
    register(store, run, "false", os.environ)
    unlink = os.unlink
    tried = []

    def last_one_fails(path, *args, **kwargs):
        if str(path).startswith(str(store.root / "registrations" / "cb-")):
            tried.append(Path(path))
            if len(tried) == 2:
                raise OSError(5, "Input/output error", str(path))
        unlink(path, *args, **kwargs)

    capsys.readouterr()
    with monkeypatch.context() as patched:
        patched.setattr(callbacks_store.os, "unlink", last_one_fails)
        code, body = hub.delete("hub-half")

    assert code == 200, body
    said = capsys.readouterr().err
    said_left(said, "hub-half", tried[-1])
    assert f"({tried[-1]}: Input/output error)" in said
    assert not hub.run_dir("hub-half").exists()
    assert kept(store, run) == (1, True), "the run file goes after the last one"

    Scheduler(store).look()

    assert kept(store, run) == (0, False)


def test_the_process_stays_until_what_a_delete_left_is_gone(
        make_hub, store, started, monkeypatch, capsys):
    """A run file that no registration leads to, which neither the hub nor the
    first look of the process can remove."""
    hub = make_hub()
    hub.seed("hub-orphan", state="succeeded")
    run = Run.at(hub.registry, "hub-orphan")
    with store.registry() as reg:
        reg.write_run(run, {"launches": []})
    path = store._run_path(run, "json")
    unlink = os.unlink
    tried = []

    def twice_not(removed, *args, **kwargs):
        if str(removed) == str(path):
            tried.append(path)
            if len(tried) <= 2:
                raise OSError(5, "Input/output error", str(path))
        unlink(removed, *args, **kwargs)

    monkeypatch.setattr(callbacks_store.os, "unlink", twice_not)
    capsys.readouterr()

    code, body = hub.delete("hub-orphan")

    assert code == 200, body
    said_left(capsys.readouterr().err, "hub-orphan", path)
    assert len(started) == 1 and len(tried) == 1

    with store.try_lock_process() as lock:
        assert callbacks_process.serve(
            store, lock, Scheduler(store),
            types.SimpleNamespace(follow=lambda registrations, idle: None),
            poll=0) == 0

    assert len(tried) == 3
    assert not path.exists()
