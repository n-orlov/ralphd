"""The worker's ingestor looks only for what is owed (PRD A.1, A.2): an acknowledgement wakes no look,
and a look visits only the assignments that owe something.

The worker is the one `serve_forever` wires, its own records, launches, commands, ingestor and session,
on a fake clock. Only its link and its launcher stand in: the test is the controller, and writes what
the launcher reads.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import Callable
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec, engine_records, frames
from ralphd.dist.protocol.durable import REAL, Filesystem, read_record
from ralphd.dist.worker import start
from ralphd.dist.worker.ingest import INGEST_PAUSE, Ingestor
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.worker import Worker
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.counting import passes
from ralphd.testing.distfake.engine import FakeEngine
from ralphd.testing.distfake.launcher_answers import live, reply

pytestmark = pytest.mark.component

ACKS = 100
RETRANSMIT = 5
BACKOFF = 2


class Launcher:
    """One reading for each assignment, ``none`` where the test wrote none. It takes a start only while
    `takes`, and ends an assignment by `end`, the reply to a `cancel` or `stop`."""

    def __init__(self) -> None:
        self.readings: dict[str, dict] = {}
        self.asked: list[str] = []
        self.started: list[str] = []
        self.takes = False
        self.end: dict | Exception | None = None
        self.on_query: Callable[[], None] = lambda: None
        self.hold: asyncio.Event | None = None  # a query is answered once this is set

    async def bind(self) -> None:
        return None

    async def query(self, run: str, assignment: str) -> dict:
        self.asked.append(assignment)
        self.on_query()
        answer = dict(self.readings.get(assignment, reply()))
        if self.hold is not None:
            await self.hold.wait()
        return answer

    async def request(self, message) -> dict:
        if message["verb"] == "start":
            if self.takes:
                self.started.append(message["assignment"])
            return {"ok": self.takes}
        if isinstance(self.end, Exception):
            raise self.end
        self.readings[message["assignment"]] = reply(self.end["state"])
        return dict(self.end)

    async def close(self) -> None:
        return None


class Counted(Ingestor):
    """The worker's ingestor, its looks counted."""

    looks = 0
    looking = False

    async def ingest(self) -> bool:
        self.looks += 1
        self.looking = True
        try:
            return await super().ingest()
        finally:
            self.looking = False


class Wired:
    """The worker of one state directory, started and stopped as often as a test asks."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.state = root / "state"
        self.runs = root / "runs"
        self.state.mkdir()
        self.runs.mkdir()
        self.launcher = Launcher()
        self.sent: list[dict] = []
        self.on_send: Callable[[dict], object] | None = None  # awaited after each frame
        self.engines: dict[int, FakeEngine] = {}
        self.records: WorkerRecords
        self.ingestor: Counted
        self.session = None
        self.task: asyncio.Task[None] | None = None
        monkeypatch.setattr(start, "LauncherClient", lambda **_: self.launcher)
        monkeypatch.setattr(start, "Ingestor", self._ingestor)
        monkeypatch.setattr(start, "stay_linked", self._linked)

    def _ingestor(self, **parts) -> Counted:
        self.ingestor = Counted(**parts, fs=self.fs)
        return self.ingestor

    async def _linked(self, scanner, config, session, **_) -> None:
        self.factory = session
        await asyncio.Event().wait()

    async def open(self, fs: Filesystem = REAL) -> WorkerRecords:
        """A new process's records over the state directory, not yet serving."""
        self.fs = fs
        self.records = WorkerRecords(self.state, fs=fs)
        await self.records.require_format()
        return self.records

    async def serve(self) -> None:
        """Run `serve_forever` over the records `open` gave, until it has made its first look."""
        config = {
            "controller_url": "ws://127.0.0.1:1", "ca_file": None, "node": "node-a",
            "state_dir": str(self.state), "run_root": str(self.runs), "launcher_socket": str(self.state / "socket"),
            "retransmit_interval": RETRANSMIT, "heartbeat_interval": 3600, "backoff_base": BACKOFF,
            "backoff_ceiling": BACKOFF,
        }
        self.clock = FakeClock()
        self.factory = None
        worker = Worker(clock=self.clock, store=self.records, jitter=lambda: 0.0)
        installation = start.Installation(identity="inst-a", catalogue=None, generation=None)
        self.task = asyncio.ensure_future(start.serve_forever(worker, config, installation))
        for _ in passes(2000, "the worker has looked"):
            await asyncio.sleep(0)
            if self.task.done():
                self.task.result()
            if self.factory is not None and self.ingestor.looks:
                break
        await self.idle()

    async def stop(self) -> None:
        if self.session is not None:
            self.session.close()
            self.session = None
        if self.task is not None:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task
            self.task = None

    async def idle(self) -> None:
        """Until no look is made or asked for and nothing that the link started still runs."""
        for _ in passes(20_000, "the worker is idle"):
            for _ in range(10):
                await asyncio.sleep(0)
            busy = self.ingestor.looking or self.ingestor._wake.is_set()
            query = getattr(self.session, "_asking", None)
            if not busy and (self.session is None or not (self.session._again or query)):
                return

    async def interval(self, seconds: float = INGEST_PAUSE) -> None:
        self.clock.advance(seconds)
        await self.idle()

    # ---- the controller ----------------------------------------------------------------------------

    async def link(self) -> None:
        """A welcomed link of a new dial."""
        await self.records.next_attempt()
        self.number = 0
        self.session = self.factory(self.send)
        await self.handle(
            "welcome", version=frames.PROTOCOL_VERSION, catalogue=manifests.CATALOGUE, generation=5, positions=[]
        )

    async def send(self, message: str) -> None:
        frame = codec.decode(message)
        self.sent.append(frame)
        if self.on_send is not None:
            await self.on_send(frame)

    async def handle(self, frame_type: str, **fields) -> None:
        await self.session.handle(
            frames.encode_frame(frame_type, link=1, attempt=self.records.attempt(), **fields).decode()
        )
        await self.idle()

    async def numbered(self, frame_type: str, **fields) -> None:
        self.number += 1
        await self.handle(frame_type, number=self.number, **fields)

    async def link_ack(self, *numbers: int) -> None:
        await self.handle(
            "link_ack", dispositions=[{"number": number, "disposition": "applied"} for number in numbers]
        )

    def of(self, frame_type: str) -> list[dict]:
        return [frame for frame in self.sent if frame["type"] == frame_type]

    # ---- the engines -------------------------------------------------------------------------------

    def engine(self, n: int, events: int, *, hold_at: int | None = None) -> FakeEngine:
        """The started engine of run `n`, which the launcher reads ``live``."""
        script = {"events": events} if hold_at is None else {"events": events, "hold_at": hold_at}
        engine = self.engines[n] = FakeEngine(
            self.runs / f"run-{n}", assignment=f"a-{n}", epoch=1, marker="inst-a",
            payload=codec.canonical_dumps(script).decode(), clock=FakeClock(),
        )
        assert engine.start()
        self.launcher.readings[f"a-{n}"] = live(f"a-{n}")
        return engine

    def exits(self, n: int) -> None:
        """The engine of run `n` runs to its end, and the launcher reads that."""
        for _ in passes(1000, f"the engine of run-{n} is done"):
            if not self.engines[n].step():
                break
        identity = read_record(
            engine_records.identity_path(str(self.runs / f"run-{n}")), engine_records.IDENTITY_FIELDS
        )
        ended = identity["exit"]
        self.launcher.readings[f"a-{n}"] = reply(
            "exited", outcome=ended["outcome"], evidence="record", mark=ended["mark"]
        )

    def record(self, n: int) -> dict:
        return self.records.assignment(f"a-{n}")


