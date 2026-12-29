"""The controller's commit of a completion and its verdict (PRD P.9).

The real worker reports an engine that exited (``tests.component.distributed.test_dist_links.Wire``);
where a `finished` frame the worker never sends is needed, it is its own altered on the way, and a
new frame takes the link's next number.

The points a completion passes through are each reached once and judged (a tuple settled at once, a
history of nothing, a tuple pending across a cut or a controller restart, and one that covers events
written while the worker was dead), and at each the contradictions of D.3 rows 20 to 22 are delivered.
The engines of the signalled cases are real processes under the real launcher and worker start.
"""

from __future__ import annotations

import os
import signal
from dataclasses import dataclass
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import delivery, start
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Ledger
from ralphd.dist.protocol import codec, engine_records, frames
from ralphd.dist.worker.ingest import INGEST_PAUSE, Ingestor
from ralphd.dist.worker.records import WorkerRecords
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.launcher_answers import reply
from tests.component.distributed.test_dist_dispatch import ask, world  # noqa: F401
from tests.component.distributed.test_dist_links import Wire, assigned, changed, decoded, wire
from tests.component.distributed.test_dist_refusal_matrix_holds import (
    HOLDS,
    PENDING,
    VERDICTS,
    admit,
    completed,
    other_tuple,
    redigested,
)
from tests.event_wait import wait_for_event_async

pytestmark = pytest.mark.component

SUCCEEDED = [("run-1", "succeeded", 3)]


async def test_the_verdict_waits_for_the_history_to_reach_the_final(wire) -> None:
    events, finished = await completed(wire)
    admit(wire, await wire.hello())  # the tuple arrives, none of its events has

    assert wire.rows(PENDING) == SUCCEEDED and wire.rows(VERDICTS) == []

    await wire.connect()
    wire.collect()
    for message in wire.take_down():
        await wire.give_down(message)
    seen = []
    for message in wire.take_up():
        assert wire.give_up(message)
        if decoded(message)["type"] == "events":
            seen.append((wire.committed(), wire.rows(VERDICTS)))

    assert seen == [([1], []), ([1, 2], []), ([1, 2, 3], SUCCEEDED)]
    [(outcome, tup, final, generation)] = wire.rows(
        "SELECT outcome, tuple_json, final_position, committed_generation FROM verdicts"
    )
    assert (outcome, codec.decode(tup), final) == ("succeeded", decoded(finished)["tuple"], 3)
    assert wire.rows(HOLDS) == []


async def test_the_tuple_that_finds_its_history_whole_settles_at_once_and_stays(wire) -> None:
    events, finished = await completed(wire)
    for frame in events:
        assert wire.give_up(frame)
    assert wire.rows(PENDING) == [] and wire.rows(VERDICTS) == []

    assert wire.give_up(finished)

    assert wire.rows(PENDING) == SUCCEEDED and wire.rows(VERDICTS) == SUCCEEDED
    verdict = wire.rows("SELECT * FROM verdicts")

    await wire.connect()  # reported again, in the hello and in a `finished` frame
    await wire.pump()

    assert wire.rows("SELECT * FROM verdicts") == verdict
    assert wire.rows(PENDING) == SUCCEEDED and wire.rows(HOLDS) == []


@pytest.mark.parametrize("barred", ["hold", "stop"])
async def test_no_verdict_commits_under_a_hold_or_the_stop(wire, barred: str) -> None:
    events, _ = await completed(wire)
    admit(wire, await wire.hello())
    await wire.connect()
    getattr(wire.controlling, barred)(*(["run-1"] if barred == "hold" else []))

    await wire.pump()

    assert wire.rows(PENDING) == SUCCEEDED
    assert wire.committed() == [] and wire.rows(VERDICTS) == []


def forged(finished: str, *, run: str = "run-1", **changes) -> str:
    return changed(finished, run=run, tuple={**decoded(finished)["tuple"], **changes})


