"""The completion tuple the worker builds, records and reports (PRD P.9 construction).

A fake engine writes into the run dir, the worker's records, ingestion and session are the real ones,
and what the worker sends reaches a real controller over a link carried by hand
(``tests.component.distributed.test_dist_ingest.Rig``). Where the launcher's reading is not the one
the engine's identity record gives, a test writes it. The last test runs the whole chain: a real
worker start, launcher and engine on a loopback link.
"""

from __future__ import annotations

import asyncio
import errno
import os
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import assignments
from ralphd.dist.protocol import codec, engine_records, frames, seam
from ralphd.dist.protocol.durable import Filesystem, read_record
from ralphd.dist.protocol.manifest import HISTORY_KIND
from ralphd.dist.worker.ingest import INGEST_PAUSE
from ralphd.dist.worker.records import RecordConflict, WorkerRecords
from ralphd.dist.worker.scan import Scanner
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.launcher_answers import holder, live, reply
from tests.component.distributed.test_dist_dispatch import ask, world  # noqa: F401
from tests.component.distributed.test_dist_ingest import LOST, rig_at
from tests.event_wait import wait_for_event_async

pytestmark = pytest.mark.component


@pytest.fixture
def rig(tmp_path):
    with rig_at(tmp_path) as one:
        one.reads_launcher = True
        yield one


async def linked(rig, *, attempt: int = 1) -> None:
    """A welcomed link that the ingestion publishes on, as the worker's start wires it."""
    assert await rig.link(attempt=attempt) == "admitted"
    rig.ingestor.buffered = rig.session.publish


def says(rig, **reading) -> None:
    """From now on the launcher reads every assignment as `reading`."""

    async def query(run: str, assignment: str) -> dict:
        return reply(**reading)

    rig.query = rig.ingestor.query = query


def record(rig) -> dict:
    return rig.records.assignment("a-1")


def finished(rig) -> list[frames.Frame]:
    return [frame for frame, _ in rig.sent if frame.type == "finished"]


def carried(rig) -> list[dict]:
    """The history reports the worker's `evidence` frames carried."""
    return [frame["body"] for frame, _ in rig.sent if frame.type == "evidence"]


def tuple_of(outcome: str, evidence: str, final: int) -> dict:
    return {"assignment": "a-1", "epoch": 1, "outcome": outcome, "evidence": evidence, "final": final}


async def exited(rig, events: int = 3, *, seen_live: bool = False) -> None:
    """An engine that emits `events` events and exits, ingested after that, or also while it ran."""
    engine = rig.engine(events)
    assert engine.start()
    if seen_live:
        await rig.ingestor.ingest()
    while engine.step():
        pass


def exit_mark(rig) -> dict:
    identity = read_record(engine_records.identity_path(rig.run_dir), engine_records.IDENTITY_FIELDS)
    return identity["exit"]["mark"]


async def scanned(rig, attempt: int) -> tuple[str | None, dict]:
    """Why a new scan failed, if it did, and its hello."""
    sent: list[str] = []

    async def bind() -> None:
        return None

    async def keep(message: str) -> None:
        sent.append(message)

    scanner = Scanner(
        store=rig.records, bind=bind, query=rig.query, run_root=rig.run_root, node="node-a",
        identity="inst-a", clock=FakeClock(),
    )
    failed = (await scanner.hello(attempt, keep)).failed
    return failed, codec.decode(sent[0])


async def hello_evidence(rig, attempt: int) -> list[dict]:
    """The evidence a new scan's hello carries."""
    failed, hello = await scanned(rig, attempt)
    assert failed is None
    return [(entry["kind"], entry["body"]) for entry in hello["evidence"]]


# ---- the exited form -----------------------------------------------------------------------------


