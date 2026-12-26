"""D.3's hold rows: each hold raised by its evidence, through the real worker, with what it leaves
unchanged.

Row 20: an event that contradicts the committed history (PRD P.10). The worker's frame is altered on
the way, keeping its link number, so the controller takes it in valid link order.

Rows 21 and 24: a completion that contradicts what the catalogue holds (PRD P.9, P.8). A second or
short tuple is the worker's own `finished` frame or `hello` altered on the way; a rolled back record is
the worker's own earlier one put back, and reported by its next scan.

Row 29: a command log the worker cannot read, as its next scan reports it. Row 30: a result unequal
to the committed one, the worker's own `result` altered on its way, which the worker's log then
contradicts in a `hello`, or delivered a second time altered.

Rows 17-19: a run the catalogue does not know, another installation speaking of a known one, and a
holder of a run's lock that is not the engine its worker was handed (PRD P.4, P.7 step 7). The lock
readings are a real launcher's on the worker's run root, and every holder is another process.

Row 22: a tuple that proves nothing: by itself, or against the launcher's read beside it. The worker's
own `finished` frame or `hello` is altered on the way (PRD P.9).

Row 23: an accepted assignment's record removed from the worker's state directory, running or with
its completion pending, and a settled one's record removed with its answered command log kept (PRD
P.7 steps 7 and 8). Each run has no lock holder, so only its own step can speak for it.

Rows 26 and 27: what a run's launcher says (PRD P.5, P.8). For row 26 a real launcher on the worker's
run root answers it, brought into each case it calls ambiguous or cannot read, its engines fake ones
behind stand-in processes. For row 27 the worker's record is its own and the launcher's reading of it
is written by the test.

Row 25: a previous epoch's record reading `live` again in a `hello`, and a worker refusing a resumed
assignment whose predecessor it cannot show over (PRD P.4 renewal check): its own record of it, the
launcher's reading of it, or a process that took the run's lock after the frame was sent. The worker's
launcher is a real one.

Row 28: every case of unavailable history (PRD P.10). An engine's source is damaged in one way at a
time, the worker's ingestion finds it, and its report on a live link holds the run, neither the
worker's buffer nor the controller's cursors moving.

Row 31, for any hold. One of each cause, raised by a `hello` a test writes on a seeded catalogue,
outlasts restarts, disconnects and manifests that no longer show what raised it. And with run-1 held
by another node's report of its lock, each operation P.13 forbids is tried on run-1 and on run-2,
which is in the same state and not held.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import functools
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

import pytest

from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import manifests, needs

needs.require_websockets()

from ralphd.dist.controller import admin_server, completion, links
from ralphd.dist.controller import start as controller_start
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Decision, Ledger
from ralphd.dist.launcher.launcher import Launcher, effect_path, spawn_engine, state_path
from ralphd.dist.lock import try_lock
from ralphd.dist.protocol import codec, engine_records, frames, seam
from ralphd.dist.protocol.causes import HOLD_CAUSES
from ralphd.dist.protocol.durable import Filesystem, read_record, write_record
from ralphd.dist.protocol.manifest import ACK_REFUSAL_KIND, HISTORY_KIND, PREDECESSOR_KIND
from ralphd.dist.worker.ingest import CASES
from ralphd.dist.worker.records import WorkerRecords
from ralphd.testing.distfake.arrivals import assert_delivered, hello_id, times_arrived
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.launcher_answers import holder, reply
from tests.component.distributed.test_dist_commands_controller import Commanding, commanding  # noqa: F401  (a fixture)
from tests.component.distributed.test_dist_ingest import LOST, Rig, rig_at, run_events
from tests.component.distributed.test_dist_launcher_evidence import TIMEOUT, Node, Spawned, write_identity
from tests.component.distributed.test_dist_links import (
    ANSWERS,
    DELIVERY,
    Answering,
    Connection,
    Wire,
    assigned,
    changed,
    decoded,
    emitted,
    of_type,
    wire,
)
from tests.component.distributed.test_dist_redelivery_processes import _default_sigint
from tests.component.distributed.test_dist_refusal_matrix_fixtures import deliveries  # noqa: F401  (autouse)
from tests.component.distributed.test_dist_refusal_matrix_mixed import FREE, lock_entry
from tests.event_wait import wait_bound, wait_for_event

pytestmark = pytest.mark.component


def mark_of(rig: Rig) -> dict:
    return read_record(engine_records.mark_path(rig.run_dir, 1), engine_records.MARK_FIELDS)


def write(path: str, data: bytes) -> None:
    """In place: the file keeps its identity."""
    with open(path, "r+b" if os.path.exists(path) else "wb") as handle:
        handle.write(data)
        handle.truncate()


def set_mark(rig: Rig, **changes) -> None:
    write(engine_records.mark_path(rig.run_dir, 1), codec.canonical_dumps({**mark_of(rig), **changes}))


def alter_line(rig: Rig, seq: int) -> None:
    """Change line `seq` of the source, its length kept."""
    lines = rig.lines()
    lines[seq - 1] = lines[seq - 1].replace(f'"n":{seq}'.encode(), b'"n":9')
    write(rig.source(), b"".join(lines))


def missing(rig: Rig) -> None:
    os.unlink(rig.source())


def replaced(rig: Rig) -> None:
    with open(rig.source(), "rb") as handle:
        data = handle.read()
    write(rig.source() + ".other", data)
    os.replace(rig.source() + ".other", rig.source())


def shorter_than_offset(rig: Rig) -> None:
    first = rig.lines()[0]
    write(rig.source(), first)
    set_mark(rig, length=len(first), count=1, chain=engine_records.chain_hash(engine_records.EMPTY_CHAIN, first))


def shorter_than_mark(rig: Rig) -> None:
    write(rig.source(), b"".join(rig.lines()[:2]))


class DeniedSource(Filesystem):
    def open_read(self, path: str):
        if path.endswith(".jsonl"):
            raise PermissionError(path)
        return super().open_read(path)


class FailingSource(Filesystem):
    def read_range(self, fd: int, start: int, stop: int) -> bytes:
        raise OSError(errno.EIO, "the disk fails")


def line_cut_short(rig: Rig) -> None:
    """The third line's first bytes alone are left, past the two ingested."""
    lines = rig.lines()
    write(rig.source(), b"".join(lines[:2]) + lines[2][:3])


class FailingPast(Filesystem):
    """A source that reads up to `offset` and no further."""

    def __init__(self, offset: int) -> None:
        self.offset = offset

    def read_range(self, fd: int, start: int, stop: int) -> bytes:
        if stop > self.offset:
            raise OSError(errno.EIO, "the disk fails")
        return super().read_range(fd, start, stop)


def failing_past_the_offset(rig: Rig) -> None:
    rig.ingestor.fs = FailingPast(sum(len(line) for line in rig.lines()[:2]))


def unreadable_source(rig: Rig) -> None:
    rig.ingestor.fs = DeniedSource()


def failing_source(rig: Rig) -> None:
    rig.ingestor.fs = FailingSource()


def unreadable_mark(rig: Rig) -> None:
    write(engine_records.mark_path(rig.run_dir, 1), b"{")


def partial_line(rig: Rig) -> None:
    rig.append(b'{"assignment"')


def unmarked_line(rig: Rig) -> None:
    rig.append(b'{"n":4}\n')


def no_mark(rig: Rig) -> None:
    os.unlink(engine_records.mark_path(rig.run_dir, 1))


def mark_of_another_source(rig: Rig) -> None:
    set_mark(rig, inode=str(int(mark_of(rig)["inode"]) + 1))


def other_final_mark(rig: Rig) -> None:
    path = engine_records.identity_path(rig.run_dir)
    identity = read_record(path, engine_records.IDENTITY_FIELDS)
    identity["exit"]["mark"]["chain"] = engine_records.EMPTY_CHAIN
    write(path, codec.canonical_dumps(identity))


class Case(NamedTuple):
    case: str  # what the worker reports
    damage: Callable[[Rig], None]
    emitted: int = 2  # events ingested before the damage
    then: int = 0  # engine steps after that ingestion, before the damage
    before_any_read: bool = False  # nothing is ingested before the damage


# each of P.10's: the three events of the script, and at the end the exit
UNAVAILABLE = {
    "source_missing": Case("source_missing", missing),
    "exited_before_live_was_read": Case("source_missing", missing, emitted=0, then=4, before_any_read=True),
    "another_identity": Case("source_replaced", replaced),
    "shorter_than_the_recorded_offset": Case("shorter_than_offset", shorter_than_offset),
    "shorter_than_the_mark": Case("shorter_than_mark", shorter_than_mark, then=1),
    "an_unread_lines_hash_differs": Case("hash_differs", lambda rig: alter_line(rig, 3), then=1),
    "an_ingested_lines_hash_differs": Case("hash_differs", lambda rig: alter_line(rig, 2)),
    "a_line_altered_before_the_first_read": Case(
        "hash_differs", lambda rig: alter_line(rig, 1), emitted=0, then=2, before_any_read=True
    ),
    "the_source_cannot_be_opened": Case("unreadable", unreadable_source),
    "the_source_cannot_be_read": Case("unreadable", failing_source),
    "the_mark_cannot_be_read": Case("unreadable", unreadable_mark),
    "a_partial_line_after_the_exit": Case("longer_after_exit", partial_line, then=2),
    "a_line_no_mark_covers_after_the_exit": Case("longer_after_exit", unmarked_line, then=2),
    "the_mark_is_missing": Case("mark_missing", no_mark),
    "the_mark_names_another_source": Case("mark_other_source", mark_of_another_source),
    "the_final_mark_differs": Case("final_mark_differs", other_final_mark, then=2),
}

first_read = functools.partial(Case, emitted=0, before_any_read=True)
past_the_offset = functools.partial(Case, then=1)  # a third line is written and not yet read

