"""The table of faults over the recovery of an event buffer that a failed append left owed
(``ralphd.testing.distfake.faults``), for every use that rests on it.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import os
from dataclasses import replace
from functools import partial
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol.durable import UnreadableRecord
from ralphd.dist.worker.records import ScanFailed, WorkerRecords
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.faults import EFFECTS, Use, World, probe
from tests.component.distributed.test_dist_worker_buffer_facts import RUN, Link, event, hello, line
from tests.component.distributed.test_dist_worker_unreadable_faults import worker
from tests.component.distributed import journalled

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
            world.records = journalled.opened(WorkerRecords(records.state_dir, fs=fs))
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
    wanted |= {f"ENOENT at read_open {path}", "EIO at lstat events", "EIO at fsync_dir events"}
    wanted |= {f"ENOENT at close {path}", f"ENOENT at fsync {path}"}
    assert wanted <= {name.rsplit(" #", 1)[0] for name in ran}, ran


# ---- a buffer that is recovered again while facts of it are held --------------------------------------

AGAIN = {  # what fails in the append over a torn last line: (operation, on which file or directory, nth, error)
    "read": ("read_open", "events/buffer", 1, errno.EIO),
    "read_gone": ("read_open", "events/buffer", 1, errno.ENOENT),
    "file_synced": ("fsync", "events/buffer", 1, errno.EIO),
    "file_closed": ("close", "events/buffer", 1, errno.EIO),
    "state_dir_synced": ("fsync_dir", ".", 1, errno.EIO),
    "events_dir_synced": ("fsync_dir", "events", 1, errno.EIO),
    "torn_line_removed": ("rename", "events/buffer", 1, errno.EIO),
    "removal_synced": ("fsync_dir", "events", 2, errno.EIO),
    "appended": ("write", "events/buffer", 1, errno.EIO),
}


async def torn_and_held(root: Path, whole: int = 2) -> World:
    """A buffer of `whole` events and a part of the next, whose facts a look-up has recovered and holds."""
    records, fs = await worker(root)
    await records.accept(manifests.assignment_frame(1))
    for seq in range(1, whole + 1):
        await records.buffer_event(event(seq))
    path = records._buffer_path(RUN, 1)
    fs.failing = lambda found, where: (found, where) == ("write", path)
    with pytest.raises(OSError):
        await records.buffer_event(event(whole + 1))
    fs.failing = lambda found, where: False
    with open(path, "ab") as file:
        file.write(line(whole + 1)[:40])  # as much of it as the failed append wrote
    last = records.last_buffered(RUN, 1)
    assert (last and last["seq"]) == (whole or None)
    start = len(fs.tried)
    records.last_buffered(RUN, 1)
    assert {step for step, _ in fs.tried[start:]} <= {"lstat"}  # from memory now, the directory looked at
    return World(records, fs, path, (ScanFailed,), {"root": root, "next": whole + 1})


def owed_again(name: str, whole: int = 2):
    """That buffer, once the append that was to remove the torn line failed at the step `name`."""

    async def make(root: Path) -> World:
        world = await torn_and_held(root, whole)
        step, where, nth, code = AGAIN[name]
        base = Path(world.records.state_dir)
        world.fs.fail_once(step, world.path if where == "events/buffer" else str(base / where), nth, code)
        with pytest.raises((OSError, UnreadableRecord)):
            await append(world)
        assert world.fs.failed is not None
        return world

    return make


@pytest.mark.parametrize(
    ("name", "whole", "use"),
    [(name, 2, use) for name in AGAIN for use in USES] + [(name, 0, "append") for name in AGAIN],
)
async def test_no_fact_held_before_a_recovery_that_failed_is_used_after_it(
    tmp_path, name: str, whole: int, use: str
) -> None:
    ran = await probe(owed_again(name, whole), USES[use], tmp_path, DAMAGES if whole else {})
    path = f"events/{hashlib.sha256(RUN.encode()).hexdigest()}.1.jsonl"
    wanted = {f"EIO at {op}" for op in (f"read_open {path}", f"fsync {path}", "fsync_dir .", "fsync_dir events")}
    assert wanted | {f"ENOENT at read_open {path}"} <= {one.rsplit(" #", 1)[0] for one in ran}, ran


@pytest.mark.parametrize("name", ["read", "file_synced", "state_dir_synced", "events_dir_synced"])
async def test_a_link_that_is_sending_sends_nothing_more_after_a_recovery_that_failed(tmp_path, name: str) -> None:
    world = await torn_and_held(tmp_path)
    fs, path = world.fs, world.path
    link = world.of["link"] = Link(world.records, window=1, sent=fs.sent)
    await link.welcome()
    assert link.events() == [1]  # the window holds back the second, read forward so far
    step, where, _, code = AGAIN[name]
    target = path if where == "events/buffer" else str(Path(world.records.state_dir) / where)
    fs.fail_once(step, target, 1, code)
    with pytest.raises((OSError, UnreadableRecord)):
        await append(world)
    fs.failing = lambda found, at: (found, at) == (step, target)
    link.session.window = 2
    with contextlib.suppress(OSError, UnreadableRecord):
        await link.session.publish()
    assert link.events() == [1]
    fs.failing = lambda found, at: False
    start = len(fs.tried)
    await link.session.publish()
    assert link.events() == [1, 2]
    done = iter(fs.tried[start : first_effect(fs.tried, start)])
    assert all(one in done for one in [("open_read", path), ("fsync", path), ("fsync_dir", str(Path(path).parent))])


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
    """A buffer whose first append failed at `step`, beside the buffer of another run that cannot be
    read, in a directory that the other run's append did not confirm."""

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
        # the append syncs the directory when it settles it, when it recovers the buffer, and last
        fs.fail_once(step, directory if step == "fsync_dir" else path, 3 if step == "fsync_dir" else 1, errno.EIO)
        with pytest.raises(OSError):
            await records.buffer_event(event(1))
        assert fs.failed is not None and path not in records._held
        return World(records, fs, path, (ScanFailed,), {"root": root, "next": 1 if step == "write" else 2})

    return make