@pytest.mark.parametrize("seen_live", [True, False], ids=["seen_live", "exited_before_it_was_seen"])
async def test_an_exit_builds_the_tuple_and_records_it_before_the_finished_frame(rig, seen_live: bool) -> None:
    await rig.prepare()
    await linked(rig)
    at_frame: list = []
    receive = rig.receive

    async def receiving(message: str) -> None:
        if codec.decode(message)["type"] == "finished":
            # a new reader of the state directory: what a restarted worker would find
            at_frame.append(WorkerRecords(rig.state).assignment("a-1"))
        await receive(message)

    rig.session.send = receiving

    await exited(rig, seen_live=seen_live)
    await rig.ingestor.ingest()

    built = tuple_of("succeeded", "record", 3)
    assert (record(rig)["state"], record(rig)["completion"]) == ("finished", built)
    assert [(held["state"], held["completion"]) for held in at_frame] == [("finished", built)]
    [frame] = finished(rig)
    assert (frame["run"], frame["tuple"]) == ("run-1", built)
    assert frame["launcher"] == {
        "state": "exited", "outcome": "succeeded", "evidence": "record", "mark": exit_mark(rig),
    }
    assert rig.sent[-1][1] == "ordinary" and rig.buffered() == [1, 2, 3]
    assert rig.holds() == [] and rig.reports() == []


async def test_without_an_exit_record_the_final_is_the_last_mark(rig) -> None:
    await rig.prepare()
    await linked(rig)
    engine = rig.engine()
    assert engine.start() and engine.step() and engine.step()
    engine.kill()
    says(rig, state="exited", outcome="failed", evidence="child")

    await rig.ingestor.ingest()

    assert record(rig)["completion"] == tuple_of("failed", "child", 2)
    assert finished(rig)[0]["launcher"]["mark"] is None and rig.holds() == []


async def test_a_proven_empty_source_settles_at_0(rig) -> None:
    await rig.prepare()
    await linked(rig)
    engine = rig.engine()
    assert engine.start()
    engine.kill()
    says(rig, state="exited", outcome="aborted", evidence="child")

    await rig.ingestor.ingest()

    assert record(rig)["completion"] == tuple_of("aborted", "child", 0)
    assert rig.holds() == []


@pytest.mark.parametrize(
    "reading",
    [
        {"state": "live", "by": holder("a-1")},
        {"state": "exited", "outcome": None, "evidence": "child"},
        {"state": "exited", "outcome": "failed", "evidence": None},
        {"state": "exited", "outcome": "lost", "evidence": "child"},
        {"state": "exited", "outcome": "failed", "evidence": "cancelled"},
    ],
    ids=["running", "no_outcome", "no_evidence", "no_such_outcome", "no_such_evidence"],
)
async def test_no_tuple_without_the_launchers_exit_evidence(rig, reading: dict) -> None:
    await rig.prepare()
    await linked(rig)
    engine = rig.engine()
    assert engine.start() and engine.step()
    says(rig, **reading)

    await rig.ingestor.ingest()

    assert record(rig)["completion"] is None and record(rig)["state"] in ("pending", "live")
    assert finished(rig) == [] and rig.buffered() == [1]
    assert seam.hits()["completion_built_from_evidence"] > 0


# ---- permanent missing preconditions -------------------------------------------------------------


def longer_than_the_final_mark(rig) -> dict:
    rig.append(b'{"n":4}\n')
    return {"mark": exit_mark(rig)}


def no_mark(rig) -> dict:
    os.remove(engine_records.mark_path(rig.run_dir, 1))
    return {"mark": None}


def no_source(rig) -> dict:
    os.remove(rig.source())
    return {"mark": None}


def other_final_mark(rig) -> dict:
    return {"mark": {**exit_mark(rig), "count": 4}}