# damage found by the first read of the source, nothing of it ingested before
BEFORE_THE_FIRST_READ = {
    "source_missing": first_read("source_missing", missing, then=2),
    "another_file_than_the_mark_names": first_read("mark_other_source", replaced, then=2),
    "shorter_than_the_mark": first_read("shorter_than_mark", shorter_than_mark, then=3),
    "the_source_cannot_be_read": first_read("unreadable", failing_source, then=2),
    "the_mark_is_missing": first_read("mark_missing", no_mark, then=2),
    "a_partial_line_after_the_exit": first_read("longer_after_exit", partial_line, then=4),
    "the_final_mark_differs": first_read("final_mark_differs", other_final_mark, then=4),
}
# damage past what is ingested, the ingested lines left as they were
BEYOND_THE_LAST_INGESTED_OFFSET = {
    "a_line_cut_short": past_the_offset("shorter_than_mark", line_cut_short),
    "the_source_cannot_be_read": past_the_offset("unreadable", failing_past_the_offset),
    "the_mark_is_missing": past_the_offset("mark_missing", no_mark),
}
UNAVAILABLE |= {f"before_the_first_read-{name}": one for name, one in BEFORE_THE_FIRST_READ.items()}
UNAVAILABLE |= {f"beyond_the_offset-{name}": one for name, one in BEYOND_THE_LAST_INGESTED_OFFSET.items()}


def test_every_case_the_worker_reports_is_covered() -> None:
    assert {one.case for one in UNAVAILABLE.values()} == set(CASES)


@pytest.mark.parametrize("name", UNAVAILABLE)
async def test_hold_history_unavailable(tmp_path, name: str) -> None:
    one = UNAVAILABLE[name]
    with rig_at(tmp_path) as rig:
        await rig.prepare()
        await rig.link()
        engine = rig.engine()
        assert engine.start()
        run_events(engine, one.emitted)
        if not one.before_any_read:
            await rig.ingestor.ingest()
        run_events(engine, one.then)
        assert rig.reports() == [] and rig.holds() == []
        verified, cursors = rig.buffered(), rig.cursors()
        assert (verified == []) is (one.emitted == 0 or one.before_any_read)

        one.damage(rig)
        await rig.ingestor.ingest()
        await rig.ingestor.ingest()

        [(frame, kind)] = rig.sent
        assert_delivered(link=frame.link, number=frame.number, type="evidence")
        assert [body["case"] for body in rig.reports()] == [one.case]
        assert (frame.type, frame["body"]["case"], kind) == ("evidence", one.case, "contradiction")
        assert rig.holds() == LOST
        assert rig.buffered() == verified and rig.cursors() == cursors


def event(seq: int, sent: dict) -> dict:
    """The sent event, numbered `seq`."""
    return {"seq": seq, "content": sent["content"]}


class Conflict(NamedTuple):
    events: Callable[[list[dict]], list[dict]]  # what the third frame carries, of the three events sent
    check: str
    seq: int
    final: int | None = None  # of the completion the catalogue holds as the frames arrive
    later: tuple[str, ...] = ()  # what the worker's next hello adds, its record still `live`


# run-1's events 1 and 2 are committed when its third frame arrives
CONFLICTS = {
    "a_committed_seq_with_other_content": Conflict(
        lambda sent: [{"seq": 1, "content": sent[1]["content"]}], "other_content", 1
    ),
    "one_past_the_next_seq": Conflict(lambda sent: [event(4, sent[2])], "gap", 4),
    "a_gap_behind_a_next_event_in_one_frame": Conflict(lambda sent: [sent[2], event(5, sent[2])], "gap", 5),
    # event 2 makes the history whole, so the verdict commits with it and event 3 is above its final
    "one_above_the_final": Conflict(
        lambda sent: [sent[2]], "above_final", 3, final=2, later=("live_after_verdict",)
    ),
}
HISTORY = "SELECT seq, content FROM events WHERE run_id = 'run-1' ORDER BY seq"
CONFLICT = [("run-1", "history_conflict")]
HOLDS = "SELECT run_id, cause FROM holds"


async def third_frames(wire: Wire) -> tuple[list[str], str, list[dict]]:
    """run-1 and run-2 have each sent three events: every frame, run-1's third and run-1's events."""
    await emitted(wire, 3, ("run-1", "run-2"))
    frames = wire.take_up()
    mine = [frame for frame in frames if decoded(frame)["run"] == "run-1"]
    return frames, mine[2], [decoded(frame)["events"][0] for frame in mine]


@pytest.mark.parametrize("name", CONFLICTS)
async def test_hold_history_conflict(wire, name: str) -> None:
    one = CONFLICTS[name]
    frames, third, sent = await third_frames(wire)
    forged = changed(third, events=one.events(sent))
    if one.final is not None:
        pend(wire, decoded(third)["assignment"], final=one.final)

    for frame in frames:
        assert wire.give_up(forged if frame == third else frame)

    assert_delivered(forged)
    down = wire.take_down()
    dispositions = {
        done["number"]: done["disposition"] for ack in of_type(down, "link_ack") for done in ack["dispositions"]
    }
    assert dispositions[decoded(third)["number"]] == "refused"
    assert [ack["position"] for ack in of_type(down, "event_ack") if ack["run"] == "run-1"] == [1, 2]
    assert wire.rows(HOLDS) == CONFLICT
    [(evidence,)] = wire.rows("SELECT evidence FROM holds")
    recorded = codec.decode(evidence)
    assert (recorded["check"], recorded["seq"]) == (one.check, one.seq)
    history = [(n["seq"], codec.canonical_dumps(n["content"]).decode()) for n in sent[:2]]
    assert wire.rows(HISTORY) == history
    assert wire.committed("run-2") == [1, 2, 3]  # the other run goes on

    for message in down:
        await wire.give_down(message)
    await wire.connect()  # the worker resends event 3 as it is: no retransmission repairs the history
    await wire.pump()
    await wire.interval()
    await wire.pump()

    assert_delivered(correlation=hello_id("node-a", wire.attempt))
    assert sorted(wire.rows(HOLDS)) == sorted([*CONFLICT, *(("run-1", cause) for cause in one.later)])
    assert wire.rows(HISTORY) == history
    assert (wire.watermark(), wire.buffered()) == (2, [2, 3])
    assert wire.rows(VERDICTS) == ([] if one.final is None else [("run-1", "succeeded", one.final)])


@pytest.mark.parametrize("name", [name for name, one in CONFLICTS.items() if one.final is None])
async def test_a_forged_event_lost_with_its_link_holds_nothing(wire, name: str) -> None:
    frames, third, sent = await third_frames(wire)
    lost = changed(third, events=CONFLICTS[name].events(sent))
    for frame in frames[: frames.index(third)]:
        wire.give_up(frame)
    wire.take_down()

    await wire.connect()
    assert wire.give_up(lost)  # of the superseded link: dropped unread
    await wire.pump()

    assert wire.rows(HOLDS) == []
    assert (wire.committed("run-1"), wire.committed("run-2")) == ([1, 2, 3], [1, 2, 3])


VERDICTS = "SELECT run_id, outcome, final_position FROM verdicts"
PENDING = "SELECT run_id, outcome, final_position FROM completion_pending"


def pend(wire: Wire, assignment: str, *, final: int) -> None:
    """Commit a completion of run-1 as the controller does, no event of it committed yet."""
    tup = {"assignment": assignment, "epoch": 1, "outcome": "succeeded", "evidence": "child", "final": final}
    wire.ledger.transition(
        lambda view: Decision(
            completion.commit_writes(view, tup, assignment=assignment, run="run-1", epoch=1, position=0)
        )
    )


async def completed(wire: Wire) -> tuple[list[str], str]:
    """run-1's engine has emitted three events and exited: the three event frames and the `finished`
    frame, none delivered."""
    wire.reads_launcher = True
    await emitted(wire)
    wire.end()
    await wire.ingest()
    sent = wire.take_up()
    assert [decoded(frame)["type"] for frame in sent] == ["events"] * 3 + ["finished"]
    return sent[:3], sent[3]


def other_tuple(finished: str, *, number: int | None = None, **changes) -> str:
    """The `finished` frame with its tuple changed, the launcher's read beside it saying the same."""
    fields = decoded(finished)
    tup = {**fields["tuple"], **changes}
    launcher = {
        **fields["launcher"],
        "outcome": tup["outcome"],
        "mark": {**fields["launcher"]["mark"], "count": tup["final"]},
    }
    return changed(finished, tuple=tup, launcher=launcher, number=number or fields["number"])


def redigested(hello: str, change: Callable[[dict], None]) -> str:
    """The `hello` with its one entry changed, its digest recomputed."""
    fields = decoded(hello)
    [entry] = fields["entries"]
    change(entry)
    fields["digest"] = manifests.manifest_digest(fields)
    return codec.canonical_dumps(fields).decode()


def admit(wire: Wire, hello: str) -> str:
    """Deliver `hello`, which is admitted; the hello."""
    admission, _ = links.accept_hello(wire.controller, wire.ledger, hello, Connection())
    assert admission.outcome == "admitted", admission
    return hello


async def second_tuple_frame(wire: Wire) -> str:
    events, finished = await completed(wire)
    for frame in [*events, finished]:
        assert wire.give_up(frame)
    assert wire.rows(VERDICTS) == [("run-1", "succeeded", 3)]
    second = other_tuple(finished, number=decoded(finished)["number"] + 1, outcome="failed")
    assert wire.give_up(second)
    return second


async def second_tuple_manifest(wire: Wire) -> str:
    await completed(wire)
    admit(wire, await wire.hello())  # the tuple, its events uncommitted: pending

    def fail(entry: dict) -> None:
        entry["completion"]["outcome"] = entry["launcher"]["outcome"] = "failed"

    return admit(wire, redigested(await wire.hello(), fail))


async def second_tuple_beside_a_live_launcher(wire: Wire) -> str:
    await completed(wire)
    admit(wire, await wire.hello())

    def contradict(entry: dict) -> None:
        entry["completion"]["outcome"] = "failed"
        entry["launcher"] = manifests.launcher("live")

    return admit(wire, redigested(await wire.hello(), contradict))


async def final_below_committed(wire: Wire) -> str:
    events, finished = await completed(wire)
    for frame in events:
        assert wire.give_up(frame)
    short = other_tuple(finished, final=2)
    assert wire.give_up(short)
    return short


async def final_below_advertised(wire: Wire) -> str:
    """A new link's `hello` lists events 1 to 3 as buffered; a `finished` frame on it, the events not
    there yet, says the history ends at 2."""
    wire.reads_launcher = True
    await emitted(wire)
    wire.take_up()  # the three events are lost with their link
    await wire.connect()
    assert wire.buffered() == [1, 2, 3]
    link = wire.controller.links["node-a"]
    [record] = wire.records.assignments()
    short = {"assignment": record["assignment"], "epoch": 1, "outcome": "succeeded", "evidence": "record", "final": 2}
    frame = frames.encode_frame(
        "finished", link=link.link, attempt=link.attempt, number=1, run="run-1", tuple=short,
        launcher=manifests.launcher("exited", outcome="succeeded", evidence="record", mark={"count": 2}),
    )
    assert wire.give_up(frame.decode())
    return frame.decode()


