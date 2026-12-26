"""The worker's ingestion of engine events into its buffer (PRD P.10).

A fake engine writes the source and its mark in this process, the worker's records and ingestion are
the real ones, and what the worker reports reaches a real controller over a link carried by hand. The
launcher's reading is made from the engine's identity record, as the launcher makes it.
"""

from __future__ import annotations

import asyncio
import builtins
import contextlib
import hashlib
import io
import mmap
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import assignments, links
from ralphd.dist.controller.admin_server import Admin
from ralphd.dist.controller.classification import Classified
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Ledger
from ralphd.dist.protocol import codec, engine_records, frames, seam
from ralphd.dist.protocol.durable import Filesystem, read_record
from ralphd.dist.protocol.manifest import ACK_REFUSAL_KIND, HISTORY_KIND
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import consistency
from ralphd.dist.worker.ingest import INGEST_PAUSE, Ingestor
from ralphd.dist.worker.records import ScanFailed, WorkerRecords
from ralphd.dist.worker.session import Session
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.engine import FakeEngine, read_oracle
from ralphd.testing.distfake.launcher_answers import holder, live, reply
from tests.component.distributed import test_dist_worker_start as starting
from tests.event_wait import wait_for_event_async

pytestmark = pytest.mark.component

LOST = [("run-1", "history_unavailable")]