@pytest.mark.parametrize(
    ("step", "use"),
    [("write", "append")] + [(step, use) for step in ("fsync", "fsync_dir") for use in ("append", "look_up", "send")],
)
async def test_no_read_that_fails_is_passed_over_beside_a_buffer_that_cannot_be_read(
    tmp_path, step: str, use: str
) -> None:
    ran = await probe(owed_beside_another(step), USES[use], tmp_path, {})
    path = f"events/{hashlib.sha256(RUN.encode()).hexdigest()}.1.jsonl"
    assert f"ENOENT at read_open {path} #1" in ran and "EIO at fsync_dir events #1" in ran, ran


async def test_a_recovered_buffer_is_read_no_more_because_another_one_cannot_be_read(tmp_path) -> None:
    world = await owed_beside_another("fsync")(tmp_path)
    records, fs = world.records, world.fs
    other = records._buffer_path("run-2", 1)
    records.last_buffered(RUN, 1)
    start = len(fs.tried)
    for seq in range(2, 40):
        await records.buffer_event(event(seq))
        assert records.last_buffered(RUN, 1)["seq"] == seq
    assert [step for step, where in fs.tried[start:] if where in (world.path, other) and step == "open_read"] == []
    with pytest.raises(UnreadableRecord):
        records.last_buffered("run-2", 1)
    async with records.scan() as scan:  # what a hello carries still has to hold every buffer
        with pytest.raises(ScanFailed):
            scan.snapshot()


# ---- a buffer that is no buffer when its recovery reads it ------------------------------------------


def lines(change, index: int):
    def damage(held: bytes) -> bytes:
        found = held.split(b"\n")
        found[index] = change(found[index])
        return b"\n".join(found)

    return damage


def renamed(old: bytes, new: bytes):
    def change(found: bytes) -> bytes:
        assert old in found
        return found.replace(old, new)

    return change


MALFORMED = {
    "of_another_epoch": renamed(b'"epoch":1', b'"epoch":2'),
    "of_another_run": renamed(b'"run":"run-1"', b'"run":"run-9"'),
    "no_record": lambda found: b"no record",
    "a_field": renamed(b'"run":"run-1"', b'"run":1'),
    "not_canonical": renamed(b'"epoch":1', b'"epoch": 1'),
    "out_of_order": renamed(b'"seq":', b'"seq":7'),
}


def started(make):
    """The same buffer, for a new process."""

    async def made(root: Path) -> World:
        world = await make(root)
        world.records = journalled.opened(WorkerRecords(world.records.state_dir, fs=world.fs))
        return world

    return made


def first_effect(tried: list, start: int) -> int:
    """Where in `tried`, from `start`, something is first written or sent; its end where nothing is."""
    return next((at for at in range(start, len(tried)) if tried[at][0] in EFFECTS), len(tried))


