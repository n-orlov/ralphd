"""A delayed trim cut short at each of its durable steps, by the end of the worker process or by a step
that fails while it lives on, loses nothing that was acknowledged or sent.

The steps are those that a clean trim is recorded to take, with events of the run appended between them.
The worker is linked to a real controller, one before the trim and one after the restart: what is
committed is what the controller's catalogue holds.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import os
from collections import deque
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import links
from ralphd.dist.protocol import codec
from ralphd.dist.protocol.durable import Filesystem, UnreadableRecord
from ralphd.dist.worker import start as worker_start
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.scan import Scanner
from ralphd.dist.worker.session import Session
from ralphd.dist.worker.worker import Worker
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.counting import passes, settled
from ralphd.testing.distfake.faults import FaultingFilesystem
from ralphd.testing.distfake.fs import PowerLossFilesystem
from ralphd.testing.distfake.launcher_answers import ScriptedLauncher, live
from tests.component.distributed.test_dist_controller_queries import Connection, Plane
from tests.component.distributed.test_dist_worker_buffer_facts import RUN
from tests.component.distributed.test_dist_worker_trim_pace import Unsynced, encoded, padded
from tests.event_wait import wait_for_event_async

pytestmark = pytest.mark.component

FIRST = 1_000  # so that every seq here has the same width
LONG = 9_700  # the lines are this much longer than usual, so that few of them make a long buffer
HELD = 50  # the events of the buffer: each phase of its trim takes more than one step
TAKEN = FIRST + 28  # the position that makes the trim due
SENT = 4  # the events that were sent and committed before the trim runs, and whose acks never came
TRIMS = ("create_temp", "write", "fsync", "rename", "fsync_dir")
PARTS = 3  # of the steps of a test, so that none of its items runs long: together they run all of them


def longer(seq: int) -> dict:
    return padded(seq, LONG)


class Gone(BaseException):
    """The worker process ends here: nothing of it runs any further."""


class Unasked(Filesystem):
    """Makes no sync of its own: a `Disk` says itself what one keeps, and there are many."""

    def fsync(self, fd: int) -> None:
        pass

    def fsync_dir(self, directory: str) -> None:
        pass


class Disk(FaultingFilesystem, PowerLossFilesystem, Unasked):
    """A disk that knows what a power loss leaves of it. At the operation `at`, counted in `tried`, that
    operation fails, or with `ends` the process ends before it."""

    done_all_the_same: str | None = None  # the target of a rename that is done and says it failed

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.at: int | None = None
        self.ends = self.dead = False
        self._written: dict[object, bytes] = {}  # file -> what was written to it, synced or not

    def write(self, fd: int, data: bytes) -> None:
        super().write(fd, data)
        file = self._files[os.fstat(fd).st_ino]
        self._written[file] = self._written.get(file, file.content) + data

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
        """A power loss that keeps or loses each kind of what was never confirmed (`OUTCOMES`): the names in
        the directories of records, a rename or a new file among them, and what was written to a file."""
        names, contents = OUTCOMES[outcome]
        if names:
            for name in ("events", "watermarks"):
                directory = os.path.join(self.root, "state", name)
                if os.path.isdir(directory):
                    self._entries[directory] = self._listed(directory)
        if contents:
            for file, content in self._written.items():
                file.content = content
        self.power_loss()
        self._written.clear()


# what a power loss keeps of what was never confirmed: (the names, what was written to the files)
OUTCOMES = {
    "kept": (True, True), "lost": (False, False), "renamed": (True, False), "written": (False, True),
}


class ByHand:
    """Stands where a delayed trim would get its task: the test takes the steps itself."""

    def create_task(self, coroutine):
        coroutine.close()
        return self

    def add_done_callback(self, done) -> None:
        pass


class Held(Connection):
    """The controller's end of a connection: what it sends directly, its `welcome`, is kept."""

    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    async def send(self, message, text=None) -> None:
        self.messages.append(message)