class Rig:
    """node-a's worker with its record of assignment a-1, whose engine writes into `run_dir`, and the
    controller it reports to: `link` opens one, and every frame the worker sends on it is judged."""

    def __init__(self, path, ledger: Ledger) -> None:
        self.ledger = ledger
        self.run_root = path / "runs"
        self.run_dir = str(self.run_root / "run-1")
        (path / "state").mkdir()
        self.state = path / "state"
        self.records = WorkerRecords(self.state)
        self.controller = Controller(clock=FakeClock(), node_auth="none")
        self.session: Session | None = None
        self.sent: list[tuple[frames.Frame, str]] = []  # with the class the controller gave it
        self.state_override: str | None = None
        self.reads_launcher = False  # whether a link's session reports completion tuples
        self.clock = FakeClock()
        self.ingestor = self._ingestor()

    def _ingestor(self, fs: Filesystem | None = None) -> Ingestor:
        return Ingestor(
            store=self.records,
            query=self.query,
            report=self.report,
            run_root=self.run_root,
            clock=self.clock,
            **({} if fs is None else {"fs": fs}),
        )

    async def prepare(self) -> None:
        await self.records.bind(manifests.CATALOGUE, 5)
        await self.records.accept(manifests.assignment_frame(1))

    def restart(self) -> None:
        """A new worker process over the same state directory, with no link."""
        self.records = WorkerRecords(self.state)
        self.session = None
        self.ingestor = self._ingestor()

    def engine(self, events: int = 3, *, fs: Filesystem | None = None, hold_at: int | None = None) -> FakeEngine:
        script = {"events": events} if hold_at is None else {"events": events, "hold_at": hold_at}
        return FakeEngine(
            self.run_dir,
            assignment="a-1",
            epoch=1,
            marker="inst-a",
            payload=codec.canonical_dumps(script).decode(),
            clock=FakeClock(),
            **({} if fs is None else {"fs": fs}),
        )

    async def query(self, run: str, assignment: str) -> dict:
        identity = read_record(engine_records.identity_path(self.run_dir), engine_records.IDENTITY_FIELDS)
        if self.state_override is not None:
            return reply(self.state_override, by=holder(assignment))
        if identity is None:
            return reply("none")
        ended = identity["exit"]
        if ended is None:
            return live(assignment)
        return reply("exited", outcome=ended["outcome"], evidence="record", mark=ended["mark"])

    async def link(self, *, attempt: int = 1, evidence: tuple = ()) -> str:
        """A hello of the node's three healthy entries, welcomed; the admission's outcome."""
        entries = [manifests.assignment_entry(n) for n in (1, 2, 3)]
        welcomes: list[str] = []

        class Connection:
            transport = None

            async def send(self, message, text=None) -> None:
                welcomes.append(message)

        connection = Connection()
        connection.transport = type("Cut", (), {"abort": staticmethod(lambda: None)})()
        message = manifests.hello(entries, attempt=attempt, evidence=list(evidence))
        admission, link = links.accept_hello(self.controller, self.ledger, message, connection)
        if admission.outcome == "admitted":
            await links.welcome(self.controller, admission, link, connection)
            self.session = Session(
                store=self.records, launches=None, send=self.receive, node="node-a", identity="inst-a",
                clock=FakeClock(), retransmit_interval=5,
                # whatever `query` is when the frame is built
                read_launcher=(lambda run, assignment: self.query(run, assignment)) if self.reads_launcher else None,
            )
            # the hello speaks for three records and this worker keeps one at most: only the positions
            # of what it holds are heard, the others being ones it would refuse
            held = {one["run"] for one in self.records.assignments()}
            welcome = codec.decode(welcomes[0])
            welcome["positions"] = [one for one in welcome["positions"] if one["run"] in held]
            await self.session.handle(codec.canonical_dumps(welcome).decode())
        return admission.outcome

    async def receive(self, message: str) -> None:
        judged = assignments.receive_frame(self.controller, self.ledger, "node-a", "inst-a", message)
        self.sent.append((judged.frame, judged.kind))

    def reported_by_node_b(self, **report) -> Classified:
        """A report on node-b's own link: its installation holds none of the seeded assignments."""
        hello = manifests.hello(name="node-b", identity=manifests.NODES["node-b"])
        admission, link = links.accept_hello(self.controller, self.ledger, hello, None)
        assert admission.outcome == "admitted"
        message = frames.encode_frame("evidence", link=link, attempt=1, number=1, id=1, **report).decode()
        return assignments.receive_frame(
            self.controller, self.ledger, "node-b", manifests.NODES["node-b"], message
        )

    async def report(self, entry) -> None:
        if self.session is not None:
            await self.session.report(entry)

    # ---- what a test reads ----

    def reports(self) -> list[dict]:
        return [entry["body"] for entry in self.records.evidence() if entry["kind"] == HISTORY_KIND]

    def buffered(self) -> list[int]:
        return [record["seq"] for record in self.records.buffer("run-1", 1)]

    def rows(self, sql: str) -> list:
        return self.ledger.read(lambda view: view.rows(sql))

    def holds(self) -> list:
        return self.rows("SELECT run_id, cause FROM holds ORDER BY run_id, cause")

    def cursors(self) -> list:
        return [self.rows("SELECT * FROM event_cursors"), self.rows("SELECT * FROM events")]

    def source(self) -> str:
        return engine_records.source_path(self.run_dir, 1)

    def lines(self) -> list[bytes]:
        with open(self.source(), "rb") as handle:
            return handle.read().splitlines(keepends=True)

    def append(self, data: bytes) -> None:
        with open(self.source(), "ab") as handle:
            handle.write(data)


class WatchedReads(Filesystem):
    """How far into a source any read got."""

    furthest = 0

    def read_range(self, fd: int, start: int, stop: int) -> bytes:
        data = super().read_range(fd, start, stop)
        self.furthest = max(self.furthest, start + len(data))
        return data


@contextlib.contextmanager
def rig_at(path):
    database = path / "catalogue.db"
    database.touch()
    store.create_catalogue(database, manifests.CATALOGUE).close()
    conn = sqlite3.connect(database, isolation_level=None)
    manifests.seed_catalogue(conn)
    conn.close()
    conn = store.open_connection(database)
    seam.reset_hits()
    yield Rig(path, Ledger(conn, die=pytest.fail))
    conn.close()
    assert consistency.classify_with_consistency(database).ok


@pytest.fixture
def rig(tmp_path):
    with rig_at(tmp_path) as one:
        yield one


def run_events(engine: FakeEngine, steps: int) -> None:
    for _ in range(steps):
        assert engine.step()


