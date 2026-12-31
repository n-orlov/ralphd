"""A step that fails under a watermark record leaves it owed: before a trim, a position in a `hello` or
the next ack rests on it, it is read again and it and its directory are synced, and a power loss before or
after that takes back nothing that was rested on.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec
from ralphd.dist.protocol.durable import UnreadableRecord
from ralphd.dist.worker.records import ScanFailed, WorkerRecords
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.counting import passes
from ralphd.testing.distfake.faults import EFFECTS, RECOVERY
from tests.component.distributed.test_dist_worker_buffer_facts import RUN
from tests.component.distributed.test_dist_worker_trim_crashes import OUTCOMES, ByHand, Disk
from tests.component.distributed.test_dist_worker_trim_pace import FIRST, encoded, padded

pytestmark = pytest.mark.component

SHORT, LONG = 10, 500  # the events of a buffer that an ack trims itself, and of one that is trimmed later
FAILS = (OSError, UnreadableRecord, ScanFailed)
FAULTS = ("write", "fsync", "rename", "rename_done", "fsync_dir")


def longer(seq: int) -> dict:
    return padded(seq, 700)


class World:
    """A worker with a buffer and, once `taken`, a watermark that a trim has rested on."""

    def __init__(self, root: Path, held: int) -> None:
        self.root, self.state = root, root / "state"
        self.sent = [longer(seq) for seq in range(FIRST, FIRST + held)]
        # the position that is taken first, the one whose record fails and the next one
        self.first, self.failing, self.next = (FIRST + held * part // 10 for part in (6, 7, 8))
        self.rested = 0

    async def open(self, *, taken: bool) -> World:
        self.state.mkdir(parents=True)
        first = WorkerRecords(self.state)
        await first.bind(manifests.CATALOGUE, 5)
        await first.accept(manifests.assignment_frame(1))
        (self.state / "events").mkdir()
        self.buffer = first._buffer_path(RUN, 1)
        Path(self.buffer).write_bytes(encoded(self.sent))
        self.fs = Disk(self.root)
        self.records = WorkerRecords(self.state, fs=self.fs)
        assert self.records.last_buffered(RUN, 1) == self.sent[-1]
        self.records.task_group = ByHand()
        self.record = self.records._watermark_path(RUN, 1)
        if taken:
            await self.records.move_watermark(RUN, 1, self.first)
            self.rested = self.first  # acknowledged: a long buffer's trim is due, a short one was trimmed
        return self

    async def fail(self, fault: str) -> None:
        """Take the position `failing`, with one step of its record's write failing."""
        directory, new = os.path.dirname(self.record), f".{os.path.basename(self.record)}."
        hit = []

        def failing(step: str, path: str) -> bool:
            of_the_record = {
                "write": os.path.basename(path).startswith(new),
                "fsync": os.path.basename(path).startswith(new),
                "rename": path == self.record,
                "fsync_dir": path == directory,
            }.get(step, False)
            if step != fault or not of_the_record or hit:
                return False
            hit.append(step)
            return True

        if fault == "rename_done":
            self.fs.done_all_the_same = self.record
        self.fs.failing = failing
        with pytest.raises(OSError):
            await self.records.move_watermark(RUN, 1, self.failing)
        assert hit or (fault == "rename_done" and self.fs.done_all_the_same is None), "the fault never came"

    def first_seq(self) -> int:
        return codec.decode(Path(self.buffer).read_bytes().split(b"\n")[0])["seq"]


async def ack(world: World) -> None:
    """The next ack, of a higher position."""
    await world.records.move_watermark(RUN, 1, world.next)
    drive(world)
    world.rested = max(world.rested, world.first_seq())


async def trim(world: World) -> None:
    """An ack that repeats an earlier position: it writes no record, and trims by the one there is."""
    await world.records.move_watermark(RUN, 1, world.first)
    drive(world)
    world.rested = max(world.rested, world.first_seq())


async def hello(world: World) -> None:
    async with world.records.scan() as scan:
        found = scan.snapshot()
    positions = [one["position"] for one in found.watermarks]
    world.fs.sent("hello")
    world.rested = max(world.rested, *positions, 0)


async def delayed(world: World) -> None:
    """The steps of a delayed trim that was running when the record failed; it reads the watermark. Where
    a failure dropped it, the repeated ack starts the next."""
    if world.buffer not in world.records._trims:
        await world.records.move_watermark(RUN, 1, world.first)
    drive(world)
    world.rested = max(world.rested, world.first_seq())


def drive(world: World) -> None:
    """Take the steps of the delayed trim, where one was started, until it is over."""
    job = world.records._trims.get(world.buffer)
    turns = passes(100, "the trim ends")
    while job is not None and world.records._trim_step(world.buffer, job):
        next(turns)


USES = {"ack": (ack, SHORT), "trim": (trim, SHORT), "hello": (hello, SHORT), "delayed": (delayed, LONG)}


