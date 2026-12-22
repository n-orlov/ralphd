"""D.3's hold rows: each hold raised by its evidence, through the real worker, with what it leaves
unchanged.

Row 20: an event that contradicts the committed history (PRD P.10). The worker's frame is altered on
the way, keeping its link number, so the controller takes it in valid link order.

Row 28: every case of unavailable history (PRD P.10). An engine's source is damaged in one way at a
time, the worker's ingestion finds it, and its report on a live link holds the run, neither the
worker's buffer nor the controller's cursors moving.
"""

from __future__ import annotations

import errno
import functools
import os
from collections.abc import Callable
from typing import NamedTuple

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec, engine_records
from ralphd.dist.protocol.durable import Filesystem, read_record
from ralphd.dist.worker.ingest import CASES
from tests.component.distributed.test_dist_ingest import LOST, Rig, rig_at, run_events
from tests.component.distributed.test_dist_links import Wire, changed, decoded, emitted, of_type, wire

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


# run-1's events 1 and 2 are committed when its third frame arrives
CONFLICTS = {
    "a_committed_seq_with_other_content": Conflict(
        lambda sent: [{"seq": 1, "content": sent[1]["content"]}], "other_content", 1
    ),
    "one_past_the_next_seq": Conflict(lambda sent: [event(4, sent[2])], "gap", 4),
    "a_gap_behind_a_next_event_in_one_frame": Conflict(lambda sent: [sent[2], event(5, sent[2])], "gap", 5),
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

    assert wire.rows(HOLDS) == CONFLICT and wire.rows(HISTORY) == history
    assert (wire.watermark(), wire.buffered()) == (2, [2, 3])


@pytest.mark.parametrize("name", CONFLICTS)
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