@pytest.mark.parametrize(
    ("damage", "case"),
    [
        (longer_than_the_final_mark, "longer_after_exit"),
        (no_mark, "mark_missing"),
        (no_source, "source_missing"),
        (other_final_mark, "final_mark_differs"),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
async def test_a_permanent_missing_precondition_is_reported_at_once_and_at_each_scan(rig, damage, case: str) -> None:
    await rig.prepare()
    await linked(rig)
    await exited(rig)
    says(rig, state="exited", outcome="succeeded", evidence="child", **damage(rig))

    await rig.ingestor.ingest()

    body = {"run": "run-1", "epoch": 1, "assignment": "a-1", "case": case}
    assert carried(rig) == [body]  # on the live link, in the same look
    assert record(rig)["completion"] is None and finished(rig) == []
    assert rig.holds() == LOST
    assert await hello_evidence(rig, 2) == [(HISTORY_KIND, body)]
    rig.restart()
    says(rig, state="exited", outcome="succeeded", evidence="child", mark=None)
    await rig.ingestor.ingest()
    assert await hello_evidence(rig, 3) == [(HISTORY_KIND, body)]
    assert rig.reports() == [body] and record(rig)["completion"] is None


# ---- the never-started form ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "outcome", "why"),
    [("cancelled", "aborted", None), ("refused", "failed", "invalid_payload")],
    ids=["cancelled", "refused"],
)
async def test_an_assignment_the_launcher_never_started_builds_the_never_started_tuple(
    rig, state: str, outcome: str, why: str | None
) -> None:
    await rig.prepare()
    await linked(rig)
    says(rig, state=state, reason=why)

    await rig.ingestor.ingest()

    built = tuple_of(outcome, state, 0)
    held = record(rig)
    assert (held["state"], held["completion"], held["reason"]) == ("never_started", built, why)
    [frame] = finished(rig)
    assert frame["tuple"] == built
    assert frame["launcher"] == {"state": state, "outcome": None, "evidence": None, "mark": None}
    assert rig.sent[-1][1] == "ordinary" and rig.holds() == []
    assert not os.path.exists(rig.source())  # none was needed
    assert seam.hits()["never_started_tuple"] > 0


def _source(rig) -> None:
    os.makedirs(os.path.dirname(rig.source()))
    Path(rig.source()).write_bytes(b"")


def _mark(rig) -> None:
    os.makedirs(os.path.dirname(rig.source()))
    Path(engine_records.mark_path(rig.run_dir, 1)).write_bytes(b"{}")


async def _buffered(rig) -> None:
    await rig.records.buffer_event(
        {
            "run": "run-1", "epoch": 1, "seq": 1, "device": "1", "inode": "2", "start": 0, "end": 1,
            "sha256": "0" * 64, "chain": "0" * 64,
        }
    )


async def _recorded_source(rig) -> None:
    await rig.records.record_source("run-1", 1, "1", "2")


async def _live_record(rig) -> None:
    await rig.records.mark_live("a-1")


@pytest.mark.parametrize("trace", [_source, _mark, _buffered, _recorded_source, _live_record, "own_engine"])
async def test_no_never_started_tuple_beside_a_trace_of_the_engine(rig, trace) -> None:
    await rig.prepare()
    await linked(rig)
    if trace == "own_engine":
        says(rig, state="cancelled", by=holder("a-1"))
    else:
        if asyncio.iscoroutinefunction(trace):
            await trace(rig)
        else:
            trace(rig)
        says(rig, state="cancelled")
    before = record(rig)

    await rig.ingestor.ingest()

    assert record(rig) == before and finished(rig) == []


# ---- the tuple stands ----------------------------------------------------------------------------


async def test_the_recorded_tuple_never_changes_and_each_delivery_reads_the_launcher(rig) -> None:
    await rig.prepare()
    await linked(rig)
    await exited(rig)
    await rig.ingestor.ingest()
    built = record(rig)["completion"]
    rig.restart()
    says(rig, state="exited", outcome="aborted", evidence="child")

    await rig.ingestor.ingest()
    await linked(rig, attempt=2)  # the welcome alone sends it

    assert record(rig)["completion"] == built
    [first, again] = finished(rig)
    assert first["tuple"] == again["tuple"] == built
    assert (first["launcher"]["outcome"], again["launcher"]["outcome"]) == ("succeeded", "aborted")
    await rig.session.publish()
    assert len(finished(rig)) == 2  # once per link
    with pytest.raises(RecordConflict):
        await rig.records.finish("a-1", {**built, "outcome": "aborted"})


async def test_a_tuple_built_with_no_link_is_sent_after_the_welcome(rig) -> None:
    await rig.prepare()
    await exited(rig)
    await rig.ingestor.ingest()
    assert finished(rig) == [] and record(rig)["state"] == "finished"

    await linked(rig)

    assert [frame["tuple"] for frame in finished(rig)] == [record(rig)["completion"]]


class FailingRecord(Filesystem):
    """Fails one step of every write under `directory` while `failing`."""

    failing = True

    def __init__(self, step: str, directory: str = "assignments") -> None:
        self.step = step
        self.directory = directory

    def rename(self, source: str, target: str) -> None:
        if self.failing and self.step == "rename" and Path(target).parent.name == self.directory:
            raise OSError(errno.EIO, "no rename")
        super().rename(source, target)

    def fsync_dir(self, directory: str) -> None:
        if self.failing and self.step == "fsync_dir" and Path(directory).name == self.directory:
            raise OSError(errno.EIO, "no sync")
        super().fsync_dir(directory)


@pytest.mark.parametrize("step", ["rename", "fsync_dir"])
async def test_no_tuple_is_reported_before_its_record_is_durable(rig, step: str) -> None:
    await rig.prepare()
    await linked(rig)
    await exited(rig)
    rig.records.fs = fs = FailingRecord(step)

    assert await rig.ingestor.ingest() is True  # to be tried again
    assert await rig.ingestor.ingest() is True
    await rig.session.publish()
    assert finished(rig) == []

    fs.failing = False
    await rig.ingestor.ingest()

    assert [frame["tuple"] for frame in finished(rig)] == [tuple_of("succeeded", "record", 3)]
    assert WorkerRecords(rig.state).assignment("a-1")["state"] == "finished"


async def test_a_scan_makes_the_record_durable_or_fails(rig) -> None:
    await rig.prepare()
    await exited(rig)
    rig.records.fs = fs = FailingRecord("fsync_dir")
    await rig.ingestor.ingest()
    assert record(rig)["state"] == "finished" and rig.records.completion_owed("a-1")

    async with rig.records.scan() as scan:
        with pytest.raises(Exception, match="cannot be made durable"):
            scan.snapshot()
    fs.failing = False
    async with rig.records.scan() as scan:
        scan.snapshot()

    assert not rig.records.completion_owed("a-1")


@pytest.mark.parametrize("form", ["finished", "never_started"])
async def test_a_restart_reports_no_tuple_it_has_not_synced(rig, form: str) -> None:
    """The tuple's directory sync fails, and goes on failing in the next process, whether that
    begins before or after the process has synced what it found at its start."""
    await rig.prepare()
    if form == "finished":
        await exited(rig)
    else:
        os.makedirs(rig.run_root)
        says(rig, state="cancelled")
    fs = FailingRecord("fsync_dir")
    rig.records.fs = fs
    assert await rig.ingestor.ingest() is True
    built = record(rig)["completion"]
    assert record(rig)["state"] == form and built is not None

    with pytest.raises(OSError, match="no sync"):  # the start itself is refused, once the mark is judged
        await WorkerRecords(rig.state, fs=fs).require_format()
    rig.restart()
    await rig.records.require_format()  # what a worker does first: what it found is synced, the disk willing
    rig.records.fs = fs

    failed, hello = await scanned(rig, 1)
    assert "cannot be made durable" in failed and hello["entries"] == []
    await linked(rig, attempt=2)
    assert await rig.ingestor.ingest() is True
    assert record(rig)["completion"] == built and finished(rig) == []

    fs.failing = False
    await rig.ingestor.ingest()

    assert [frame["tuple"] for frame in finished(rig)] == [built]
    failed, hello = await scanned(rig, 3)
    assert failed is None and [entry["completion"] for entry in hello["entries"]] == [built]


@pytest.mark.parametrize("restarts", [False, True], ids=["same_process", "restarted"])
@pytest.mark.parametrize("step", ["rename", "fsync_dir"])
async def test_no_missing_precondition_is_reported_before_its_evidence_is_durable(
    rig, step: str, restarts: bool
) -> None:
    await rig.prepare()
    await linked(rig)
    await exited(rig)
    says(rig, state="exited", outcome="succeeded", evidence="child", **no_mark(rig))
    rig.records.fs = fs = FailingRecord(step, "evidence")

    assert await rig.ingestor.ingest() is True  # to be tried again
    if restarts:
        rig.restart()
        rig.records.fs = fs
        await linked(rig, attempt=2)
    assert await rig.ingestor.ingest() is True
    assert carried(rig) == []
    failed, hello = await scanned(rig, 3)
    assert hello["evidence"] == [] and (failed is None) == (step == "rename")

    fs.failing = False
    await rig.ingestor.ingest()

    body = {"run": "run-1", "epoch": 1, "assignment": "a-1", "case": "mark_missing"}
    assert carried(rig) == [body] and await hello_evidence(rig, 4) == [(HISTORY_KIND, body)]
    assert record(rig)["completion"] is None and finished(rig) == []


async def test_a_launcher_that_cannot_be_read_is_asked_again_each_interval(rig) -> None:
    await rig.prepare()
    await exited(rig)
    await rig.ingestor.ingest()
    real = rig.query
    down = [True]

    async def query(run: str, assignment: str) -> dict:
        if down[0]:
            raise ConnectionRefusedError("no launcher")
        return await real(run, assignment)

    rig.query = query
    await linked(rig)
    assert finished(rig) == []

    down[0] = False
    rig.session.clock.advance(5)
    await wait_for_event_async(lambda: finished(rig) or None, what="the finished frame")

    assert [frame["tuple"] for frame in finished(rig)] == [record(rig)["completion"]]


def test_the_controller_handles_a_finished_frame() -> None:
    message = frames.encode_frame(
        "finished", link=1, attempt=1, number=1, run="run-1", tuple=tuple_of("failed", "child", 0),
        launcher={"state": "exited", "outcome": "failed", "evidence": "child", "mark": None},
    )

    assert assignments.handles(frames.decode_frame(message, sender=frames.WORKER))


# ---- the whole chain -----------------------------------------------------------------------------


async def test_a_started_worker_reports_its_engines_exit(world, monkeypatch) -> None:  # noqa: F811
    node, controller, admin = world
    await ask(admin, "register", node="node-a", identity="inst-a")
    received: list = []
    receive = assignments.receive_frame

    def receiving(*arguments):
        judged = receive(*arguments)
        if judged.frame.type == "finished":
            received.append((judged.frame, judged.kind))
        return judged

    monkeypatch.setattr(assignments, "receive_frame", receiving)

    async with node.launching(), controller.listening() as url, node.running(url):
        await controller.welcomed()
        link = controller.controller.links["node-a"].link
        await ask(admin, "submit", run="run-1", payload={"events": 1})

        def looked_again() -> list | None:
            # no server loop polls the in-process launcher's children, and the worker's pause between
            # two looks at a source is on the fake clock: the wait moves both
            node.launcher.poll()
            node.clock.advance(INGEST_PAUSE)
            return received or None

        await wait_for_event_async(looked_again, what="the finished frame")
        assert controller.controller.links["node-a"].link == link and controller.eligible()

    [(frame, kind)] = received
    [held] = node.records.assignments()
    assert kind == "ordinary"
    assert frame["tuple"] == held["completion"]
    assert (held["state"], held["completion"]["final"], frame["launcher"]["state"]) == ("finished", 1, "exited")