# (the frame, the history committed before it) -> what it holds
UNPROVEN = {
    "null_evidence": (lambda finished: forged(finished, evidence=None), 0),
    "an_outcome_of_no_exit": (lambda finished: forged(finished, outcome="cancelled"), 0),
    "another_runs_name": (lambda finished: forged(finished, run="run-9"), 0),
    "never_started_beside_events": (
        lambda finished: forged(finished, evidence="refused", outcome="failed", final=0), 3
    ),
}


@pytest.mark.parametrize("name", UNPROVEN)
async def test_a_finished_frame_that_proves_nothing_commits_no_tuple(wire: Wire, name: str) -> None:
    make, history = UNPROVEN[name]
    events, finished = await completed(wire)
    if history:
        for frame in events:
            assert wire.give_up(frame)
        message = make(finished)
    else:
        message = changed(make(finished), number=decoded(events[0])["number"])

    assert wire.give_up(message)

    assert ("run-1", "completion_unproven") in wire.rows(HOLDS)
    assert wire.rows(PENDING) == [] and wire.rows(VERDICTS) == []


@pytest.mark.parametrize("tuples", ["equal", "conflicting"])
@pytest.mark.parametrize("delivery", ["finished_frame", "manifest_entry"])
@pytest.mark.parametrize("first", ["pending", "settled"])
async def test_tuple_launcher_disagreement_holds(wire, first: str, delivery: str, tuples: str) -> None:
    """A tuple delivered again, the committed one or another, against a launcher read that says
    something else: held before it is taken for a duplicate, and beside the conflict."""
    await completed(wire)
    admit(wire, await wire.hello())  # the first tuple, none of its events yet: pending
    await wire.connect()
    wire.collect()
    for message in wire.take_down():
        await wire.give_down(message)
    *events, finished = wire.take_up()
    if first == "settled":
        for message in events:
            assert wire.give_up(message)
    verdicts = SUCCEEDED if first == "settled" else []
    assert (wire.rows(PENDING), wire.rows(VERDICTS), wire.rows(HOLDS)) == (SUCCEEDED, verdicts, [])

    fields = decoded(finished)
    # a conflicting tuple against the true read, or the committed one against a read of another outcome
    tup = {"outcome": "failed"} if tuples == "conflicting" else {}
    read = manifests.launcher("exited", outcome="succeeded", evidence="record", mark=fields["launcher"]["mark"])
    if tuples == "equal":
        read["outcome"] = "failed"

    if delivery == "finished_frame":
        number = fields["number"] if first == "settled" else decoded(events[0])["number"]
        forged = changed(finished, tuple={**fields["tuple"], **tup}, launcher=read, number=number)
        assert wire.give_up(forged)
    else:

        def alter(entry: dict) -> None:
            entry["completion"].update(tup)
            entry["launcher"] = read

        admit(wire, redigested(await wire.hello(), alter))

    causes = ["completion_conflict"] if tuples == "conflicting" else []
    assert sorted(wire.rows(HOLDS)) == [("run-1", cause) for cause in [*causes, "completion_unproven"]]
    assert (wire.rows(PENDING), wire.rows(VERDICTS)) == (SUCCEEDED, verdicts)


# ---- the points of a completion ------------------------------------------------------------------

RUN = "run-1"
EVENTS = 3


@dataclass(frozen=True)
class Point:
    """Where a completion stands: the final of its tuple, the events committed and whether the verdict
    is."""

    final: int = EVENTS
    committed: int = EVENTS
    settled: bool = True

    def found(self) -> tuple[list, list, list[int]]:
        """The pending rows, the verdict rows and the committed positions of run-1 at this point."""
        row = [(RUN, "succeeded", self.final)]
        return row, row if self.settled else [], list(range(1, self.committed + 1))


def standing(wire: Wire) -> tuple[list, list, list[int]]:
    return wire.rows(PENDING), wire.rows(VERDICTS), wire.committed()


def cut(wire: Wire) -> None:
    """The link ends at both ends."""
    delivery.end_link(wire.controller, wire.ledger, "node-a", wire.controller.links["node-a"].link, "closed")
    wire.session.close()