async def test_ingestion_buffers_each_verified_line_and_resumes_after_a_restart(rig) -> None:
    await rig.prepare()
    engine = rig.engine(4)
    assert engine.start()
    run_events(engine, 2)

    await rig.ingestor.ingest()
    await rig.ingestor.ingest()

    lines = rig.lines()
    first, second = rig.records.buffer("run-1", 1)
    status = os.stat(rig.source())
    assert (first["seq"], first["start"], first["end"]) == (1, 0, len(lines[0]))
    assert (second["seq"], second["start"], second["end"]) == (2, len(lines[0]), len(lines[0] + lines[1]))
    assert second["sha256"] == hashlib.sha256(lines[1]).hexdigest()
    assert second["chain"] == engine_records.chain_hash(
        engine_records.chain_hash(engine_records.EMPTY_CHAIN, lines[0]), lines[1]
    )
    assert (second["device"], second["inode"]) == (str(status.st_dev), str(status.st_ino))

    rig.restart()
    await rig.records.move_watermark("run-1", 1, 2)  # the trim keeps the verified state
    run_events(engine, 2)
    await rig.ingestor.ingest()

    assert rig.buffered() == [2, 3, 4] and rig.reports() == []
    assert seam.hits()["ingest_within_mark"] > 0


async def test_bytes_past_the_mark_are_left_for_a_later_read(rig) -> None:
    await rig.prepare()
    engine = rig.engine()
    assert engine.start()
    run_events(engine, 1)
    rig.append(b'{"assignment"')  # an engine in the middle of its next line

    await rig.ingestor.ingest()

    assert rig.buffered() == [1] and rig.reports() == []


@contextlib.contextmanager
def reads_of(path: str):
    """The length of each read this process makes of the file at `path`, by any of the calls that
    read a descriptor; a file object or a mapping over it, whose reads cannot be counted, is refused.
    Counted here, for a kernel need not keep per-process read counters."""
    wanted = os.stat(path)
    taken: list[int] = []

    def is_it(file) -> bool:
        try:
            found = os.stat(file)  # a path or a descriptor
        except (OSError, TypeError, ValueError):
            return False
        return (found.st_dev, found.st_ino) == (wanted.st_dev, wanted.st_ino)

    def counted(real):
        def read(fd, *args):
            got = real(fd, *args)
            if is_it(fd):
                taken.append(got if isinstance(got, int) else len(got))
            return got

        return read

    def refused(real):
        def call(*args, **kwargs):
            file = args[0] if args else kwargs.get("file")
            assert not is_it(file), "the source is read by a call whose bytes are not counted"
            return real(*args, **kwargs)

        return call

    with pytest.MonkeyPatch.context() as patch:
        for name in ("read", "pread", "readv", "preadv"):
            patch.setattr(os, name, counted(getattr(os, name)))
        for module in (builtins, io):  # `open`, `Path.read_bytes` and `os.fdopen` among them
            patch.setattr(module, "open", refused(module.open))
        patch.setattr(mmap, "mmap", refused(mmap.mmap))
        yield taken


def test_every_way_of_reading_the_source_is_counted_or_refused(tmp_path) -> None:
    source = tmp_path / "source"
    source.write_bytes(b"0123456789")
    with reads_of(str(source)) as taken:
        fd = os.open(source, os.O_RDONLY)
        try:
            os.pread(fd, 4, 0)
            os.read(fd, 3)
            os.readv(fd, [bytearray(2)])
            os.preadv(fd, [bytearray(1)], 0)
            for way in (source.read_bytes, lambda: open(source, "rb"), lambda: os.fdopen(fd, "rb")):
                with pytest.raises(AssertionError, match="not counted"):
                    way()
            with pytest.raises(AssertionError, match="not counted"):
                mmap.mmap(fd, 0, prot=mmap.PROT_READ)
        finally:
            os.close(fd)
    assert taken == [4, 3, 2, 1]


