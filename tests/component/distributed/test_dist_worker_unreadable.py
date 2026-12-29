"""No outcome is sent from the moment an event buffer, an assignment record or an evidence entry is
found unreadable until it has been read well again (PRD A.4).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import frames, manifest
from ralphd.dist.protocol.durable import UnreadableRecord
from ralphd.dist.worker.ingest import Ingestor
from ralphd.dist.worker.launch import Launches
from ralphd.dist.worker.records import ScanFailed, WorkerRecords
from ralphd.dist.worker.scan import Scanner
from ralphd.dist.worker.session import Session
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.launcher_answers import ScriptedLauncher, drive, reply

pytestmark = pytest.mark.component

RETRANSMIT = 5


class Worker:
    """The records of a worker with two assignments and the session of its welcomed link. The
    unaffected one is the one whose record is read first, so its report would leave before anything
    of the other is read."""

    def __init__(self, root: Path) -> None:
        (root / "state").mkdir()
        (root / "runs").mkdir()
        self.root = root
        self.records = WorkerRecords(root / "state")
        self.launcher = ScriptedLauncher()
        self.clock = FakeClock()
        self.sent: list[dict] = []
        self.woken = 0
        self.numbers = sorted((1, 2), key=lambda n: self.records._assignment_path(f"a-{n}"))
        self.unaffected, self.affected = (f"a-{n}" for n in self.numbers)
        self.run = f"run-{self.numbers[1]}"  # the affected one's

    async def send(self, message: str) -> None:
        self.sent.append(json.loads(message))

    def woke(self) -> None:
        self.woken += 1

    async def start(self) -> None:
        await self.records.bind(manifests.CATALOGUE, 5)
        self.session = Session(
            store=self.records,
            launches=Launches(store=self.records, request=None, clock=self.clock, delay=float),
            send=self.send, node="node-a", identity="inst-a", clock=self.clock, retransmit_interval=RETRANSMIT,
            read_launcher=self.launcher.query, read_event=lambda event: {}, handled=self.woke,
        )
        welcome = frames.encode_frame(
            "welcome", link=1, attempt=1, version=frames.PROTOCOL_VERSION, catalogue=manifests.CATALOGUE,
            generation=5, positions=[],
        )
        await self.session.handle(welcome.decode())
        for n in self.numbers:
            await self.records.accept(manifests.assignment_frame(n))
            self.launcher.answers(f"run-{n}", f"a-{n}", reply("exited", outcome="succeeded", evidence="child"))

    async def finish(self) -> None:
        for n in self.numbers:
            tuple_ = {"assignment": f"a-{n}", "epoch": 1, "outcome": "succeeded", "evidence": "child", "final": 0}
            await self.records.finish(f"a-{n}", tuple_)

    async def interval(self) -> None:
        """One retransmission interval, and what it starts."""
        self.clock.advance(RETRANSMIT)
        await asyncio.gather(*list(self.session._again))

    async def look(self) -> None:
        """One look of the ingestor, which publishes."""

        async def report(entry) -> None:
            return None

        await Ingestor(
            store=self.records, query=self.launcher.query, report=report, run_root=self.root / "runs",
            clock=self.clock, buffered=self.session.publish,
        ).ingest()

    async def scan(self) -> None:
        """The reads of a `hello`."""
        async with self.records.scan() as scan:
            scan.snapshot()

    def reported(self) -> set[str]:
        return {one["tuple"]["assignment"] for one in self.sent if one["type"] == "finished"}


@pytest.fixture
async def worker(tmp_path) -> Worker:
    found = Worker(tmp_path)
    await found.start()
    return found


async def buffered(worker: Worker) -> Path:
    """Two events buffered for the affected run."""
    for seq in (1, 2):
        await worker.records.buffer_event(
            {
                "run": worker.run, "epoch": 1, "seq": seq, "device": "1", "inode": "2", "start": seq - 1,
                "end": seq, "sha256": "0" * 64, "chain": "0" * 64,
            }
        )
    return Path(worker.records._buffer_path(worker.run, 1))


def bad_line_before_the_last(data: bytes) -> bytes:
    return b"no record\n" + data.partition(b"\n")[2]


async def damaged_buffer(worker: Worker) -> tuple[Path, bytes]:
    """Each of these damages a file, has its next use find it, and gives what it held."""
    path = await buffered(worker)
    held = path.read_bytes()
    path.write_bytes(bad_line_before_the_last(held))
    with pytest.raises(UnreadableRecord):
        worker.records.buffer(worker.run, 1)
    return path, held


async def damaged_record(worker: Worker) -> tuple[Path, bytes]:
    path = Path(worker.records._assignment_path(worker.affected))
    held = path.read_bytes()
    path.write_bytes(held[:-5])
    with pytest.raises(UnreadableRecord):
        worker.records.durable_assignment(worker.affected)
    return path, held


async def damaged_entry(worker: Worker) -> tuple[Path, bytes]:
    path = Path(worker.records._evidence_path(await worker.records.log_evidence(manifest.OBSERVATION_KIND, {})))
    held = path.read_bytes()
    path.write_bytes(held[:-5])
    with pytest.raises(UnreadableRecord):
        worker.records.evidence()
    return path, held


async def held_until_it_reads(worker: Worker, path: Path, held: bytes) -> None:
    """No report leaves while the file at `path` is damaged, by a publish or at an interval; with
    `held` back in it, both runs are reported."""
    await worker.session.publish()
    await worker.interval()
    await worker.interval()
    assert worker.reported() == set()
    path.write_bytes(held)
    woken = worker.woken
    await worker.interval()
    assert worker.woken == woken + 1, "the ingestor is told, for what the record's completion owes"
    await worker.look()
    assert worker.reported() == {worker.unaffected, worker.affected}


async def test_a_buffer_found_unreadable_holds_every_report_back(worker) -> None:
    await worker.finish()
    path, held = await damaged_buffer(worker)
    await held_until_it_reads(worker, path, held)


async def test_an_assignment_record_found_unreadable_holds_every_report_back(worker) -> None:
    await worker.finish()
    path, held = await damaged_record(worker)
    await held_until_it_reads(worker, path, held)


async def test_an_evidence_entry_found_by_a_hello_holds_every_report_back(worker) -> None:
    """An acknowledged entry is read by nothing but a `hello`."""
    identity = await worker.records.log_evidence(manifest.OBSERVATION_KIND, {"run": "run-9"})
    await worker.records.ack_evidence(identity)
    await worker.finish()
    path = Path(worker.records._evidence_path(identity))
    held = path.read_bytes()
    path.write_bytes(held[:-5])
    with pytest.raises(ScanFailed):
        await worker.scan()
    await held_until_it_reads(worker, path, held)


async def waiting_report(worker: Worker) -> tuple[Path, bytes]:
    """Both finished reports wait for the launcher; an unacknowledged evidence entry is logged."""
    identity = await worker.records.log_evidence(manifest.OBSERVATION_KIND, {"run": "run-9"})
    await worker.finish()
    for n in worker.numbers:
        worker.launcher.answers(
            f"run-{n}", f"a-{n}", {"ok": False}, reply("exited", outcome="succeeded", evidence="child")
        )
    await worker.session.publish()
    assert worker.reported() == set() and len(worker.launcher.asked) == 2
    path = Path(worker.records._evidence_path(identity))
    return path, path.read_bytes()


async def test_an_entry_found_while_a_report_waits_holds_it_though_the_launcher_answers(worker) -> None:
    path, held = await waiting_report(worker)
    path.write_bytes(held[:-5])
    with pytest.raises(UnreadableRecord):
        worker.records.evidence()
    await worker.interval()
    await worker.interval()
    assert worker.reported() == set()
    path.write_bytes(held)
    await worker.interval()
    assert worker.reported() == {worker.unaffected, worker.affected}


async def test_an_entry_found_while_the_launcher_is_asked_holds_that_report(worker) -> None:
    path, held = await waiting_report(worker)

    def found(run: str, assignment: str) -> None:
        path.write_bytes(held[:-5])
        with pytest.raises(UnreadableRecord):
            worker.records.evidence()

    worker.launcher.before = found
    await worker.interval()
    assert len(worker.launcher.asked) > 2 and worker.reported() == set()
    worker.launcher.before = lambda run, assignment: None
    path.write_bytes(held)
    await worker.interval()
    assert worker.reported() == {worker.unaffected, worker.affected}


def nack(number: int) -> str:
    return frames.encode_frame("nack", link=1, attempt=1, missing=number).decode()


@pytest.mark.parametrize("damage", [damaged_buffer, damaged_record, damaged_entry])
async def test_a_numbered_report_is_not_sent_again_while_a_file_is_unreadable(worker, damage) -> None:
    """Neither at an interval nor for a `nack`, while any other frame is; it keeps its number and its
    bytes, and goes out again once the file reads well."""
    await worker.session.report({"id": 7, "kind": manifest.OBSERVATION_KIND, "body": {"run": "run-9"}})
    await worker.finish()
    await worker.session.publish()
    evidence, *reports = worker.sent
    assert [one["type"] for one in reports] == ["finished", "finished"]
    path, held = await damage(worker)
    worker.sent.clear()
    for one in reports:
        await worker.session.handle(nack(one["number"]))
    assert worker.sent == []
    await worker.interval()
    await worker.interval()
    await worker.session.handle(nack(evidence["number"]))
    assert worker.sent == [evidence] * 3
    path.write_bytes(held)
    worker.sent.clear()
    await worker.interval()
    assert worker.sent[:3] == [evidence, *reports], worker.sent
    assert worker.reported() == {worker.unaffected, worker.affected}
    worker.sent.clear()
    await worker.session.handle(nack(reports[0]["number"]))
    assert worker.sent == reports[:1]


async def test_a_file_found_between_two_repeated_reports_holds_the_second(worker) -> None:
    """Each repeat is judged when it is sent: the link was waited for since the one before."""
    path, held = await waiting_report(worker)
    await worker.interval()
    assert worker.reported() == {worker.unaffected, worker.affected}
    first, second = worker.sent
    worker.sent.clear()
    send = worker.session.send

    async def finds(message: str) -> None:
        await send(message)
        path.write_bytes(held[:-5])
        with pytest.raises(UnreadableRecord):
            worker.records.evidence()

    worker.session.send = finds
    await worker.interval()
    assert worker.sent == [first]
    worker.session.send = send
    path.write_bytes(held)
    await worker.interval()
    assert worker.sent == [first, first, second]


async def test_a_torn_last_line_of_a_buffer_is_dropped_and_holds_no_report_back(worker) -> None:
    path = await buffered(worker)
    await worker.finish()
    path.write_bytes(path.read_bytes()[:-5])
    assert [event["seq"] for event in worker.records.buffer(worker.run, 1)] == [1]
    await worker.session.publish()
    assert worker.reported() == {worker.unaffected, worker.affected}


async def test_an_unreadable_command_entry_is_reported_as_such_and_holds_no_report_back(worker) -> None:
    binding = {
        "run": worker.run, "epoch": 1, "assignment": worker.affected, "kind": "note", "arguments": "{}",
        "principal": {"id": "local", "name": "local"},
    }
    await worker.records.begin_command("c-1", binding)
    await worker.finish()
    path = Path(worker.records._command_path("c-1"))
    path.write_bytes(path.read_bytes()[:-5])
    assert worker.records.command("c-1")["state"] == "unreadable"
    hellos: list[dict] = []

    async def send(message: str) -> None:
        hellos.append(json.loads(message))

    scanner = Scanner(
        store=worker.records, bind=worker.launcher.bind, query=worker.launcher.query,
        run_root=worker.root / "runs", node="node-a", identity="inst-a", clock=worker.clock,
    )
    await drive(worker.clock, scanner.hello(1, send))
    assert hellos[-1]["scan"] == "ok"
    (entry,) = [one for one in hellos[-1]["entries"] if one["assignment"] == worker.affected]
    assert [command["state"] for command in entry["commands"]] == ["unreadable"]
    await worker.session.publish()
    assert worker.reported() == {worker.unaffected, worker.affected}


async def test_a_failure_that_is_no_unreadable_file_of_these_wakes_the_ingestor_not_at_all(worker) -> None:
    """A publish that fails at a watermark is asked again at the interval; it wakes no look, whose own
    publish would fail and wake the next one."""
    await buffered(worker)
    await worker.finish()
    worker.launcher.answers(f"run-{worker.numbers[0]}", worker.unaffected, {"ok": False})
    path = Path(worker.records._watermark_path(worker.run, 1))
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b"no record")
    woken = worker.woken
    for _ in range(3):
        await worker.session.publish()
        await worker.interval()
    assert worker.woken == woken
