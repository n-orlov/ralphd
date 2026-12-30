"""A delayed trim cut short at each of its durable steps, by the end of the worker process or by a step
that fails while it lives on, loses nothing that was acknowledged or sent.

The steps are those that a clean trim is recorded to take, with events of the run appended between them.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import os
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec
from ralphd.dist.protocol.durable import UnreadableRecord
from ralphd.dist.worker import start as worker_start
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.worker import Worker
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.counting import passes
from ralphd.testing.distfake.faults import FaultingFilesystem
from ralphd.testing.distfake.fs import PowerLossFilesystem
from tests.component.distributed.test_dist_worker_buffer_facts import RUN, Link
from tests.component.distributed.test_dist_worker_trim_pace import FIRST, encoded, padded
from tests.event_wait import wait_for_event_async

pytestmark = pytest.mark.component

LONG = 700  # the lines are this much longer than usual, so that few of them make a long buffer
HELD = 500  # the events of the buffer: each phase of its trim takes more than one step
TAKEN = FIRST + 280  # the position that makes the trim due
TRIMS = ("create_temp", "write", "fsync", "rename", "fsync_dir")


def longer(seq: int) -> dict:
    return padded(seq, LONG)


class Gone(BaseException):
    """The worker process ends here: nothing of it runs any further."""


class Disk(FaultingFilesystem, PowerLossFilesystem):
    """A disk that knows what a power loss leaves of it. At the operation `at`, counted in `tried`, that
    operation fails, or with `ends` the process ends before it."""

    done_all_the_same: str | None = None  # the target of a rename that is done and says it failed

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.at: int | None = None
        self.ends = self.dead = False

    def _try(self, step: str, path: str) -> None:
        if self.dead:
            raise OSError(errno.EIO, "the process is gone", path)
        super()._try(step, path)
        if self.at == len(self.tried) - 1:
            self.failed = self.at
            if self.ends:
                self.dead = True
                raise Gone
            raise OSError(errno.EIO, f"no {step}", path)

    def unlink(self, path: str) -> None:
        if self.dead:  # a process that is gone removes nothing
            raise OSError(errno.EIO, "the process is gone", path)
        super().unlink(path)

    def rename(self, source: str, target: str) -> None:
        super().rename(source, target)
        if target == self.done_all_the_same:
            self.done_all_the_same, self.failed = None, len(self.tried) - 1
            raise OSError(errno.EIO, "no rename", target)

    def lose_power(self, outcome: str) -> None:
        """`lost`: what was never confirmed goes. `renamed`: so does the content that was never synced,
        but each name in the directories of records stays as it is, a rename or a new file included.
        `kept`: nothing goes, as when the process alone ends."""
        if outcome == "kept":
            return
        if outcome == "renamed":
            for name in ("events", "watermarks"):
                directory = os.path.join(self.root, "state", name)
                if os.path.isdir(directory):
                    self._entries[directory] = self._listed(directory)
        self.power_loss()


class ByHand:
    """Stands where a delayed trim would get its task: the test takes the steps itself."""

    def create_task(self, coroutine):
        coroutine.close()
        return self

    def add_done_callback(self, done) -> None:
        pass


class World:
    """An installation whose worker holds a long buffer of `RUN`, on a `Disk`."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.state, self.runs = root / "state", root / "runs"
        root.mkdir(mode=0o700)
        worker_start.init_installation(str(self.state), str(self.runs))
        self.sent = [longer(seq) for seq in range(FIRST, FIRST + HELD)]  # what was buffered durably
        self.next = FIRST + HELD

    async def open(self) -> World:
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
        await self.records.move_watermark(RUN, 1, TAKEN)  # acknowledged, and the trim is due
        self.from_here = len(self.fs.tried)
        return self

    def append(self) -> None:
        """Buffer the run's next event, turn after turn. One that was refused is tried again."""
        event, turns = longer(self.next), passes(100, "the event is buffered")
        owed = None
        with contextlib.suppress(OSError, UnreadableRecord):
            while owed := self.records._buffer_event(event, owed):
                next(turns)
            self.sent.append(event)
            self.next += 1

    def trim(self, *, until_it_fails: bool = False) -> None:
        """Take the trim's steps, an event of the run appended after each, and a few events once it is
        over. `until_it_fails`: stop as soon as the operation that is to fail has."""
        job = self.records._trims[self.buffer]
        turns, more = passes(100, "the trim ends"), True
        while more:
            next(turns)
            try:
                more = self.records._trim_step(self.buffer, job)
            except (OSError, UnreadableRecord):
                more = False
            if until_it_fails and self.fs.failed is not None:
                return
            self.append()
            if until_it_fails and self.fs.failed is not None:
                return
        for _ in range(3):
            self.append()

    def operations(self) -> list[tuple[str, str]]:
        return [(step, os.path.relpath(path, self.root)) for step, path in self.fs.tried[self.from_here :]]


def durable_steps(world: World) -> list[int]:
    """Where in `world.fs.tried` the trim's durable steps are: the making of the new file, its writes and
    syncs, the rename that puts it in the buffer's place and the directory's sync after that."""
    events, found, renamed = os.path.dirname(world.buffer), [], False
    for at in range(world.from_here, len(world.fs.tried)):
        step, path = world.fs.tried[at]
        new = os.path.basename(path).startswith(".")
        if (
            (step in ("create_temp", "rename") and path == world.buffer)
            or (step in ("write", "fsync") and new)
            or (step == "fsync_dir" and path == events and renamed)
        ):
            found.append(at)
            renamed = step == "rename"
    return found