@pytest.fixture
async def wired(tmp_path, monkeypatch):
    found = Wired(tmp_path, monkeypatch)
    yield found
    await found.stop()


async def test_a_hundred_link_acks_and_event_acks_cause_no_look_and_no_query(wired) -> None:
    records = await wired.open()
    for n in (1, 2):
        await records.accept(manifests.assignment_frame(n))
    wired.engine(1, 150)
    wired.exits(1)
    wired.engine(2, 1, hold_at=1).step()  # a live one, whose state any look would ask for
    await wired.serve()
    await wired.link()
    assert wired.of("events") and wired.of("finished")
    looks, asked = wired.ingestor.looks, list(wired.launcher.asked)

    for k in range(ACKS):
        await wired.link_ack(wired.of("events")[k]["number"])
    assert len(wired.of("events")) > ACKS, "each ack made room, which was filled"
    for position in range(1, ACKS + 1):
        await wired.handle("event_ack", run="run-1", epoch=1, position=position, generation=6)

    assert wired.records.watermark("run-1", 1) == ACKS
    assert (wired.ingestor.looks, wired.launcher.asked) == (looks, asked)


# ---- what a look visits ------------------------------------------------------------------------------

OPERATIONS = tuple(name for name, found in vars(Filesystem).items() if callable(found) and name[0] != "_")


class Counting(Filesystem):
    """Every operation of the seam, counted."""

    def __init__(self) -> None:
        self.calls: list[str] = []


def _counted(name: str):
    def operation(self, *args, **kwargs):
        self.calls.append(name)
        return getattr(Filesystem, name)(self, *args, **kwargs)

    return operation


for _name in OPERATIONS:
    setattr(Counting, _name, _counted(_name))


class Visits:
    """Containers that count the entries read out of them by walking them."""

    def __init__(self) -> None:
        self.entries = 0

    def watch(self, holder: object) -> None:
        """Put a counting container in the place of every set and dict `holder` keeps."""
        for name, value in list(vars(holder).items()):
            if type(value) in (set, dict):
                setattr(holder, name, self._of(type(value))(value))

    def _of(self, base: type) -> type:
        visits = self

        def walked(method):
            def walk(container, *args):
                for entry in method(container, *args):
                    visits.entries += 1
                    yield entry

            return walk

        class View:
            def __init__(self, container, method) -> None:
                self.container, self.method = container, method

            def __iter__(self):
                return walked(lambda container: iter(self.method(container)))(self.container)

            def __reversed__(self):
                return walked(lambda container: reversed(self.method(container)))(self.container)

        def combined(method):
            def combine(container, other):
                visits.entries += len(container) + len(other)
                return method(container, other)

            return combine

        class Watched(base):
            __iter__ = walked(base.__iter__)

        if base is set:
            for name in ("__or__", "__ror__", "__and__", "__rand__", "__sub__", "__rsub__", "__xor__"):
                setattr(Watched, name, combined(getattr(set, name)))
        else:
            for name in ("keys", "values", "items"):
                setattr(Watched, name, lambda self, method=getattr(dict, name): View(self, method))
        return Watched


