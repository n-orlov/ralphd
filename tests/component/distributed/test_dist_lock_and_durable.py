"""The run-dir lock (P.1) and the atomic durable write (P.2) on a real temporary filesystem."""

from __future__ import annotations

import errno
import fcntl
import os
import stat
import subprocess
import sys
from unittest.mock import Mock

import pytest

from tests.event_wait import wait_bound
from ralphd.dist.lock import LockState, lock_path, process_holds_lock, read_lock, try_lock
from ralphd.dist.protocol import codec, durable
from ralphd.dist.protocol.durable import (
    UnreadableRecord,
    read_record,
    read_record_in_turns,
    replace,
    write_record,
)
from ralphd.testing.distfake.fs import Op, RecordingFilesystem

pytestmark = pytest.mark.component


# ---- the run-dir lock ----------------------------------------------------------------------------


def test_a_take_holds_the_lock_until_it_is_released(tmp_path) -> None:
    run = tmp_path / "runs" / "run-1"
    with try_lock(run) as held:
        assert held.held and held.path == lock_path(run)
        assert try_lock(run) is None
        assert read_lock(run) is LockState.HELD
        assert read_lock(run) is LockState.HELD  # a reading neither releases nor steals it
    assert not held.held
    held.release()  # releasing twice is harmless
    assert read_lock(run) is LockState.FREE
    with try_lock(run) as again:
        assert again is not None


def test_a_refused_take_leaves_no_descriptor_behind(tmp_path) -> None:
    with try_lock(tmp_path):
        before = len(os.listdir("/proc/self/fd"))
        assert try_lock(tmp_path) is None
        assert read_lock(tmp_path) is LockState.HELD
        assert len(os.listdir("/proc/self/fd")) == before


def test_a_take_does_not_wait(tmp_path, monkeypatch) -> None:
    modes: list[int] = []
    real = fcntl.flock

    def flock(fd: int, mode: int) -> None:
        modes.append(mode)
        real(fd, mode)

    monkeypatch.setattr(fcntl, "flock", flock)
    with try_lock(tmp_path):
        read_lock(tmp_path)
    assert modes == [fcntl.LOCK_EX | fcntl.LOCK_NB, fcntl.LOCK_SH | fcntl.LOCK_NB]


def test_a_reading_takes_no_exclusive_lock(tmp_path) -> None:
    try_lock(tmp_path).release()
    other = os.open(lock_path(tmp_path), os.O_RDONLY)
    try:
        # another reading in progress: it is not a holder
        fcntl.flock(other, fcntl.LOCK_SH | fcntl.LOCK_NB)
        assert read_lock(tmp_path) is LockState.FREE
    finally:
        os.close(other)


@pytest.mark.parametrize("reading", ["ends", "stays"])
def test_a_take_is_not_turned_away_by_a_reading(tmp_path, monkeypatch, reading: str) -> None:
    try_lock(tmp_path).release()
    other = os.open(lock_path(tmp_path), os.O_RDONLY)
    between: list[None] = []

    def give_up_the_processor() -> None:
        between.append(None)
        if reading == "ends":
            fcntl.flock(other, fcntl.LOCK_UN)

    monkeypatch.setattr(os, "sched_yield", give_up_the_processor)
    try:
        fcntl.flock(other, fcntl.LOCK_SH | fcntl.LOCK_NB)
        taken = try_lock(tmp_path)
    finally:
        os.close(other)

    if reading == "ends":
        assert taken is not None and len(between) == 1
        taken.release()
    else:  # no reading lasts so long: the take gives up and does not wait
        assert taken is None and len(between) > 1


def test_a_reading_creates_nothing(tmp_path) -> None:
    assert read_lock(tmp_path / "absent") is LockState.FREE
    assert read_lock(tmp_path) is LockState.FREE
    assert os.listdir(tmp_path) == []


@pytest.mark.parametrize("kind", ["directory", "symlink", "dangling", "fifo"])
def test_what_is_not_a_lock_file_reads_neither_free_nor_held(tmp_path, kind: str) -> None:
    path = lock_path(tmp_path)
    if kind == "directory":
        os.mkdir(path)
    elif kind == "fifo":
        os.mkfifo(path)
    else:
        if kind == "symlink":
            (tmp_path / "elsewhere").touch()
        os.symlink(tmp_path / "elsewhere", path)
    with pytest.raises(OSError):
        read_lock(tmp_path)
    with pytest.raises(OSError):
        try_lock(tmp_path)


def test_an_error_from_flock_is_not_a_held_lock(tmp_path, monkeypatch) -> None:
    try_lock(tmp_path).release()

    def flock(fd: int, mode: int) -> None:
        raise OSError(37, "no locks available")

    monkeypatch.setattr(fcntl, "flock", flock)
    with pytest.raises(OSError):
        read_lock(tmp_path)
    with pytest.raises(OSError):
        try_lock(tmp_path)


