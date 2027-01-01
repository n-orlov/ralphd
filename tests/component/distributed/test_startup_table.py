"""The start table (P.3): the pure function `store/startup.py`, the actions it has of its own, and on real
files, through the controller's command, what its refusals leave.

On files the catalogue has migration 3 (`MIGRATIONS` of `test_dist_init.py`), which the product's default
does not have yet, and the two directories are given to the command, as no configuration names them yet.
"""

from __future__ import annotations

import contextlib
import dataclasses
import errno
import hashlib
import json
import os
import re
import shutil
import sqlite3
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import start as command
from ralphd.dist.protocol import codec
from ralphd.dist.protocol.durable import REAL, UnreadableRecord
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import classify as cls
from ralphd.dist.store import initialise, journal, mark, startup
from ralphd.dist.store import reading as reading_of
from ralphd.dist.store.journal import Statement
from ralphd.dist.store.mark import Mark, MarkRefused
from ralphd.dist.store.startup import Catalogue, Found, Paths
from ralphd.testing.distfake.faults import FaultingFilesystem
from ralphd.testing.distfake.fs import PowerLossFilesystem
from tests.component.distributed.b1_stores import b1_catalogue
from tests.component.distributed.test_dist_init import (
    MIGRATIONS,
    ROW,
    World,
    committed,
    one_behind,
    only_in_the_wal,
)

JOURNAL = "1" * 32
CATALOGUE = "0" * 32
OTHER = "2" * 32
PATHS = Paths("/marks/mark.json", "/journal/journal.jsonl", "/state/catalogue.db")


def lines(count: int, journal_id: str = JOURNAL) -> list[bytes]:
    """A journal of `count` entries: `init`, then changes of one table."""
    previous, out = None, []
    for position in range(1, count + 1):
        if position == 1:
            statements, facts = [], [journal.init_fact(journal_id, CATALOGUE)]
        else:
            statements = [Statement("INSERT INTO t VALUES (?)", (position,))]
            facts = [{"fact": "reserve", "run": f"run-{position}", "epoch": 1}]
        entry, line = journal.encode(position, previous, position, statements, facts)
        previous = entry.digest
        out.append(line)
    return out


def reading(count: int, journal_id: str = JOURNAL, tail: bytes = b"") -> journal.Reading:
    return journal.scan(b"".join(lines(count, journal_id)) + tail)


THREE = reading(3)
INIT = reading(1)
TORN = b'{"half'


def ready(entries: int, journal_id: str = JOURNAL, digest: str | None = None) -> Mark:
    return Mark(mark.READY, journal_id, entries, digest or THREE.entries[entries - 1].digest)


INITIALISING = Mark(mark.INITIALISING, JOURNAL, catalogue=CATALOGUE)
UPGRADING = Mark(mark.UPGRADING, JOURNAL)


def at(position: int, **changes) -> Catalogue:
    """A usable catalogue of this wave at `position` of `THREE`."""
    digest = THREE.entries[position - 1].digest if 0 < position <= 3 else "f" * 64
    found = Catalogue(None, catalogue_id=CATALOGUE, schema_version=3, position=position, digest=digest)
    return dataclasses.replace(found, **changes)


MISSING = Catalogue(cls.MISSING)
EMPTY = Catalogue(cls.EMPTY, "zero-length file")
CORRUPT = Catalogue(cls.CORRUPT, "integrity_check")
B1 = Catalogue(None, catalogue_id=CATALOGUE, schema_version=2)
A1 = Catalogue(None, catalogue_id=CATALOGUE, schema_version=1)
INITIAL = Catalogue(None, catalogue_id=CATALOGUE, schema_version=3, position=1, initial=True)
MIGRATED = Catalogue(None, catalogue_id=CATALOGUE, schema_version=3, journal_id=JOURNAL)
UNDRAINED_B1 = dataclasses.replace(B1, undrained="this catalogue is b1's and is not drained")
POSITIONED = dataclasses.replace(MIGRATED, position=2, digest=THREE.entries[1].digest)


def found(mark_found, journal_found, catalogue=MISSING, *, init=False) -> Found:
    return Found(PATHS, mark_found, journal_found, catalogue, init)


UNREADABLE_MARK = MarkRefused(mark.UNREADABLE, PATHS.mark, "cut")
NEWER_MARK = MarkRefused(mark.NEWER, PATHS.mark, "format 2")
UNREADABLE_JOURNAL = UnreadableRecord(PATHS.journal, "unreadable", "EIO")
BAD_MIDDLE = journal.scan(lines(3)[0] + b"rubbish\n" + lines(3)[2])
COUNTED_TORN = journal.scan(b"".join(lines(2)) + TORN)
NOT_INIT = journal.scan(lines(2)[1])


def newer_line() -> bytes:
    """A whole line of a newer format, after `init`."""
    body = {"position": 2, "previous": INIT.entries[0].digest, "format": 2, "clock": 2}
    body["digest"] = hashlib.sha256(codec.canonical_dumps(body)).hexdigest()
    return codec.canonical_dumps(body) + b"\n"


NEWER_JOURNAL = journal.scan(lines(1)[0] + newer_line())