async def while_dead_or_cut(wire: Wire) -> None:
    """What the worker ingests with no link to say anything on."""

    async def unsent(entry) -> None:
        """A report stays in the log for the next link's `hello`."""

    await Ingestor(
        store=wire.records, query=wire.query, report=unsent, run_root=wire.run_root, clock=FakeClock()
    ).ingest()


def restart_controller(wire: Wire) -> None:
    """A new controller process over the same catalogue."""
    database = str(wire.run_root.parent / "catalogue.db")
    wire.controlling.conn.close()
    wire.controlling.conn = start.open_catalogue(database)
    wire.ledger = wire.controlling.ledger = Ledger(wire.controlling.conn, die=pytest.fail)
    wire.controller = wire.controlling.controller = Controller(clock=FakeClock(), node_auth="none")


async def started(wire: Wire, *, emitted: int) -> None:
    """run-1 is assigned and its engine of `EVENTS` events has emitted `emitted`, all delivered."""
    wire.reads_launcher = True
    await assigned(wire, RUN)
    wire.engine(RUN, EVENTS, emitted=emitted)
    await wire.ingest()
    await wire.pump()
    assert wire.committed() == list(range(1, emitted + 1))


def finish(wire: Wire, rest: int) -> None:
    wire.emit(RUN, rest)
    wire.end()


async def settled_while_connected(wire: Wire) -> Point:
    await started(wire, emitted=1)
    finish(wire, EVENTS - 1)
    await wire.ingest()
    await wire.pump()
    return Point()


async def final_of_0_at_once(wire: Wire) -> Point:
    wire.reads_launcher = True
    await assigned(wire, RUN)
    wire.engine(RUN, 0)
    wire.end()
    await wire.ingest()
    await wire.pump()
    return Point(final=0, committed=0)


async def cut_with_unsent_events(wire: Wire, *, restarted: bool = False) -> Point:
    """The engine finishes while the link is cut: the next `hello` brings the tuple, two events short."""
    await started(wire, emitted=1)
    cut(wire)
    finish(wire, EVENTS - 1)
    await while_dead_or_cut(wire)
    if restarted:
        restart_controller(wire)
    await wire.connect()
    return Point(committed=1, settled=False)


async def restarted_with_the_cut(wire: Wire) -> Point:
    return await cut_with_unsent_events(wire, restarted=True)


async def restarted_while_pending(wire: Wire) -> Point:
    point = await cut_with_unsent_events(wire)
    restart_controller(wire)
    await wire.connect()
    return point


async def events_written_while_the_worker_was_dead(wire: Wire) -> Point:
    await started(wire, emitted=1)
    cut(wire)
    wire.records = WorkerRecords(wire.records.state_dir)  # the next worker process
    finish(wire, EVENTS - 1)
    await while_dead_or_cut(wire)
    assert wire.buffered() == [1, 2, 3]  # the last delivered event is never trimmed
    await wire.connect()
    return Point(committed=1, settled=False)


async def drained_after_a_cut(wire: Wire) -> Point:
    await cut_with_unsent_events(wire)
    await wire.pump()
    return Point()


POINTS = {
    "settled_while_connected": settled_while_connected,
    "final_of_0_at_once": final_of_0_at_once,
    "pending_after_a_cut": cut_with_unsent_events,
    "drained_after_a_cut": drained_after_a_cut,
    "restarted_controller_with_the_cut": restarted_with_the_cut,
    "restarted_controller_while_pending": restarted_while_pending,
    "events_written_while_the_worker_was_dead": events_written_while_the_worker_was_dead,
}