def test_a_process_holds_only_the_lock_it_took_and_has_not_given_up(tmp_path, monkeypatch) -> None:
    run, other = tmp_path / "run-1", tmp_path / "run-2"
    assert not process_holds_lock(os.getpid(), run)  # no lock file
    with try_lock(run):
        assert process_holds_lock(os.getpid(), run)
        try_lock(other).release()
        assert not process_holds_lock(os.getpid(), other)
        with monkeypatch.context() as patched:
            patched.setattr(os, "listdir", Mock(side_effect=PermissionError))
            assert not process_holds_lock(os.getpid(), run)  # not shown
    assert not process_holds_lock(os.getpid(), run)
    with open(lock_path(run), "rb") as reader:
        fcntl.flock(reader, fcntl.LOCK_SH)  # as a reading does
        assert not process_holds_lock(os.getpid(), run)


def test_a_dead_holders_lock_is_free(tmp_path) -> None:
    script = (
        "import sys\n"
        "from ralphd.dist.lock import try_lock\n"
        "held = try_lock(sys.argv[1])\n"
        "print('held', flush=True)\n"
        "sys.stdin.read()\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", script, str(tmp_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout.readline() == "held\n"
        assert read_lock(tmp_path) is LockState.HELD
        assert try_lock(tmp_path) is None
        assert process_holds_lock(child.pid, tmp_path)
        with open(lock_path(tmp_path), "rb"):  # the file open, the lock another's
            assert not process_holds_lock(os.getpid(), tmp_path)
        child.kill()
        child.wait(timeout=wait_bound())
        assert not process_holds_lock(child.pid, tmp_path)
        assert os.path.exists(lock_path(tmp_path))  # the file stays, the lock does not
        assert read_lock(tmp_path) is LockState.FREE
    finally:
        child.kill()
        child.communicate(timeout=wait_bound())


# ---- atomic replacement --------------------------------------------------------------------------


def test_a_replacement_writes_syncs_renames_and_syncs_the_directory(tmp_path) -> None:
    target = tmp_path / "state.json"
    fs = RecordingFilesystem()
    write_record(target, {"state": "starting"}, fs)
    temp = fs.ops[0].path
    assert os.path.dirname(temp) == str(tmp_path) and temp != str(target)
    assert durable.is_temporary(os.path.basename(temp))
    assert not durable.is_temporary("state.json")
    assert fs.ops == [
        Op("create_temp", temp),
        Op("write", temp),
        Op("fsync", temp),
        Op("close", temp),
        Op("rename", temp, str(target)),
        Op("fsync_dir", str(tmp_path)),
    ]
    assert target.read_bytes() == b'{"state":"starting"}'
    assert os.listdir(tmp_path) == ["state.json"]


def test_the_real_filesystem_really_syncs_the_file_then_renames_then_syncs_the_directory(
    tmp_path, monkeypatch
) -> None:
    target = tmp_path / "state.json"
    target.write_bytes(b'{"n":1}')
    calls: list[tuple] = []
    real_fsync, real_rename = os.fsync, os.rename

    def fsync(fd: int) -> None:
        info = os.fstat(fd)
        calls.append(("fsync", info.st_ino, stat.S_ISDIR(info.st_mode), info.st_size))
        real_fsync(fd)

    def rename(source: str, destination: str) -> None:
        calls.append(("rename", os.stat(source).st_ino, destination))
        real_rename(source, destination)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "rename", rename)
    write_record(target, {"n": 2})
    new = os.stat(target).st_ino
    assert [call[:3] for call in calls] == [
        ("fsync", new, False),
        ("rename", new, str(target)),
        ("fsync", os.stat(tmp_path).st_ino, True),
    ]
    assert calls[0][3] == len(b'{"n":2}')  # the whole record was written before it was synced


def test_short_writes_are_continued(tmp_path, monkeypatch) -> None:
    real = os.write
    monkeypatch.setattr(os, "write", lambda fd, data: real(fd, bytes(data[:3])))
    write_record(tmp_path / "r", {"state": "starting"})
    assert (tmp_path / "r").read_bytes() == b'{"state":"starting"}'


@pytest.mark.parametrize("step", ["write", "fsync", "rename"])
def test_a_failure_before_the_rename_keeps_the_old_record_and_no_temporary(tmp_path, step: str) -> None:
    target = tmp_path / "state.json"
    write_record(target, {"state": "pending"})

    class Failing(RecordingFilesystem):
        def _fail(self, *args: object) -> None:
            raise OSError(28, "no space left")

    setattr(Failing, step, Failing._fail)
    fs = Failing()
    with pytest.raises(OSError):
        write_record(target, {"state": "live"}, fs)
    assert read_record(target) == {"state": "pending"}
    assert os.listdir(tmp_path) == ["state.json"]
    assert "rename" not in [op.op for op in fs.ops]


def test_a_failed_directory_sync_is_reported(tmp_path) -> None:
    class Failing(RecordingFilesystem):
        def fsync_dir(self, directory: str) -> None:
            raise OSError(5, "input/output error")

    with pytest.raises(OSError):
        write_record(tmp_path / "r", {"n": 1}, Failing())


def test_a_relative_path_is_replaced_in_the_current_directory(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    fs = RecordingFilesystem()
    replace("r", b"{}", fs)
    assert fs.ops[-1] == Op("fsync_dir", ".")
    assert (tmp_path / "r").read_bytes() == b"{}"


def test_a_new_name_is_given_by_a_rename(tmp_path) -> None:
    (tmp_path / "a").write_text("a")

    durable.REAL.rename_new(str(tmp_path / "a"), str(tmp_path / "b"))

    assert os.listdir(tmp_path) == ["b"]
    assert (tmp_path / "b").read_text() == "a" and (tmp_path / "b").lstat().st_nlink == 1


@pytest.mark.parametrize("there", ["file", "empty_file", "directory", "dangling"])
def test_a_new_name_replaces_nothing(tmp_path, there: str) -> None:
    source, target = tmp_path / "a", tmp_path / "b"
    source.write_text("a")
    {
        "file": lambda: target.write_text("b"),
        "empty_file": target.touch,
        "directory": target.mkdir,
        "dangling": lambda: target.symlink_to(tmp_path / "nothing"),
    }[there]()
    held = target.lstat()

    with pytest.raises(FileExistsError):
        durable.REAL.rename_new(str(source), str(target))

    assert source.read_text() == "a" and target.lstat() == held


def test_a_new_name_that_cannot_be_given_in_one_step_is_an_error(tmp_path, monkeypatch) -> None:
    (tmp_path / "a").write_text("a")
    monkeypatch.setattr(durable.ctypes, "CDLL", lambda name, use_errno: object())

    with pytest.raises(OSError) as refused:
        durable.REAL.rename_new(str(tmp_path / "a"), str(tmp_path / "b"))

    assert refused.value.errno == errno.ENOSYS and os.listdir(tmp_path) == ["a"]


def test_a_value_the_codec_refuses_touches_no_file(tmp_path) -> None:
    fs = RecordingFilesystem()
    with pytest.raises(codec.CodecError):
        write_record(tmp_path / "r", {"n": 1.5}, fs)
    assert fs.ops == [] and os.listdir(tmp_path) == []


# ---- reading -------------------------------------------------------------------------------------


def test_a_written_record_reads_back_and_an_absent_one_is_none(tmp_path) -> None:
    assert read_record(tmp_path / "r") is None
    assert read_record(tmp_path / "absent" / "r") is None
    write_record(tmp_path / "r", {"epoch": 2, "state": "live"})
    assert read_record(tmp_path / "r") == {"epoch": 2, "state": "live"}
    fields = {"epoch": codec.POS, "state": codec.STR}
    assert read_record(tmp_path / "r", fields) == {"epoch": 2, "state": "live"}


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b'{"state":"li',
        b"null",
        b"[]",
        b'"live"',
        b'{"state":"a","state":"b"}',
        b'{"epoch":2.0}',
        b'{ "epoch": 2 }',
        b'{"state":"\xff"}',
        b"\x00" * 16,
    ],
)
def test_an_unparsable_record_is_unreadable_never_defaulted(tmp_path, data: bytes) -> None:
    (tmp_path / "r").write_bytes(data)
    with pytest.raises(UnreadableRecord) as refused:
        read_record(tmp_path / "r")
    assert refused.value.path == str(tmp_path / "r") and refused.value.reason