class Completion(NamedTuple):
    deliver: Callable
    causes: tuple[str, ...]  # the whole set
    pending: tuple[tuple[str, int], ...]  # (outcome, final) as committed
    verdict: bool = False
    cursor: int = 0


SUCCEEDED = (("succeeded", 3),)
COMPLETIONS = {
    "a_second_tuple_on_a_finished_frame": Completion(
        second_tuple_frame, ("completion_conflict",), SUCCEEDED, verdict=True, cursor=3
    ),
    "a_second_tuple_in_a_manifest": Completion(second_tuple_manifest, ("completion_conflict",), SUCCEEDED),
    "a_second_tuple_beside_a_contradicting_record": Completion(
        second_tuple_beside_a_live_launcher,
        ("completion_conflict", "completion_unproven"),
        SUCCEEDED,
    ),
    "a_final_below_the_committed_position": Completion(
        final_below_committed, ("completion_conflict",), (), cursor=3
    ),
    "a_final_below_the_highest_buffered_seq": Completion(final_below_advertised, ("completion_conflict",), ()),
}


@pytest.mark.parametrize("name", COMPLETIONS)
async def test_hold_completion_conflict(wire, name: str) -> None:
    one = COMPLETIONS[name]

    sent = await one.deliver(wire)

    assert_delivered(sent)
    assert wire.rows(HOLDS) == [("run-1", cause) for cause in one.causes]
    assert wire.rows(PENDING) == [("run-1", *found) for found in one.pending]
    assert wire.rows(VERDICTS) == ([("run-1", "succeeded", 3)] if one.verdict else [])
    assert wire.committed() == list(range(1, one.cursor + 1))

    await wire.connect()  # every event the worker still buffers arrives: nothing of the run moves
    await wire.pump()

    assert_delivered(correlation=hello_id("node-a", wire.attempt))
    assert wire.rows(VERDICTS) == ([("run-1", "succeeded", 3)] if one.verdict else [])
    assert wire.committed() == list(range(1, one.cursor + 1))
    assert set(wire.rows(HOLDS)) >= {("run-1", cause) for cause in one.causes}


async def refused_start(wire: Wire) -> tuple[list[str], str]:
    """run-1's start was refused before any engine: no event frame, and the `finished` frame of the
    never-started tuple, not delivered."""

    async def refused(run: str, assignment: str) -> dict:
        return reply("refused")

    wire.query, wire.reads_launcher = refused, True
    await assigned(wire, "run-1")
    await wire.ingest()
    sent = wire.take_up()
    assert [decoded(frame)["type"] for frame in sent] == ["finished"]
    return [], sent[0]


class Unproven(NamedTuple):
    """What is changed of a delivery that would otherwise settle."""

    tup: dict
    launcher: dict = {}
    started: bool = True  # an engine ran and exited, or the start was refused


UNPROVEN = {
    "null_evidence": Unproven({"evidence": None}),
    # a `finished` frame names it by its run, a manifest entry by its record's assignment
    "another_id": Unproven({"assignment": "a-other"}),
    "an_outcome_its_evidence_does_not_give": Unproven({"outcome": "cancelled"}, {"outcome": "cancelled"}),
    "the_outcome_alone": Unproven({"outcome": "failed"}),
    "the_evidence_kind_alone": Unproven({"evidence": "child"}),
    "the_final_alone": Unproven({"final": 4}),
    "a_flipped_never_started_pair": Unproven({"evidence": "cancelled", "outcome": "aborted"}, started=False),
}


@pytest.mark.parametrize(
    "name,delivery",
    [(name, delivery) for name in UNPROVEN for delivery in ("finished_frame", "manifest_entry")]
    # only a manifest entry reads a lock
    + [("the_outcome_alone", "manifest_entry_beside_a_held_lock")],
)
async def test_hold_completion_unproven(wire, name: str, delivery: str) -> None:
    one = UNPROVEN[name]
    events, finished = await (completed if one.started else refused_start)(wire)
    causes = ["completion_unproven"]
    history: list[int] = []

    if delivery == "finished_frame":
        for frame in events:  # the history is whole: an accepted tuple would settle at once
            assert wire.give_up(frame)
        history = list(range(1, len(events) + 1))
        fields = decoded(finished)
        if name == "another_id":
            sent = changed(finished, run="run-9")
        else:
            sent = changed(
                finished, tuple={**fields["tuple"], **one.tup}, launcher={**fields["launcher"], **one.launcher}
            )
        assert wire.give_up(sent)
    else:

        def alter(entry: dict) -> None:
            entry["completion"].update(one.tup)
            entry["launcher"].update(one.launcher)
            if delivery.endswith("held_lock"):
                holder = {"assignment": entry["assignment"], "epoch": entry["epoch"]}
                entry["lock"] = {"reading": "own", "holder": holder}
                causes.append("execution_mismatch")

        sent = admit(wire, redigested(await wire.hello(), alter))

    assert_delivered(sent)
    assert sorted(wire.rows(HOLDS)) == [("run-1", cause) for cause in causes]
    assert wire.rows(PENDING) == [] and wire.rows(VERDICTS) == []
    assert wire.committed() == history


class Rolled(NamedTuple):
    cause: str
    verdicts: list


# how far the completion got before the record reads `live` again (P.8 rows 3 and 4)
ROLLED_BACK = {
    "completion_pending": Rolled("completion_conflict", []),
    "settled": Rolled("live_after_verdict", [("run-1", "succeeded", 3)]),
}


@pytest.mark.parametrize("name", ROLLED_BACK)
async def test_hold_rolled_back_record(wire, name: str) -> None:
    one = ROLLED_BACK[name]
    wire.reads_launcher = True
    await emitted(wire)
    [record] = Path(wire.records.state_dir, "assignments").glob("*.json")
    earlier = record.read_bytes()
    assert wire.records.assignments()[0]["state"] == "live"
    wire.end()
    await wire.ingest()
    if name == "settled":
        await wire.pump()
    else:
        wire.take_up()
        admit(wire, await wire.hello())  # the tuple, its events uncommitted
    assert wire.rows(PENDING) == [("run-1", "succeeded", 3)]
    assert wire.rows(VERDICTS) == one.verdicts and wire.rows(HOLDS) == []
    before = wire.committed()

    record.write_bytes(earlier)
    wire.records = WorkerRecords(wire.records.state_dir)
    assert wire.records.assignments()[0]["state"] == "live"
    sent = admit(wire, await wire.hello())

    assert_delivered(sent)
    assert wire.rows(HOLDS) == [("run-1", one.cause)]
    assert wire.rows(PENDING) == [("run-1", "succeeded", 3)]
    assert wire.rows(VERDICTS) == one.verdicts and wire.committed() == before


@pytest.fixture
def answering(tmp_path):
    one = Answering(tmp_path)
    yield one
    one.close()


async def answer_sent(wire: Answering) -> str:
    """c-1 bound and logged answered at the worker: its `result`, not yet delivered."""
    [frame] = await wire.told(("c-1", "run-1"))
    await wire.give_down(frame)
    [result] = [message for message in wire.take_up() if decoded(message)["type"] == "result"]
    return result