R, S = startup.REFUSE, startup
# name: what was found, the row that decides, the action, the refusal
CASES: dict[str, tuple[Found, int, str, str | None]] = {
    "mark unreadable": (found(UNREADABLE_MARK, THREE, at(3)), 0, R, "mark_unreadable"),
    "mark newer": (found(NEWER_MARK, THREE, at(3)), 0, R, "mark_newer_schema"),
    "mark unreadable beside no journal": (found(UNREADABLE_MARK, None, at(3)), 0, R, "mark_unreadable"),
    "mark unreadable, init": (found(UNREADABLE_MARK, None, init=True), 0, R, "mark_unreadable"),
    # row 1
    "initialising, a start": (found(INITIALISING, None), 1, R, "init_unfinished"),
    "initialising, init over nothing": (found(INITIALISING, None, init=True), 1, S.BEGIN_AGAIN, None),
    "initialising, init over both": (found(INITIALISING, INIT, INITIAL, init=True), 1, S.BEGIN_AGAIN, None),
    "initialising, init beside a torn tail": (
        found(INITIALISING, reading(1, tail=TORN), init=True), 1, S.BEGIN_AGAIN, None),
    "initialising, a later entry": (found(INITIALISING, reading(2), init=True), 1, R, "init_unfinished"),
    "initialising, another journal": (found(INITIALISING, reading(1, OTHER), init=True), 1, R, "init_unfinished"),
    "initialising, an empty journal": (found(INITIALISING, journal.scan(b""), init=True), 1, R, "init_unfinished"),
    "initialising, an unreadable journal": (
        found(INITIALISING, UNREADABLE_JOURNAL, init=True), 1, R, "init_unfinished"),
    "initialising, a later change": (
        found(INITIALISING, INIT, dataclasses.replace(INITIAL, initial=False), init=True), 1, R, "init_unfinished"),
    "initialising, another catalogue": (
        found(INITIALISING, INIT, dataclasses.replace(INITIAL, catalogue_id=OTHER), init=True),
        1, R, "init_unfinished"),
    "initialising, a -wal alone": (
        found(INITIALISING, INIT, Catalogue(cls.MISSING, wal_alone=True), init=True), 1, R, "init_unfinished"),
    "initialising, an empty catalogue": (found(INITIALISING, INIT, EMPTY, init=True), 1, R, "init_unfinished"),
    # row 2
    "upgrading, b1 untouched": (found(UPGRADING, None, B1), 2, S.CONTINUE_UPGRADE, None),
    "upgrading, migrated": (found(UPGRADING, None, MIGRATED), 2, S.CONTINUE_UPGRADE, None),
    "upgrading, both written": (found(UPGRADING, reading(2), MIGRATED), 2, S.CONTINUE_UPGRADE, None),
    "upgrading, catalogue lost": (found(UPGRADING, reading(2), MISSING), 2, R, "upgrade_unfinished"),
    "upgrading, catalogue corrupt": (found(UPGRADING, None, CORRUPT), 2, R, "upgrade_unfinished"),
    "upgrading, another upgrade's catalogue": (
        found(UPGRADING, None, dataclasses.replace(MIGRATED, journal_id=OTHER)), 2, R, "upgrade_unfinished"),
    "upgrading, another journal": (found(UPGRADING, reading(2, OTHER), MIGRATED), 2, R, "upgrade_unfinished"),
    "upgrading, an unreadable journal": (
        found(UPGRADING, UNREADABLE_JOURNAL, MIGRATED), 2, R, "upgrade_unfinished"),
    "upgrading, init": (found(UPGRADING, None, B1, init=True), 2, R, "upgrade_unfinished"),
    "upgrading, b1 untouched and undrained": (found(UPGRADING, None, UNDRAINED_B1), 2, R, "upgrade_needs_drain"),
    "upgrading, positioned": (found(UPGRADING, reading(2), POSITIONED), 2, S.CONTINUE_UPGRADE, None),
    "upgrading, a journal of one entry": (found(UPGRADING, INIT, MIGRATED), 2, R, "upgrade_unfinished"),
    "upgrading, a journal of three entries": (found(UPGRADING, THREE, MIGRATED), 2, R, "upgrade_unfinished"),
    "upgrading, a position without its journal": (
        found(UPGRADING, None, POSITIONED), 2, R, "upgrade_unfinished"),
    "upgrading, a position with another digest": (
        found(UPGRADING, reading(2), dataclasses.replace(POSITIONED, digest="e" * 64)), 2, R, "upgrade_unfinished"),
    # row 3
    "nothing": (found(None, None), 3, R, "not_initialised"),
    "b1": (found(None, None, B1), 3, S.UPGRADE, None),
    "b1 undrained": (found(None, None, UNDRAINED_B1), 3, R, "upgrade_needs_drain"),
    "b1 undrained, init": (found(None, None, UNDRAINED_B1, init=True), 3, R, "already_initialised"),
    "a1": (found(None, None, A1), 3, R, "mark_missing"),
    "a catalogue of this wave alone": (found(None, None, at(3)), 3, R, "mark_missing"),
    "a corrupt catalogue alone": (found(None, None, CORRUPT), 3, R, "mark_missing"),
    "nothing, init": (found(None, None, init=True), 3, S.INITIALISE, None),
    "b1, init": (found(None, None, B1, init=True), 3, R, "already_initialised"),
    "a -wal alone, init": (
        found(None, None, Catalogue(cls.MISSING, wal_alone=True), init=True), 3, R, "already_initialised"),
    # rows 4 to 8
    "journal missing beside an intact catalogue": (found(ready(3), None, at(3)), 4, R, "journal_missing"),
    "journal of a newer format": (found(ready(1), NEWER_JOURNAL, at(1)), 5, R, "journal_newer_schema"),
    "a bad line in the middle": (found(ready(3), BAD_MIDDLE, at(3)), 5, R, "journal_unreadable"),
    "a counted line torn": (found(ready(3), COUNTED_TORN, at(3)), 5, R, "journal_unreadable"),
    "no init first": (found(ready(1), NOT_INIT, at(1)), 5, R, "journal_unreadable"),
    "journal unreadable": (found(ready(3), UNREADABLE_JOURNAL, at(3)), 5, R, "journal_unreadable"),
    "a bad line and no mark": (found(None, BAD_MIDDLE, at(3)), 5, R, "journal_unreadable"),
    "no mark beside a journal": (found(None, THREE, at(3)), 6, R, "mark_missing"),
    "a torn journal and no mark": (found(None, journal.scan(TORN), at(3)), 6, R, "mark_missing"),
    "another journal's mark": (found(ready(3, OTHER), THREE, at(3)), 6, R, "mark_missing"),
    "another journal, and short": (found(ready(3, OTHER), reading(2), at(2)), 6, R, "mark_missing"),
    "rolled back": (found(ready(3), reading(2), at(2)), 7, R, "journal_rolled_back"),
    "another digest at the count": (found(ready(2, digest="e" * 64), THREE, at(3)), 7, R, "journal_rolled_back"),
    "an empty journal": (found(ready(1), journal.scan(b""), at(1)), 7, R, "journal_rolled_back"),
    "rolled back beside no catalogue": (found(ready(3), reading(2), MISSING), 7, R, "journal_rolled_back"),
    "another digest, and two past": (found(ready(1, digest="e" * 64), THREE, at(3)), 7, R, "journal_rolled_back"),
    "mark behind": (found(ready(1), THREE, at(3)), 8, R, "mark_behind"),
    "mark behind, no catalogue": (found(ready(1), THREE, MISSING), 8, R, "mark_behind"),
    # rows 9 to 12
    "no catalogue": (found(ready(3), THREE, MISSING), 9, R, "catalogue_missing"),
    "an empty catalogue": (found(ready(3), THREE, EMPTY), 9, R, "catalogue_missing"),
    **{
        f"a1 refuses: {reason}": (found(ready(3), THREE, Catalogue(reason, "why")), 10, R, "catalogue_unusable")
        for reason in (
            cls.CORRUPT, "catalogue_inconsistent", cls.UNREADABLE, cls.TOO_NEW, cls.UNSUPPORTED, cls.PATH_UNSUPPORTED)
    },
    "unusable, and another id": (
        found(ready(3), THREE, dataclasses.replace(CORRUPT, catalogue_id=OTHER)), 10, R, "catalogue_unusable"),
    "another id": (found(ready(3), THREE, at(3, catalogue_id=OTHER)), 11, R, "catalogue_foreign"),
    "another digest": (found(ready(3), THREE, at(2, digest="e" * 64)), 11, R, "catalogue_foreign"),
    "another id, and ahead": (found(ready(3), THREE, at(4, catalogue_id=OTHER)), 11, R, "catalogue_foreign"),
    "another id, and old": (found(ready(3), THREE, at(1, catalogue_id=OTHER)), 11, R, "catalogue_foreign"),
    "ahead": (found(ready(3), THREE, at(4)), 12, R, "catalogue_ahead"),
    "ahead, of an earlier version": (found(ready(3), THREE, at(4, schema_version=2)), 12, R, "catalogue_ahead"),
    # rows 13 to 15
    "b1's beside a journal": (found(ready(3), THREE, B1), 13, R, "catalogue_old"),
    "an earlier version, one behind": (
        found(ready(3), THREE, at(2, schema_version=2, fits=True)), 13, R, "catalogue_old"),
    "two behind": (found(ready(3), THREE, at(1, fits=True)), 13, R, "catalogue_old"),
    "one behind": (found(ready(3), THREE, at(2, fits=True)), 14, S.APPLY_LAST_ENTRY, None),
    "one behind, past the mark": (found(ready(2), THREE, at(2, fits=True)), 14, S.APPLY_LAST_ENTRY, None),
    "one behind, does not fit": (found(ready(3), THREE, at(2, fits=False)), 14, R, "catalogue_old"),
    "one behind, not tried": (found(ready(3), THREE, at(2)), 14, R, "catalogue_old"),
    "at the mark": (found(ready(3), THREE, at(3)), 15, S.START, None),
    "one past the mark": (found(ready(2), THREE, at(3)), 15, S.START, None),
    "a torn tail": (found(ready(3), reading(3, tail=TORN), at(3)), 15, S.START, None),
    # --init past the mark's own states
    "init over finished empty stores": (found(ready(1), INIT, at(1, initial=True), init=True), 15, S.KEEP, None),
    "init over finished stores with rows": (found(ready(1), INIT, at(1), init=True), 15, R, "already_initialised"),
    "init over stores in use": (found(ready(3), THREE, at(3), init=True), 15, R, "already_initialised"),
    "init over one past the mark": (found(ready(1), reading(2), at(2), init=True), 15, R, "already_initialised"),
    "init over a rolled back journal": (
        found(ready(3), reading(1), at(1), init=True), 7, R, "already_initialised"),
    "init over a mark alone": (found(ready(1), None, init=True), 4, R, "already_initialised"),
    "init over one behind": (
        found(ready(3), THREE, at(2, fits=True), init=True), 14, R, "already_initialised"),
}