@pytest.mark.parametrize("ingested", [0, 1], ids=["the_first_read", "a_later_read"])
async def test_no_byte_past_the_mark_is_read(rig, ingested: int) -> None:
    await rig.prepare()
    fs = WatchedReads()
    rig.ingestor = rig._ingestor(fs)
    engine = rig.engine()
    assert engine.start()
    run_events(engine, ingested)
    await rig.ingestor.ingest()
    run_events(engine, 1)
    marked = os.path.getsize(rig.source())
    tail = b"x" * (8 << 20)
    rig.append(tail)

    with reads_of(rig.source()) as taken:
        await rig.ingestor.ingest()

    assert 0 < sum(taken) <= marked
    assert fs.furthest == marked
    assert rig.buffered() == list(range(1, ingested + 2)) and rig.reports() == []


async def test_a_starting_engine_is_waited_for(rig) -> None:
    await rig.prepare()
    rig.state_override = "starting"

    await rig.ingestor.ingest()

    assert rig.buffered() == [] and rig.reports() == []


async def test_a_source_replaced_with_its_mark_before_any_line_is_another_source(rig) -> None:
    await rig.prepare()
    engine = rig.engine()
    assert engine.start()
    await rig.ingestor.ingest()
    rig.restart()  # the identity of the first read is kept durably

    mark_path = engine_records.mark_path(rig.run_dir, 1)
    mark = read_record(mark_path, engine_records.MARK_FIELDS)
    with open(rig.source() + ".other", "wb"):
        pass
    os.replace(rig.source() + ".other", rig.source())
    status = os.stat(rig.source())
    with open(mark_path, "wb") as handle:
        handle.write(codec.canonical_dumps({**mark, "device": str(status.st_dev), "inode": str(status.st_ino)}))
    await rig.ingestor.ingest()

    assert [body["case"] for body in rig.reports()] == ["source_replaced"]


async def test_an_unreadable_source_record_fails_the_scan_and_takes_nothing(rig) -> None:
    await rig.prepare()
    engine = rig.engine()
    assert engine.start()
    await rig.ingestor.ingest()
    [record] = (rig.state / "sources").iterdir()
    record.write_bytes(b"{")
    run_events(engine, 1)

    assert await rig.ingestor.ingest() is True  # it is tried again
    async with rig.records.scan() as scan:
        with pytest.raises(ScanFailed):
            scan.snapshot()

    assert rig.buffered() == [] and rig.reports() == []


async def test_the_report_is_logged_once_and_sent_once_on_each_link(rig) -> None:
    await rig.prepare()
    engine = rig.engine()
    assert engine.start()
    run_events(engine, 1)
    os.unlink(rig.source())

    await rig.ingestor.ingest()  # no link: the log keeps it
    assert rig.sent == []
    await rig.link()
    await rig.ingestor.ingest()
    await rig.ingestor.ingest()

    [(frame, kind)] = rig.sent
    assert (frame.type, frame["kind"], frame.number, kind) == ("evidence", HISTORY_KIND, 1, "contradiction")
    assert frame["body"] == {"run": "run-1", "epoch": 1, "assignment": "a-1", "case": "source_missing"}
    assert len(rig.reports()) == 1 and rig.holds() == LOST

    rig.restart()
    await rig.link(attempt=2)
    await rig.ingestor.ingest()

    assert len(rig.reports()) == 1 and len(rig.sent) == 2 and rig.holds() == LOST


async def test_a_logged_report_holds_from_a_hello_alone(rig) -> None:
    await rig.prepare()
    engine = rig.engine()
    assert engine.start()
    os.unlink(rig.source())
    await rig.ingestor.ingest()

    assert await rig.link(evidence=tuple(rig.records.evidence())) == "admitted"

    assert rig.holds() == LOST


BODY = {"run": "run-1", "epoch": 1, "assignment": "a-1", "case": "source_missing"}


