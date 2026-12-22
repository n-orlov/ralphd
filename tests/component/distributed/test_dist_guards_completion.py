"""F.2 rows of completion: each scenario passes on the real code and reaches its guard.

In the rows of the final mark a fake engine ends between two of its durable writes, or loses its
mark, and the worker's real ingestion and construction read what is left and report to a real
controller (``tests.component.distributed.test_dist_ingest.Rig``). The never-started row submits a
job to a real controller, hands its frames to the worker's real session by hand and starts it at a
real launcher, which refuses it before any engine is spawned.

In the rows of the controller's checks the real worker reports an engine that exited after three events,
or a start its launcher refused (``tests.component.distributed.test_dist_links.Wire``), and one of its
frames or its `hello` is altered or repeated on the way, a new frame with the next link number.
"""

from __future__ import annotations

import os
import sys

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import assignments, links
from ralphd.dist.launcher.launcher import MAX_ARGUMENT_BYTES, Launcher
from ralphd.dist.protocol import codec, engine_records, frames, seam
from ralphd.dist.protocol.durable import write_record
from ralphd.dist.worker.ingest import Ingestor
from ralphd.dist.worker.launch import Launches
from ralphd.dist.worker.link import backoff
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.scan import Scanner
from ralphd.dist.worker.session import Session
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.launcher_answers import reply
from tests.component.distributed.test_dist_dispatch import Controlling, ask
from tests.component.distributed.test_dist_guards_events import Died, DiesAtTheMark
from tests.component.distributed.test_dist_ingest import LOST, rig_at
from tests.component.distributed.test_dist_refusal_matrix_holds import (
    HOLDS,
    PENDING,
    VERDICTS,
    admit,
    completed,
    other_tuple,
    redigested,
    refused_start,
)
from tests.component.distributed.test_dist_links import Connection, Wire, changed, decoded, wire

pytestmark = pytest.mark.component


@pytest.fixture
def rig(tmp_path):
    with rig_at(tmp_path) as one:
        yield one


def child_ended(rig) -> None:
    """The launcher saw its child die by a signal: no exit record."""

    async def query(run: str, assignment: str) -> dict:
        return reply("exited", outcome="failed", evidence="child")

    rig.ingestor.query = query


@pytest.mark.parametrize("variant", ["death_before_mark"])
async def test_guard_final_mark_equals_source(rig, variant: str) -> None:
    """J5: the engine dies with its second event's line written and the mark that would cover it not."""
    await rig.prepare()
    await rig.link()
    fs = DiesAtTheMark()
    engine = rig.engine(fs=fs)
    assert engine.start() and engine.step()
    fs.armed = True
    with pytest.raises(Died):
        engine.step()
    engine.kill()
    child_ended(rig)

    await rig.ingestor.ingest()

    assert rig.holds() == LOST, "J5: an uncertain tail was delivered as a history and its run is not held"
    assert rig.records.assignment("a-1")["completion"] is None
    assert seam.hits()["final_mark_equals_source"] > 0


@pytest.mark.parametrize("variant", ["empty_source_no_mark"])
async def test_guard_mark_required(rig, variant: str) -> None:
    """Drain: the engine's mark alone is gone and its empty source is still there, so the hold the
    lost mark requires is due by the drain's end."""
    await rig.prepare()
    await rig.link()
    engine = rig.engine()
    assert engine.start()
    os.remove(engine_records.mark_path(rig.run_dir, 1))
    engine.kill()
    child_ended(rig)

    await rig.ingestor.ingest()

    assert rig.holds() == LOST, "drain: a missing mark was read as 0 and the required hold was never raised"
    assert rig.records.assignment("a-1")["completion"] is None
    assert seam.hits()["mark_required"] > 0


@pytest.fixture
def refusing(tmp_path):
    """A controller with node-a's link welcomed, and node-a's launcher on its run root."""
    seam.reset_hits()
    controlling = Controlling(tmp_path)
    controlling.welcome("node-a")
    run_root = tmp_path / "runs"
    run_root.mkdir()
    write_record(engine_records.run_root_marker_path(run_root), {"identity": "inst-a"})
    launcher = Launcher(
        run_root=str(run_root), engine_command=[sys.executable, "-c", "raise SystemExit(70)"],
        launch_timeout=10, clock=FakeClock(),
    )
    launcher.open()
    yield controlling, launcher, run_root
    launcher.close()
    controlling.conn.close()