class Committing:
    """A real controller, whose catalogue has the events of `RUN` up to `TAKEN` committed, and the links
    to it of the workers that hold the run one after the other."""

    def __init__(self, directory: Path) -> None:
        directory.mkdir()
        self.plane = Plane(directory)
        with self.plane.plans as conn:
            conn.executemany(
                "INSERT INTO events (run_id, epoch, seq, content) VALUES (?, 1, ?, ?)",
                [(RUN, seq, content(seq)) for seq in range(1, TAKEN + 1)],
            )
            conn.execute("INSERT INTO event_cursors (run_id, epoch, cursor) VALUES (?, 1, ?)", (RUN, TAKEN))

    async def link(self, records: WorkerRecords, runs: Path, *, window: int) -> Linked:
        """A new welcomed link of the worker with `records`, its `hello` that of a real scan."""
        launcher = ScriptedLauncher()
        launcher.answers(RUN, "a-1", live("a-1"))
        clock = FakeClock()
        scanner = Scanner(
            store=records, bind=launcher.bind, query=launcher.query, run_root=runs, node="node-a",
            identity="inst-a", clock=clock,
        )
        said: list[str] = []

        async def dialled(attempt: int) -> int:
            return attempt

        async def say(message: str) -> None:
            said.append(message)

        scanned = await scanner.hello(await records.dial(dialled), say)
        assert scanned.failed is None, scanned.failed
        plane, connection = self.plane, Held()
        admission, link = links.accept_hello(plane.controller, plane.ledger, said[0], connection)
        assert admission.outcome == "admitted", admission
        await links.admit(plane.controller, plane.ledger, admission, link, connection)
        linked = Linked(plane, records, clock, window)
        [welcome] = connection.messages
        await linked.session.handle(welcome)
        return linked

    def committed(self) -> int:
        """The last committed event of `RUN`, all of them from the first on being there once each."""
        rows = self.plane.rows("SELECT seq, content FROM events WHERE run_id = ? AND epoch = 1 ORDER BY seq", (RUN,))
        assert [tuple(row) for row in rows] == [(seq, content(seq)) for seq in range(1, len(rows) + 1)]
        assert self.plane.rows("SELECT cursor FROM event_cursors WHERE run_id = ?", (RUN,)) == [(len(rows),)]
        return len(rows)


def content(seq: int) -> str:
    return f'{{"n":{seq}}}'


class Linked:
    """The worker's end of one link to the controller of `plane`."""

    def __init__(self, plane: Plane, records: WorkerRecords, clock: FakeClock, window: int) -> None:
        self.plane = plane
        self.sent: list[int] = []  # the event of each `events` frame
        self.waiting: deque[str] = deque()  # what the controller has not received yet
        self.session = Session(
            store=records, launches=None, send=self.send, node="node-a", identity="inst-a", clock=clock,
            retransmit_interval=5, window=window, read_event=lambda record: {"n": record["seq"]},
        )

    async def send(self, message: str) -> None:
        frame = codec.decode(message)
        if frame["type"] == "events":
            self.sent += [one["seq"] for one in frame["events"]]
        self.waiting.append(message)

    def received(self) -> list[str]:
        """The controller takes what was sent, and applies each frame; its answers."""
        answers = []
        while self.waiting:
            message = self.waiting.popleft()
            assert links.receive(self.plane.controller, self.plane.ledger, "node-a", "inst-a", message)
            outbox = self.plane.controller.links["inst-a"].outbox
            while not outbox.empty():
                answer = outbox.get_nowait()
                for one in codec.decode(answer).get("dispositions", ()):
                    assert one["disposition"] == "applied", (answer, message)
                answers.append(answer)
        return answers

    async def drain(self) -> None:
        """Until neither end has anything left to say."""
        turns = passes(1000, "every event is committed and acknowledged")
        while answers := self.received():
            next(turns)
            for answer in answers:
                await self.session.handle(answer)