def outcome(case: Found, rows=startup.ROWS):
    try:
        verdict = startup.decide(case, rows)
    except Exception as exc:  # a table with a row gone may fail instead of answering
        return type(exc).__name__
    return verdict.row, verdict.action, verdict.reason


@pytest.mark.parametrize("name", CASES)
def test_the_first_matching_row_decides(name):
    case, row, action, reason = CASES[name]
    assert outcome(case) == (row, action, reason)


def test_every_row_and_every_reason_has_a_case():
    assert {row for _, row, _, _ in CASES.values()} == set(range(16))
    assert {reason for _, _, _, reason in CASES.values() if reason} == set(startup.START_REASONS)
    assert {action for _, _, action, _ in CASES.values()} == {
        S.REFUSE, S.INITIALISE, S.BEGIN_AGAIN, S.UPGRADE, S.CONTINUE_UPGRADE, S.APPLY_LAST_ENTRY, S.START, S.KEEP}


def test_the_rows_are_in_the_tables_order():
    assert [row.__name__ for row in startup.ROWS] == [f"_row_{number}" for number in range(16)]


@pytest.mark.parametrize("gone", range(16))
def test_a_table_without_one_row_decides_a_case_otherwise(gone):
    rows = startup.ROWS[:gone] + startup.ROWS[gone + 1:]
    assert any(outcome(case, rows) != outcome(case) for case, *_ in CASES.values())


def matching(case: Found) -> set[int]:
    """The rows that would take `case` if they were asked first."""
    out = set()
    for number, row in enumerate(startup.ROWS):
        with contextlib.suppress(Exception):  # a row that needs what an earlier one refused
            if row(case) is not None:
                out.add(number)
    return out


# pairs of rows that one state matches both, which the cases must therefore hold
OVERLAPS = [(0, 4), (0, 15), (3, 4), (4, 9), (4, 15), (5, 6), (6, 7), (7, 8), (7, 9), (8, 9), (9, 10), (10, 11),
            (11, 12), (11, 13), (12, 13), (13, 14), (13, 15), (14, 15)]


@pytest.mark.parametrize("first, second", OVERLAPS)
def test_two_rows_swapped_decide_a_case_otherwise(first, second):
    assert any({first, second} <= matching(case) and min(matching(case)) == first for case, *_ in CASES.values())
    rows = list(startup.ROWS)
    rows[first], rows[second] = rows[second], rows[first]
    assert any(outcome(case, tuple(rows)) != outcome(case) for case, *_ in CASES.values())


@pytest.mark.parametrize("catalogue, row, reason", [
    (MISSING, 9, "catalogue_missing"),
    (EMPTY, 9, "catalogue_missing"),
    (CORRUPT, 10, "catalogue_unusable"),
    (at(3, catalogue_id=OTHER), 11, "catalogue_foreign"),
    (at(4), 12, "catalogue_ahead"),
    (at(1), 13, "catalogue_old"),
    (at(2, fits=False), 14, "catalogue_old"),
], ids=["missing", "empty", "unusable", "foreign", "ahead", "old", "does-not-fit"])
def test_a_torn_tail_is_left_out_before_the_catalogue_is_judged(catalogue, row, reason):
    torn = reading(3, tail=TORN)
    assert torn.torn_tail(3)
    assert outcome(found(ready(3), torn, catalogue)) == (row, S.REFUSE, reason)


@pytest.mark.parametrize("name", [name for name, case in CASES.items() if case[3]])
def test_a_refusal_names_the_case_and_says_that_nothing_was_changed(name):
    case, *_, reason = CASES[name]
    verdict = startup.decide(case)
    with pytest.raises(startup.Refused) as refused:
        startup.refuse(verdict)
    assert str(refused.value).startswith(f"{reason}: ")
    assert str(refused.value).endswith("; nothing was changed")
    assert refused.value.reason == reason
    underneath = case.catalogue.reason
    if refused.value.underneath is not None:
        assert refused.value.underneath == underneath


@pytest.mark.parametrize("name, said", [
    ("rolled back", ("counts 3 entries", "holds 2")),
    ("another digest at the count", ("counts 2 entries", "holds 3", "at entry 2")),
    ("mark behind", ("holds 3 entries", "counts 1")),
    ("another digest", ("at position 2", "ends at 3")),
    ("ahead", ("at position 4", "ends at 3")),
    ("two behind", ("at position 1", "ends at 3")),
    ("b1's beside a journal", ("holds no position", "ends at 3")),
    ("one behind, does not fit", ("at position 2", "ends at 3")),
    ("a1", ("b1's version upgrades it first",)),
    ("initialising, a start", ("`--init` begins it again", PATHS.mark)),
    ("initialising, a later entry", ("`--init` can't begin it again", PATHS.journal)),
    ("mark unreadable", (PATHS.mark,)),
    ("a bad line in the middle", ("at entry 2",)),
    ("a corrupt catalogue alone", ("catalogue_corrupt: integrity_check",)),
    ("a1 refuses: catalogue_too_new", ("catalogue_too_new: why",)),
    ("a counted line torn", ("at entry 3", "counts 3 entries")),
    ("init over a rolled back journal", ("journal_rolled_back", "counts 3 entries", "holds 1")),
    ("init over stores in use", ("holds 3 entries", "at position 3")),
    ("init over one behind", ("holds 3 entries", "at position 2")),
    ("b1, init", ("of version 2", PATHS.catalogue)),
    ("a -wal alone, init", ("not_initialised", "a `-wal` of the catalogue", PATHS.catalogue)),
])
def test_a_refusal_says_what_it_compared(name, said):
    detail = startup.decide(CASES[name][0]).detail
    for part in said:
        assert part in detail


