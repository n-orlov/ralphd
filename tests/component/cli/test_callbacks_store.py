"""PRD C.3: the callbacks directory, its files and its locks.

The store of `ralphd.cli.callbacks_store` over a temporary `RALPHD_CALLBACKS_DIR`.
Who must be another process is one: a lock holder that stays until its stdin
closes, or until this test kills it by its own pid.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import threading
import unicodedata
from pathlib import Path

import pytest

from ralphd.cli import callbacks_store
from ralphd.cli.callbacks_store import NewerSchema, Run, Store, StoreError
from tests.conftest import with_ralphd_importable
from tests.event_wait import settle, wait_bound

COMMAND = "my-chat send session-7 -"
REG_ID = "cb-0123abcd"


@pytest.fixture
def root(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "state" / "callbacks"
    monkeypatch.setenv("RALPHD_CALLBACKS_DIR", str(path))
    return path


@pytest.fixture
def run(tmp_path) -> Run:
    (tmp_path / "registry").mkdir()
    return Run.at(tmp_path / "registry", "my-run")


def registration(run: Run, registration_id: str = REG_ID, **extra) -> dict:
    return {"id": registration_id, "command": COMMAND, "stateDir": run.state_dir,
            "run": run.run_id, **extra}


def write_both(store: Store, run: Run, **extra) -> None:
    with store.registry() as reg:
        reg.write_registration(registration(run, **extra))
        reg.write_run(run, {"launches": [], **extra})


def write_inbox(store: Store, command: str, record: dict) -> None:
    with store.try_lock_inbox(command) as inbox:
        inbox.write(record)


def files_under(path: Path) -> dict[str, Path]:
    return {str(p.relative_to(path)): p for p in path.rglob("*") if p.is_file()}


# -- the directory ------------------------------------------------------------

def test_the_directory_is_under_the_home_state_unless_overridden(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("RALPHD_CALLBACKS_DIR", raising=False)
    assert Store().root == tmp_path / "home" / ".local" / "state" / "ralphd" / "callbacks"

    monkeypatch.setenv("RALPHD_CALLBACKS_DIR", str(tmp_path / "other"))
    assert Store().root == tmp_path / "other"

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RALPHD_CALLBACKS_DIR", "relative")
    assert Store().root == tmp_path / "relative"


def test_looking_creates_nothing(root, run):
    store = Store()
    assert store.any_registrations() is False
    assert store.registrations() == []
    assert store.registration(REG_ID) is None
    assert store.run_file(run) is None
    assert store.inbox(COMMAND) is None
    assert store.launch_lock_held(run) is False
    assert not root.exists()


@pytest.mark.parametrize("preexisting", [False, True])
def test_modes_under_a_permissive_umask(root, run, preexisting):
    old = os.umask(0)
    try:
        if preexisting:
            (root / "registrations").mkdir(parents=True, mode=0o777)
            (root / "registry.lock").touch(mode=0o666)
        store = Store()
        write_both(store, run)
        write_inbox(store, COMMAND, {"positions": {}})
        store.launch_lock(run).release()
        store.log("one line")
    finally:
        os.umask(old)

    files = files_under(root)
    assert sorted(files) == sorted([
        "registry.lock", "log", "log.lock", f"registrations/{REG_ID}.json",
        f"runs/{run.key}.json", f"runs/{run.key}.lock",
        f"inboxes/{callbacks_store.inbox_key(COMMAND)}.json",
        f"inboxes/{callbacks_store.inbox_key(COMMAND)}.lock"])
    assert {name: oct(p.stat().st_mode & 0o777) for name, p in files.items()} == {
        name: oct(0o600) for name in files}
    directories = [root, *(p for p in root.rglob("*") if p.is_dir())]
    assert {p.name: oct(p.stat().st_mode & 0o777) for p in directories} == {
        p.name: oct(0o700) for p in directories}


# -- the files ----------------------------------------------------------------

def test_the_files_read_back_with_schema_1(root, run):
    store = Store()
    assert store.any_registrations() is False
    write_both(store, run, note="kept")
    write_inbox(store, COMMAND, {"positions": {REG_ID: 7}})

    assert store.any_registrations() is True
    expected = {**registration(run, note="kept"), "schema": 1}
    assert store.registration(REG_ID) == expected
    assert store.registrations() == [expected]
    assert store.run_file(run) == {"launches": [], "note": "kept", "schema": 1,
                                   "stateDir": run.state_dir, "run": "my-run"}
    assert store.inbox(COMMAND) == {"positions": {REG_ID: 7}, "schema": 1}

    with store.registry() as reg:
        assert reg.remove_registration(REG_ID) is True
        assert reg.remove_registration(REG_ID) is False
        assert reg.remove_run(run) is True
    assert store.registrations() == []
    assert store.run_file(run) is None
    assert (root / f"runs/{run.key}.lock").parent.is_dir()


def test_a_writer_cannot_be_used_without_its_lock(root, run):
    store = Store()
    with store.registry() as reg:
        pass
    with pytest.raises(StoreError):
        reg.write_registration(registration(run))
    with pytest.raises(StoreError):
        reg.remove_run(run)
    inbox = store.try_lock_inbox(COMMAND)
    inbox.release()
    inbox.release()
    with pytest.raises(StoreError):
        inbox.write({})
    assert store.registrations() == []
    assert store.inbox(COMMAND) is None


def test_an_id_never_forms_another_path(root, run):
    store = Store()
    write_both(store, run)
    for bad in ("../registry.lock", "cb-0123abcd/..", "cb-XYZ", ""):
        assert store.registration(bad) is None
        with store.registry() as reg:
            assert reg.remove_registration(bad) is False
            with pytest.raises(StoreError):
                reg.write_registration(registration(run, bad))
    assert (root / "registry.lock").exists()


def test_a_reader_never_sees_a_half_written_file(root, run, monkeypatch):
    store = Store()
    write_both(store, run, note="old")
    write_inbox(store, COMMAND, {"note": "old"})
    paths = [root / f"registrations/{REG_ID}.json", root / f"runs/{run.key}.json",
             root / f"inboxes/{callbacks_store.inbox_key(COMMAND)}.json"]
    before = [p.read_bytes() for p in paths]
    opened_before = [p.open("rb") for p in paths]

    def look() -> tuple:
        return (store.registration(REG_ID)["note"], store.run_file(run)["note"],
                store.inbox(COMMAND)["note"], len(store.registrations()))

    seen = []
    real_write = os.write

    def short_write(fd, data):
        # a few bytes at a time, with a reader between any two
        written = real_write(fd, bytes(data[:16]))
        seen.append(look())
        return written

    monkeypatch.setattr(os, "write", short_write)
    write_both(store, run, note="new" * 40)
    write_inbox(store, COMMAND, {"note": "new" * 40})
    monkeypatch.undo()

    assert len(seen) > 20, "the store's writes went past the reader"
    new = "new" * 40
    assert set(seen) <= {("old", "old", "old", 1), (new, "old", "old", 1),
                         (new, new, "old", 1), (new, new, new, 1)}
    assert look() == (new, new, new, 1)
    # replaced, not rewritten: who had the old file open still reads all of it
    for handle, content in zip(opened_before, before, strict=True):
        with handle:
            assert handle.read() == content
    assert not list(root.rglob("*.tmp"))


def test_a_failed_write_keeps_the_old_file_and_leaves_no_temporary(root, run, monkeypatch):
    store = Store()
    write_both(store, run, note="old")

    def full(fd, data):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "write", full)
    with pytest.raises(OSError, match="No space"), store.registry() as reg:
        reg.write_registration(registration(run, note="new"))
    monkeypatch.undo()
    assert store.registration(REG_ID)["note"] == "old"
    assert not list(root.rglob("*.tmp"))


@pytest.mark.parametrize("content", ['{"schema": 2, "command": "planted-secret"}',
                                     '{"schema": 7}'])
def test_a_file_with_a_higher_schema_is_left_alone_and_named_in_the_log(root, run, content):
    store = Store()
    write_both(store, run)
    write_inbox(store, COMMAND, {})
    names = [f"registrations/{REG_ID}.json", f"runs/{run.key}.json",
             f"inboxes/{callbacks_store.inbox_key(COMMAND)}.json"]
    for name in names:
        (root / name).write_text(content)

    for _ in range(3):
        assert store.registration(REG_ID) is None
        assert store.registrations() == []
        assert store.run_file(run) is None
        assert store.inbox(COMMAND) is None
    with store.registry() as reg:
        with pytest.raises(NewerSchema):
            reg.write_registration(registration(run))
        with pytest.raises(NewerSchema):
            reg.write_run(run, {"launches": []})
        assert reg.remove_registration(REG_ID) is False
        assert reg.remove_run(run) is False
    with store.try_lock_inbox(COMMAND) as inbox, pytest.raises(NewerSchema):
        inbox.write({})

    assert [(root / name).read_text() for name in names] == [content] * 3
    log = (root / "log").read_text()
    for name in names:
        assert log.count(name) == 1, log
    assert "newer than 1" in log
    assert "planted-secret" not in log


@pytest.mark.parametrize("content", ["", "not json planted-secret", "[1]",
                                     '{"command": "planted-secret"}', '{"schema": true}'])
def test_an_unreadable_file_is_skipped_named_and_can_be_replaced(root, run, content):
    store = Store()
    write_both(store, run)
    (root / f"registrations/{REG_ID}.json").write_text(content)

    assert store.registrations() == []
    log = (root / "log").read_text()
    assert f"registrations/{REG_ID}.json" in log
    assert "planted-secret" not in log
    write_both(store, run)
    assert store.registration(REG_ID)["command"] == COMMAND


def test_the_log_is_one_file_of_bounded_size_and_one_older(root):
    store = Store()
    for n in range(600):
        store.log(f"line {n} " + "x" * 4000)
    assert sorted(p.name for p in root.iterdir()) == ["log", "log.1", "log.lock"]
    for name in ("log", "log.1"):
        assert 0 < (root / name).stat().st_size <= 1024 * 1024
    assert "line 599 " in (root / "log").read_text()


# -- what a run and an inbox are -----------------------------------------------

def test_an_inbox_is_the_command_compared_byte_for_byte(root):
    composed = unicodedata.normalize("NFC", "say café")
    commands = [composed, unicodedata.normalize("NFD", composed), composed + " ",
                composed + "\n", composed.upper(), "say  café", "say \udcff"]
    store = Store()
    held = [store.try_lock_inbox(command) for command in commands]
    assert all(held), "different commands must be different inboxes"
    for command, lock in zip(commands, held, strict=True):
        lock.write({"n": commands.index(command)})
        assert store.try_lock_inbox(command) is None
    for n, command in enumerate(commands):
        assert store.inbox(command)["n"] == n
    assert len({store.script_path(command) for command in commands}) == len(commands)
    for lock in held:
        lock.release()
    with store.try_lock_inbox(commands[0]) as again:
        assert again.read()["n"] == 0


def test_a_run_is_its_resolved_state_directory_and_its_run_id(root, tmp_path):
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "one")
    one, two = Run.at(tmp_path / "one", "my-run"), Run.at(tmp_path / "two", "my-run")
    linked = Run.at(f"{tmp_path}/two/../link/", "my-run")
    assert linked == one
    assert one != two and one.key != two.key
    assert Run.at(tmp_path / "one", "other").key != one.key

    store = Store()
    with store.registry() as reg:
        reg.write_run(one, {"launches": ["a"]})
        reg.write_run(two, {"launches": ["b"]})
        reg.write_registration(registration(one, "cb-00000001"))
        reg.write_registration(registration(two, "cb-00000002"))
    assert store.run_file(linked)["launches"] == ["a"]
    assert store.run_file(two)["launches"] == ["b"]
    assert [r["id"] for r in store.registrations(linked)] == ["cb-00000001"]
    assert [r["id"] for r in store.registrations(two)] == ["cb-00000002"]
    assert [r["id"] for r in store.registrations()] == ["cb-00000001", "cb-00000002"]

    with store.launch_lock(one):
        assert store.launch_lock_held(linked) is True
        assert store.launch_lock_held(two) is False
        store.launch_lock(two).release()
    assert store.launch_lock_held(one) is False


def exclusive_lock_is_refused(store, run) -> bool:
    with (store.root / "runs" / f"{run.key}.lock").open("rb") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


@pytest.mark.parametrize("locked_before", [True, False],
                         ids=["lock-file", "no-lock-file"])
def test_no_launch_begins_while_a_settled_run_file_is_used(
        root, run, monkeypatch, locked_before):
    store = Store(root)
    with store.registry() as reg:
        reg.write_run(run, {"launches": ["a"]})
    if locked_before:
        store.launch_lock(run).release()
    read, refused = store.run_file, []

    def read_it(which):
        refused.append(exclusive_lock_is_refused(store, run))
        return read(which)

    monkeypatch.setattr(store, "run_file", read_it)
    with store.settled_run_file(run) as record:
        assert record["launches"] == ["a"]
        assert exclusive_lock_is_refused(store, run), "nor after it was read"
        assert store.launch_lock_held(run) is False, "another who looks is no launch"
        with store.settled_run_file(run) as also:
            assert also == record
    assert refused == [True, True], "nor while it is read"
    assert not exclusive_lock_is_refused(store, run)


def test_a_run_file_is_not_settled_while_the_launch_lock_is_held(root, run):
    store = Store(root)
    with store.registry() as reg:
        reg.write_run(run, {"launches": ["a"]})
    with store.launch_lock(run):
        with store.settled_run_file(run) as record:
            assert record is None
        assert store.launch_lock_held(run) is True, "the look took nothing away"
    with store.settled_run_file(run) as record:
        assert record["launches"] == ["a"]


# -- the locks ----------------------------------------------------------------

_HOLDER = """
import sys
from ralphd.cli.callbacks_store import Run, Store

