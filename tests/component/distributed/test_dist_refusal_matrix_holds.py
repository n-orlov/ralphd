"""D.3's hold rows: each hold raised by its evidence, through the real worker, with what it leaves
unchanged.

Row 28: every case of unavailable history (PRD P.10). An engine's source is damaged in one way at a
time, the worker's ingestion finds it, and its report on a live link holds the run, neither the
worker's buffer nor the controller's cursors moving.
"""

from __future__ import annotations

import errno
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

        one.damage(rig)
        await rig.ingestor.ingest()
        await rig.ingestor.ingest()

        assert [body["case"] for body in rig.reports()] == [one.case]
        [(frame, kind)] = rig.sent
        assert (frame.type, frame["body"]["case"], kind) == ("evidence", one.case, "contradiction")
        assert rig.holds() == LOST
        assert rig.buffered() == verified and rig.cursors() == cursors