@pytest.mark.parametrize("name", POINTS)
async def test_a_completion_reaches_one_verdict_at_its_final(wire: Wire, name: str) -> None:
    point = await POINTS[name](wire)

    assert standing(wire) == point.found() and wire.rows(HOLDS) == []

    await wire.pump()  # the drain

    full = Point(final=point.final, committed=point.final)
    assert standing(wire) == full.found() and wire.rows(HOLDS) == []
    rows = wire.rows("SELECT * FROM completion_pending"), wire.rows("SELECT * FROM verdicts")
    record = wire.records.assignments()[0]

    for _ in range(2):  # the equal tuple again, in a `hello` and in a `finished` frame
        cut(wire)
        await wire.connect()
        await wire.pump()

    assert (wire.rows("SELECT * FROM completion_pending"), wire.rows("SELECT * FROM verdicts")) == rows
    assert standing(wire) == full.found() and wire.rows(HOLDS) == []
    assert wire.records.assignments()[0]["completion"] == record["completion"]


# ---- D.3 rows 20 to 22 at each point -------------------------------------------------------------


def next_frame(wire: Wire, frame_type: str, **fields) -> str:
    """A frame under the next number of the current link, as the worker would number it."""
    link = wire.controller.links["node-a"]
    return frames.encode_frame(
        frame_type, link=link.link, attempt=link.attempt, number=link.inbound.applied + 1, **fields
    ).decode()


def assignment_of(wire: Wire) -> str:
    return wire.controlling.assignment(RUN)


def event_frame(wire: Wire, seq: int, content: dict) -> str:
    return next_frame(
        wire, "events", run=RUN, epoch=1, assignment=assignment_of(wire),
        events=[{"seq": seq, "content": content}],
    )


async def tuple_frame(wire: Wire, tup: dict, read: dict | None = None) -> str:
    """A `finished` frame of the committed tuple changed by `tup`, the launcher read beside it being
    what the tuple says, or the true one changed by `read`."""
    [(found,)] = wire.rows("SELECT tuple_json FROM completion_pending")
    committed = codec.decode(found)
    said = {**committed, **tup}
    answer = await wire.query(RUN, assignment_of(wire))
    launcher = {name: answer[name] for name in frames.LAUNCHER_FIELDS}
    if read is None:
        launcher.update(outcome=said["outcome"], mark={**launcher["mark"], "count": said["final"]})
    else:
        launcher.update(read)
    return next_frame(wire, "finished", run=RUN, tuple=said, launcher=launcher)


@dataclass(frozen=True)
class Contradiction:
    frame: object  # (wire, point) -> the frame
    causes: tuple[str, ...]
    least_committed: int = 0  # events that must be committed for it to be made
    least_final: int = 0


async def _other_content(wire: Wire, point: Point) -> str:
    return event_frame(wire, 1, {"n": 999})


async def _above_the_final(wire: Wire, point: Point) -> str:
    return event_frame(wire, point.final + 1, {"n": point.final + 1})


async def _past_the_next_position(wire: Wire, point: Point) -> str:
    return event_frame(wire, point.committed + 2, {"n": point.committed + 2})


async def _second_tuple(wire: Wire, point: Point) -> str:
    return await tuple_frame(wire, {"outcome": "failed"})


async def _final_below(wire: Wire, point: Point) -> str:
    return await tuple_frame(wire, {"final": point.final - 1})


async def _launcher_contradicts(wire: Wire, point: Point) -> str:
    return await tuple_frame(wire, {}, read={"outcome": "failed"})


async def _null_evidence(wire: Wire, point: Point) -> str:
    return await tuple_frame(wire, {"evidence": None}, read={})


HISTORY_CONFLICT = ("history_conflict",)
CONTRADICTIONS = {
    "row_20_other_content_at_a_committed_position": Contradiction(_other_content, HISTORY_CONFLICT, 1),
    "row_20_an_event_above_the_final": Contradiction(_above_the_final, HISTORY_CONFLICT),
    "row_20_an_event_past_the_next_position": Contradiction(_past_the_next_position, HISTORY_CONFLICT),
    "row_21_a_second_tuple": Contradiction(_second_tuple, ("completion_conflict",)),
    "row_21_a_final_below": Contradiction(_final_below, ("completion_conflict",), least_final=1),
    "row_22_the_launcher_contradicts": Contradiction(_launcher_contradicts, ("completion_unproven",)),
    "row_22_null_evidence": Contradiction(_null_evidence, ("completion_conflict", "completion_unproven")),
}