async def clean(root: Path) -> tuple[World, list[int]]:
    """A trim that nothing stops, and where its durable steps are."""
    world = await World(root).open()
    world.trim()
    steps = durable_steps(world)
    taken = [world.fs.tried[at][0] for at in steps]
    assert set(taken) == set(TRIMS) and taken.count("write") > 1 and taken.count("fsync") > 1, taken
    assert taken[-2:] == ["rename", "fsync_dir"]
    assert Path(world.buffer).read_bytes() == encoded(world.sent[TAKEN - FIRST :])
    assert len(world.sent) > HELD + 3, "nothing was appended during the trim"
    return world, steps


def leftovers(world: World) -> list[str]:
    return [name for name in os.listdir(world.state / "events") if name.startswith(".")]


async def start(world: World, monkeypatch) -> WorkerRecords:
    """A new worker process over what is there, started as `serve_forever` starts one, up to its link."""
    linked = asyncio.Event()

    async def link(*args, **kwargs) -> None:
        linked.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(worker_start, "stay_linked", link)
    records = WorkerRecords(world.state)
    config = {
        "node": "node-a", "controller_url": "ws://127.0.0.1:9", "state_dir": str(world.state),
        "run_root": str(world.runs), "launcher_socket": str(world.root / "launcher.sock"), "ca_file": None,
        "heartbeat_interval": 1000, "heartbeat_deadline": 3000, "backoff_base": 1, "backoff_ceiling": 4,
        "retransmit_interval": 5,
    }
    installation = worker_start.check_installation(str(world.state), str(world.runs))
    worker = Worker(clock=FakeClock(), store=records)
    running = asyncio.ensure_future(worker_start.serve_forever(worker, config, installation))
    try:
        await wait_for_event_async(lambda: linked.is_set() or running.done() or None, what="the worker's start")
    finally:
        running.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await running
    return records


async def nothing_is_lost(world: World, records: WorkerRecords, *, in_flight: bool) -> None:
    """The position that was acknowledged and every event from it on are there once and in order, and the
    events above it are sent once each. `in_flight`: the event that was being appended may be there too."""
    position = records.watermark(RUN, 1)
    assert position == TAKEN
    held = Path(records._buffer_path(RUN, 1)).read_bytes()
    found = [codec.decode(line) for line in held.split(b"\n")[:-1]]
    wanted = [longer(seq) for seq in range(found[0]["seq"], world.next)]
    assert found[0]["seq"] <= position
    assert found == wanted or (in_flight and found == [*wanted, longer(world.next)]), (
        [one["seq"] for one in found], world.next)
    assert wanted == world.sent[found[0]["seq"] - FIRST :]
    link = Link(records, window=10)
    await link.welcome()
    turns = passes(1000, "every event is acknowledged")
    while link.unacked:
        next(turns)
        await link.ack()
    assert link.events() == list(range(position + 1, found[-1]["seq"] + 1))


@pytest.mark.parametrize("outcome", ["kept", "lost", "renamed"])
async def test_a_worker_that_ends_at_a_step_of_a_trim_has_every_event_after_its_start(
    tmp_path, monkeypatch, outcome: str
) -> None:
    recorded, steps = await clean(tmp_path / "clean")
    # before each step, and after it: before whatever is done next
    ends = sorted({at + after for at in steps for after in (0, 1)})
    left = 0
    for at in ends:
        world = await World(tmp_path / str(at)).open()
        world.fs.at, world.fs.ends = at, True
        with contextlib.suppress(Gone):
            world.trim()
        assert world.fs.dead, f"the process did not end at {recorded.operations()[at - recorded.from_here]}"
        world.fs.lose_power(outcome)
        left += bool(leftovers(world))
        records = await start(world, monkeypatch)
        assert leftovers(world) == [], recorded.operations()[at - recorded.from_here]
        await nothing_is_lost(world, records, in_flight=True)
    assert left or outcome == "lost", "no end left the new file behind"


async def failing_steps(root: Path) -> tuple[World, list[int]]:
    """The trim's durable steps, and the sync of an event that is appended while it runs."""
    recorded, steps = await clean(root)
    appends = [at for at in range(recorded.from_here, steps[-1]) if recorded.fs.tried[at] == ("fsync", recorded.buffer)]
    assert appends, "no event was synced while the trim ran"
    return recorded, sorted({*steps, appends[0], appends[-1]})


@pytest.mark.parametrize("outcome", ["lost", "renamed"])
@pytest.mark.parametrize("when", ["at_once", "after_more_events"])
async def test_a_failed_step_of_a_trim_and_then_a_power_loss_lose_nothing(
    tmp_path, when: str, outcome: str
) -> None:
    recorded, steps = await failing_steps(tmp_path / "clean")
    # the last is the rename once more: it says it failed, and was done
    for case, at in enumerate([*steps, None]):
        name = "a rename that was done" if at is None else recorded.operations()[at - recorded.from_here]
        world = await World(tmp_path / str(case)).open()
        if at is None:
            world.fs.done_all_the_same = world.buffer
        world.fs.at = at
        world.trim(until_it_fails=when == "at_once")
        assert world.fs.failed is not None and at in (None, world.fs.failed), f"{name}: the fault never came"
        if when == "after_more_events":
            before = world.next
            world.append()
            assert world.next == before + 1, f"nothing is appended after {name}"
        world.fs.lose_power(outcome)
        records = WorkerRecords(world.state)
        # the append that failed may have left its line, which was never sent
        await nothing_is_lost(world, records, in_flight=True)
