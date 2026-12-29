"""The table of faults over the recovery of an event buffer that a failed append left owed
(``ralphd.testing.distfake.faults``), for every use that rests on it.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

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
    return line(world.of["next"]) in Path(world.path).read_bytes()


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