class World:
    """An installation whose worker holds a long buffer of `RUN`, on a `Disk`, and its controller."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.state, self.runs = root / "state", root / "runs"
        root.mkdir(mode=0o700)
        worker_start.init_installation(str(self.state), str(self.runs))
        self.sent = [longer(seq) for seq in range(FIRST, FIRST + HELD)]  # what was buffered durably
        self.next = FIRST + HELD
        self.controller = Committing(root.parent / f"{root.name}-controller")

    async def open(self) -> World:
        first = WorkerRecords(self.state)
        await first.bind(manifests.CATALOGUE, 5)
        await first.accept(manifests.assignment_frame(1))
        await first.mark_live("a-1")
        (self.state / "events").mkdir()
        self.buffer = first._buffer_path(RUN, 1)
        Path(self.buffer).write_bytes(encoded(self.sent))
        self.fs = Disk(self.root)
        self.records = WorkerRecords(self.state, fs=self.fs)
        assert self.records.last_buffered(RUN, 1) == self.sent[-1]
        self.records.task_group = ByHand()
        await self.records.move_watermark(RUN, 1, TAKEN)  # acknowledged, and the trim is due
        self.linked = await self.controller.link(self.records, self.runs, window=0)
        await self.send(SENT)
        self.from_here = len(self.fs.tried)
        return self

    async def send(self, window: int) -> None:
        """Send events above the watermark until `window` of them were sent on this link. The controller
        commits them, and none of its acks comes back."""
        self.linked.session.window = window
        await self.linked.session.publish()
        self.linked.received()
        self.committed = self.controller.committed()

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
    world.controller.plane.close()
    return world, steps


def leftovers(world: World) -> list[str]:
    return [name for name in os.listdir(world.state / "events") if name.startswith(".")]


async def start(world: World, monkeypatch) -> WorkerRecords:
    """A new worker process over what is there, started as `serve_forever` starts one, up to its link.
    Nothing ends this one, so its syncs are not made."""
    linked = asyncio.Event()

    async def link(*args, **kwargs) -> None:
        linked.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(worker_start, "stay_linked", link)
    records = WorkerRecords(world.state, fs=Unsynced())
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


async def nothing_is_lost(world: World, records: WorkerRecords, *, in_flight: bool) -> bool:
    """The position that was acknowledged and every event from it on are there once and in order, and the
    controller commits each event above it once, the next one of the run too. `in_flight`: the event that
    was being appended may be there as well; whether it is."""
    position = records.watermark(RUN, 1)
    assert position == TAKEN
    held = Path(records._buffer_path(RUN, 1)).read_bytes()
    found = [codec.decode(line) for line in held.split(b"\n")[:-1]]
    wanted = [longer(seq) for seq in range(found[0]["seq"], world.next)]
    assert found[0]["seq"] <= position
    more = in_flight and found == [*wanted, longer(world.next)]
    assert found == wanted or more, ([one["seq"] for one in found], world.next)
    assert wanted == world.sent[found[0]["seq"] - FIRST :]
    world.linked.session.close()
    last = found[-1]["seq"] + 1
    await records.buffer_event(longer(last))
    before = world.controller.committed()
    assert before == world.committed >= TAKEN + SENT
    linked = await world.controller.link(records, world.runs, window=32)
    await linked.drain()
    linked.session.close()
    await settled(records)
    # none that is committed is sent again, and none is sent twice
    assert linked.sent == list(range(before + 1, last + 1))
    assert world.controller.committed() == records.watermark(RUN, 1) == last
    assert Path(records._buffer_path(RUN, 1)).read_bytes() == encoded([longer(last)])
    world.controller.plane.close()
    return more


@pytest.mark.parametrize("part", range(PARTS))
@pytest.mark.parametrize("outcome", OUTCOMES)
async def test_a_worker_that_ends_at_a_step_of_a_trim_has_every_event_after_its_start(
    tmp_path, monkeypatch, outcome: str, part: int
) -> None:
    recorded, steps = await clean(tmp_path / "clean")
    # before each step, and after it: before whatever is done next
    ends = sorted({at + after for at in steps for after in (0, 1)})
    # from the making of each new file to its rename
    new_files = list(zip(
        *([at for at in steps if recorded.fs.tried[at][0] == step] for step in ("create_temp", "rename")),
        strict=True,
    ))
    assert new_files
    assert ends[part::PARTS], f"no end of the {len(ends)} is left for this part"
    for at in ends[part::PARTS]:
        world = await World(tmp_path / str(at)).open()
        world.fs.at, world.fs.ends = at, True
        with contextlib.suppress(Gone):
            world.trim()
        assert world.fs.dead, f"the process did not end at {recorded.operations()[at - recorded.from_here]}"
        world.fs.lose_power(outcome)
        # the new file is left behind by an end after its making and before its rename, where names are kept
        between = any(made < at <= renamed for made, renamed in new_files)
        assert bool(leftovers(world)) == (OUTCOMES[outcome][0] and between), at
        records = await start(world, monkeypatch)
        assert leftovers(world) == [], recorded.operations()[at - recorded.from_here]
        await nothing_is_lost(world, records, in_flight=True)


async def failing_steps(root: Path) -> tuple[World, list[int]]:
    """The trim's durable steps, and the sync of an event that is appended while it runs."""
    recorded, steps = await clean(root)
    appends = [at for at in range(recorded.from_here, steps[-1]) if recorded.fs.tried[at] == ("fsync", recorded.buffer)]
    assert appends, "no event was synced while the trim ran"
    return recorded, sorted({*steps, appends[0], appends[-1]})


@pytest.mark.parametrize("part", range(PARTS))
@pytest.mark.parametrize("outcome", OUTCOMES)
@pytest.mark.parametrize("when", ["at_once", "after_more_events"])
async def test_a_failed_step_of_a_trim_and_then_a_power_loss_lose_nothing(
    tmp_path, monkeypatch, when: str, outcome: str, part: int
) -> None:
    recorded, steps = await failing_steps(tmp_path / "clean")
    # the last is the rename once more: it says it failed, and was done
    cases = list(enumerate([*steps, None]))[part::PARTS]
    assert cases, f"no step of the {len(steps) + 1} is left for this part"
    for case, at in cases:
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
            await world.send(2 * HELD)  # all there are
            assert world.committed == world.next - 1, f"not every event is sent after {name}"
        world.fs.lose_power(outcome)
        records = await start(world, monkeypatch)
        # the append that failed may have left its line, which was never sent
        unconfirmed = await nothing_is_lost(world, records, in_flight=when == "at_once")
        # a line whose sync failed is there after the loss that keeps it, and only then
        of_an_append = at is not None and recorded.fs.tried[at] == ("fsync", recorded.buffer)
        assert unconfirmed == (when == "at_once" and OUTCOMES[outcome][1] and of_an_append), name