def test_the_counting_containers_count_what_is_walked() -> None:
    visits = Visits()
    held = type("Held", (), {})()
    held.one, held.other = {1, 2, 3}, {"a": 1, "b": 2}
    visits.watch(held)

    assert sorted(held.one) == [1, 2, 3] and visits.entries == 3
    assert 4 in held.one | {4} and visits.entries == 7
    assert list(held.other) == ["a", "b"] and visits.entries == 9
    assert list(reversed(held.other.items())) == [("b", 2), ("a", 1)] and visits.entries == 11


async def one_look(wired: Wired, finished: int) -> dict:
    """The work of one look at a worker with `finished` runs that owe nothing, a starting engine and a
    live one, on a welcomed link that has carried every report."""
    records = await wired.open()
    for n in range(1, finished + 3):
        await records.accept(manifests.assignment_frame(n))
    for n in range(1, finished + 1):
        done = {"assignment": f"a-{n}", "epoch": 1, "outcome": "succeeded", "evidence": "child", "final": 0}
        await records.finish(f"a-{n}", done)
        wired.launcher.readings[f"a-{n}"] = reply("exited", outcome="succeeded", evidence="child")
    starting, running = finished + 1, finished + 2
    wired.launcher.readings[f"a-{starting}"] = reply("starting")
    wired.engine(running, 1, hold_at=1).step()
    fs = Counting()
    await wired.open(fs)  # a restarted worker, which owes each tuple its confirmation once
    await wired.serve()
    await wired.link()
    assert len(wired.of("finished")) == finished
    await wired.link_ack(*(frame["number"] for frame in wired.sent if "number" in frame))

    visits = Visits()
    for n in range(1, finished + 1):  # as a process holds them that took each run to its end
        wired.ingestor._done.add(f"a-{n}")
        wired.ingestor._told.add(f"a-{n}")
    for holder in (wired.records, wired.ingestor, wired.session):
        visits.watch(holder)
    looks = wired.ingestor.looks
    fs.calls.clear()
    wired.launcher.asked.clear()
    await wired.interval()

    assert wired.ingestor.looks == looks + 1
    names = {f"a-{starting}": "starting", f"a-{running}": "running"}
    asked = sorted(names.get(one, one) for one in wired.launcher.asked)  # the order is that of the file names
    return {"operations": sorted(fs.calls), "queries": asked, "visited": visits.entries}


async def test_a_look_does_the_same_work_beside_ten_and_a_thousand_finished_runs(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(os, "fsync", lambda fd: None)  # thousands of records are written: durability is not asked
    found = []
    for finished in (10, 1000):
        root = tmp_path / str(finished)
        root.mkdir()
        wired = Wired(root, monkeypatch)
        try:
            found.append(await one_look(wired, finished))
        finally:
            await wired.stop()

    few, many = found
    assert few["queries"] == ["running", "starting"] and few["operations"] and few["visited"]
    assert many == few


# ---- a completion that could not be written ----------------------------------------------------------


class Refusing(Filesystem):
    """A disk that, while `at` is set, lets no assignment record be replaced (``rename``) or not be made
    durable there (``fsync_dir``)."""

    at: str | None = None

    def rename(self, source: str, target: str) -> None:
        self._refuse("rename", os.path.dirname(target))
        super().rename(source, target)

    def fsync_dir(self, directory: str) -> None:
        self._refuse("fsync_dir", directory)
        super().fsync_dir(directory)

    def _refuse(self, operation: str, directory: str) -> None:
        if self.at == operation and os.path.basename(directory) == "assignments":
            raise OSError(5, "refused by the test")


@pytest.mark.parametrize("process", ["the_same", "a_restarted_one"])
@pytest.mark.parametrize("operation", ["rename", "fsync_dir"])
async def test_a_finished_run_whose_completion_write_failed_is_completed(wired, operation: str, process: str) -> None:
    disk = Refusing()
    records = await wired.open(disk)
    await records.accept(manifests.assignment_frame(1))
    wired.engine(1, 2)
    wired.exits(1)
    disk.at = operation
    await wired.serve()
    await wired.link()
    await wired.link_ack(*(frame["number"] for frame in wired.sent if "number" in frame))
    assert not wired.of("finished")
    assert wired.records.completion_owed("a-1")

    if process == "a_restarted_one":
        await wired.stop()
        await wired.open()
        await wired.serve()
        await wired.link()
    else:
        disk.at = None
        await wired.interval()

    assert wired.record(1)["state"] == "finished" and not wired.records.completion_owed("a-1")
    assert [frame["tuple"]["final"] for frame in wired.of("finished")] == [2]