def test_a_refusal_of_init_says_all_that_the_row_compared():
    """Every state that a start refuses in the rows past the mark's own states, given to `--init`."""
    rows = set()
    for name, (case, row, _, reason) in CASES.items():
        if row < 3 or reason is None or case.init or name == "nothing":
            continue
        rows.add(row)
        asked = startup.decide(dataclasses.replace(case, init=True))
        compared = startup.decide(case).detail
        assert (asked.row, asked.reason) == (row, startup.ALREADY_INITIALISED), name
        assert f"{reason}: {compared}" in asked.detail, name
        assert asked.detail.count("nothing was changed") == 1, name
    assert rows == set(range(3, 15))


# --- the actions -------------------------------------------------------------------------------------


class Disk(FaultingFilesystem, PowerLossFilesystem):
    pass


def stores(root: Path) -> Found:
    """A journal of three entries and a torn tail, under a mark that counts two."""
    paths = Paths(str(root / "marks" / "mark.json"), str(root / "journal" / "journal.jsonl"), str(root / "catalogue.db"))
    for one in (paths.mark, paths.journal):
        Path(one).parent.mkdir()
    Path(paths.journal).write_bytes(b"".join(lines(3)) + TORN)
    mark.replace(paths.mark, ready(2))
    return read(paths)


def read(paths: Paths) -> Found:
    return Found(paths, mark.read(paths.mark), journal.read(paths.journal), at(3))


@pytest.mark.usefixtures("journals_alone")
def test_a_start_cuts_the_torn_tail_and_moves_the_mark(tmp_path):
    settled = startup.start(stores(tmp_path))
    assert len(settled.entries) == 3
    assert (tmp_path / "journal" / "journal.jsonl").read_bytes() == b"".join(lines(3))
    assert mark.read(str(tmp_path / "marks" / "mark.json")) == ready(3)
    assert os.listdir(tmp_path / "journal") == ["journal.jsonl"]
    assert os.listdir(tmp_path / "marks") == ["mark.json"]


def steps_of_a_start(root: Path) -> list[str]:
    case = stores(root)
    disk = Disk(root)
    startup.start(case, disk)
    return [step for step, _ in disk.tried]


@pytest.mark.usefixtures("journals_alone")
def test_a_start_that_fails_at_any_step_leaves_what_the_next_one_finishes(tmp_path):
    (tmp_path / "clean").mkdir()
    steps = steps_of_a_start(tmp_path / "clean")
    assert {"truncate", "fsync", "fsync_dir", "write", "rename"} <= set(steps)
    for number, step in enumerate(steps):
        for lose in (False, True):
            root = tmp_path / f"{number}-{lose}"
            root.mkdir()
            case = stores(root)
            disk = Disk(root)
            disk.failing = lambda at_step, path, disk=disk, number=number: len(disk.tried) - 1 == number
            with pytest.raises(OSError) as raised:
                startup.start(case, disk)
            assert raised.value.errno == errno.EIO, step
            if lose:
                disk.power_loss()
            again = read(case.paths)
            assert startup.decide(again).action == S.START, (number, step, lose)
            startup.start(again)
            assert read(case.paths).journal == reading(3)
            assert mark.read(case.paths.mark) == ready(3)


@pytest.mark.usefixtures("journals_alone")
@pytest.mark.parametrize("lose, left", [(False, 3), (True, 2)], ids=["the new mark stays", "the old mark is back"])
def test_a_failed_directory_sync_after_the_marks_rename_leaves_either_mark(tmp_path, lose, left):
    case = stores(tmp_path)
    disk = Disk(tmp_path)
    disk.failing = lambda step, path: step == "fsync_dir" and path == os.path.dirname(case.paths.mark)
    with pytest.raises(OSError):
        startup.start(case, disk)
    assert [step for step, _ in disk.tried][-2:] == ["rename", "fsync_dir"]
    if lose:
        disk.power_loss()
    again = read(case.paths)
    assert again.mark == ready(left)
    assert startup.decide(again).action == S.START
    startup.start(again)
    assert mark.read(case.paths.mark) == ready(3)


def a_catalogue() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.execute("CREATE TABLE catalogue_meta (position INTEGER, digest TEXT)")
    conn.execute("INSERT INTO catalogue_meta VALUES (2, 'two')")
    conn.execute("CREATE TABLE t (x INTEGER PRIMARY KEY)")
    conn.execute("INSERT INTO t VALUES (2)")
    return conn


def rows_of(conn: sqlite3.Connection) -> tuple[list, list]:
    return (conn.execute("SELECT * FROM catalogue_meta").fetchall(), conn.execute("SELECT x FROM t").fetchall())


@pytest.mark.usefixtures("journals_alone")
def test_the_last_entry_is_applied_after_the_start_step(tmp_path):
    case = stores(tmp_path)
    conn = a_catalogue()
    startup.apply_last_entry(case, conn)
    assert rows_of(conn) == ([(3, THREE.entries[2].digest)], [(2,), (3,)])
    assert mark.read(case.paths.mark) == ready(3)


def test_an_entry_is_applied_whole_or_not_at_all():
    conn = a_catalogue()
    entry, _ = journal.encode(
        4, "0" * 64, 4,
        [Statement("INSERT INTO t VALUES (?)", (4,), counted=False), Statement("INSERT INTO t VALUES (?)", (2,))],
        [],
    )
    with pytest.raises(sqlite3.IntegrityError):
        startup.apply_entry(conn, entry)
    assert rows_of(conn) == ([(2, "two")], [(2,)])
    assert not conn.in_transaction
    startup.apply_entry(conn, dataclasses.replace(entry, statements=entry.statements[:1]))
    assert rows_of(conn) == ([(4, entry.digest)], [(2,), (4,)])


NAMES = ("initialise", "begin_again", "upgrade", "continue_upgrade", "apply_last_entry", "start", "keep")


@pytest.mark.parametrize("name", CASES)
def test_the_one_function_of_the_action_is_called(name):
    case, _, action, reason = CASES[name]
    called = []
    actions = startup.Actions(**{one: lambda given, one=one: called.append((one, given)) for one in NAMES})
    if reason is None:
        startup.perform(case, actions)
        assert called == [(action, case)]
    else:
        with pytest.raises(startup.Refused):
            startup.perform(case, actions)
        assert called == []


def test_keeping_finished_stores_answers_with_their_id():
    assert startup.keep_id(CASES["init over finished empty stores"][0]) == CATALOGUE
    assert [field.name for field in dataclasses.fields(startup.Actions)] == list(NAMES)


# --- the page ----------------------------------------------------------------------------------------


def documented() -> list[list[str]]:
    page = (Path(__file__).resolve().parents[3] / "docs" / "distributed.md").read_text(encoding="utf-8")
    section = page.split("\n### The start table\n", 1)[1].split("\n### ", 1)[0].split("\n## ", 1)[0]
    return [re.split(r"(?<!\\)\|", line)[1:-1] for line in section.splitlines() if re.match(r"\| \d", line)]