# what each point has committed and its final: the contradictions a point cannot make are left out
SHAPES = {
    "final_of_0_at_once": (0, 0),
    "pending_after_a_cut": (1, 3),
    "restarted_controller_with_the_cut": (1, 3),
    "restarted_controller_while_pending": (1, 3),
    "events_written_while_the_worker_was_dead": (1, 3),
}


@pytest.mark.parametrize(
    ("name", "contradiction"),
    [
        (name, contradiction)
        for name in POINTS
        for contradiction, one in CONTRADICTIONS.items()
        if SHAPES.get(name, (3, 3))[0] >= one.least_committed and SHAPES.get(name, (3, 3))[1] >= one.least_final
    ],
)
async def test_rows_20_to_22_hold_at_each_point(wire: Wire, name: str, contradiction: str) -> None:
    point = await POINTS[name](wire)
    assert standing(wire) == point.found() and wire.rows(HOLDS) == []
    one = CONTRADICTIONS[contradiction]

    assert wire.give_up(await one.frame(wire, point))

    assert sorted(wire.rows(HOLDS)) == [(RUN, cause) for cause in one.causes]
    assert standing(wire) == point.found()

    cut(wire)
    await wire.connect()
    await wire.pump()  # whatever the worker still buffers arrives: nothing of the held run moves

    assert standing(wire) == point.found()
    assert set(wire.rows(HOLDS)) >= {(RUN, cause) for cause in one.causes}


# ---- construction ----------------------------------------------------------------------------------


async def test_the_outcome_is_the_exit_records_and_a_tuple_it_contradicts_is_unproven(wire: Wire) -> None:
    """The engine ends cleanly and its exit record says it failed: that is the outcome."""
    wire.reads_launcher = True
    await assigned(wire, RUN)
    wire.engine(RUN, EVENTS, outcome="failed")
    wire.end()
    await wire.ingest()
    *events, finished = wire.take_up()
    for frame in events:
        assert wire.give_up(frame)
    assert wire.records.assignments()[0]["completion"]["outcome"] == "failed"

    said = changed(finished, tuple={**decoded(finished)["tuple"], "outcome": "succeeded"})
    assert wire.give_up(said)

    assert wire.rows(HOLDS) == [(RUN, "completion_unproven")]
    assert wire.rows(PENDING) == [] and wire.rows(VERDICTS) == [] and wire.committed() == [1, 2, 3]


async def test_an_exit_records_outcome_is_the_verdicts(wire: Wire) -> None:
    wire.reads_launcher = True
    await assigned(wire, RUN)
    wire.engine(RUN, EVENTS, outcome="failed")
    wire.end()
    await wire.ingest()
    await wire.pump()

    assert wire.rows(VERDICTS) == [(RUN, "failed", 3)] and wire.rows(HOLDS) == []


async def buffered_past_the_committed(wire: Wire) -> None:
    """Three events are buffered, one of them committed, and the other two are lost with the link."""
    await started(wire, emitted=1)
    wire.emit(RUN, EVENTS - 1)
    await wire.ingest()
    wire.take_up()
    cut(wire)


async def test_a_final_below_the_buffered_events_conflicts_at_a_finished_frame(wire: Wire) -> None:
    """The `hello` lists events 1 to 3 as buffered, 1 is committed and a `finished` frame says the
    history ends at 2, the other events delayed past it: the conflict is at delivery and there is no
    verdict."""
    await buffered_past_the_committed(wire)
    await wire.connect()
    for message in wire.take_down():
        await wire.give_down(message)
    late = [message for message in wire.take_up() if decoded(message)["type"] == "events"]
    assert [decoded(message)["events"][0]["seq"] for message in late] == [2, 3]

    short = {"assignment": assignment_of(wire), "epoch": 1, "outcome": "succeeded", "evidence": "record", "final": 2}
    read = manifests.launcher("exited", outcome="succeeded", evidence="record", mark={"count": 2})
    assert wire.give_up(next_frame(wire, "finished", run=RUN, tuple=short, launcher=read))

    assert wire.rows(HOLDS) == [(RUN, "completion_conflict")]
    assert standing(wire) == ([], [], [1])

    for number, message in enumerate(late, 2):
        assert wire.give_up(changed(message, number=number))

    assert (RUN, "completion_conflict") in wire.rows(HOLDS)
    assert standing(wire) == ([], [], [1])