@pytest.mark.parametrize("depth", [durable.MAX_NESTING, 900, 1000, 1100, 100_000])
@pytest.mark.parametrize("spaced", [False, True])
def test_a_deeply_nested_record_is_unreadable(tmp_path, depth: int, spaced: bool) -> None:
    # around and beyond the interpreter's default recursion limit; the object adds one level
    data = b'{"value":' + b" " * spaced + b"[" * depth + b"0" + b"]" * depth + b"}"
    (tmp_path / "r").write_bytes(data)
    for fields in (None, {"value": codec.ANY}, {"value": codec.POS}):
        with pytest.raises(UnreadableRecord):
            read_record(tmp_path / "r", fields)


def test_the_deepest_record_that_can_be_written_reads_back(tmp_path) -> None:
    value: object = 0
    for _ in range(durable.MAX_NESTING - 1):
        value = [value]
    write_record(tmp_path / "r", {"value": value})
    assert read_record(tmp_path / "r") == {"value": value}
    fs = RecordingFilesystem()
    with pytest.raises(codec.CodecError):
        write_record(tmp_path / "r", {"value": [value]}, fs)
    assert fs.ops == []


@pytest.mark.parametrize(
    "record",
    [{}, {"epoch": 0, "state": "live"}, {"epoch": 1}, {"epoch": 1, "state": "live", "extra": 1}],
)
def test_a_record_that_does_not_fit_its_fields_is_unreadable(tmp_path, record: dict) -> None:
    write_record(tmp_path / "r", record)
    with pytest.raises(UnreadableRecord):
        read_record(tmp_path / "r", {"epoch": codec.POS, "state": codec.STR})