def confirmed(world: World, ops: list[tuple[str, str]], *, there: bool) -> None:
    """Before the first of `ops` that writes or sends: the record, where one is `there`, was read and then
    synced, and after that its directory."""
    effect = next((at for at, (step, _) in enumerate(ops) if step in EFFECTS), len(ops))
    wanted = [("open_read", world.record), ("fsync", world.record)] if there else []
    wanted += [("fsync_dir", os.path.dirname(world.record))]
    left = list(wanted)
    for one in ops[:effect]:
        if left and one == left[0]:
            del left[0]
    assert not left, (left, ops[: effect + 1])


def whole_after_a_power_loss(world: World, outcome: str) -> None:
    world.fs.failing = lambda step, path: False
    world.fs.lose_power(outcome)
    records = WorkerRecords(world.state)
    position = records.watermark(RUN, 1)
    assert position >= world.rested, "the watermark is below one that was rested on"
    found = records.buffer(RUN, 1)
    assert found == world.sent[found[0]["seq"] - FIRST :]  # to the last, in order
    assert not position or found[0]["seq"] <= position, "the event at the watermark is gone"


@pytest.mark.parametrize("outcome", OUTCOMES)
@pytest.mark.parametrize("record", ["held", "first"])
@pytest.mark.parametrize("fault", FAULTS)
async def test_a_power_loss_before_a_failed_watermark_record_is_confirmed_takes_nothing_rested_on(
    tmp_path, fault: str, record: str, outcome: str
) -> None:
    world = await World(tmp_path / "world", SHORT).open(taken=record == "held")
    await world.fail(fault)
    whole_after_a_power_loss(world, outcome)


@pytest.mark.parametrize("record", ["held", "first"])
@pytest.mark.parametrize("fault", FAULTS)
@pytest.mark.parametrize("use", USES)
async def test_a_failed_watermark_record_is_confirmed_before_it_is_used(
    tmp_path, use: str, fault: str, record: str
) -> None:
    if use == "delayed" and record == "first":
        return  # no trim runs before a first position was taken
    act, held = USES[use]
    for outcome in OUTCOMES:
        world = await World(tmp_path / outcome, held).open(taken=record == "held")
        await world.fail(fault)
        there, start = os.path.exists(world.record), len(world.fs.tried)
        await act(world)
        confirmed(world, world.fs.tried[start:], there=there)
        whole_after_a_power_loss(world, outcome)


# ---- what is owed is discharged by the recovery alone ------------------------------------------------


async def owed(root: Path, held: int) -> World:
    world = await World(root, held).open(taken=True)
    await world.fail("fsync_dir")
    return world


def recovery(world: World, ops: list[tuple[str, str]]) -> list[int]:
    """Where in `ops` the watermark's recovery is: what reads or syncs the record, its directory or the
    state directory before anything is written or sent."""
    ours = {world.record, os.path.dirname(world.record), str(world.state)}
    found = []
    for at, (step, path) in enumerate(ops):
        if step in EFFECTS:
            break
        if step in RECOVERY and path in ours:
            found.append(at)
    return found


def whole_at(world: World, ops: list[tuple[str, str]]) -> int:
    """Where in `ops` the recovery of the record is whole: it was read, then it, its directory and that
    one's entry were synced. A later failure of the same try finds nothing owed."""
    left = [
        ("open_read", world.record), ("fsync", world.record), ("fsync_dir", os.path.dirname(world.record)),
        ("fsync_dir", str(world.state)),
    ]
    for at, one in enumerate(ops):
        if left and one == left[0]:
            del left[0]
            if not left:
                return at
    raise AssertionError((left, ops))


@pytest.mark.parametrize("use", USES)
async def test_nothing_rests_on_a_watermark_whose_recovery_failed(tmp_path, use: str) -> None:
    act, held = USES[use]
    clean = await owed(tmp_path / "clean", held)
    start = len(clean.fs.tried)
    await act(clean)
    ran = clean.fs.tried[start:]
    places = recovery(clean, ran)
    assert {ran[at][0] for at in places} >= {"lstat", "open_read", "read_open", "open_append", "fsync", "fsync_dir"}
    whole = whole_at(clean, ran)
    assert places[0] < whole < places[-1] + 1
    for at in places:
        name = (ran[at][0], os.path.relpath(ran[at][1], clean.state))
        world = await owed(tmp_path / str(at), held)
        start, before = len(world.fs.tried), Path(world.buffer).read_bytes()
        world.fs.at = start + at
        with pytest.raises(FAILS):
            await act(world)
        assert world.fs.failed == start + at, name
        assert not [one for one in world.fs.tried[start:] if one[0] in EFFECTS], name
        assert Path(world.buffer).read_bytes() == before and world.rested == world.first, name
        owed_still = world.record in world.records._files_owed
        assert owed_still or at > whole, name  # nothing but a whole recovery discharged it

        start = len(world.fs.tried)
        await act(world)
        if owed_still:  # else the failed try had read and synced it, before the step that failed
            confirmed(world, world.fs.tried[start:], there=True)
        assert world.rested > 0 and world.record not in world.records._files_owed, name
        whole_after_a_power_loss(world, "lost")