def test_the_page_has_the_table_with_the_reasons_of_the_code():
    table = documented()
    assert [int(row[0]) for row in table] == list(range(16))
    named = {reason for row in table for reason in re.findall(r"`([a-z_]+)`", row[3])}
    assert named | {startup.ALREADY_INITIALISED} == set(startup.START_REASONS)
    by_row: dict[int, set[str]] = {}
    for case, row, _, reason in CASES.values():
        if reason and not case.init:
            by_row.setdefault(row, set()).add(reason)
    assert {number: set(re.findall(r"`([a-z_]+)`", row[3])) for number, row in enumerate(table)} == {
        number: by_row.get(number, set()) for number in range(16)}


# --- on real files: the controller's command over the stores -----------------------------------------

FORMS = ("start", "init", "recover")


class OnFiles:
    """A controller's stores on real files, under closed directories, and the three forms of its command."""

    def __init__(self, root: Path) -> None:
        root.mkdir(exist_ok=True)
        self.world = World(root)
        self.root = self.world.root
        self.paths = self.world.paths
        (self.root / "admin").mkdir(exist_ok=True)
        for name in ("marks", "journal", "state", "admin"):
            (self.root / name).chmod(0o700)
        self.fs = None  # a test's filesystem for the command
        self.served = 0

    async def _serve(self, controller, config, ledger) -> None:
        self.served += 1

    def run(self, form: str) -> int:
        config = {
            "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": self.paths.catalogue,
            "admin_socket": str(self.root / "admin" / "s"), "heartbeat_interval": 5, "heartbeat_deadline": 15,
            "auth": "none", "node_auth": "none",
        }
        path = self.root / "controller.json"
        path.write_bytes(codec.canonical_dumps(config))
        argv = {
            "start": [str(path)],
            "init": ["--init", str(path)],
            "recover": ["--new-admin-token", str(path), "--token-file", str(self.root / "token")],
        }[form]
        stores = command.Stores(str(self.root / "journal"), str(self.root / "marks"))
        if self.fs is not None:
            stores = dataclasses.replace(stores, fs=self.fs)
        return command.main(argv, serve=self._serve, stores=stores, migrations=MIGRATIONS)

    def refused(self, form: str, capsys) -> tuple[str, str]:
        """The reason and the words of the refusal of `form`, which must be one."""
        capsys.readouterr()
        status = self.run(form)
        said = capsys.readouterr().err
        assert status == command.EXIT_REFUSED, (form, status, said)
        return said.split(": ")[1], said

    def init_refuses(self) -> str:
        """The reason `--init`'s module function refuses with, which the command does not call yet."""
        with pytest.raises(startup.Refused) as refused:
            initialise.init(self.paths, migrations=MIGRATIONS, now=lambda: 7, fs=self.fs or REAL)
        return refused.value.reason

    def files(self) -> dict[str, bytes]:
        """Every file but the catalogue's lock, which a refusal may leave, and the command's configuration."""
        exempt = (f"{os.path.relpath(self.paths.catalogue, self.root)}.lock", "controller.json")
        return {name: data for name, data in self.world.files().items() if name not in exempt}

    def decided(self, *, init: bool = False) -> startup.Verdict:
        return startup.decide(reading_of.read(self.paths, init=init, migrations=MIGRATIONS))


def id_of(world: World) -> str:
    conn = sqlite3.connect(world.paths.catalogue)
    found, = conn.execute("SELECT catalogue_id FROM catalogue_meta").fetchone()
    conn.close()
    return found


def catalogue_of_version(world: World, version: int) -> None:
    """In the catalogue's place, one of the same id at which only `version` migrations ran."""
    catalogue_id = id_of(world)
    os.unlink(world.paths.catalogue)
    Path(world.paths.catalogue).touch()
    store.create_catalogue(world.paths.catalogue, catalogue_id, MIGRATIONS[:version]).close()


def rewrite_mark(world: World, **changes) -> None:
    mark.replace(world.paths.mark, dataclasses.replace(world.mark(), **changes))


def journal_bytes(world: World) -> bytes:
    return Path(world.paths.journal).read_bytes()


def one_more_entry(world: World) -> bytes:
    """The line of an entry that follows the journal's last good one."""
    last = journal.read(world.paths.journal).entries[-1]
    return journal.encode(last.position + 1, last.digest, 99, [], [])[1]


def append(world: World, data: bytes) -> None:
    with open(world.paths.journal, "ab") as handle:
        handle.write(data)


def newer_entry(world: World) -> None:
    last = journal.read(world.paths.journal).entries[-1]
    body = {"position": last.position + 1, "previous": last.digest, "format": 2, "clock": 2}
    body["digest"] = hashlib.sha256(codec.canonical_dumps(body)).hexdigest()
    append(world, codec.canonical_dumps(body) + b"\n")


def two_past(world: World) -> None:
    """A journal of three entries under a mark that counts them, and the catalogue at the first."""
    for _ in range(2):
        append(world, one_more_entry(world))
    third = journal.read(world.paths.journal).entries[-1]
    rewrite_mark(world, entries=3, digest=third.digest)


def bad_middle(world: World) -> None:
    one_behind(world)
    first, second = journal_bytes(world).splitlines(keepends=True)
    Path(world.paths.journal).write_bytes(first + b"rubbish\n" + second)


def cut_to_one(world: World) -> None:
    one_behind(world)
    Path(world.paths.journal).write_bytes(journal_bytes(world).splitlines(keepends=True)[0])


def a_wal_alone(world: World) -> None:
    os.unlink(world.paths.mark)
    os.unlink(world.paths.journal)
    os.rename(world.paths.catalogue, f"{world.paths.catalogue}-wal")


def of_a1(world: World) -> None:
    catalogue_of_version(world, 1)
    os.unlink(world.paths.mark)
    os.unlink(world.paths.journal)


def mark_as(world: World, **changes) -> None:
    """The mark's record with `changes`, whether or not a reader takes it."""
    record = {**json.loads(Path(world.paths.mark).read_bytes()), **changes}
    Path(world.paths.mark).write_bytes(codec.canonical_dumps(record))


def meta(column: str, value: str):
    return lambda world: committed(world.paths.catalogue, f"UPDATE catalogue_meta SET {column} = {value}")