@pytest.mark.parametrize("variant", ["invalid_payload_refusal"])
async def test_guard_never_started_tuple(refusing, tmp_path, variant: str) -> None:
    """Drain: a payload too long to start an engine with is refused by the launcher, and the run has
    no way to an end but the never-started tuple."""
    controlling, launcher, run_root = refusing
    (tmp_path / "state").mkdir()
    records = WorkerRecords(tmp_path / "state")

    async def request(message) -> dict:
        return launcher.handle(dict(message))

    async def query(run: str, assignment: str) -> dict:
        return launcher.handle({"verb": "query", "run": run, "assignment": assignment})

    async def send(message: str) -> None:
        assignments.receive_frame(controlling.controller, controlling.ledger, "node-a", "inst-a", message)

    launches = Launches(store=records, request=request, clock=FakeClock(), delay=backoff(1, 4))
    session = Session(
        store=records, launches=launches, send=send, node="node-a", identity="inst-a", clock=FakeClock(),
        retransmit_interval=5, read_launcher=query,
    )
    ingestor = Ingestor(
        store=records, query=query, report=session.report, run_root=run_root, clock=FakeClock(),
        buffered=session.publish,
    )
    await session.handle(frames.encode_frame(
        "welcome", link=1, attempt=1, version=1, catalogue=manifests.CATALOGUE, generation=1, positions=[]
    ).decode())
    payload = {"pad": "x" * MAX_ARGUMENT_BYTES}
    await ask(controlling.admin, "submit", run="run-1", payload=payload)
    await session.handle(controlling.controller.links["node-a"].outbox.get_nowait())
    assignment = controlling.assignment("run-1")
    assert await launches.start_pending()

    await ingestor.ingest()

    record = records.assignment(assignment)
    built = {"assignment": assignment, "epoch": 1, "outcome": "failed", "evidence": "refused", "final": 0}
    assert (record["state"], record["completion"], record["reason"]) == ("never_started", built, "invalid_payload"), (
        "drain: a refused start reaches no tuple, so its run never ends and is never held"
    )
    assert seam.hits()["never_started_tuple"] > 0

    # the tuple reaches the catalogue: the next hello carries it
    sent: list[str] = []

    async def keep(message: str) -> None:
        sent.append(message)

    async def bind() -> None:
        return None

    scanner = Scanner(
        store=records, bind=bind, query=query, run_root=run_root, node="node-a", identity="inst-a",
        clock=FakeClock(),
    )
    assert (await scanner.hello(2, keep)).failed is None
    admission, _ = links.accept_hello(controlling.controller, controlling.ledger, sent[0], Connection())
    assert admission.outcome == "admitted"
    committed = controlling.ledger.read(lambda view: view.rows("SELECT tuple_json FROM completion_pending"))
    assert [codec.decode(row[0]) for row in committed] == [built]
    # a run with no events has its whole history: the verdict commits with the tuple
    assert controlling.ledger.read(lambda view: view.rows("SELECT run_id, outcome, final_position FROM verdicts")) == [
        ("run-1", "failed", 0)
    ]
    assert controlling.ledger.read(lambda view: view.rows("SELECT * FROM holds")) == []


SETTLED = [("run-1", "succeeded", 3)]


async def settled(wire: Wire) -> tuple[list[str], str]:
    """run-1's history of three events and its tuple are committed, and so is its verdict: the frames
    that did it."""
    events, finished = await completed(wire)
    for frame in [*events, finished]:
        assert wire.give_up(frame)
    assert wire.rows(VERDICTS) == SETTLED and wire.rows(HOLDS) == []
    return events, finished


def another_event(events: list[str], finished: str, *, seq: int) -> str:
    """An `events` frame the engine never wrote, numbered after the `finished` one."""
    content = decoded(events[-1])["events"][0]["content"]
    return changed(events[-1], number=decoded(finished)["number"] + 1, events=[{"seq": seq, "content": content}])


@pytest.mark.parametrize("variant", ["gap_beyond_settled_final"])
async def test_guard_seq_gap_is_contradiction(wire, variant: str) -> None:
    """J5: event 5 is delivered after a verdict at 3, past the next position."""
    events, finished = await settled(wire)

    assert wire.give_up(another_event(events, finished, seq=5))

    assert wire.rows(HOLDS) == [("run-1", "history_conflict")], (
        "J5: a gap past a settled history was delivered and its run is not held"
    )
    assert wire.committed() == [1, 2, 3] and wire.rows(VERDICTS) == SETTLED
    assert seam.hits()["seq_gap_is_contradiction"] > 0


@pytest.mark.parametrize("variant", ["event_after_settlement"])
async def test_guard_nothing_above_final(wire, variant: str) -> None:
    """J2: the next position is delivered after the verdict, though the engine wrote no such event."""
    events, finished = await settled(wire)

    assert wire.give_up(another_event(events, finished, seq=4))

    assert wire.committed() == [1, 2, 3], "J2: the committed history is no longer a prefix of the engine's"
    assert wire.rows(HOLDS) == [("run-1", "history_conflict")]
    assert wire.rows(VERDICTS) == SETTLED
    assert seam.hits()["nothing_above_final"] > 0