@pytest.mark.parametrize("delivery", ["frame", "hello"])
@pytest.mark.parametrize(
    ("change", "held", "stopped"),
    [
        ({"run": "run-2"}, [("run-1", "execution_mismatch")], False),
        ({"assignment": "a-unknown"}, [], True),
        ({"epoch": 2}, [], True),
    ],
    ids=["another_run", "unknown_assignment", "future_epoch"],
)
async def test_a_report_that_does_not_fit_its_assignment(rig, delivery, change, held, stopped) -> None:
    logged = {"id": 1, "kind": HISTORY_KIND, "body": {**BODY, **change}}
    if delivery == "hello":
        await rig.link(evidence=(logged,))
    else:
        await rig.link()
        await rig.report(logged)

    assert rig.holds() == held
    assert bool(rig.rows("SELECT * FROM stop")) is stopped


async def test_a_report_of_another_installations_assignment_is_a_conflicting_copy(rig) -> None:
    await rig.link()

    judged = rig.reported_by_node_b(kind=HISTORY_KIND, body=BODY)

    assert judged.kind == "contradiction" and rig.holds() == [("run-1", "conflicting_copy")]


@pytest.mark.parametrize(
    ("kind", "body", "handled"),
    [
        (HISTORY_KIND, BODY, True),
        (HISTORY_KIND, {"run": "run-1"}, False),
        ("something_else", BODY, False),
        (ACK_REFUSAL_KIND, {"run": "run-1", "epoch": 1, "position": 0, "case": "not_held"}, True),
        (ACK_REFUSAL_KIND, BODY, False),
    ],
    ids=["a_report", "a_malformed_one", "another_kind", "a_refused_position", "a_malformed_refusal"],
)
def test_only_a_whole_report_is_a_frame_the_controller_handles(kind, body, handled) -> None:
    data = frames.encode_frame("evidence", link=1, attempt=1, number=1, id=1, kind=kind, body=body)

    assert assignments.handles(frames.decode_frame(data)) is handled


REFUSED = {"run": "run-1", "epoch": 1, "position": 9, "case": "above_produced"}


@pytest.mark.parametrize("delivery", ["frame", "hello"])
@pytest.mark.parametrize(
    ("change", "held", "stopped"),
    [
        ({}, [("run-1", "history_conflict")], False),
        ({"epoch": 2}, [], True),
        ({"run": "run-9"}, [], True),
    ],
    ids=["its_own", "future_epoch", "unknown_run"],
)
async def test_a_refused_position_holds_its_run(rig, delivery, change, held, stopped) -> None:
    logged = {"id": 1, "kind": ACK_REFUSAL_KIND, "body": {**REFUSED, **change}}
    if delivery == "hello":
        await rig.link(evidence=(logged,))
    else:
        await rig.link()
        await rig.report(logged)

    assert rig.holds() == held
    assert bool(rig.rows("SELECT * FROM stop")) is stopped


async def test_a_position_refused_for_another_installations_assignment_is_a_conflicting_copy(rig) -> None:
    await rig.link()

    judged = rig.reported_by_node_b(kind=ACK_REFUSAL_KIND, body=REFUSED)

    assert judged.kind == "contradiction" and rig.holds() == [("run-1", "conflicting_copy")]


@pytest.mark.parametrize(
    ("state", "while_live", "asked"),
    [
        ("ambiguous", False, 1),
        ("unreadable", False, 1),
        ("ambiguous", True, 1),
        ("unreadable", True, 1),
        ("none", True, 1),
        ("cancelled", True, 1),
        ("refused", True, 1),
        ("none", False, 0),
        ("starting", False, 0),
        ("cancelled", False, 0),
        ("refused", False, 0),
        ("live", True, 0),
    ],
)
async def test_a_state_only_a_manifest_can_tell_asks_for_a_new_hello_once(rig, state, while_live, asked) -> None:
    """`while_live` is the record's state as the launcher reads `state`."""
    due: list[str] = []
    ready = False  # whether a new hello can be given yet

    def give(assignment: str) -> bool:
        if ready:
            due.append(assignment)
        return ready

    rig.ingestor.unproven = give
    await rig.prepare()
    engine = rig.engine(hold_at=1)
    assert engine.start() and engine.step()
    if while_live:
        await rig.ingestor.ingest()
    assert rig.records.assignment("a-1")["state"] == ("live" if while_live else "pending") and due == []
    rig.state_override = state
    # while none can be given it is asked for again, and the looks go on
    assert await rig.ingestor.ingest() or not asked
    assert await rig.ingestor.ingest() or not asked
    assert due == []
    ready = True
    for _ in range(3):
        await rig.ingestor.ingest()
    assert due == ["a-1"] * asked