# name: how it comes about over finished stores, the row, the reason of a start and of the offline tool,
# and of `--init` (None: `--init` does not refuse it)
AI, IU = startup.ALREADY_INITIALISED, startup.INIT_UNFINISHED
ON_FILES = {
    "mark-unreadable": (lambda w: os.truncate(w.paths.mark, 7), 0, "mark_unreadable", "mark_unreadable"),
    "mark-newer": (lambda w: mark_as(w, format=2), 0, "mark_newer_schema", "mark_newer_schema"),
    "init-unfinished": (lambda w: mark_as(
        w, state=mark.INITIALISING, entries=0, digest=None, catalogue=id_of(w)), 1, IU, None),
    "init-unfinished-and-changed": (lambda w: [
        mark_as(w, state=mark.INITIALISING, entries=0, digest=None, catalogue=id_of(w)),
        committed(w.paths.catalogue, ROW)], 1, IU, IU),
    "upgrade-of-another-journal": (lambda w: mark_as(
        w, state=mark.UPGRADING, entries=0, digest=None, journal=OTHER), 2, "upgrade_unfinished",
        "upgrade_unfinished"),
    "a-wal-alone": (a_wal_alone, 3, "not_initialised", AI),
    "a1-catalogue": (of_a1, 3, "mark_missing", AI),
    "catalogue-alone": (lambda w: [os.unlink(w.paths.mark), os.unlink(w.paths.journal)], 3, "mark_missing", AI),
    "journal-missing": (lambda w: os.unlink(w.paths.journal), 4, "journal_missing", AI),
    "journal-newer": (newer_entry, 5, "journal_newer_schema", AI),
    "journal-bad-middle": (bad_middle, 5, "journal_unreadable", AI),
    "mark-gone": (lambda w: os.unlink(w.paths.mark), 6, "mark_missing", AI),
    "mark-of-another-journal": (lambda w: rewrite_mark(w, journal=OTHER), 6, "mark_missing", AI),
    "journal-rolled-back": (cut_to_one, 7, "journal_rolled_back", AI),
    "mark-behind": (lambda w: [append(w, one_more_entry(w)) for _ in range(2)], 8, "mark_behind", AI),
    "catalogue-gone": (lambda w: os.unlink(w.paths.catalogue), 9, "catalogue_missing", AI),
    "catalogue-empty": (lambda w: os.truncate(w.paths.catalogue, 0), 9, "catalogue_missing", AI),
    "catalogue-corrupt": (lambda w: Path(w.paths.catalogue).write_bytes(b"rubbish" * 40), 10,
                          "catalogue_unusable", AI),
    "catalogue-too-new-in-the-wal": (lambda w: only_in_the_wal(
        w.paths.catalogue, "UPDATE catalogue_meta SET schema_version = 4"), 10, "catalogue_unusable", AI),
    "catalogue-foreign": (meta("catalogue_id", f"'{OTHER}'"), 11, "catalogue_foreign", AI),
    "catalogue-ahead": (meta("position", "9"), 12, "catalogue_ahead", AI),
    "catalogue-two-behind": (two_past, 13, "catalogue_old", AI),
    "catalogue-of-b1": (lambda w: catalogue_of_version(w, 2), 13, "catalogue_old", AI),
    "catalogue-one-behind-that-does-not-fit": (
        lambda w: [one_behind(w), committed(w.paths.catalogue, ROW)], 14, "catalogue_old", AI),
}
# the cases that leave a journal and a catalogue which agree, or neither; the others leave them disagreeing,
# and so does an entry past the catalogue
AGREEING = (
    "mark-unreadable", "mark-newer", "init-unfinished", "init-unfinished-and-changed",
    "upgrade-of-another-journal", "a-wal-alone", "a1-catalogue", "mark-gone", "mark-of-another-journal",
    "journal-rolled-back",
)
NO_JOURNAL = ("a-wal-alone", "a1-catalogue", "catalogue-alone", "journal-missing")
TAILS = ("as-left", "a-torn-tail", "an-extra-entry")
AUDIT_ROW = ROW.replace("VALUES (1,", "VALUES (9,")  # an uncounted row, which is in no entry


def with_wal_and_shm(world: World) -> None:
    """Beside the catalogue a `-wal` that it has not taken in and a `-shm`, as a killed writer leaves them;
    where there is no database to open, a `-shm` of its own."""
    path = world.paths.catalogue
    if not Path(path).is_file() or not Path(path).read_bytes().startswith(cls.SQLITE_MAGIC):
        Path(f"{path}-shm").write_bytes(b"left" * 16)
        return
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute(AUDIT_ROW)
    names = (path, f"{path}-wal", f"{path}-shm")
    left = {name: Path(name).read_bytes() for name in names}
    conn.close()
    for name, data in left.items():
        Path(name).write_bytes(data)


def test_the_cases_on_files_hold_every_row_that_refuses():
    assert {row for _, row, _, _ in ON_FILES.values()} == set(range(15))


@pytest.mark.parametrize("what, tail", [
    (what, tail) for what in ON_FILES for tail in TAILS if tail == "as-left" or what not in NO_JOURNAL])
def test_a_refusal_leaves_the_bytes_of_the_stores_as_found(tmp_path, capsys, agreeing_stores, what, tail):
    change, row, reason, of_init = ON_FILES[what]
    controller = OnFiles(tmp_path)
    world = controller.world
    world.init()
    change(world)
    if what not in AGREEING or tail == "an-extra-entry":
        agreeing_stores.damaged(world.paths.catalogue)
    if tail == "a-torn-tail":
        append(world, TORN)
        if what == "journal-rolled-back":  # the mark counts that line, so it is no tail: row 5
            reason = "journal_unreadable"
    elif tail == "an-extra-entry":
        append(world, one_more_entry(world))
        if what == "init-unfinished":  # a journal of more than `init` is nothing to begin again over
            of_init = IU
    with_wal_and_shm(world)
    held = controller.files()
    assert any(name.endswith("-shm") for name in held)
    if tail == "as-left":
        assert controller.decided().row == row

    for form in FORMS:
        expected = of_init if form == "init" else reason
        if expected is None:
            continue
        said_reason, said = controller.refused(form, capsys)
        assert said_reason == expected, (form, said)
        assert "nothing was changed" in said
        assert controller.files() == held, form
    assert controller.served == 0


def test_a_newer_schema_that_is_only_in_the_wal_is_seen(tmp_path, capsys, agreeing_stores):
    controller = OnFiles(tmp_path)
    world = controller.world
    world.init()
    agreeing_stores.damaged(world.paths.catalogue)
    only_in_the_wal(world.paths.catalogue, "UPDATE catalogue_meta SET schema_version = 4")
    alone = tmp_path / "main-file-alone.db"
    shutil.copyfile(world.paths.catalogue, alone)
    conn = sqlite3.connect(alone)
    assert conn.execute("SELECT schema_version FROM catalogue_meta").fetchone() == (3,)
    conn.close()
    alone.unlink()
    held = controller.files()

    reason, said = controller.refused("start", capsys)

    assert (reason, "catalogue_too_new" in said) == ("catalogue_unusable", True), said
    assert controller.files() == held


# --- row 0 on real files ------------------------------------------------------------------------------


class Broken(FaultingFilesystem):
    """The operations on one file that `errors` names fail, each with its error, for as long as it does."""

    path = ""
    errors: dict[str, int] = {}

    def _try(self, step: str, path: str) -> None:
        super()._try(step, path)
        if path == self.path and step in self.errors:
            raise OSError(self.errors[step], f"no {step}", path)


# what of the mark fails; "not found" after the file was found, or once it is open, is no absence
FAILING = {
    "the-look": {"open_read": errno.ENOENT, "lstat": errno.EIO},
    "the-opening": {"open_read": errno.EIO},
    "the-opening-says-not-found": {"open_read": errno.ENOENT},
    "the-read": {"read_open": errno.EIO},
    "the-read-says-not-found": {"read_open": errno.ENOENT},
    "the-close": {"close": errno.EIO},
    "the-close-says-not-found": {"close": errno.ENOENT},
}


