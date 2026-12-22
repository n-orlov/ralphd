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

Row 28: every case of unavailable history (PRD P.10). An engine's source is damaged in one way at a
time, the worker's ingestion finds it, and its report on a live link holds the run, neither the
worker's buffer nor the controller's cursors moving.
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

from ralphd.testing.distfake import manifests, needs

needs.require_websockets()

from ralphd.dist.controller import completion, links
from ralphd.dist.controller.ledger import Decision
from ralphd.dist.launcher.launcher import Launcher, spawn_engine
from ralphd.dist.protocol import codec, engine_records, frames, seam
from ralphd.dist.protocol.durable import Filesystem, read_record, write_record
from ralphd.dist.worker.ingest import CASES
from ralphd.dist.worker.records import WorkerRecords
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.launcher_answers import reply
from tests.component.distributed.test_dist_ingest import LOST, Rig, rig_at, run_events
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

        assert [body["case"] for body in rig.reports()] == [one.case]
        [(frame, kind)] = rig.sent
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


def admit(wire: Wire, hello: str) -> None:
    admission, _ = links.accept_hello(wire.controller, wire.ledger, hello, Connection())
    assert admission.outcome == "admitted", admission


async def second_tuple_frame(wire: Wire) -> None:
    events, finished = await completed(wire)
    for frame in [*events, finished]:
        assert wire.give_up(frame)
    assert wire.rows(VERDICTS) == [("run-1", "succeeded", 3)]
    assert wire.give_up(other_tuple(finished, number=decoded(finished)["number"] + 1, outcome="failed"))


async def second_tuple_manifest(wire: Wire) -> None:
    await completed(wire)
    admit(wire, await wire.hello())  # the tuple, its events uncommitted: pending

    def fail(entry: dict) -> None:
        entry["completion"]["outcome"] = entry["launcher"]["outcome"] = "failed"

    admit(wire, redigested(await wire.hello(), fail))


async def second_tuple_beside_a_live_launcher(wire: Wire) -> None:
    await completed(wire)
    admit(wire, await wire.hello())

    def contradict(entry: dict) -> None:
        entry["completion"]["outcome"] = "failed"
        entry["launcher"] = manifests.launcher("live")

    admit(wire, redigested(await wire.hello(), contradict))


async def final_below_committed(wire: Wire) -> None:
    events, finished = await completed(wire)
    for frame in events:
        assert wire.give_up(frame)
    assert wire.give_up(other_tuple(finished, final=2))


async def final_below_advertised(wire: Wire) -> None:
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

    await one.deliver(wire)

    assert wire.rows(HOLDS) == [("run-1", cause) for cause in one.causes]
    assert wire.rows(PENDING) == [("run-1", *found) for found in one.pending]
    assert wire.rows(VERDICTS) == ([("run-1", "succeeded", 3)] if one.verdict else [])
    assert wire.committed() == list(range(1, one.cursor + 1))

    await wire.connect()  # every event the worker still buffers arrives: nothing of the run moves
    await wire.pump()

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
            forged = changed(finished, run="run-9")
        else:
            forged = changed(
                finished, tuple={**fields["tuple"], **one.tup}, launcher={**fields["launcher"], **one.launcher}
            )
        assert wire.give_up(forged)
    else:

        def alter(entry: dict) -> None:
            entry["completion"].update(one.tup)
            entry["launcher"].update(one.launcher)
            if delivery.endswith("held_lock"):
                holder = {"assignment": entry["assignment"], "epoch": entry["epoch"]}
                entry["lock"] = {"reading": "own", "holder": holder}
                causes.append("execution_mismatch")

        admit(wire, redigested(await wire.hello(), alter))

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
    admit(wire, await wire.hello())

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

    assert answering.rows(HOLDS) == [("run-1", "command_unproven")]
    assert [decoded(message)["type"] for message in sent] == ["welcome"]
    assert answering.rows(ANSWERS) == [("c-1", None)] and answering.rows("SELECT * FROM stop") == []
    line = codec.canonical_dumps({"verb": "command", "id": "c-1", "run": "run-1", "kind": "note", "arguments": {}})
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
        admit(answering, await answering.hello())
    else:
        answering.take_down()
        assert answering.give_up(changed(result, number=decoded(result)["number"] + 1, **other))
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

    assert wire.rows(HOLDS) == [("run-9", "unknown_run")] and wire.rows(STOP) == []
    jobs = wire.rows("SELECT * FROM jobs")
    line = codec.canonical_dumps({"verb": "submit", "run": "run-9", "payload": {}, "node": None})
    assert await wire.controlling.admin.handle(line) == {"ok": False, "status": 409, "reason": "held"}
    assert wire.rows("SELECT * FROM jobs") == jobs and wire.rows("SELECT * FROM queue") == []
    await wire.submit("run-1")  # another run goes on
    await wire.pump()
    assert wire.rows(DELIVERY) == [("run-1", "accepted")]


async def entry_of_node_a(wire: Wire) -> None:
    await emitted(wire)
    fields = decoded(await wire.hello())
    assert [one["assignment"] for one in fields["entries"]] == [assignment_of(wire, "run-1")]
    fields.update(name="node-b", identity="inst-b", attempt=1)
    fields["digest"] = manifests.manifest_digest(fields)
    admit(wire, codec.canonical_dumps(fields).decode())


async def from_node_b(wire: Wire, frame: str) -> None:
    """node-a's worker's `frame`, on node-b's link."""
    link = await node_b_link(wire)
    forged = changed(frame, link=link.link, attempt=link.attempt, number=1)
    assert links.receive(wire.controller, wire.ledger, "node-b", "inst-b", forged)


async def event_of_node_a(wire: Wire) -> None:
    await emitted(wire)
    await from_node_b(wire, wire.take_up()[0])


async def tuple_of_node_a(wire: Wire) -> None:
    _, finished = await completed(wire)
    await from_node_b(wire, finished)


async def result_of_node_a(wire: Answering) -> None:
    await from_node_b(wire, await answer_sent(wire))


@pytest.mark.parametrize("deliver", [entry_of_node_a, event_of_node_a, tuple_of_node_a, result_of_node_a])
async def test_hold_conflicting_copy(answering, deliver: Callable) -> None:
    """Another installation's link carries what node-a's worker said of its own run."""
    await deliver(answering)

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
    started = second.handle(codec.canonical_dumps(
        {"verb": "start", "run": "run-1", "assignment": "a-other-root", "epoch": 1, "payload": HOLDING}
    ))
    assert started["state"] == "starting", started
    locks.started(wire.run_root / "run-1")
    locks.read_real()

    [entry] = decoded(await wire.hello())["entries"]
    assert entry["lock"] == {"reading": "other_root", "holder": {"assignment": "a-other-root", "epoch": 1}}
    seam.reset_hits()
    await wire.connect()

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

    assert answering.committed("run-2") == [1, 2, 3]
    assert ("run-2", "succeeded", 3) in answering.rows(VERDICTS)
    assert answering.rows(HOLDS) == [("run-1", "holder_record_missing")]
