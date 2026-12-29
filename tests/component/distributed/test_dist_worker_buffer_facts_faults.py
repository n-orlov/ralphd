"""The table of faults over the recovery of an event buffer that a failed append left owed
(``ralphd.testing.distfake.faults``), for every use that rests on it.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
from dataclasses import replace
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol.durable import UnreadableRecord
from ralphd.dist.worker.records import ScanFailed, WorkerRecords
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.faults import Use, World, probe
from tests.component.distributed.test_dist_worker_buffer_facts import RUN, Link, event, hello, line
from tests.component.distributed.test_dist_worker_unreadable_faults import worker

pytestmark = pytest.mark.component


def owed_buffer(step: str):
    """A buffer of two events whose next append failed at its `step`."""

    async def make(root: Path) -> World:
        records, fs = await worker(root)
        await records.accept(manifests.assignment_frame(1))
        await records.buffer_event(event(1))
        await records.buffer_event(event(2))
        path = records._buffer_path(RUN, 1)
        world = World(records, fs, path, (ScanFailed,), {"root": root})
        if step == "fsync_dir":  # the first append of a new process syncs the directory
            world.records = WorkerRecords(records.state_dir, fs=fs)
            fs.fail_once(step, str(Path(path).parent), 2, 5)  # after the one that recovers the buffer
        else:
            fs.failing = lambda found, where: found == step and where == path
        with pytest.raises(OSError):
            await world.records.buffer_event(event(3))
        fs.failing = lambda found, where: False
        world.of["next"] = 3 if step == "write" else 4
        return world

    return make


async def append(world: World) -> None:
    await world.records.buffer_event(event(world.of["next"]))


def appended(world: World) -> bool:
    file = Path(world.path)
    return file.exists() and line(world.of["next"]) in file.read_bytes()


async def look_up(world: World) -> None:
    world.of["last"] = world.records.last_buffered(RUN, 1)


async def advertise(world: World) -> None:
    world.of["entries"] = await hello(world.records, world.fs, world.of["root"])


def advertised(world: World) -> bool:
    return any(one.get("buffered") is not None for one in world.of.get("entries", ()))


async def send(world: World) -> None:
    link = world.of.setdefault("link", Link(world.records, sent=world.fs.sent))
    if link.session._link is None:
        await link.welcome()
    else:
        await link.session.publish()


def sent(world: World) -> bool:
    return "link" in world.of and bool(world.of["link"].events())


async def trim(world: World) -> None:
    await world.records.serializer.write(lambda: world.records._trim(RUN, 1, 2))


def trimmed(world: World) -> bool:
    return Path(world.path).read_bytes().startswith(line(2))


USES = {
    "append": Use(append, appended),
    "look_up": Use(look_up, lambda world: world.of.get("last") is not None),
    "hello": Use(advertise, advertised),
    "send": Use(send, sent),
    "trim": Use(trim, trimmed),
}


def first_line(change):
    return lambda held: change(held.split(b"\n")[0]) + b"\n" + held.split(b"\n", 1)[1]


DAMAGES = {
    "no_record": first_line(lambda found: b"no record"),
    "a_field": first_line(lambda found: found.replace(b'"seq":1', b'"seq":"1"')),
    "out_of_order": first_line(lambda found: found.replace(b'"seq":1', b'"seq":7')),
}


@pytest.mark.parametrize("use", USES)
@pytest.mark.parametrize("step", ["write", "fsync", "fsync_dir"])
async def test_nothing_of_a_buffer_is_used_before_its_recovery_ran_whole(tmp_path, step: str, use: str) -> None:
    ran = await probe(owed_buffer(step), USES[use], tmp_path, DAMAGES)
    path = f"events/{hashlib.sha256(RUN.encode()).hexdigest()}.1.jsonl"
    wanted = {f"EIO at {op} {path}" for op in ("open_read", "read_open", "open_append", "fsync", "close")}
    wanted |= {f"ENOENT at read_open {path}", "EIO at fsync_dir events"}
    assert wanted <= {name.rsplit(" #", 1)[0] for name in ran}, ran


FIRST = {  # the step of the first append of all that fails -> the uses that have something to rest on
    "state_dir": ("append",),
    "write": ("append",),
    "fsync": ("append", "look_up", "hello", "send"),
    "fsync_dir": ("append", "look_up", "hello", "send"),
}


def owed_first_append(step: str):
    """A buffer whose first append failed at its `step`, in the directory that this append made: the
    directory is owed too, and its recovery reads the buffer first. Damages are not for its one line: the
    last line of a buffer that is no record is a torn one, which was never sent."""

    async def make(root: Path) -> World:
        records, fs = await worker(root)
        await records.accept(manifests.assignment_frame(1))
        path = records._buffer_path(RUN, 1)
        directory = str(Path(path).parent)
        assert not Path(directory).exists()
        world = World(records, fs, path, (ScanFailed,), {"root": root, "next": 1 if step in ("state_dir", "write") else 2})
        failed = {"state_dir": ("fsync_dir", records.state_dir), "fsync_dir": ("fsync_dir", directory)}
        fs.failing = lambda found, where: (found, where) == failed.get(step, (step, path))
        with pytest.raises(OSError):
            await records.buffer_event(event(1))
        fs.failing = lambda found, where: False
        assert Path(directory).exists()
        return world

    return make


@pytest.mark.parametrize(("step", "use"), [(step, use) for step, uses in FIRST.items() for use in uses])
async def test_nothing_of_a_first_append_that_failed_is_used_before_its_recovery_ran_whole(
    tmp_path, step: str, use: str
) -> None:
    needed = USES[use].needs if step != "state_dir" else (("fsync_dir", True),)  # there is no file yet
    ran = await probe(owed_first_append(step), replace(USES[use], needs=needed), tmp_path, {})
    faults = {name.rsplit(" #", 1)[0] for name in ran}
    assert {"EIO at fsync_dir events", "EIO at fsync_dir ."} <= faults, ran
    if step != "state_dir":
        path = f"events/{hashlib.sha256(RUN.encode()).hexdigest()}.1.jsonl"
        assert {f"EIO at {op} {path}" for op in ("open_read", "read_open", "open_append", "fsync")} <= faults, ran
        assert f"ENOENT at read_open {path}" in faults, ran


@pytest.mark.parametrize("code", [errno.EIO, errno.ENOENT])
@pytest.mark.parametrize("use", ["append", "look_up", "hello", "send"])
async def test_a_failed_first_read_of_the_recovery_ends_the_use(tmp_path, use: str, code: int) -> None:
    world = await owed_first_append("fsync_dir")(tmp_path)
    held = Path(world.path).read_bytes()
    world.fs.fail_once("read_open", world.path, 1, code)
    start = len(world.fs.tried)
    with contextlib.suppress(OSError, UnreadableRecord, ScanFailed):
        await USES[use].attempt(world)
    assert world.fs.failed is not None
    # no second read makes up for it, and nothing is confirmed, appended or advertised in that attempt
    after = world.fs.tried[world.fs.failed + 1 :]
    assert not USES[use].rested(world) and Path(world.path).read_bytes() == held
    assert ("open_read", world.path) not in after, world.fs.tried[start:]
    await USES[use].attempt(world)
    assert USES[use].rested(world)


async def test_a_buffer_that_cannot_be_read_stops_no_other_run_while_the_directory_is_owed(tmp_path) -> None:
    world = await owed_first_append("fsync_dir")(tmp_path)
    world.fs.failing = lambda found, where: found == "read_open" and where == world.path
    for seq in (1, 2):
        await world.records.buffer_event(event(seq, run="run-2"))
    assert world.records.last_buffered("run-2", 1)["seq"] == 2
    with pytest.raises(UnreadableRecord):
        await append(world)
    world.fs.failing = lambda found, where: False
    await append(world)
    assert appended(world)


def owed_beside_another(step: str):
    """A buffer whose first append failed at `step`, in a directory that stays owed because the buffer
    of another run in it cannot be read. Each use, and each append, recovers that directory again and
    reads this buffer with it. With ``held`` the buffer was recovered since, so its facts are held."""

    async def make(root: Path) -> World:
        records, fs = await worker(root)
        for number in (1, 2):
            await records.accept(manifests.assignment_frame(number))
        path, other = records._buffer_path(RUN, 1), records._buffer_path("run-2", 1)
        directory = str(Path(path).parent)
        fs.fail_once("fsync_dir", directory, 1, errno.EIO)
        with pytest.raises(OSError):
            await records.buffer_event(event(1, run="run-2"))
        fs.failing = lambda found, where: found == "read_open" and where == other
        failed = "fsync" if step == "held" else step  # the append syncs the directory for the fourth time
        fs.fail_once(failed, directory if step == "fsync_dir" else path, 4 if step == "fsync_dir" else 1, errno.EIO)
        with pytest.raises(OSError):
            await records.buffer_event(event(1))
        assert fs.failed is not None
        if step == "held":
            records.last_buffered(RUN, 1)
        assert records._unconfirmed >= {"events"} and (path in records._held) == (step == "held")
        return World(records, fs, path, (ScanFailed,), {"root": root, "next": 1 if step == "write" else 2})

    return make


@pytest.mark.parametrize(
    ("step", "use"),
    [("write", "append")]
    + [(step, use) for step in ("fsync", "fsync_dir", "held") for use in ("append", "look_up", "send")],
)
async def test_no_read_that_fails_is_passed_over_while_another_run_keeps_the_directory_owed(
    tmp_path, step: str, use: str
) -> None:
    ran = await probe(owed_beside_another(step), USES[use], tmp_path, {})
    path = f"events/{hashlib.sha256(RUN.encode()).hexdigest()}.1.jsonl"
    reads = [name for name in ran if name.startswith(f"ENOENT at read_open {path}")]
    if use == "append" and step != "held":
        assert len(reads) >= 3, ran  # the directory's, the buffer's own and the append's
    assert reads and "EIO at fsync_dir events #1" in ran, ran


# ---- the other files whose directory is owed --------------------------------------------------------

SHOWN = {"run": RUN, "epoch": 1, "assignment": "a-1", "kind": "note", "arguments": "{}",
         "principal": {"id": "local", "name": "local"}}


async def begin(records: WorkerRecords) -> None:
    await records.begin_command("c-1", SHOWN)


def begun(records: WorkerRecords) -> bool:
    entry = records.command("c-1")
    return entry is not None and entry["state"] == "begin"


FILED = {  # directory -> (the file, the write that leaves it, the use)
    "commands": (lambda records: records._command_path("c-1"), begin, begun),
    "sources": (
        lambda records: records._source_path(RUN, 1),
        lambda records: records.record_source(RUN, 1, "8", "42"),
        lambda records: records.source(RUN, 1) is not None,
    ),
    "watermarks": (
        lambda records: records._watermark_path(RUN, 1),
        lambda records: records.move_watermark(RUN, 1, 1),
        lambda records: records.watermark(RUN, 1) == 1,
    ),
}


@pytest.mark.parametrize("name", FILED)
async def test_a_file_in_an_owed_directory_is_used_only_after_a_recovery_that_read_it(tmp_path, name: str) -> None:
    file, write, look = FILED[name]

    async def make(root: Path) -> World:
        records, fs = await worker(root)
        directory = str(Path(records.state_dir) / name)
        fs.fail_once("fsync_dir", directory, 1, errno.EIO)
        with pytest.raises(OSError):
            await write(records)
        if name == "commands":  # its key is written first: its log is one that such a sync left too
            Path(file(records)).write_bytes(await logged(root / "other"))
        return World(records, fs, file(records), (ScanFailed,))

    async def logged(root: Path) -> bytes:
        records, _ = await worker(root)
        await begin(records)
        return Path(file(records)).read_bytes()

    async def attempt(world: World) -> None:
        world.of["found"] = False
        world.of["found"] = look(world.records)

    ran = await probe(make, Use(attempt, lambda world: world.of["found"]), tmp_path, {"no_record": lambda held: b"{"})
    assert any(one.startswith("EIO at read_open") for one in ran), ran


OVER = {  # what is written over -> (its directory, its file, the write that leaves it, the next write, its sign)
    "key": (
        "commands",
        lambda records: records._command_path("c-1", "key"),
        begin,
        begin,
        lambda world: begun(world.records),
    ),
    "watermark": (
        "watermarks",
        lambda records: records._watermark_path(RUN, 1),
        lambda records: records.move_watermark(RUN, 1, 1),
        lambda records: records.move_watermark(RUN, 1, 2),
        lambda world: b'"position":2' in Path(world.path).read_bytes(),
    ),
}


@pytest.mark.parametrize("name", OVER)
async def test_nothing_is_written_over_a_file_whose_directorys_recovery_could_not_read_it(tmp_path, name: str) -> None:
    kept, file, write, again, rested = OVER[name]

    async def make(root: Path) -> World:
        records, fs = await worker(root)
        directory = Path(records.state_dir) / kept
        other = directory / "other"  # one that cannot be read, and keeps the directory owed
        fs.fail_once("fsync_dir", str(directory), 1, errno.EIO)
        with pytest.raises(OSError):
            await write(records)
        other.write_bytes(b"{}")
        fs.failing = lambda found, where: found == "read_open" and where == str(other)
        return World(records, fs, file(records), (ScanFailed,))

    ran = await probe(make, Use(lambda world: again(world.records), rested), tmp_path, {})
    assert len([one for one in ran if one.startswith("ENOENT at read_open")]) >= 2, ran