# the ways a buffer comes to be owed, each with a first line that another follows where it has two
OWED = {
    "write": (owed_buffer("write"), ("append", "look_up", "hello", "send", "trim")),
    "fsync": (owed_buffer("fsync"), ("append", "look_up", "hello", "send", "trim")),
    "fsync_dir": (owed_buffer("fsync_dir"), ("append", "look_up", "hello", "send", "trim")),
    "after_a_start": (started(owed_buffer("write")), ("append", "look_up", "hello", "send", "trim")),
    "first_append": (owed_first_append("fsync_dir"), ("append", "look_up", "hello", "send")),
    "beside_another": (owed_beside_another("fsync"), ("append", "look_up", "send")),
    "recovered_again": (owed_again("events_dir_synced"), ("append", "look_up", "hello", "send", "trim")),
}


@pytest.mark.parametrize(("owed", "use"), [(owed, use) for owed, (_, uses) in OWED.items() for use in uses])
async def test_no_malformed_buffer_is_rested_on_whichever_read_of_the_use_finds_it(
    tmp_path, owed: str, use: str
) -> None:
    make = OWED[owed][0]

    async def reading(world: World, nth: int, change) -> list:
        """Try the use, with `change` made to the file just before the `nth` time it is opened to be
        read; the times it was."""
        opened = []

        def before(step: str, where: str) -> bool:
            if (step, where) == ("open_read", world.path):
                opened.append(where)
                if len(opened) == nth:
                    change()
            return False

        failing, world.fs.failing = world.fs.failing, lambda step, where: before(step, where) or failing(step, where)
        with contextlib.suppress(OSError, UnreadableRecord, ScanFailed):
            await USES[use].attempt(world)
        world.fs.failing = failing
        return opened

    clean = await make(tmp_path / "clean")
    start = len(clean.fs.tried)
    await USES[use].attempt(clean)
    assert USES[use].rested(clean)
    ran = clean.fs.tried[start : first_effect(clean.fs.tried, start)]
    reads = ran.count(("open_read", clean.path))  # what is read after that rests on an earlier one
    assert reads
    # a first line alone that is no record is a torn last one; with another after it, it is damage
    one_line = owed == "first_append" or owed == "beside_another"
    for name, change in MALFORMED.items():
        if one_line and name in ("no_record", "a_field", "not_canonical", "out_of_order"):
            continue
        for nth in range(1, reads + 1):
            world = await make(tmp_path / f"{name}-{nth}")
            file = Path(world.path)
            held = file.read_bytes()
            damaged = lines(change, 0)(held)
            assert len(await reading(world, nth, partial(file.write_bytes, damaged))) >= nth
            assert not USES[use].rested(world), f"{name} at read {nth}: rested on it"
            assert file.read_bytes() == damaged, f"{name} at read {nth}: the file was changed"
            assert world.path not in world.records._held
            for seq in (1, 2):  # another run goes on
                await world.records.buffer_event(event(seq, run="run-3"))
            assert world.records.last_buffered("run-3", 1)["seq"] == 2
            file.write_bytes(held)
            start = len(world.fs.tried)
            await USES[use].attempt(world)
            assert USES[use].rested(world), f"{name} at read {nth}: does not work once it reads well again"
            ran = world.fs.tried[start:]
            effect = first_effect(world.fs.tried, start) - start
            wanted = [("open_read", world.path), ("fsync", world.path), ("fsync_dir", str(file.parent))]
            done = iter(ran[:effect])
            assert all(one in done for one in wanted), f"{name} at read {nth}: not read and synced first: {ran}"


@pytest.mark.parametrize("seq", [3, 4], ids=["the_last_again", "the_next"])
@pytest.mark.parametrize("name", ["of_another_epoch", "of_another_run", "out_of_order"])
async def test_neither_append_takes_a_buffer_whose_last_line_does_not_belong_to_it(
    tmp_path, name: str, seq: int
) -> None:
    world = await owed_buffer("fsync")(tmp_path)  # which holds three events
    file = Path(world.path)
    held = file.read_bytes()
    damaged = lines(MALFORMED[name], -2)(held)
    file.write_bytes(damaged)
    for _ in range(2):
        with pytest.raises(UnreadableRecord):
            await world.records.buffer_event(event(seq))
        assert file.read_bytes() == damaged and world.path not in world.records._held
    file.write_bytes(held)
    await world.records.buffer_event(event(seq))
    assert world.records.last_buffered(RUN, 1)["seq"] == seq


# ---- a look at the directory or the buffer that fails ------------------------------------------------


class Looks:
    """The looks at `path`, however they are made, with where in `tried` each came; the `nth` fails."""

    def __init__(self, patch, path: str, tried: list, nth: int = 0) -> None:
        self.at: list[int] = []

        def failing(look):
            def looked(where, *args, **kwargs):
                if where == path:
                    self.at.append(len(tried))
                    if len(self.at) == nth:
                        raise OSError(errno.EIO, "no look", path)
                return look(where, *args, **kwargs)

            return looked

        for name in ("stat", "lstat"):
            patch.setattr(os, name, failing(getattr(os, name)))