async def test_a_final_below_the_buffered_events_conflicts_at_a_manifest_entry(wire: Wire) -> None:
    """The same on a `hello` whose entry lists events 1 to 3 as buffered beside a tuple ending at 2."""
    await buffered_past_the_committed(wire)
    wire.end()
    await while_dead_or_cut(wire)

    def shorten(entry: dict) -> None:
        entry["completion"]["final"] = 2
        entry["launcher"]["mark"]["count"] = 2

    admit(wire, redigested(await wire.hello(), shorten))

    assert wire.rows(HOLDS) == [(RUN, "completion_conflict")]
    assert standing(wire) == ([], [], [1])

    await wire.connect()
    await wire.pump()

    assert (RUN, "completion_conflict") in wire.rows(HOLDS)
    assert standing(wire) == ([], [], [1])


@pytest.mark.parametrize("seen_live", [False, True], ids=["before_it_was_seen", "after_it_was_live"])
async def test_a_fast_exit_with_no_source_is_no_completion(wire: Wire, seen_live: bool) -> None:
    wire.reads_launcher = True
    await assigned(wire, RUN)
    wire.engine(RUN, EVENTS, emitted=0)
    if seen_live:
        await wire.ingest()
    finish(wire, EVENTS)
    os.remove(engine_records.source_path(wire.run_root / RUN, 1))

    await wire.ingest()
    await wire.pump()

    assert wire.rows(HOLDS) == [(RUN, "history_unavailable")]
    assert wire.records.assignments()[0]["completion"] is None
    assert standing(wire) == ([], [], [])


ENDS = {
    "the_launchers_own_signal": ("aborted", 2),
    "a_signal_from_elsewhere": ("failed", 2),
    "a_signal_before_any_event": ("failed", 0),  # a genuine empty source
}


@pytest.mark.parametrize("end", ENDS)
async def test_a_signalled_engine_is_aborted_only_for_this_launchers_signal(world, end: str) -> None:  # noqa: F811
    node, controller, admin = world
    await ask(admin, "register", node="node-a", identity="inst-a")
    outcome, events = ENDS[end]

    def committed(sql: str) -> list:
        return controller.ledger.read(lambda view: view.rows(sql))

    def looked(found):
        # the launcher's children are polled and the worker's looks at the source are on the fake clock
        node.launcher.poll()
        node.clock.advance(INGEST_PAUSE)
        return found()

    async with node.launching(), controller.listening() as url, node.running(url):
        await controller.welcomed()
        script = {"events": events, "hold_at": events, "hold_timeout": 120}
        await ask(admin, "submit", run=RUN, payload=script)
        [(assignment,)] = committed("SELECT assignment_id FROM assignments")

        def holding() -> bool:
            query = {"verb": "query", "run": RUN, "assignment": assignment}
            return (
                node.launcher.handle(query)["state"] == "live"
                and committed("SELECT COUNT(*) FROM events") == [(events,)]
            )

        await wait_for_event_async(lambda: looked(holding) or None, what="the engine to hold")
        [child] = node.launcher.children.values()
        if end == "the_launchers_own_signal":
            stopped = node.launcher.handle(
                {"verb": "stop", "run": RUN, "assignment": assignment, "epoch": 1, "command": "c-stop"}
            )
            assert stopped["effect"] == "signalled"
        else:
            os.kill(child.process.pid, signal.SIGTERM)

        await wait_for_event_async(
            lambda: looked(lambda: committed("SELECT outcome, final_position FROM verdicts")) or None,
            what="the verdict",
        )

    assert committed("SELECT outcome, final_position FROM verdicts") == [(outcome, events)]
    assert committed("SELECT evidence FROM completion_pending") == [("child",)]
    assert committed("SELECT * FROM holds") == []
    assert node.records.assignments()[0]["completion"]["outcome"] == outcome