@pytest.mark.parametrize("kind", ["directory", "fifo", "dangling", "parent_is_a_file"])
def test_what_cannot_be_read_is_unreadable_not_absent(tmp_path, kind: str) -> None:
    path = tmp_path / "r"
    if kind == "directory":
        path.mkdir()
    elif kind == "fifo":
        os.mkfifo(path)
    elif kind == "dangling":
        path.symlink_to(tmp_path / "nothing")
    else:
        path.touch()
        path = path / "r"
    with pytest.raises(UnreadableRecord):
        read_record(path)


def test_an_io_error_is_unreadable(tmp_path) -> None:
    class Failing(RecordingFilesystem):
        def read(self, path: str) -> bytes:
            raise OSError(5, "input/output error")

    write_record(tmp_path / "r", {})
    with pytest.raises(UnreadableRecord) as refused:
        read_record(tmp_path / "r", fs=Failing())
    assert refused.value.reason == "io_error"


def _in_turns(path, limit: int, fs=durable.REAL):
    """What `read_record_in_turns` returns, and how often it paused."""
    reads = read_record_in_turns(path, limit, fs)
    pauses = 0
    while True:
        try:
            assert next(reads) == b""
        except StopIteration as done:
            return done.value, pauses
        pauses += 1


@pytest.mark.parametrize("limit", [1, 9, 10, 11, 19, 20, 21])
def test_a_record_read_in_turns_is_the_record_and_no_turn_reads_past_its_limit(tmp_path, limit: int) -> None:
    write_record(tmp_path / "r", {"note": "012345678"})
    size = (tmp_path / "r").stat().st_size
    assert size == 20
    ranges = []

    class Traced(durable.Filesystem):
        def read_range(self, fd: int, start: int, stop: int) -> bytes:
            ranges.append((start, stop))
            return super().read_range(fd, start, stop)

    record, pauses = _in_turns(tmp_path / "r", limit, Traced())

    assert record == read_record(tmp_path / "r")
    assert pauses == size // limit
    assert ranges == [(start, start + limit) for start in range(0, size + 1, limit)]


@pytest.mark.parametrize("kind", ["absent", "directory", "fifo", "dangling", "parent_is_a_file", "torn", "list"])
def test_a_reading_in_turns_judges_what_is_there_as_one_at_once_does(tmp_path, kind: str) -> None:
    path = tmp_path / "r"
    if kind == "directory":
        path.mkdir()
    elif kind == "fifo":
        os.mkfifo(path)
    elif kind == "dangling":
        path.symlink_to(tmp_path / "nothing")
    elif kind == "parent_is_a_file":
        path.touch()
        path = path / "r"
    elif kind != "absent":
        path.write_bytes(b'{"state":"li' if kind == "torn" else b"[1,2,3]")
    if kind == "absent":
        assert _in_turns(path, 4) == (read_record(path), 0) == (None, 0)
        return
    with pytest.raises(UnreadableRecord) as at_once:
        read_record(path)
    with pytest.raises(UnreadableRecord) as in_turns:
        _in_turns(path, 4)
    assert (in_turns.value.path, in_turns.value.reason) == (at_once.value.path, at_once.value.reason)


@pytest.mark.parametrize("then", ["replaced", "given_up"])
def test_a_reading_in_turns_keeps_to_the_file_it_opened_and_closes_it(tmp_path, then: str) -> None:
    write_record(tmp_path / "r", {"note": "old" * 10})
    held = set(os.listdir("/proc/self/fd"))
    reads = read_record_in_turns(tmp_path / "r", 8)
    next(reads)

    if then == "given_up":
        reads.close()
    else:
        write_record(tmp_path / "r", {"note": "new" * 20})
        with pytest.raises(StopIteration) as done:
            while True:
                next(reads)
        assert done.value.value == {"note": "old" * 10}
    assert set(os.listdir("/proc/self/fd")) == held