async def test_the_loop_looks_at_once_and_after_each_pause(rig) -> None:
    await rig.prepare()
    engine = rig.engine()
    assert engine.start()
    run_events(engine, 1)
    task = asyncio.ensure_future(rig.ingestor.run())
    try:
        await wait_for_event_async(lambda: rig.buffered() == [1] or None, what="the first look")
        run_events(engine, 1)
        await wait_for_event_async(rig.clock.next_deadline, what="the loop to sleep")
        rig.clock.advance(INGEST_PAUSE)
        await wait_for_event_async(lambda: rig.buffered() == [1, 2] or None, what="the next look")
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def test_the_loop_sleeps_with_no_timer_when_nothing_can_come_until_it_is_woken(rig) -> None:
    await rig.prepare()  # the launcher has not heard of the assignment
    task = asyncio.ensure_future(rig.ingestor.run())
    try:
        await asyncio.sleep(0)
        assert rig.clock.next_deadline() is None
        engine = rig.engine(1)
        assert engine.start()
        run_events(engine, 2)  # its event and its exit
        rig.ingestor.wake()
        await wait_for_event_async(lambda: rig.buffered() == [1] or None, what="the look it was woken for")
        await asyncio.sleep(0)
        assert rig.clock.next_deadline() is None  # an exited engine gives no more
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def test_a_started_worker_delivers_its_engines_events(tmp_path, monkeypatch) -> None:
    """The real controller, worker, launcher and engine child: the submitted run is started, its record
    written ``live``, and the frame saying so sent ahead of its events."""
    controller = starting.Admitting(tmp_path, monkeypatch, seed=False)
    with tempfile.TemporaryDirectory(prefix="ws-") as short:
        node = starting.Node(
            tmp_path, Path(short), engine_command=(sys.executable, "-m", "ralphd.testing.distfake.engine")
        )
        try:
            await delivers_both_events(node, controller, monkeypatch, str(tmp_path / "catalogue.db"))
        finally:
            for launcher in node.launchers:
                launcher.close()
            controller.conn.close()


async def delivers_both_events(node, controller, monkeypatch, catalogue: str) -> None:
    received: list[str] = []
    receive = assignments.receive_frame

    def receiving(*arguments):
        classified = receive(*arguments)
        received.append(classified.frame.type)
        return classified

    monkeypatch.setattr(assignments, "receive_frame", receiving)
    served = Admin(controller.controller, controller.ledger, catalogue=catalogue)
    script = {"events": 2, "hold_at": 2, "hold_timeout": 120}
    for request in (
        {"verb": "register", "node": "node-a", "identity": node.identity},
        {"verb": "submit", "run": "run-1", "payload": script},
    ):
        assert (await served.handle(socket_line.line(request)))["ok"]
    run_dir = node.run_root / "run-1"

    def both() -> bool | None:
        node.clock.advance(INGEST_PAUSE)
        node.launcher.poll()
        sql = "SELECT seq FROM events WHERE run_id = 'run-1' ORDER BY seq"
        return controller.ledger.read(lambda view: view.rows(sql)) == [(1,), (2,)] or None

    def exited() -> bool | None:
        node.launcher.poll()
        return any(one["record"] == "exit" for one in read_oracle(run_dir)) or None

    async with node.launching(), controller.listening() as url, node.running(url):
        await wait_for_event_async(both, what="both events to be committed")
        [record] = node.records.assignments()
        engine_records.send_command(
            run_dir, inbox=1, command="c-release", assignment=record["assignment"], epoch=1, kind="release"
        )
        await wait_for_event_async(exited, what="the engine to exit")

    assert record["state"] == "live"
    assert [one for one in received if one in ("live", "events")] == ["live", "events", "events"]
    assert controller.holds() == [] and node.records.evidence() == []