def cut_short(path: Path) -> None:
    path.write_bytes(path.read_bytes()[: path.stat().st_size // 2])


def of_another_command(path: Path) -> None:
    path.write_bytes(path.read_bytes().replace(b'"c-1"', b'"c-2"'))


@pytest.mark.parametrize("damage", [cut_short, of_another_command], ids=["torn", "unreadable"])
async def test_hold_command_unproven(answering, damage: Callable[[Path], None]) -> None:
    await answer_sent(answering)  # and lost
    [log] = Path(answering.records.state_dir, "commands").glob("*.json")
    damage(log)
    [entry] = decoded(await answering.hello())["entries"]
    assert [one["state"] for one in entry["commands"]] == ["unreadable"]

    await answering.connect()
    sent = list(answering.down)
    await answering.pump()
    await answering.interval()
    await answering.pump()

    assert_delivered(correlation=hello_id("node-a", answering.attempt))
    assert answering.rows(HOLDS) == [("run-1", "command_unproven")]
    assert [decoded(message)["type"] for message in sent] == ["welcome"]
    assert answering.rows(ANSWERS) == [("c-1", None)] and answering.rows("SELECT * FROM stop") == []
    line = socket_line.line({"verb": "command", "id": "c-1", "run": "run-1", "kind": "note", "arguments": {}})
    asked = asyncio.create_task(answering.controlling.admin.handle(line))
    await asyncio.sleep(0)
    answering.controller.clock.advance(answering.controller.request_timeout)
    assert await asked == {"ok": True, "id": "c-1", "state": "pending"}


@pytest.mark.parametrize("delivery", ["manifest", "frame"])
async def test_hold_command_conflict(answering, delivery: str) -> None:
    result = await answer_sent(answering)
    other = {"answer": "ok", "result": 1}
    # the answer committed: the worker's own, or with a `hello` to bring the worker's, another
    assert answering.give_up(changed(result, **other) if delivery == "manifest" else result)
    committed = answering.rows(ANSWERS)
    assert committed[0][1] is not None and answering.rows(HOLDS) == []

    if delivery == "manifest":
        reported = admit(answering, await answering.hello())
        assert_delivered(reported)
    else:
        answering.take_down()
        again = changed(result, number=decoded(result)["number"] + 1, **other)
        assert answering.give_up(again)
        assert_delivered(again)
        [ack] = of_type(answering.take_down(), "link_ack")
        assert [done["disposition"] for done in ack["dispositions"]] == ["refused"]

    assert answering.rows(HOLDS) == [("run-1", "command_conflict")]
    assert answering.rows(ANSWERS) == committed and answering.rows("SELECT * FROM stop") == []


STOP = "SELECT cause FROM stop"
HOLDING = codec.canonical_dumps({"events": 0, "hold_at": 0, "hold_timeout": 120}).decode()


class Locks:
    """Who holds the runs' locks on a wire's node: the processes a test starts, and the lock readings a
    real launcher on the node's run root gives the worker."""

    def __init__(self, wire: Wire) -> None:
        self.wire = wire
        self.launchers: list[Launcher] = []
        self.processes: list[subprocess.Popen] = []

    def launcher(self, run_root: Path, marker: str, **kwargs) -> Launcher:
        write_record(engine_records.run_root_marker_path(run_root), {"identity": marker})
        kwargs.setdefault("engine_command", ["/bin/true"])
        launcher = Launcher(run_root=str(run_root), launch_timeout=10, clock=FakeClock(), **kwargs)
        launcher.open()
        self.launchers.append(launcher)
        return launcher

    def read_real(self) -> None:
        """From now the worker reads each lock and its holder from a launcher on its run root, the
        launcher state beside them staying what the wire says."""
        launcher, told = self.launcher(self.wire.run_root, "inst-a"), self.wire.query

        async def query(run: str, assignment: str) -> dict:
            read = await told(run, assignment)
            seen = launcher.handle(codec.canonical_dumps({"verb": "query", "run": run, "assignment": assignment}))
            return {**read, "lock": seen["lock"], "holder": seen["holder"]}

        self.wire.query = query

    def keep(self, process: subprocess.Popen) -> subprocess.Popen:
        self.processes.append(process)
        return process

    def foreign(self, run: str) -> subprocess.Popen:
        """A process that is no engine takes `run`'s lock and keeps it until it is ended."""
        process = self.keep(subprocess.Popen(
            [sys.executable, "-m", "ralphd.testing.distfake.children", "hold", str(self.wire.run_root / run)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, preexec_fn=_default_sigint,  # noqa: PLW1509
        ))
        assert process.stdout.readline() == "held\n"
        return process

    def started(self, run_dir: Path) -> None:
        """Wait for the engine on `run_dir` to have said who it is."""

        def found() -> dict | None:
            return read_record(engine_records.identity_path(run_dir), engine_records.IDENTITY_FIELDS)

        wait_for_event(found, what=f"the engine on {run_dir.name} to write its identity record")

    def engine(self, run: str, assignment: str, marker: str) -> None:
        """A real engine of `assignment`, of the run root marked `marker`, running on `run`'s lock."""
        run_dir = self.wire.run_root / run
        argument = engine_records.launch_argument(
            run_dir=str(run_dir), assignment=assignment, epoch=1, marker=marker, payload=HOLDING
        )
        self.keep(subprocess.Popen(
            [sys.executable, "-m", "ralphd.testing.distfake.engine", argument],
            stdin=subprocess.DEVNULL, preexec_fn=_default_sigint,  # noqa: PLW1509
        ))
        self.started(run_dir)

    def end(self, process: subprocess.Popen) -> None:
        process.kill()
        process.wait(wait_bound())
        for pipe in (process.stdin, process.stdout):
            if pipe is not None:
                with contextlib.suppress(BrokenPipeError):
                    pipe.close()

    def close(self) -> None:
        for process in self.processes:
            self.end(process)
        for launcher in self.launchers:
            launcher.close()


@pytest.fixture
def locks(wire):
    one = Locks(wire)
    yield one
    one.close()


@pytest.fixture
def answering_locks(answering):
    one = Locks(answering)
    yield one
    one.close()


def assignment_of(wire: Wire, run: str) -> str:
    [(assignment,)] = wire.rows(f"SELECT assignment_id FROM assignments WHERE run_id = '{run}'")
    return assignment


async def never_accepted(wire: Wire, run: str, node: str = "node-a") -> None:
    """`run` assigned, its assignment frame lost: delivery `sent`, and no worker record of it."""
    await wire.controlling.submit(run, node)
    if node == "node-a":
        wire.take_down()


async def node_b_link(wire: Wire):
    """node-b's welcomed link: the other installation, with nothing to report."""
    connection = Connection()
    hello = manifests.hello(name="node-b", identity="inst-b", generation=1)
    admission, link = links.accept_hello(wire.controller, wire.ledger, hello, connection)
    assert admission.outcome == "admitted", admission
    await links.admit(wire.controller, wire.ledger, admission, link, connection)
    return wire.controller.links["node-b"]


async def test_hold_unknown_run(wire, locks) -> None:
    await wire.connect()
    await wire.pump()  # bound, with nothing
    locks.read_real()
    (wire.run_root / "run-9").mkdir()
    locks.foreign("run-9")

    hello = await wire.hello()
    assert [(one["entry"], one["run"], one["lock"]["reading"]) for one in decoded(hello)["entries"]] == [
        ("lock", "run-9", "unidentified")
    ]
    await wire.connect()
    await wire.pump()

    delivered = assert_delivered(correlation=hello_id("node-a", wire.attempt))
    assert [one["run"] for one in delivered["entries"]] == ["run-9"]
    assert wire.rows(HOLDS) == [("run-9", "unknown_run")] and wire.rows(STOP) == []
    jobs = wire.rows("SELECT * FROM jobs")
    line = socket_line.line({"verb": "submit", "run": "run-9", "payload": {}, "node": None})
    answer = await wire.controlling.admin.handle(line)
    assert_delivered(line)
    assert answer == {"ok": False, "status": 409, "reason": "held"}
    assert wire.rows("SELECT * FROM jobs") == jobs and wire.rows("SELECT * FROM queue") == []
    await wire.submit("run-1")  # another run goes on
    await wire.pump()
    assert wire.rows(DELIVERY) == [("run-1", "accepted")]


async def entry_of_node_a(wire: Wire) -> str:
    await emitted(wire)
    fields = decoded(await wire.hello())
    assert [one["assignment"] for one in fields["entries"]] == [assignment_of(wire, "run-1")]
    fields.update(name="node-b", identity="inst-b", attempt=1)
    fields["digest"] = manifests.manifest_digest(fields)
    return admit(wire, codec.canonical_dumps(fields).decode())


async def from_node_b(wire: Wire, frame: str) -> str:
    """node-a's worker's `frame`, on node-b's link."""
    link = await node_b_link(wire)
    forged = changed(frame, link=link.link, attempt=link.attempt, number=1)
    assert links.receive(wire.controller, wire.ledger, "node-b", "inst-b", forged)
    return forged


async def event_of_node_a(wire: Wire) -> str:
    await emitted(wire)
    return await from_node_b(wire, wire.take_up()[0])


async def tuple_of_node_a(wire: Wire) -> str:
    _, finished = await completed(wire)
    return await from_node_b(wire, finished)


async def result_of_node_a(wire: Answering) -> str:
    return await from_node_b(wire, await answer_sent(wire))


@pytest.mark.parametrize("deliver", [entry_of_node_a, event_of_node_a, tuple_of_node_a, result_of_node_a])
async def test_hold_conflicting_copy(answering, deliver: Callable) -> None:
    """Another installation's link carries what node-a's worker said of its own run."""
    sent = await deliver(answering)

    assert_delivered(sent)
    assert answering.rows(HOLDS) == [("run-1", "conflicting_copy")] and answering.rows(STOP) == []
    assert answering.committed() == []
    assert answering.rows(PENDING) == [] and answering.rows(VERDICTS) == []
    assert all(answer is None for _, answer in answering.rows(ANSWERS))


@pytest.mark.parametrize("whose", ["another_installation", "another_run"])
async def test_hold_conflicting_copy_of_a_lock_holder(wire, locks, whose: str) -> None:
    """The engine of an assignment that is not this run's on this node holds the run's lock."""
    await wire.connect()
    await wire.pump()
    await never_accepted(wire, "run-1")
    if whose == "another_run":
        await never_accepted(wire, "run-2")
        other, marker = "run-2", "inst-a"
    else:
        await node_b_link(wire)
        await never_accepted(wire, "run-3", "node-b")
        other, marker = "run-3", "inst-b"
    locks.read_real()
    locks.engine("run-1", assignment_of(wire, other), marker)

    [entry] = decoded(await wire.hello())["entries"]
    assert (entry["run"], entry["lock"]["holder"]["assignment"]) == ("run-1", assignment_of(wire, other))
    await wire.connect()

    assert_delivered(correlation=hello_id("node-a", wire.attempt))
    assert wire.rows(HOLDS) == [("run-1", "conflicting_copy")] and wire.rows(STOP) == []


async def no_run(wire: Wire) -> None:
    pass


async def on_the_other_node(wire: Wire) -> None:
    await node_b_link(wire)
    await never_accepted(wire, "run-1", "node-b")


async def sent_only(wire: Wire) -> None:
    await never_accepted(wire, "run-1")


def lose_record(wire: Wire, run: str) -> None:
    """`run`'s assignment record removed from the worker's state directory, the worker restarted."""
    records = Path(wire.records.state_dir, "assignments").glob("*.json")
    [record] = [path for path in records if codec.decode(path.read_text())["run"] == run]
    record.unlink()
    wire.records = WorkerRecords(wire.records.state_dir)


async def record_lost(wire: Wire) -> None:
    await assigned(wire, "run-1")
    lose_record(wire, "run-1")


async def record_pending(wire: Wire) -> None:
    await assigned(wire, "run-1")


async def record_live(wire: Wire) -> None:
    """Its engine then dies, the record still `live`."""
    await emitted(wire)
    await wire.pump()
    wire.engines["run-1"].kill()


async def record_finished(wire: Wire) -> None:
    wire.reads_launcher = True
    await emitted(wire)
    wire.end()
    await wire.ingest()
    await wire.pump()
    assert wire.rows(VERDICTS) == [("run-1", "succeeded", 3)]


async def record_never_started(wire: Wire) -> None:
    _, finished = await refused_start(wire)
    assert wire.give_up(finished)
    assert wire.rows(VERDICTS) == [("run-1", "failed", 0)]


class Held(NamedTuple):
    prepare: Callable
    records: list[str]  # the states of the worker's records when the holder takes the lock
    cause: str


FOREIGN = {
    "no_such_run": Held(no_run, [], "unknown_run"),
    "another_installations_run": Held(on_the_other_node, [], "conflicting_copy"),
    "no_record_of_a_sent_assignment": Held(sent_only, [], "unexplained_lock"),
    "no_record_of_an_accepted_assignment": Held(record_lost, [], "holder_record_missing"),
    "pending": Held(record_pending, ["pending"], "execution_mismatch"),
    "live": Held(record_live, ["live"], "execution_mismatch"),
    "finished": Held(record_finished, ["finished"], "execution_mismatch"),
    "never_started": Held(record_never_started, ["never_started"], "execution_mismatch"),
}


@pytest.mark.parametrize("name", FOREIGN)
async def test_hold_foreign_lock_holder(wire, locks, name: str) -> None:
    """An unrelated process takes run-1's lock and keeps it."""
    one = FOREIGN[name]
    await wire.connect()
    await wire.pump()
    await one.prepare(wire)
    assert [record["state"] for record in wire.records.assignments()] == one.records
    assert wire.rows(HOLDS) == []
    before = wire.rows(VERDICTS)
    locks.read_real()
    (wire.run_root / "run-1").mkdir(exist_ok=True)
    locks.foreign("run-1")

    for _ in range(2):  # it keeps the lock, and nothing about the run changes with another report
        [entry] = decoded(await wire.hello())["entries"]
        assert (entry["run"], entry["lock"]) == ("run-1", {"reading": "unidentified", "holder": None})
        await wire.connect()

        delivered = assert_delivered(correlation=hello_id("node-a", wire.attempt))
        assert [(one["run"], one["lock"]["reading"]) for one in delivered["entries"]] == [("run-1", "unidentified")]
        assert wire.rows(HOLDS) == [("run-1", one.cause)] and wire.rows(STOP) == []
        assert wire.rows(VERDICTS) == before


async def test_second_root_engine_is_conflicting_copy(wire, locks, tmp_path) -> None:
    """A second installation's launcher, its run root reaching run-1's directory, starts a real engine
    there."""
    await wire.connect()
    await wire.pump()
    await never_accepted(wire, "run-1")
    other = tmp_path / "other-runs"
    other.mkdir()
    (wire.run_root / "run-1").mkdir()
    (other / "run-1").symlink_to(wire.run_root / "run-1")
    second = locks.launcher(
        other,
        "inst-z",
        engine_command=[sys.executable, "-m", "ralphd.testing.distfake.engine"],
        spawn=lambda argv: locks.keep(spawn_engine(argv)),
    )
    start = {"verb": "start", "run": "run-1", "assignment": "a-other-root", "epoch": 1, "payload": HOLDING}
    assert second.handle(codec.canonical_dumps(start))["state"] == "starting"
    locks.started(wire.run_root / "run-1")
    locks.read_real()

    [entry] = decoded(await wire.hello())["entries"]
    assert entry["lock"] == {"reading": "other_root", "holder": {"assignment": "a-other-root", "epoch": 1}}
    seam.reset_hits()
    await wire.connect()

    assert_delivered(correlation=hello_id("node-a", wire.attempt))
    assert wire.rows(HOLDS) == [("run-1", "conflicting_copy")] and wire.rows(STOP) == []
    assert seam.hits()["other_root_is_copy"] > 0


async def running_record_lost(wire: Wire) -> None:
    """run-1's engine ran three events and ended, nothing of its completion reported."""
    await emitted(wire, 3, ("run-1", "run-2"))
    await wire.pump()
    wire.end("run-1")
    lose_record(wire, "run-1")


async def pending_record_lost(wire: Wire) -> None:
    """run-1's completion reported in a manifest, none of its events committed."""
    wire.reads_launcher = True
    await emitted(wire, 3, ("run-1", "run-2"))
    wire.end("run-1")
    await wire.ingest()
    wire.take_up()  # the events and the `finished` frame are lost with their link
    admit(wire, await wire.hello())
    assert wire.rows(PENDING) == [("run-1", "succeeded", 3)]
    lose_record(wire, "run-1")


async def settled_record_lost(wire: Answering) -> None:
    """c-1 answered at the worker and run-1 then settled: the record goes, the command log stays."""
    wire.reads_launcher = True
    await wire.submit("run-2")
    [frame] = await wire.told(("c-1", "run-1"))
    await wire.give_down(frame)
    await wire.pump()
    wire.engine("run-1", 3)
    wire.engine("run-2", 3)
    await wire.ingest()
    wire.end("run-1")
    await wire.ingest()
    await wire.pump()
    assert wire.rows(VERDICTS) == [("run-1", "succeeded", 3)]
    assert wire.rows(ANSWERS)[0][1] is not None
    lose_record(wire, "run-1")


class Lost(NamedTuple):
    lose: Callable
    entries: list[tuple[str, str]]  # what the next hello says of run-1
    named: str  # what the hold's evidence names: the assignment missed, or the orphan's command


LOST_RECORDS = {
    "missing_record_holds": Lost(running_record_lost, [], "assignment"),
    "missing_record_after_tuple": Lost(pending_record_lost, [], "assignment"),
    "settled_orphan_record_missing": Lost(settled_record_lost, [("orphan_command", "c-1")], "command"),
}


@pytest.mark.parametrize("guard", LOST_RECORDS)
async def test_hold_holder_record_missing(answering, guard: str) -> None:
    one = LOST_RECORDS[guard]
    await one.lose(answering)
    assert answering.rows(HOLDS) == []
    completed_before = answering.rows(PENDING), answering.rows(VERDICTS), answering.committed()

    seam.reset_hits()

    for _ in range(2):  # the record stays gone, and another report changes nothing
        entries = decoded(await answering.hello())["entries"]
        assert [
            (entry["entry"], entry["command"]["command"]) for entry in entries if entry["run"] == "run-1"
        ] == one.entries
        await answering.connect()
        await answering.pump()

        assert_delivered(correlation=hello_id("node-a", answering.attempt))
        assert answering.rows(HOLDS) == [("run-1", "holder_record_missing")] and answering.rows(STOP) == []
        [(evidence,)] = answering.rows("SELECT evidence FROM holds")
        assert one.named in codec.decode(evidence)
        assert (answering.rows(PENDING), answering.rows(VERDICTS), answering.committed()) == completed_before
    assert seam.hits()[guard] > 0

    answering.reads_launcher = True  # the other run goes on to its verdict
    await answering.connect()
    answering.end("run-2")
    await answering.ingest()
    await answering.pump()

    assert_delivered(correlation=hello_id("node-a", answering.attempt))
    assert answering.committed("run-2") == [1, 2, 3]
    assert ("run-2", "succeeded", 3) in answering.rows(VERDICTS)
    assert answering.rows(HOLDS) == [("run-1", "holder_record_missing")]


class Launching:
    """A real launcher on the run root of a wire's node, answering the node's worker. Its engines are
    fake ones behind stand-in processes, driven by the test."""

    def __init__(self, wire: Wire) -> None:
        self.wire = wire
        self.node = Node(wire.run_root)
        write_record(engine_records.run_root_marker_path(wire.run_root), {"identity": "inst-a"})
        self.open()
        wire.query, wire.request = self.query, self.request

    def open(self, **kwargs) -> None:
        """The next launcher of the run root, the one before it closed."""
        self.launcher = self.node.open(**kwargs)

    def close(self) -> None:
        self.node.close()

    async def query(self, run: str, assignment: str) -> dict:
        return self.launcher.handle(codec.canonical_dumps({"verb": "query", "run": run, "assignment": assignment}))

    async def request(self, message: dict) -> dict:
        return self.launcher.handle(dict(message))

    def read(self) -> dict:
        """The launcher's reading of run-1's assignment."""
        assignment = assignment_of(self.wire, "run-1")
        return self.launcher.handle({"verb": "query", "run": "run-1", "assignment": assignment})

    def end(self, verb: str) -> dict:
        about = {"run": "run-1", "assignment": assignment_of(self.wire, "run-1"), "epoch": 1}
        return self.launcher.handle({"verb": verb, **about, "command": "c-end"})

    async def ask_to_start(self) -> None:
        """The worker asks for every start it has authority for."""
        assert await self.wire.session.launches.start_pending()

    async def start(self) -> Spawned:
        """run-1 assigned, and its engine spawned at the worker's request but not yet run."""
        await assigned(self.wire, "run-1")
        await self.ask_to_start()
        return self.node.spawned[-1]

    async def live(self) -> Spawned:
        """run-1's engine running, and its worker's record `live`."""
        child = await self.start()
        assert child.engine.start()
        await self.wire.ingest()
        await self.wire.pump()
        assert [record["state"] for record in self.wire.records.assignments()] == ["live"]
        return child

    @contextlib.contextmanager
    def lock_held(self):
        """Another holder has run-1's lock."""
        self.node.run_dir.mkdir(exist_ok=True)
        with try_lock(self.node.run_dir):
            yield

    def torn_identity(self) -> None:
        Path(engine_records.identity_path(self.node.run_dir)).write_bytes(b"{")


@pytest.fixture
def launching(wire):
    one = Launching(wire)
    yield one
    one.close()


async def start_under_a_held_lock(rig: Launching) -> None:
    await assigned(rig.wire, "run-1")
    with rig.lock_held():
        await rig.ask_to_start()


async def cancel_under_a_held_lock(rig: Launching, verb: str = "cancel") -> None:
    await assigned(rig.wire, "run-1")
    with rig.lock_held():
        rig.end(verb)


async def stop_under_a_held_lock(rig: Launching) -> None:
    await cancel_under_a_held_lock(rig, "stop")


async def begin_alone_under_a_held_lock(rig: Launching) -> None:
    """A `cancel` cut off after its `begin`, finished by the next launcher while the lock is held."""
    await assigned(rig.wire, "run-1")
    assignment = assignment_of(rig.wire, "run-1")
    path = Path(effect_path(rig.wire.run_root, assignment, "c-end"))
    path.parent.mkdir(parents=True)
    begin = {"assignment": assignment, "run": "run-1", "epoch": 1, "command": "c-end"}
    write_record(path, {**begin, "effect": "begin", "acting": None})
    with rig.lock_held():
        rig.open()


async def spawn_fails(rig: Launching) -> None:
    def fail(argv):
        raise OSError(errno.ENOMEM, "no process")

    rig.open(spawn=fail)
    await assigned(rig.wire, "run-1")
    await rig.ask_to_start()


async def child_ends_unmatched(rig: Launching) -> None:
    (await rig.start()).die()


async def not_matched_in_time(rig: Launching) -> None:
    """The engine comes up only once the launcher has given up on it, and runs on."""
    child = await rig.start()
    rig.node.clock.advance(TIMEOUT + 1)
    rig.read()
    assert child.engine.start()


async def childs_end_under_a_held_lock(rig: Launching) -> None:
    child = await rig.live()
    child.run()
    with rig.lock_held():
        child.end(0)
        rig.read()


async def childs_end_with_a_torn_identity(rig: Launching) -> None:
    child = await rig.live()
    child.run()
    rig.torn_identity()
    child.end(0)


async def childs_end_with_another_identity(rig: Launching) -> None:
    child = await rig.live()
    child.run()
    write_identity(rig.node, child, assignment="a-9", marker="inst-a")
    child.end(0)


async def childs_death_with_a_torn_effect(rig: Launching) -> None:
    child = await rig.live()
    path = Path(effect_path(rig.wire.run_root, assignment_of(rig.wire, "run-1"), "c-end"))
    path.parent.mkdir(parents=True)
    path.write_bytes(b"{")
    child.die()


async def adopted_ends_without_an_exit_record(rig: Launching) -> None:
    child = await rig.live()
    rig.open()
    child.die()


async def adopted_lock_held_by_another(rig: Launching) -> None:
    child = await rig.live()
    rig.open()
    child.die()
    with rig.lock_held():
        rig.read()


async def adopted_with_a_torn_identity(rig: Launching) -> None:
    child = await rig.live()
    rig.open()
    child.die()
    rig.torn_identity()


async def starting_at_a_launcher_start(rig: Launching) -> None:
    await rig.start()
    rig.open()


async def state_record(rig: Launching, change: Callable[[dict], bytes]) -> None:
    """The launcher's record of a running assignment, spoiled."""
    await rig.live()
    path = Path(state_path(rig.wire.run_root, assignment_of(rig.wire, "run-1")))
    path.write_bytes(change(codec.decode(path.read_text())))


def spoiled(**changes) -> Callable[[dict], bytes]:
    return lambda record: codec.canonical_dumps({**record, **changes})


class Doubted(NamedTuple):
    bring: Callable
    reason: str | None  # the launcher's, of `ambiguous`; none of `unreadable`


AMBIGUOUS = {
    "a_start_under_a_held_lock": Doubted(start_under_a_held_lock, "lock_held"),
    "a_cancel_under_a_held_lock": Doubted(cancel_under_a_held_lock, "lock_held"),
    "a_stop_under_a_held_lock": Doubted(stop_under_a_held_lock, "lock_held"),
    "a_begin_alone_under_a_held_lock": Doubted(begin_alone_under_a_held_lock, "lock_held"),
    "a_spawn_that_fails": Doubted(spawn_fails, "spawn_failed"),
    "a_child_that_ends_unmatched": Doubted(child_ends_unmatched, "identity_unmatched"),
    "no_match_within_the_launch_timeout": Doubted(not_matched_in_time, "launch_timeout"),
    "a_childs_end_under_a_held_lock": Doubted(childs_end_under_a_held_lock, "lock_held"),
    "a_childs_end_with_a_torn_identity": Doubted(childs_end_with_a_torn_identity, "identity_unreadable"),
    "a_childs_end_with_another_identity": Doubted(childs_end_with_another_identity, "identity_replaced"),
    "a_childs_death_with_a_torn_effect": Doubted(childs_death_with_a_torn_effect, "effect_unreadable"),
    "an_adopted_engine_without_an_exit_record": Doubted(adopted_ends_without_an_exit_record, "no_exit_record"),
    "an_adopted_lock_held_by_another": Doubted(adopted_lock_held_by_another, "lock_held"),
    "an_adopted_engine_with_a_torn_identity": Doubted(adopted_with_a_torn_identity, "identity_unreadable"),
    "a_starting_record_at_a_launcher_start": Doubted(starting_at_a_launcher_start, "no_exit_record"),
}
UNREADABLE = {
    "a_torn_record": lambda record: b"{",
    "an_unconfirmed_running_state": spoiled(confirmed=False),
    "an_exit_without_its_evidence": spoiled(state="exited"),
    "another_assignments_record": spoiled(assignment="a-9"),
}
AMBIGUOUS |= {name: Doubted(functools.partial(state_record, change=one), None) for name, one in UNREADABLE.items()}


@pytest.mark.parametrize("name", AMBIGUOUS)
async def test_hold_launch_ambiguous(wire, launching, name: str) -> None:
    one = AMBIGUOUS[name]
    state = "unreadable" if one.reason is None else "ambiguous"

    await one.bring(launching)

    read = launching.read()
    assert (read["state"], read["reason"]) == (state, one.reason)
    assert wire.rows(HOLDS) == []
    [entry] = decoded(await wire.hello())["entries"]
    assert entry["launcher"]["state"] == state
    spawned = len(launching.node.spawned)

    for _ in range(2):  # a new link, then the restarted worker's: all it has is delivered and asked
        await wire.connect()
        await wire.pump()
        await launching.ask_to_start()
        await wire.ingest()
        await wire.pump()

        delivered = assert_delivered(correlation=hello_id("node-a", wire.attempt))
        assert [one["launcher"]["state"] for one in delivered["entries"]] == [state]
        assert wire.rows(HOLDS) == [("run-1", "launch_ambiguous")] and wire.rows(STOP) == []
        assert wire.rows(PENDING) == [] and wire.rows(VERDICTS) == []
        wire.records = WorkerRecords(wire.records.state_dir)

    about = {"run": "run-1", "assignment": assignment_of(wire, "run-1"), "epoch": 1}
    [record] = wire.records.assignments()
    again = await launching.request({"verb": "start", **about, "payload": record["payload"]})
    assert again["state"] == state
    assert len(launching.node.spawned) == spawned


async def held_pending(wire: Wire) -> None:
    await assigned(wire, "run-1")


async def held_live(wire: Wire) -> None:
    await emitted(wire)
    await wire.pump()


async def held_behind(wire: Wire) -> None:
    """A record still `pending`, as it was before the events the catalogue holds."""
    await assigned(wire, "run-1")
    [record] = Path(wire.records.state_dir, "assignments").glob("*.json")
    earlier = record.read_bytes()
    wire.engine("run-1", 3)
    await wire.ingest()
    await wire.pump()
    assert wire.committed() == [1, 2, 3]
    record.write_bytes(earlier)
    wire.records = WorkerRecords(wire.records.state_dir)


async def held_finished(wire: Wire) -> None:
    """Its completion not yet delivered: the catalogue holds none of it, and no verdict."""
    await completed(wire)


async def held_never_started(wire: Wire) -> None:
    """A refused start, its completion not yet delivered."""
    await refused_start(wire)


class Pair(NamedTuple):
    prepare: Callable
    record: str  # the state the worker's record is in


RECORDS = {
    "pending": Pair(held_pending, "pending"),
    "pending_behind_history": Pair(held_behind, "pending"),
    "live": Pair(held_live, "live"),
    "finished": Pair(held_finished, "finished"),
    "never_started": Pair(held_never_started, "never_started"),
}
LAUNCHER_STATES = ("none", "starting", "live", "exited", "cancelled", "refused")
LOCKS = ("free", "own", "unidentified")
# what the worker's scan never reports: it reads again until these have gone (P.6)
UNSETTLED = {("live", "free"), ("starting", "unidentified")}
# the pairs of rows 6-13, and of row 11 the two that row 27 names first
ORDINARY = {
    "pending": {("none", "free"), ("none", "own"), ("starting", "free"), ("starting", "own"), ("live", "own"),
                ("exited", "free"), ("cancelled", "free"), ("refused", "free")},
    # behind the committed history, no engine of the assignment can be shown not to have run
    "pending_behind_history": {("live", "own"), ("exited", "free")},
    "live": {("live", "own"), ("exited", "free")},
    "finished": {("exited", "free")},
    "never_started": {("cancelled", "free"), ("refused", "free")},
}
NEVER_STARTED_LIVE = [("live", "cancelled", "free"), ("live", "refused", "free")]
# `pending_behind_history` differs from `pending` only where `pending` would be ordinary
UNLISTED = [
    (record, state, lock)
    for record in RECORDS
    for state in LAUNCHER_STATES
    for lock in LOCKS
    if (state, lock) not in ORDINARY[record] | UNSETTLED
    and (record, state, lock) not in NEVER_STARTED_LIVE
    and (record != "pending_behind_history" or (state, lock) in ORDINARY["pending"])
]


def launcher_says(state: str, lock: str, assignment: str) -> dict:
    exit_ = {"outcome": "succeeded", "evidence": "record"} if state == "exited" else {}
    by = holder(assignment) if lock == "own" else None
    return reply(state, held=lock == "unidentified", by=by, **exit_)


@pytest.mark.parametrize(
    "record,state,lock",
    [*NEVER_STARTED_LIVE, *UNLISTED],
    ids=["-".join(one) for one in [*NEVER_STARTED_LIVE, *UNLISTED]],
)
async def test_hold_execution_mismatch(wire, record: str, state: str, lock: str) -> None:
    one = RECORDS[record]
    await one.prepare(wire)
    assert [found["state"] for found in wire.records.assignments()] == [one.record]
    assert wire.rows(HOLDS) == []
    completed_before = wire.rows(PENDING), wire.rows(VERDICTS), wire.committed()

    async def said(run: str, assignment: str) -> dict:
        return launcher_says(state, lock, assignment)

    wire.query, wire.reads_launcher = said, False
    [entry] = decoded(await wire.hello())["entries"]
    assert (entry["state"], entry["launcher"]["state"], entry["lock"]["reading"]) == (one.record, state, lock)

    await wire.connect()

    assert_delivered(correlation=hello_id("node-a", wire.attempt))
    causes = {"execution_mismatch"}
    # a tuple is still checked (P.7 step 9): only the reading it was built from agrees with it
    if one.record == "finished" and state != "exited" or one.record == "never_started" and state != "refused":
        causes.add("completion_unproven")
    assert sorted(wire.rows(HOLDS)) == [("run-1", cause) for cause in sorted(causes)]
    assert wire.rows(STOP) == []
    found = dict(wire.rows("SELECT cause, evidence FROM holds"))
    row = 11 if (record, state, lock) in NEVER_STARTED_LIVE else 14
    assert codec.decode(found["execution_mismatch"])["row"] == row
    assert (wire.rows(PENDING), wire.rows(VERDICTS), wire.committed()) == completed_before


async def resumed(rig: Launching) -> tuple[str, str]:
    """run-1's first engine dead and its `failed` verdict committed, then the run resumed: the second
    epoch's assignment id, and its frame taken off the wire before the worker has it."""
    wire = rig.wire
    wire.reads_launcher = True
    child = await rig.live()
    child.die()
    await wire.ingest()
    await wire.pump()
    assert wire.rows(VERDICTS) == [("run-1", "failed", 0)]
    reply_ = await wire.controlling.admin.handle(socket_line.line({"verb": "resume", "run": "run-1"}))
    assert reply_["epoch"] == 2
    [frame] = wire.take_down()
    return reply_["assignment"], frame


def asked_to_start(wire: Wire) -> list[str]:
    """The assignments this link's worker asks its launcher to start, from now on."""
    made: list[str] = []
    launches = wire.session.launches
    real = launches.request

    async def request(message: dict) -> dict:
        if message["verb"] == "start":
            made.append(message["assignment"])
        return await real(message)

    launches.request = request
    return made


async def refuses_the_resume(
    rig: Launching, assignment: str, frame: str, case: str, *, accepted: bool = False
) -> None:
    """Give the worker the second epoch's `frame`: no `accepted`, no start, and the run held
    `stale_epoch_live` alone on the worker's report. The delivery stays `sent`, unless an earlier
    link's `hello` showed it `accepted`."""
    wire = rig.wire
    started = asked_to_start(wire)

    await wire.give_down(frame)
    sent = [decoded(message) for message in wire.up]
    [reported_by] = [message for message in wire.up if "number" in decoded(message)]
    assert await wire.session.launches.start_pending()
    await wire.pump()

    assert_delivered(reported_by)
    assert wire.rows(HOLDS) == [("run-1", "stale_epoch_live")] and wire.rows(STOP) == [], (
        "J5: a resumed grant was accepted or renewed while another process held the run's lock"
    )
    [report] = [one for one in sent if "number" in one]  # no `accepted`
    assert (report["type"], report["kind"]) == ("evidence", "stale_epoch_live")
    assert report["body"] == {"run": "run-1", "epoch": 2, "assignment": assignment, "case": case}
    assert started == [] and len(rig.node.spawned) == 1
    assert wire.rows(VERDICTS) == [("run-1", "failed", 0)]
    assert wire.rows(f"SELECT delivery FROM assignments WHERE assignment_id = '{assignment}'") == [("accepted" if accepted else "sent",)]
    assert seam.hits()["worker_refuses_live_predecessor"] > 0


def records_dir(wire: Wire) -> Path:
    return Path(wire.records.state_dir, "assignments")


@pytest.mark.parametrize("name", ["record_reading_live", "record", "launcher", "lock"])
async def test_hold_stale_epoch_live(wire, launching, locks, name: str) -> None:
    await launching.live()
    [first] = records_dir(wire).glob("*.json")
    running = first.read_bytes()
    launching.node.spawned[-1].die()
    wire.reads_launcher = True
    wire.session.read_launcher = launching.query
    await wire.ingest()
    await wire.pump()
    assert wire.rows(VERDICTS) == [("run-1", "failed", 0)] and wire.rows(HOLDS) == []
    resumed_ = await wire.controlling.admin.handle(socket_line.line({"verb": "resume", "run": "run-1"}))
    second, [frame] = resumed_["assignment"], wire.take_down()

    if name == "record_reading_live":  # the worker's side is not asked: its next `hello` says it
        first.write_bytes(running)
        wire.records = WorkerRecords(wire.records.state_dir)
        await wire.connect()
        await wire.pump()
        assert_delivered(correlation=hello_id("node-a", wire.attempt))
        assert wire.rows(HOLDS) == [("run-1", "stale_epoch_live")] and wire.rows(STOP) == []
        assert wire.rows(VERDICTS) == [("run-1", "failed", 0)]
        return
    if name == "record":
        first.write_bytes(running)
        await refuses_the_resume(launching, second, frame, "record")
    elif name == "launcher":
        read = wire.session.read_launcher

        async def unended(run: str, assignment: str) -> dict:
            return reply("ambiguous") if assignment != second else await read(run, assignment)

        wire.session.read_launcher = unended
        await refuses_the_resume(launching, second, frame, "launcher")
    else:
        locks.foreign("run-1")
        await refuses_the_resume(launching, second, frame, "lock")
    assert wire.records.assignment(second) is None


# ---- row 31: a hold is for good ------------------------------------------------------------------


HELD = {"ok": False, "status": 409, "reason": "held"}
HOLD_ROWS = "SELECT run_id, cause, installation, evidence, generation FROM holds ORDER BY run_id, cause"


class Raised(NamedTuple):
    """One hold cause on a seeded catalogue (`Commanding`: run-n is assignment a-n, accepted on
    node-a): what the catalogue gets first, and the `hello` whose report raises it. `later` is run-1's
    entry in a healthy report afterwards, which finds the cause no more."""

    entries: list  # of the raising `hello`
    before: Callable[[Commanding], None] = lambda world: None
    node: str = "node-a"
    header: dict = {}
    run: str = "run-1"
    later: dict = manifests.assignment_entry(1)


def healthy(*entries: dict) -> list:
    """node-a's manifest: run-1's `entries`, and the other runs' engines running."""
    return [*entries, manifests.assignment_entry(2), manifests.assignment_entry(3)]


def reported(kind: str, **body) -> dict:
    """One entry of the worker's evidence log, about run-1, its first epoch unless said."""
    return {"id": 1, "kind": kind, "body": {"run": "run-1", "epoch": 1, **body}}


def only_sent(world: Commanding) -> None:
    world.write("UPDATE assignments SET delivery = 'sent' WHERE assignment_id = 'a-1'")


def settled_and_resumed(world: Commanding) -> None:
    world.settle()
    world.resume()
    world.write("UPDATE assignments SET delivery = 'sent' WHERE assignment_id = 'a-1-2'")


def bound_note(world: Commanding) -> None:
    for statement in manifests.bound("c-1", run="run-1", assignment="a-1", generation=3):
        world.write(*statement)


def noted(result: int) -> dict:
    return manifests.assignment_entry(1, commands=[manifests.command_entry("c-1", result=result)])


SETTLED = manifests.finished_entry(
    1,
    completion=manifests.completion(1, outcome="failed"),
    launcher=manifests.launcher("exited", outcome="failed", evidence="child"),
)

RAISED = {
    "unknown_run": Raised(healthy(manifests.assignment_entry(1), lock_entry("run-9")), run="run-9"),
    "conflicting_copy": Raised([lock_entry("run-1")], node="node-b"),
    "unexplained_lock": Raised(healthy(lock_entry("run-1")), before=only_sent),
    "execution_mismatch": Raised(
        healthy(manifests.assignment_entry(1, launcher=manifests.launcher("cancelled"), lock=FREE))
    ),
    "holder_record_missing": Raised(healthy()),
    "history_conflict": Raised(
        healthy(manifests.assignment_entry(1)),
        header={"evidence": [reported(ACK_REFUSAL_KIND, position=5, case="beyond_produced")]},
    ),
    "completion_conflict": Raised(
        healthy(
            manifests.finished_entry(1, completion=manifests.completion(1, final=2)),
            manifests.finished_entry(1, completion=manifests.completion(1, final=3)),
        )
    ),
    "completion_unproven": Raised(
        healthy(manifests.finished_entry(1, completion=manifests.completion(1, outcome="failed")))
    ),
    "live_after_verdict": Raised(
        healthy(manifests.assignment_entry(1)), before=lambda world: world.settle(), later=SETTLED
    ),
    "stale_epoch_live": Raised(
        healthy(),
        before=settled_and_resumed,
        header={"evidence": [reported(PREDECESSOR_KIND, epoch=2, assignment="a-1-2", case="record")]},
        later=SETTLED,
    ),
    "launch_ambiguous": Raised(
        healthy(manifests.assignment_entry(1, launcher=manifests.launcher("ambiguous")))
    ),
    "history_unavailable": Raised(
        healthy(manifests.assignment_entry(1)),
        header={"evidence": [reported(HISTORY_KIND, assignment="a-1", case="missing")]},
    ),
    "command_unproven": Raised(
        healthy(manifests.assignment_entry(
            1, commands=[{"command": "c-1", "state": "unreadable", "binding": None, "reply": None}]
        ))
    ),
    "command_conflict": Raised(healthy(noted(1), noted(2)), before=bound_note),
}


def restart(world: Commanding) -> None:
    """A new controller process over the same catalogue, which passes an ordinary start's checks."""
    world.conn.close()
    world.conn = controller_start.open_catalogue(str(world.path))
    world.ledger = Ledger(world.conn, die=pytest.fail)
    world.controller = Controller(clock=FakeClock(), node_auth="none")
    world.admin = admin_server.Admin(world.controller, world.ledger, catalogue=str(world.path))


def test_every_hold_cause_is_covered() -> None:
    assert tuple(RAISED) == HOLD_CAUSES


@pytest.mark.parametrize("cause", RAISED)
async def test_hold_persists(commanding, cause: str) -> None:
    one = RAISED[cause]
    one.before(commanding)
    await commanding.connect(one.node, one.entries, **one.header)
    assert_delivered(correlation=hello_id(one.node, commanding.attempt))
    held = commanding.rows(HOLD_ROWS)
    assert [row[:2] for row in held] == [(one.run, cause)] and commanding.rows(STOP) == []
    later = healthy(one.later)
    seam.reset_hits()  # from here, what judging later reports reaches

    await commanding.connect("node-a", later)  # a manifest
    assert_delivered(correlation=hello_id("node-a", commanding.attempt))
    assert commanding.rows(HOLD_ROWS) == held
    commanding.disconnect()  # a disconnect
    assert commanding.rows(HOLD_ROWS) == held
    restart(commanding)  # a restart
    assert commanding.rows(HOLD_ROWS) == held
    await commanding.connect("node-a", later)
    assert_delivered(correlation=hello_id("node-a", commanding.attempt))
    await commanding.connect(one.node, later if one.node == "node-a" else [])  # the reporter again

    assert_delivered(correlation=hello_id(one.node, commanding.attempt))
    assert commanding.rows(HOLD_ROWS) == held and commanding.rows(STOP) == []
    # the later manifests judged the run again, and took nothing away. No healthy report names a run
    # the catalogue never gave out
    assert (seam.hits().get("holds_never_lift", 0) > 0) == (one.run != "run-9")
    request = socket_line.line({"verb": "catalogue"})
    shown = await commanding.admin.handle(request)
    assert_delivered(request)
    assert [(hold["run"], hold["cause"]) for hold in shown["holds"]] == [(one.run, cause)]
    answer = await commanding.ask("c-held", run=one.run)
    assert_delivered(correlation=("command", "c-held"))
    assert answer == HELD
    assert await commanding.ask("c-other", run="run-2") == {"ok": True, "id": "c-other", "state": "pending"}


# ---- row 31: what a hold forbids -----------------------------------------------------------------


BOTH = ("run-1", "run-2")
ASSIGNED_RUNS = "SELECT run_id, epoch FROM assignments ORDER BY run_id, epoch"
QUEUED = "SELECT j.run_id FROM queue q JOIN jobs j ON j.job_id = q.job_id ORDER BY q.position"
PENDING_RUNS = "SELECT run_id FROM completion_pending ORDER BY run_id"
VERDICT_RUNS = "SELECT run_id, outcome FROM verdicts ORDER BY run_id, epoch"
BOUND = "SELECT command_id, run_id FROM command_bindings ORDER BY rowid"


async def hold_run_1(wire: Wire) -> None:
    """node-b reports run-1's lock held: a run the catalogue never gave it (P.7 step 7), or never gave
    anyone. node-a's link and state are untouched."""
    given = wire.rows("SELECT 1 FROM assignments WHERE run_id = 'run-1'")
    hello = manifests.hello([lock_entry("run-1")], name="node-b", identity="inst-b", generation=1)
    admission, _ = links.accept_hello(wire.controller, wire.ledger, hello, Connection())
    assert admission.outcome == "admitted", admission
    assert_delivered(hello)
    assert wire.rows(HOLDS) == [("run-1", "conflicting_copy" if given else "unknown_run")]
    seam.reset_hits()


async def admin_says(wire: Wire, **request) -> dict:
    """The reply to `request`, which reached the controller, asked before or not."""
    line = socket_line.line(request)
    before = times_arrived(line)
    said = await wire.controlling.admin.handle(line)
    assert_delivered(line, times=before + 1)
    return said


def dispositions(wire: Wire) -> list[str]:
    """What the controller's link acks in flight say of the worker's numbered frames, in their order."""
    wire.collect()
    said = {one["number"]: one["disposition"] for ack in of_type(wire.down, "link_ack") for one in ack["dispositions"]}
    return [said[number] for number in sorted(said)]


def give_all_up(wire: Wire) -> None:
    for message in wire.take_up():
        assert wire.give_up(message)
        assert_delivered(message)


async def pump_up(wire: Wire) -> None:
    """Deliver everything, both ways, with the worker's numbered frames in flight."""
    wire.collect()
    sent = [message for message in wire.up if "number" in decoded(message)]
    assert sent
    await wire.pump()
    for message in sent:
        assert_delivered(message)


async def submitting(wire: Wire) -> None:
    await wire.connect()
    await wire.pump()
    await hold_run_1(wire)

    assert await admin_says(wire, verb="submit", run="run-1", payload={}) == HELD
    assert (await admin_says(wire, verb="submit", run="run-2", payload={}))["ok"]

    assert wire.rows("SELECT run_id FROM jobs") == [("run-2",)]


async def assigning(wire: Wire) -> None:
    await wire.submit(*BOTH)  # queued: no node is linked
    await hold_run_1(wire)

    await wire.connect()
    await wire.pump()

    assert_delivered(correlation=hello_id("node-a", wire.attempt))
    assert wire.rows(ASSIGNED_RUNS) == [("run-2", 1)]
    assert wire.rows(QUEUED) == [("run-1",)]


async def resending(wire: Wire) -> None:
    await wire.submit(*BOTH)
    await wire.connect()
    assert [one["type"] for one in map(decoded, wire.take_down())][1:] == ["assignment"] * 2  # both lost
    await hold_run_1(wire)

    await wire.connect()

    assert_delivered(correlation=hello_id("node-a", wire.attempt))
    down = [decoded(message) for message in wire.take_down()]
    assert [(one["type"], one.get("run")) for one in down] == [("welcome", None), ("resend", "run-2")]
    for message in down:
        await wire.give_down(codec.canonical_dumps(message).decode())
    await pump_up(wire)
    assert wire.rows(DELIVERY) == [("run-1", "sent"), ("run-2", "accepted")]


async def accepting(wire: Wire) -> None:
    await wire.submit(*BOTH)
    await wire.connect()
    for message in wire.take_down():
        await wire.give_down(message)
    await hold_run_1(wire)

    give_all_up(wire)  # an `accepted` of each

    assert dispositions(wire) == ["refused", "applied"]
    assert wire.rows(DELIVERY) == [("run-1", "sent"), ("run-2", "accepted")]


async def advancing(wire: Wire) -> None:
    await emitted(wire, 3, BOTH)
    await hold_run_1(wire)

    await pump_up(wire)

    assert (wire.committed("run-1"), wire.committed("run-2")) == ([], [1, 2, 3])
    assert (wire.watermark("run-1"), wire.watermark("run-2")) == (0, 3)
    assert wire.buffered("run-1") == [1, 2, 3]
    assert wire.rows("SELECT run_id, cursor FROM event_cursors") == [("run-2", 3)]


async def ended(wire: Wire) -> None:
    """Both runs accepted, their engines gone with one event each, all of it ingested and not sent."""
    wire.reads_launcher = True
    await assigned(wire, *BOTH)
    for run in BOTH:
        wire.engine(run, 1)
        wire.end(run)
    await wire.ingest()


async def completing(wire: Wire) -> None:
    await ended(wire)
    assert sorted(one["run"] for one in of_type(wire.up, "finished")) == list(BOTH)
    await hold_run_1(wire)

    await pump_up(wire)

    assert wire.rows(PENDING_RUNS) == [("run-2",)]
    assert wire.rows(VERDICT_RUNS) == [("run-2", "succeeded")]


async def giving_a_verdict(wire: Wire) -> None:
    await ended(wire)
    await wire.connect()  # its `hello` brings each tuple, and no event
    assert wire.rows(PENDING_RUNS) == [("run-1",), ("run-2",)] and wire.rows(VERDICT_RUNS) == []
    await hold_run_1(wire)

    await wire.pump()  # the events

    link = wire.controller.links["node-a"].link
    # each run's one event, then its `finished`, the runs in either order
    named = [assert_delivered(link=link, number=number, type="events") for number in (1, 3)]
    assert sorted(one["run"] for one in named) == list(BOTH)
    assert wire.rows(VERDICT_RUNS) == [("run-2", "succeeded")]
    assert wire.rows(PENDING_RUNS) == [("run-1",), ("run-2",)]  # run-1's tuple still waits
    assert (wire.committed("run-1"), wire.committed("run-2")) == ([], [1])


async def resuming(wire: Wire) -> None:
    wire.reads_launcher = True
    await assigned(wire, *BOTH)
    for run in BOTH:
        wire.engine(run, 1, outcome="failed")
    await wire.ingest()
    await wire.pump()
    for run in BOTH:
        wire.end(run)
    await wire.ingest()
    await wire.pump()
    assert wire.rows(VERDICT_RUNS) == [("run-1", "failed"), ("run-2", "failed")]
    await hold_run_1(wire)

    assert await admin_says(wire, verb="resume", run="run-1") == HELD
    assert (await admin_says(wire, verb="resume", run="run-2"))["epoch"] == 2

    assert wire.rows(ASSIGNED_RUNS) == [("run-1", 1), ("run-2", 1), ("run-2", 2)]


async def asked(wire: Wire, **request) -> dict:
    """The reply to a request that waits for an answer no one gives: its timeout passes."""
    task = asyncio.create_task(admin_says(wire, **request))
    await asyncio.sleep(0)
    if not task.done():
        wire.controller.clock.advance(wire.controller.request_timeout)
    return await task


async def commanded(wire: Wire, verb: str, **arguments) -> None:
    await assigned(wire, *BOTH)
    await hold_run_1(wire)

    assert await asked(wire, verb=verb, id="c-1", run="run-1", **arguments) == HELD
    assert await asked(wire, verb=verb, id="c-2", run="run-2", **arguments) == {
        "ok": True, "id": "c-2", "state": "pending",
    }

    assert wire.rows(BOUND) == [("c-2", "run-2")]
    # sent, and sent again while no link ack came
    assert {(one["type"], one["command"]) for one in map(decoded, wire.take_down())} == {("command", "c-2")}


async def forwarding(wire: Answering) -> None:
    await wire.told(("c-1", "run-1"), ("c-2", "run-2"))  # both `command` frames lost
    await hold_run_1(wire)

    await wire.connect()

    assert_delivered(correlation=hello_id("node-a", wire.attempt))
    sent = [decoded(message) for message in wire.take_down()]
    # run-2's record is still `pending`, so its launch authority goes out again too, and run-1's does not
    assert [(one["type"], one.get("run"), one.get("command")) for one in sent] == [
        ("welcome", None, None), ("resend", "run-2", None), ("command", "run-2", "c-2"),
    ]


async def answering_a_command(wire: Answering) -> None:
    for frame in await wire.told(("c-1", "run-1"), ("c-2", "run-2")):
        await wire.give_down(frame)
    assert [one["command"] for one in of_type(wire.up, "result")] == ["c-1", "c-2"]
    await hold_run_1(wire)

    await pump_up(wire)

    [(first, unanswered), (second, answer)] = wire.rows(ANSWERS)
    assert (first, second) == ("c-1", "c-2") and unanswered is None and answer is not None


# each operation P.13 forbids a held run, and the guard that refuses it
FORBIDDEN = {
    "submit": (submitting, "hold_admission"),
    "assign": (assigning, "hold_admission"),
    "resend": (resending, "resend_only_if_assignable"),
    "accept": (accepting, "hold_admission"),
    "advance": (advancing, "hold_admission"),
    "complete": (completing, "hold_admission"),
    "verdict": (giving_a_verdict, "hold_admission"),
    "resume": (resuming, "hold_admission"),
    "command": (functools.partial(commanded, verb="command", kind="note", arguments={}), "hold_admission"),
    "abort": (functools.partial(commanded, verb="abort"), "hold_admission"),
    "forward": (forwarding, "hold_admission"),
    "answer": (answering_a_command, "hold_admission"),
}


@pytest.mark.parametrize("operation", FORBIDDEN)
async def test_hold_blocks_each_operation(answering, operation: str) -> None:
    attempt, guard = FORBIDDEN[operation]

    await attempt(answering)

    assert seam.hits()[guard] > 0
    assert answering.rows(HOLDS) and {run for run, _ in answering.rows(HOLDS)} == {"run-1"}
    assert answering.rows(STOP) == []