@pytest.mark.parametrize("variant", ["final_below_committed_valid_evidence", "null_evidence_wrong_outcome"])
async def test_guard_tuple_validated(wire, variant: str) -> None:
    """J5: three events are committed and either a tuple says the history ends at 2, its form, outcome,
    evidence and launcher read all sound, or a manifest entry's tuple has `null` evidence and an
    outcome its launcher read does not give (both guards find that one)."""
    events, finished = await completed(wire)
    for frame in events:
        assert wire.give_up(frame)

    if variant == "final_below_committed_valid_evidence":
        assert wire.give_up(other_tuple(finished, final=2))
        cause, guards = "completion_conflict", ["tuple_validated"]
    else:
        admit(wire, redigested(await wire.hello(), lambda e: e["completion"].update(evidence=None, outcome="failed")))
        cause, guards = "completion_unproven", ["tuple_validated", "entry_agrees_with_launcher"]

    assert wire.rows(HOLDS) == [("run-1", cause)], "J5: a tuple that proves nothing was delivered and its run is not held"
    assert wire.rows(VERDICTS) == [] and wire.rows(PENDING) == []
    assert all(seam.hits()[guard] > 0 for guard in guards)


@pytest.mark.parametrize("variant", ["wrong_outcome", "never_started_flipped"])
async def test_guard_entry_agrees_with_launcher(wire, variant: str) -> None:
    """J5: a manifest entry's tuple, sound by itself, says something else than the launcher read beside
    it: another outcome than the engine's, or cancelled for a start the launcher refused."""
    started = variant == "wrong_outcome"
    events, _ = await (completed if started else refused_start)(wire)
    for frame in events:
        assert wire.give_up(frame)
    change = {"outcome": "failed"} if started else {"evidence": "cancelled", "outcome": "aborted"}

    admit(wire, redigested(await wire.hello(), lambda entry: entry["completion"].update(change)))

    assert wire.rows(HOLDS) == [("run-1", "completion_unproven")], (
        "J5: an entry the launcher's read contradicts was delivered and its run is not held"
    )
    assert wire.rows(VERDICTS) == [] and wire.rows(PENDING) == []
    assert seam.hits()["entry_agrees_with_launcher"] > 0


@pytest.mark.parametrize("variant", ["finished_frame"])
async def test_guard_frame_agrees_with_launcher(wire, variant: str) -> None:
    """J5: the history is committed and a `finished` frame's tuple has another outcome than the
    launcher read it carries."""
    events, finished = await completed(wire)
    for frame in events:
        assert wire.give_up(frame)

    assert wire.give_up(changed(finished, tuple={**decoded(finished)["tuple"], "outcome": "failed"}))

    assert wire.rows(HOLDS) == [("run-1", "completion_unproven")], (
        "J5: a frame the launcher's read contradicts was delivered and its run is not held"
    )
    assert wire.rows(VERDICTS) == [] and wire.rows(PENDING) == []
    assert seam.hits()["frame_agrees_with_launcher"] > 0


@pytest.mark.parametrize("variant", ["lost_acceptance_then_null_evidence"])
async def test_guard_causes_before_apply(wire, variant: str) -> None:
    """J7: the worker's `accepted` is lost, so the assignment is still `sent` when a manifest brings its
    record, with a tuple of `null` evidence: nothing ordinary of the run may apply."""
    await wire.submit("run-1")
    wire.reads_launcher = True
    await wire.connect()
    for message in wire.take_down():
        await wire.give_down(message)
    wire.take_up()  # the acceptance is lost
    wire.engine("run-1", 3)
    wire.end()
    await wire.ingest()
    delivered = "SELECT delivery FROM assignments"
    assert wire.rows(delivered) == [("sent",)]

    admit(wire, redigested(await wire.hello(), lambda entry: entry["completion"].update(evidence=None)))

    assert wire.rows(HOLDS) == [("run-1", "completion_unproven")]
    assert wire.rows(delivered) == [("sent",)], "J7: a held run's delivery was taken as accepted"
    assert wire.rows(VERDICTS) == [] and wire.rows(PENDING) == []
    assert seam.hits()["causes_before_apply"] > 0 and seam.hits()["entry_agrees_with_launcher"] > 0


@pytest.mark.parametrize("variant", ["second_tuple"])
async def test_guard_first_tuple_final(wire, variant: str) -> None:
    """J5: after the verdict, a tuple of another outcome is delivered for the same assignment."""
    _, finished = await settled(wire)

    second = other_tuple(finished, number=decoded(finished)["number"] + 1, outcome="failed")
    assert wire.give_up(second)

    assert wire.rows(HOLDS) == [("run-1", "completion_conflict")], (
        "J5: a second tuple was delivered and its run is not held"
    )
    assert wire.rows(VERDICTS) == SETTLED
    assert seam.hits()["first_tuple_final"] > 0