# ---- the prefix ------------------------------------------------------------------------------------


def alter_line(wire: Wire, seq: int) -> None:
    path = Path(engine_records.source_path(wire.run_root / RUN, 1))
    lines = path.read_bytes().splitlines(keepends=True)
    lines[seq - 1] = lines[seq - 1].replace(b'"n":', b'"m":')
    path.write_bytes(b"".join(lines))  # the same file, the same length


@pytest.mark.parametrize("exited", [False, True], ids=["running", "exited"])
async def test_a_line_altered_before_the_first_read_holds(wire: Wire, exited: bool) -> None:
    wire.reads_launcher = True
    await assigned(wire, RUN)
    wire.engine(RUN, EVENTS)
    if exited:
        wire.end()
    alter_line(wire, 1)

    await wire.ingest()
    await wire.pump()

    assert wire.rows(HOLDS) == [(RUN, "history_unavailable")]
    assert wire.buffered() == [] and standing(wire) == ([], [], [])
    assert wire.records.assignments()[0]["completion"] is None


ALTERED = {
    "a_trimmed_line": (1, True),
    "the_last_verified_line": (2, False),
    "a_line_not_yet_read": (3, False),
}


@pytest.mark.parametrize("name", ALTERED)
async def test_verification_is_kept_across_a_worker_restart_and_a_trim(wire: Wire, name: str) -> None:
    """Two events are verified, committed and the first trimmed before the worker restarts. The next
    worker goes on from what it verified: a trimmed line is not read again, and a later line that is
    not what the engine marked is refused."""
    line, settles = ALTERED[name]
    await started(wire, emitted=2)
    assert wire.buffered() == [2] and wire.watermark() == 2
    cut(wire)
    wire.records = WorkerRecords(wire.records.state_dir)
    wire.emit(RUN, EVENTS - 2)
    alter_line(wire, line)
    wire.end()

    await while_dead_or_cut(wire)
    await wire.connect()
    await wire.pump()

    if settles:
        assert standing(wire) == Point().found() and wire.rows(HOLDS) == []
        contents = wire.rows("SELECT content FROM events ORDER BY seq")
        assert [codec.decode(content)["n"] for (content,) in contents] == [1, 2, 3]
    else:
        assert wire.rows(HOLDS) == [(RUN, "history_unavailable")]
        assert standing(wire) == ([], [], [1, 2])


@pytest.mark.parametrize("link_then", ["carries_everything", "is_lost"])
async def test_invalid_ack_after_queued_tuple(wire: Wire, link_then: str) -> None:
    """The worker's three events and its tuple are on their way when it refuses a position: the refusal
    is queued behind them, so the verdict commits first and stands, and the run is held all the same.
    With the link lost the next `hello` carries tuple and refusal together: the hold comes first."""
    events, finished = await completed(wire)
    link = wire.controller.links["node-a"]
    ack = frames.encode_frame(
        "event_ack", link=link.link, attempt=link.attempt, run=RUN, epoch=1, position=9, generation=1
    )

    await wire.give_down(ack.decode())

    assert wire.buffered() == [1, 2, 3] and wire.watermark() == 0  # nothing is trimmed
    [refusal] = [message for message in wire.take_up() if decoded(message)["type"] == "evidence"]
    assert decoded(refusal)["number"] > decoded(finished)["number"]
    assert standing(wire) == ([], [], []) and wire.rows(HOLDS) == []

    if link_then == "carries_everything":
        for frame in [refusal, *events, finished]:  # the refusal overtakes what was queued before it
            assert wire.give_up(frame)
        assert standing(wire) == Point().found()
    else:
        cut(wire)
        await wire.connect()
        await wire.pump()
        assert standing(wire) == ([], [], [])

    assert wire.rows(HOLDS) == [(RUN, "history_conflict")]