@pytest.mark.parametrize("looked_at", ["directory", "buffer"])
@pytest.mark.parametrize(("owed", "use"), [(owed, use) for owed, (_, uses) in OWED.items() for use in uses])
async def test_a_look_that_fails_is_no_absence_to_the_recovery_of_a_buffer(
    tmp_path, monkeypatch, owed: str, use: str, looked_at: str
) -> None:
    make = OWED[owed][0]

    async def attempt(world: World, nth: int = 0) -> int:
        """Try the use with its `nth` look failing; how many looks came before anything was written or sent."""
        path = os.path.dirname(world.path) if looked_at == "directory" else world.path
        start = len(world.fs.tried)
        with monkeypatch.context() as patch:
            looks = Looks(patch, path, world.fs.tried, nth)
            with contextlib.suppress(OSError, UnreadableRecord, ScanFailed) if nth else contextlib.nullcontext():
                await USES[use].attempt(world)
        effect = first_effect(world.fs.tried, start)
        return sum(at <= effect for at in looks.at)

    count = await attempt(await make(tmp_path / "clean"))
    assert count or looked_at == "buffer"
    for nth in range(1, count + 1):
        world = await make(tmp_path / str(nth))
        held, start = Path(world.path).read_bytes(), len(world.fs.tried)
        assert await attempt(world, nth) >= nth
        failed = world.fs.tried[start:]
        assert not USES[use].rested(world), f"look {nth}: rested on what was not recovered"
        assert Path(world.path).read_bytes() == held, f"look {nth}: the file was changed"
        start = len(world.fs.tried)
        await USES[use].attempt(world)
        assert USES[use].rested(world), f"look {nth}: the next try does not work"
        # the look that failed may have come after a recovery that ran whole; else this try runs it first
        before = world.fs.tried[start : first_effect(world.fs.tried, start)]
        wanted = [("open_read", world.path), ("fsync", world.path), ("fsync_dir", os.path.dirname(world.path))]
        assert any(all(one in done for one in wanted) for done in (iter(failed), iter(before))), (
            f"look {nth}: not read and synced first"
        )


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
    # a file that could not be looked at is not passed over as one that is none
    assert any(one.startswith(f"EIO at lstat {name}/") for one in ran), ran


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


async def test_a_failed_look_at_a_watermark_never_moves_it_down(tmp_path, monkeypatch) -> None:
    records, fs = await worker(tmp_path)
    await records.move_watermark(RUN, 1, 5)
    path = records._watermark_path(RUN, 1)
    with monkeypatch.context() as patch:
        Looks(patch, path, fs.tried, 1)
        with contextlib.suppress(OSError, UnreadableRecord):
            await records.move_watermark(RUN, 1, 3)
    assert records.watermark(RUN, 1) == 5
    await records.move_watermark(RUN, 1, 3)
    assert records.watermark(RUN, 1) == 5


async def test_a_failed_look_at_the_binding_does_not_pass_over_its_sync(tmp_path, monkeypatch) -> None:
    records, fs = await worker(tmp_path)
    fs.fail_once("fsync_dir", records.state_dir, 1, errno.EIO)
    with pytest.raises(OSError):
        await records.see_generation(9)  # renamed, and not made durable
    start = len(fs.tried)
    with monkeypatch.context() as patch:
        Looks(patch, os.path.join(records.state_dir, "binding.json"), fs.tried, 1)
        with pytest.raises((OSError, UnreadableRecord)):
            await records.see_generation(9)
    await records.see_generation(9)
    assert ("fsync_dir", records.state_dir) in fs.tried[start:]


async def test_a_buffer_whose_directory_cannot_be_looked_at_is_found_unreadable_until_it_reads_well(
    tmp_path, monkeypatch
) -> None:
    records, fs = await worker(tmp_path)
    await records.buffer_event(event(1))
    path = records._buffer_path(RUN, 1)
    with monkeypatch.context() as patch:
        Looks(patch, os.path.dirname(path), fs.tried, 1)
        with pytest.raises(UnreadableRecord):
            records.last_buffered(RUN, 1)
    assert records.found_unreadable(again=False)  # which holds every outcome back
    start = len(fs.tried)
    assert not records.found_unreadable()  # which recovers it
    assert ("open_read", path) in fs.tried[start:] and ("fsync", path) in fs.tried[start:]
    await records.buffer_event(event(2))
    assert records.last_buffered(RUN, 1)["seq"] == 2
