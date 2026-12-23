"""PRD C.2: the hub's delete takes a run's registrations and run file with it.

The hub's own server over a temp registry and an in-process docker, as in
`test_hub_delete`. No `ralphctl` command runs, so no background process could
remove a file in the endpoint's place.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from ralphd.cli import callbacks_store
from ralphd.cli import main as cli_main
from ralphd.cli.callbacks_register import register
from ralphd.cli.callbacks_store import ENV_DIR, Run, Store


@pytest.fixture
def store(tmp_path, monkeypatch) -> Store:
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


@pytest.mark.parametrize("container", [False, True])
def test_a_run_whose_callbacks_cannot_be_removed_is_not_deleted(
        make_hub, store, container):
    hub = make_hub(container=container)
    run = seed(hub, store, "hub-locked")
    lock = store.root / "registry.lock"
    lock.unlink()
    lock.mkdir()

    code, body = hub.delete("hub-locked")

    assert code == 500, body
    assert body["error"] == ("could not remove hub-locked with its callbacks "
                             f"({lock}: Is a directory) — hub-locked was not deleted")
    assert hub.run_dir("hub-locked").exists()
    assert kept(store, run) == (1, True)

    # once it is repaired, the same request takes both
    lock.rmdir()
    code, body = hub.delete("hub-locked")
    assert (code, body) == (200, {"removed": "hub-locked", "stoppedContainer": container})
    assert not hub.run_dir("hub-locked").exists()
    assert kept(store, run) == (0, False)


def test_a_removal_that_fails_once_the_run_is_gone_brings_both_back(
        make_hub, store, monkeypatch):
    hub = make_hub()
    run = seed(hub, store, "hub-half")
    register(store, run, "false", os.environ)
    unlink = os.unlink
    there = []

    def last_one_fails(path, *args, **kwargs):
        if str(path).startswith(str(store.root / "registrations" / "cb-")):
            there.append(hub.run_dir("hub-half").exists())
            if len(there) == 2:
                raise OSError(5, "Input/output error", str(path))
        unlink(path, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(callbacks_store.os, "unlink", last_one_fails)
        code, body = hub.delete("hub-half")

    assert there == [False, False]
    assert code == 500, body
    assert body["error"].endswith("Input/output error) — hub-half was not deleted")
    assert (hub.run_dir("hub-half") / "status.json").exists()
    assert kept(store, run) == (2, True)

    code, body = hub.delete("hub-half")
    assert code == 200, body
    assert not hub.run_dir("hub-half").exists()
    assert kept(store, run) == (0, False)