@pytest.mark.parametrize("errors", FAILING.values(), ids=FAILING)
def test_a_mark_that_cannot_be_read_refuses_every_form_until_the_error_has_gone(tmp_path, capsys, errors):
    controller = OnFiles(tmp_path)
    controller.world.init()
    append(controller.world, TORN)
    held = controller.files()
    fs = controller.fs = Broken()
    fs.path, fs.errors = controller.paths.mark, errors

    for form in FORMS:
        fs.tried.clear()
        reason, said = controller.refused(form, capsys)
        assert reason == "mark_unreadable", (form, said)
        assert controller.paths.mark in said
        assert {step for step, path in fs.tried if path == fs.path} >= set(errors), "the fault was not reached"
        assert controller.files() == held, form
    assert controller.init_refuses() == "mark_unreadable"
    assert controller.files() == held

    fs.errors = {}
    assert controller.run("start") == 0, capsys.readouterr().err
    assert controller.served == 1
    # an ordinary start: the torn tail is cut before anything acts, and the mark stays
    assert journal_bytes(controller.world) == held["journal/journal.jsonl"].removesuffix(TORN)
    assert controller.files()["marks/mark.json"] == held["marks/mark.json"]


def flipped(data: bytes, at: int) -> bytes:
    return data[:at] + bytes([data[at] ^ 1]) + data[at + 1:]


def of_record(data: bytes, **changes) -> bytes:
    return codec.canonical_dumps({**json.loads(data), **changes})