state_dir, run_id, command = sys.argv[1:]
store = Store()
run = Run.at(state_dir, run_id)
with store.registry():
    launch = store.launch_lock(run)
    inbox = store.try_lock_inbox(command)
    assert inbox is not None
    print("held", flush=True)
    sys.stdin.read()
"""


@pytest.fixture
def holder(root, run):
    """Another process holding the registry, launch and inbox locks."""
    process = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, run.state_dir, run.run_id, COMMAND],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        env=with_ralphd_importable(dict(os.environ)))
    try:
        assert process.stdout.readline() == "held\n"
        yield process
    finally:
        process.kill()
        process.wait()
        for pipe in (process.stdin, process.stdout):
            pipe.close()


def registry_lock_is_free(root: Path) -> bool:
    with open(root / "registry.lock", "rb") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
    return True


def in_thread(work) -> threading.Thread:
    started = threading.Event()

    def body():
        started.set()
        work()

    thread = threading.Thread(target=body, daemon=True)
    thread.start()
    assert started.wait(wait_bound())
    return thread


@pytest.mark.parametrize("change", ["write_registration", "remove_registration",
                                    "write_run", "remove_run"])
def test_registration_and_run_files_wait_for_the_registry_lock(root, run, change, request):
    store = Store()
    write_both(store, run, note="old")
    paths = [root / f"registrations/{REG_ID}.json", root / f"runs/{run.key}.json"]
    before = [p.read_bytes() for p in paths]
    holder = request.getfixturevalue("holder")

    def work():
        with Store().registry() as reg:
            if change == "write_registration":
                reg.write_registration(registration(run, note="new"))
            elif change == "remove_registration":
                reg.remove_registration(REG_ID)
            elif change == "write_run":
                reg.write_run(run, {"launches": ["new"]})
            else:
                reg.remove_run(run)

    writer = in_thread(work)
    settle(0.3)
    assert writer.is_alive()
    assert [p.read_bytes() for p in paths] == before

    holder.stdin.close()
    writer.join(wait_bound())
    assert not writer.is_alive()
    after = [p.read_bytes() if p.exists() else None for p in paths]
    assert after != before


def test_a_lock_is_freed_when_its_holder_is_killed(root, run, holder):
    store = Store()
    assert registry_lock_is_free(root) is False
    assert store.launch_lock_held(run) is True
    assert store.try_lock_inbox(COMMAND) is None
    inodes = {name: p.stat().st_ino for name, p in files_under(root).items()
              if name.endswith(".lock")}
    assert len(inodes) == 3

    holder.kill()
    holder.wait(wait_bound())

    assert registry_lock_is_free(root) is True
    assert store.launch_lock_held(run) is False
    with store.try_lock_inbox(COMMAND) as inbox:
        assert inbox is not None
    with store.launch_lock(run), store.registry() as reg:
        reg.remove_run(run)
    assert {name: p.stat().st_ino for name, p in files_under(root).items()
            if name.endswith(".lock")} == inodes


def test_release_unlocks_while_another_descriptor_of_the_lock_is_open(root):
    """What a command that kept the inherited file open sees after a normal end."""
    store = Store()
    lock = store.try_lock_inbox(COMMAND)
    assert os.get_inheritable(lock.fileno()) is False
    kept = os.dup(lock.fileno())
    try:
        lock.release()
        again = store.try_lock_inbox(COMMAND)
        assert again is not None
        again.release()
    finally:
        os.close(kept)


def test_the_files_on_disk_are_json(root, run):
    store = Store()
    write_both(store, run)
    for name, path in files_under(root).items():
        if name.endswith(".json"):
            assert json.loads(path.read_text())["schema"] == 1