# what the mark's content becomes, and why that refuses
DAMAGED = {
    "empty": (lambda data: b"", "mark_unreadable"),
    "cut": (lambda data: data[: len(data) // 2], "mark_unreadable"),
    "cut-by-its-last-byte": (lambda data: data.rstrip(b"\n")[:-1], "mark_unreadable"),
    "a-flipped-brace": (lambda data: flipped(data, 0), "mark_unreadable"),
    "a-flipped-quote": (lambda data: flipped(data, data.index(b'"')), "mark_unreadable"),
    "a-flipped-byte-of-a-key": (lambda data: flipped(data, data.index(b"state")), "mark_unreadable"),
    "an-unknown-state": (lambda data: of_record(data, state="paused"), "mark_unreadable"),
    "a-newer-format": (lambda data: of_record(data, format=2), "mark_newer_schema"),
    "a-newer-format-with-more": (lambda data: of_record(data, format=2, more=1), "mark_newer_schema"),
}


@pytest.mark.parametrize("beside", ["finished-stores", "nothing", "no-journal-directory"])
@pytest.mark.parametrize("what", DAMAGED)
def test_a_damaged_or_newer_mark_refuses_every_form_and_stays(tmp_path, capsys, agreeing_stores, what, beside):
    damage, expected = DAMAGED[what]
    controller = OnFiles(tmp_path)
    controller.world.init()
    path = Path(controller.paths.mark)
    path.write_bytes(damage(path.read_bytes()))
    if beside == "nothing":
        os.unlink(controller.paths.journal)
        os.unlink(controller.paths.catalogue)
    elif beside == "no-journal-directory":
        shutil.rmtree(controller.root / "journal")
        agreeing_stores.damaged(controller.paths.catalogue)
    held = held_of(controller)

    for form in FORMS:
        reason, said = controller.refused(form, capsys)
        assert reason == expected, (form, said)
        assert str(path) in said
        assert held_of(controller) == held, form
    assert controller.init_refuses() == expected
    assert held_of(controller) == held
    assert controller.served == 0


def test_an_upgrade_is_continued_only_over_the_catalogue_that_it_migrated(tmp_path, capsys):
    controller = of_b1(tmp_path)
    assert controller.run("start") == 0, capsys.readouterr().err
    mark_as(controller.world, state=mark.UPGRADING, entries=0, digest=None)  # as ahead of the ready mark
    verdict = controller.decided()
    assert (verdict.row, verdict.action) == (2, startup.CONTINUE_UPGRADE)

    committed(controller.paths.catalogue, f"UPDATE catalogue_meta SET journal_id = '{OTHER}'")
    held = controller.files()
    for form in ("start", "recover"):
        assert controller.refused(form, capsys)[0] == "upgrade_unfinished"
        assert controller.files() == held, form
    assert controller.served == 1  # of the upgrade above


# the state of the mark and of what is beside it; the reading of each is a refusal or an action of its own
TEMPORARY_STATES = {
    "no-mark-and-nothing": lambda w: [os.unlink(p) for p in (w.paths.mark, w.paths.journal, w.paths.catalogue)],
    "no-mark-beside-stores": lambda w: os.unlink(w.paths.mark),
    "initialising": lambda w: mark_as(w, state=mark.INITIALISING, entries=0, digest=None, catalogue=id_of(w)),
    "upgrading-refused": lambda w: mark_as(w, state=mark.UPGRADING, entries=0, digest=None, journal=OTHER),
    "upgrading-continued": lambda w: [
        mark_as(w, state=mark.UPGRADING, entries=0, digest=None), catalogue_of_version(w, 2),
        os.unlink(w.paths.journal)],
    "ready": lambda w: None,
}
TEMPORARIES = {
    "half-written": lambda data: data[: len(data) // 2],
    "whole": lambda data: of_record(data, state=mark.READY, entries=7, digest="e" * 64),
}
LEFT_OVER = "marks/.mark.json.left.tmp"


@pytest.mark.parametrize("temporary", TEMPORARIES)
@pytest.mark.parametrize("state", TEMPORARY_STATES)
def test_a_temporary_file_of_the_mark_changes_nothing(tmp_path, capsys, agreeing_stores, state, temporary):
    made = OnFiles(tmp_path / "made")
    made.world.init()
    left = TEMPORARIES[temporary](Path(made.paths.mark).read_bytes())
    TEMPORARY_STATES[state](made.world)

    def over(name: str, with_it: bool) -> OnFiles:
        shutil.copytree(made.root, tmp_path / name)
        controller = OnFiles(tmp_path / name)
        if with_it:
            (controller.root / LEFT_OVER).write_bytes(left)
        return controller

    outcomes = []
    for with_it in (False, True):
        seen = []
        for form in ("start", "recover"):
            controller = over(f"{form}-{with_it}", with_it)
            verdict = controller.decided()
            capsys.readouterr()
            status = controller.run(form)
            said = capsys.readouterr().err.split(": ")[1:2]
            if form == "recover" and status == 0:  # its token is in no entry: the ledger does not journal yet
                agreeing_stores.damaged(controller.paths.catalogue)
            seen.append((verdict.row, verdict.action, verdict.reason, status, said, controller.served))
            if with_it:
                # a start that writes a mark removes what cut replacements of one left, as `--init` does
                if (state, form) == ("upgrading-continued", "start"):
                    assert not (controller.root / LEFT_OVER).exists()
                else:
                    assert (controller.root / LEFT_OVER).read_bytes() == left
        # `--init` as the module makes it, which the command does not call yet
        controller = over(f"init-{with_it}", with_it)
        try:
            controller.world.init()
            seen.append("made or kept")
        except startup.Refused as refused:
            seen.append(refused.reason)
        outcomes.append(seen)

    assert outcomes[0] == outcomes[1]


# --- row 0 over b1's drained catalogue: the upgrade's start -------------------------------------------


def of_b1(root: Path, *, journal_directory: bool = True) -> OnFiles:
    """b1's drained catalogue, and beside it the directories of the journal and of the mark, with nothing in
    them; or no directory of a journal, as b1 leaves the installation."""
    controller = OnFiles(root)
    b1_catalogue(controller.paths.catalogue)
    if not journal_directory:
        os.rmdir(controller.root / "journal")
    return controller


def upgrading_mark(controller: OnFiles) -> None:
    mark.replace(controller.paths.mark, Mark(mark.UPGRADING, JOURNAL))


def upgraded(controller: OnFiles) -> tuple[Mark, list]:
    """The mark and the journal of a finished upgrade, whose catalogue holds its last entry."""
    entries = journal.read(controller.paths.journal).entries
    found_mark = controller.world.mark()
    assert found_mark == Mark(mark.READY, found_mark.journal, 2, entries[1].digest)
    conn = sqlite3.connect(controller.paths.catalogue)
    assert conn.execute("SELECT schema_version, position, digest, journal_id FROM catalogue_meta").fetchone() == (
        3, 2, entries[1].digest, found_mark.journal)
    conn.close()
    return found_mark, [entries[1].statements, entries[1].facts]


def held_of(controller: OnFiles) -> tuple[dict[str, bytes], dict[str, list[str]]]:
    """Every file, and the whole listing of the journal's directory, where it is there, and of the mark's."""
    listed = {
        name: sorted(os.listdir(controller.root / name))
        for name in ("journal", "marks") if (controller.root / name).is_dir()
    }
    return controller.files(), listed


# a mark that is not there can fail only its look: what else fails needs the mark of an interrupted upgrade
OVER_B1 = [("no-mark", "the-look"), *(("an-upgrading-mark", what) for what in FAILING)]


@pytest.mark.parametrize("journal_directory", [True, False], ids=["", "no-journal-directory"])
@pytest.mark.parametrize("state, what", OVER_B1, ids=[f"{state}-{what}" for state, what in OVER_B1])
def test_a_mark_that_cannot_be_read_stops_the_upgrade_until_the_error_has_gone(
    tmp_path, capsys, state, what, journal_directory
):
    controller = of_b1(tmp_path, journal_directory=journal_directory)
    if state == "an-upgrading-mark":
        upgrading_mark(controller)
    with_wal_and_shm(controller.world)
    held = held_of(controller)
    assert any(name.endswith("-wal") for name in held[0]) and any(name.endswith("-shm") for name in held[0])
    fs = controller.fs = Broken()
    fs.path, fs.errors = controller.paths.mark, FAILING[what]

    reason, said = controller.refused("start", capsys)

    assert reason == "mark_unreadable" and "nothing was changed" in said, said
    assert {step for step, path in fs.tried if path == fs.path} >= set(fs.errors), "the fault was not reached"
    assert held_of(controller) == held
    assert controller.served == 0

    fs.errors = {}
    assert controller.run("start") == 0, capsys.readouterr().err  # a missing directory the upgrade makes
    assert controller.served == 1
    found_mark, _ = upgraded(controller)
    assert (found_mark.journal == JOURNAL) is (state == "an-upgrading-mark")


# the operations of the seam that change nothing
LOOKING = ("lstat", "open_read", "read_open", "read_range", "close", "list_dir")


@pytest.mark.parametrize("journal_directory", [True, False], ids=["", "no-journal-directory"])
@pytest.mark.parametrize("state", ["no-mark", "an-upgrading-mark"])
def test_whichever_look_or_read_ahead_of_the_upgrade_fails_everything_stays_as_found(
    tmp_path, capsys, state, journal_directory
):
    """Each look and each read ahead of the first change, and every one of the mark until the upgrade writes it,
    fails in a start of its own."""
    controller = of_b1(tmp_path, journal_directory=journal_directory)
    if state == "an-upgrading-mark":
        upgrading_mark(controller)
    with_wal_and_shm(controller.world)
    shutil.copytree(controller.root, tmp_path / "probe")
    probe = OnFiles(tmp_path / "probe")
    if not journal_directory:
        os.rmdir(probe.root / "journal")
    probe.fs = Broken()
    assert probe.run("start") == 0, capsys.readouterr().err
    tried = [(step, os.path.relpath(path, probe.root)) for step, path in probe.fs.tried]
    first_change = next(k for k, (step, _) in enumerate(tried) if step not in LOOKING)
    tried = tried[: tried.index(("create_temp", "marks/mark.json"))]
    assert {step for step, name in tried if name == "marks/mark.json"} == (
        {"open_read", "lstat"} if state == "no-mark" else {"open_read", "read_open", "close"})
    held = held_of(controller)

    for k, (step, name) in enumerate(tried):
        if k >= first_change and name != "marks/mark.json":
            continue
        fs = controller.fs = Broken()
        path = os.path.normpath(controller.root / name)
        fs.fail_once(step, path, tried[: k + 1].count((step, name)), errno.EIO)
        reason, said = controller.refused("start", capsys)
        assert fs.failed is not None, "the fault was not reached"
        assert held_of(controller) == held, (step, name, said)
        if path == controller.paths.mark:
            assert reason == "mark_unreadable" and "nothing was changed" in said, said
    assert controller.served == 0

    controller.fs = None
    assert controller.run("start") == 0, capsys.readouterr().err
    assert controller.served == 1
    upgraded(controller)


@pytest.mark.parametrize("journal_directory", [True, False], ids=["", "no-journal-directory"])
@pytest.mark.parametrize("what", DAMAGED)
def test_a_damaged_or_newer_mark_stops_the_upgrade_and_stays(tmp_path, capsys, what, journal_directory):
    damage, expected = DAMAGED[what]
    controller = of_b1(tmp_path, journal_directory=journal_directory)
    upgrading_mark(controller)
    path = Path(controller.paths.mark)
    path.write_bytes(damage(path.read_bytes()))
    with_wal_and_shm(controller.world)
    held = held_of(controller)

    reason, said = controller.refused("start", capsys)

    assert reason == expected and str(path) in said and "nothing was changed" in said, said
    assert held_of(controller) == held
    assert controller.served == 0


@pytest.mark.parametrize("temporary", TEMPORARIES)
def test_a_temporary_file_of_the_mark_beside_no_mark_does_not_hinder_the_upgrade(tmp_path, capsys, temporary):
    seen = []
    for name, with_it in (("without", False), ("with", True)):
        controller = of_b1(tmp_path / name)
        if with_it:
            record = codec.canonical_dumps({
                "format": 1, "state": mark.UPGRADING, "journal": JOURNAL, "entries": 0, "digest": None})
            (controller.root / LEFT_OVER).write_bytes(TEMPORARIES[temporary](record))
        assert controller.run("start") == 0, capsys.readouterr().err
        assert controller.served == 1
        _, everything = upgraded(controller)
        seen.append((everything, sorted(os.listdir(controller.root / "marks"))))
    assert seen[0] == seen[1] and seen[0][1] == ["mark.json"]
