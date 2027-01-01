"""The start table (P.3): what a start does with the journal, the mark and the catalogue it found.

`decide` is a pure function over a `Found`, which holds what was read under the locks before anything is
written. It asks the rows of the table in order, 0 to 15, and the first that matches decides. Its
`Verdict` names one action or a refusal; `perform` calls the one function of that action.

What precedes any action is here too: the torn tail is cut, the journal is synced again and the mark is
moved (`start`), and row 14 applies the last entry to the catalogue in one transaction (`apply_entry`).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import NoReturn

from ralphd.dist.protocol import upgrade
from ralphd.dist.protocol.durable import REAL, Filesystem, UnreadableRecord
from ralphd.dist.store import classify as cls
from ralphd.dist.store import journal as journal_mod
from ralphd.dist.store import mark as mark_mod

B1_SCHEMA = 2  # the catalogue b1 leaves
SCHEMA = 3  # the catalogue that holds its position in the journal
UPGRADED_ENTRIES = 2  # of the journal that an upgrade makes: `init` and the one with every row

NOT_INITIALISED = "not_initialised"
ALREADY_INITIALISED = "already_initialised"
INIT_UNFINISHED = "init_unfinished"
UPGRADE_UNFINISHED = "upgrade_unfinished"
UPGRADE_NEEDS_DRAIN = upgrade.UNDRAINED
MARK_MISSING = "mark_missing"
MARK_BEHIND = "mark_behind"
JOURNAL_MISSING = "journal_missing"
JOURNAL_NEWER = "journal_newer_schema"
JOURNAL_UNREADABLE = "journal_unreadable"
JOURNAL_ROLLED_BACK = "journal_rolled_back"
CATALOGUE_MISSING = cls.MISSING
CATALOGUE_UNUSABLE = "catalogue_unusable"
CATALOGUE_FOREIGN = "catalogue_foreign"
CATALOGUE_AHEAD = "catalogue_ahead"
CATALOGUE_OLD = "catalogue_old"

# every reason the table refuses with; a1's reason stands underneath (`Verdict.underneath`)
START_REASONS: tuple[str, ...] = (
    mark_mod.UNREADABLE,
    mark_mod.NEWER,
    INIT_UNFINISHED,
    UPGRADE_UNFINISHED,
    UPGRADE_NEEDS_DRAIN,
    NOT_INITIALISED,
    ALREADY_INITIALISED,
    MARK_MISSING,
    JOURNAL_MISSING,
    JOURNAL_NEWER,
    JOURNAL_UNREADABLE,
    JOURNAL_ROLLED_BACK,
    MARK_BEHIND,
    CATALOGUE_MISSING,
    CATALOGUE_UNUSABLE,
    CATALOGUE_FOREIGN,
    CATALOGUE_AHEAD,
    CATALOGUE_OLD,
)

REFUSE = "refuse"
INITIALISE = "initialise"  # `--init` where no store is
BEGIN_AGAIN = "begin_again"  # `--init` over what an unfinished one left, with the mark's two ids
UPGRADE = "upgrade"
CONTINUE_UPGRADE = "continue_upgrade"
APPLY_LAST_ENTRY = "apply_last_entry"
START = "start"
KEEP = "keep"  # `--init` over finished stores that hold nothing: it answers with their id

UNCHANGED = "; nothing was changed"  # what every refusal ends with


@dataclass(frozen=True)
class Paths:
    mark: str
    journal: str
    catalogue: str


@dataclass(frozen=True)
class Catalogue:
    """What a reading of a private copy of the catalogue found."""

    reason: str | None  # a1's refusal, the consistency check's included; `cls.MISSING` when nothing is there
    detail: str = ""
    catalogue_id: str | None = None
    schema_version: int | None = None
    position: int | None = None  # of the last entry it holds, and that entry's digest (schema 3)
    digest: str | None = None
    journal_id: str | None = None  # that an upgrade recorded in it
    wal_alone: bool = False  # a `-wal` without its catalogue
    initial: bool = False  # exactly what `--init` makes, with no later change, in a `-wal` neither
    fits: bool | None = None  # row 14: whether the last entry applies to a private copy; None: not tried
    undrained: str | None = None  # of b1's catalogue: the refusal of its upgrade, which b1 has to drain it for


@dataclass(frozen=True)
class Found:
    """What a start found, all of it read before anything is written."""

    paths: Paths
    mark: mark_mod.Mark | mark_mod.MarkRefused | None  # None: the look said "not found"
    journal: journal_mod.Reading | UnreadableRecord | None
    catalogue: Catalogue
    init: bool = False  # the command is `--init`
    # whether the one entry that a kill leaves ahead of the mark counts as if the mark were on it
    one_past_counts: bool = True


@dataclass(frozen=True)
class Verdict:
    row: int  # the row of P.3 that matched
    action: str
    reason: str | None = None  # of a refusal
    detail: str = ""
    underneath: str | None = None  # a1's reason


class Refused(Exception):
    """The start is refused: `reason` names the case, and nothing was changed."""

    def __init__(self, reason: str, detail: str, underneath: str | None = None) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail
        self.underneath = underneath


Row = Callable[[Found], "Verdict | None"]


def _refuse(row: int, reason: str, text: str, catalogue: Catalogue | None = None) -> Verdict:
    underneath = None
    if catalogue is not None and catalogue.reason is not None:
        underneath = catalogue.reason
        text = f"{text} ({underneath}{f': {catalogue.detail}' if catalogue.detail else ''})"
    return Verdict(row, REFUSE, reason, f"{text}{UNCHANGED}", underneath)


def _init_of(found: Found) -> dict[str, str]:
    """The `init` fact of the journal's first entry."""
    return dict(found.journal.entries[0].facts[0])  # type: ignore[union-attr]


def _torn_or_whole(reading: journal_mod.Reading) -> bool:
    """Whether a journal that a mark of no entry stands beside has nothing but entries and a torn tail."""
    return reading.bad is None or reading.torn_tail(0)


def _row_0(found: Found) -> Verdict | None:
    if not isinstance(found.mark, mark_mod.MarkRefused):
        return None
    return _refuse(0, found.mark.reason, f"the mark {found.mark.path} can't be used: {found.mark.detail}")


def _row_1(found: Found) -> Verdict | None:
    mark = found.mark
    if not (isinstance(mark, mark_mod.Mark) and mark.state == mark_mod.INITIALISING):
        return None
    reading, catalogue = found.journal, found.catalogue
    wrong = []
    if reading is not None and not (
        isinstance(reading, journal_mod.Reading)
        and _torn_or_whole(reading)
        and len(reading.entries) == 1
        and _init_of(found)["journal"] == mark.journal
    ):
        wrong.append(f"the journal {found.paths.journal} is not this initialisation's with `init` alone")
    missing = catalogue.reason == cls.MISSING and not catalogue.wal_alone
    if not missing and not (
        catalogue.reason is None and catalogue.initial and catalogue.catalogue_id == mark.catalogue
    ):
        wrong.append(f"the catalogue {found.paths.catalogue} is not this initialisation's initial one")
    if found.init and not wrong:
        return Verdict(1, BEGIN_AGAIN)
    why = f"`--init` can't begin it again: {' and '.join(wrong)}" if wrong else "`--init` begins it again"
    return _refuse(1, INIT_UNFINISHED, f"the mark {found.paths.mark} says an initialisation is unfinished: {why}")


def _row_2(found: Found) -> Verdict | None:
    mark = found.mark
    if not (isinstance(mark, mark_mod.Mark) and mark.state == mark_mod.UPGRADING):
        return None
    reading, catalogue = found.journal, found.catalogue
    needs = []
    ours = (
        isinstance(reading, journal_mod.Reading)
        and _torn_or_whole(reading)
        and len(reading.entries) == UPGRADED_ENTRIES
        and _init_of(found)["journal"] == mark.journal
    )
    if reading is not None and not ours:
        needs.append(f"no journal at {found.paths.journal}, or the one of this upgrade")
    position = catalogue.position
    if position is not None and not (
        ours and position == UPGRADED_ENTRIES and reading.entries[-1].digest == catalogue.digest  # type: ignore[union-attr]
    ):
        needs.append(f"the journal that the catalogue {found.paths.catalogue} holds its position in")
    untouched = catalogue.schema_version == B1_SCHEMA and catalogue.journal_id is None
    if not (catalogue.reason is None and (untouched or catalogue.journal_id == mark.journal)):
        needs.append(f"at {found.paths.catalogue} b1's catalogue or the one this upgrade migrated")
    if found.init:
        needs.append("an ordinary start to continue it, not `--init`")
    if not needs:
        if untouched and catalogue.undrained is not None:  # b1 ran on it again
            return _refuse(2, UPGRADE_NEEDS_DRAIN, catalogue.undrained)
        return Verdict(2, CONTINUE_UPGRADE)
    return _refuse(
        2,
        UPGRADE_UNFINISHED,
        f"the mark {found.paths.mark} says an upgrade is unfinished, which needs {' and '.join(needs)}",
        catalogue,
    )


def _row_3(found: Found) -> Verdict | None:
    if found.mark is not None or found.journal is not None:
        return None
    catalogue = found.catalogue
    if catalogue.reason == cls.MISSING:
        text = "no mark, no journal and no catalogue"
        if catalogue.wal_alone:
            text += f", but a `-wal` of the catalogue {found.paths.catalogue}"
        return _refuse(3, NOT_INITIALISED, f"{text}: only `--init` makes the stores, and only where none is")
    if catalogue.reason is None and catalogue.schema_version == B1_SCHEMA:
        if catalogue.undrained is not None:
            return _refuse(3, UPGRADE_NEEDS_DRAIN, catalogue.undrained)
        return Verdict(3, UPGRADE)
    text = f"no mark at {found.paths.mark} beside the catalogue {found.paths.catalogue}"
    if catalogue.schema_version == 1:
        text += ", which is of version 1: b1's version upgrades it first"
    return _refuse(3, MARK_MISSING, text, catalogue)


def _row_4(found: Found) -> Verdict | None:
    if found.journal is not None:
        return None
    return _refuse(4, JOURNAL_MISSING, f"no journal at {found.paths.journal}")


def _row_5(found: Found) -> Verdict | None:
    reading = found.journal
    if isinstance(reading, UnreadableRecord):
        return _refuse(
            5, JOURNAL_UNREADABLE, f"the journal {found.paths.journal} can't be read: {reading.reason} {reading.detail}"
        )
    committed = found.mark.entries if isinstance(found.mark, mark_mod.Mark) else 0
    if reading is None or reading.bad is None or reading.torn_tail(committed):
        return None
    reason = JOURNAL_NEWER if reading.bad.newer else JOURNAL_UNREADABLE
    text = f"the journal {found.paths.journal} at entry {reading.bad.position}: {reading.bad.why}"
    if committed:
        text += f"; the mark counts {committed} entries"
    return _refuse(5, reason, text)


def _row_6(found: Found) -> Verdict | None:
    mark = found.mark
    if mark is None:
        return _refuse(6, MARK_MISSING, f"no mark at {found.paths.mark} beside the journal {found.paths.journal}")
    entries = found.journal.entries  # type: ignore[union-attr]
    if not entries or _init_of(found)["journal"] == mark.journal:  # type: ignore[union-attr]
        return None
    return _refuse(6, MARK_MISSING, f"the mark {found.paths.mark} is not of the journal {found.paths.journal}")


def _row_7(found: Found) -> Verdict | None:
    mark, entries = found.mark, found.journal.entries  # type: ignore[union-attr]
    counted = mark.entries  # type: ignore[union-attr]
    if len(entries) < counted:
        text = f"the mark counts {counted} entries and the journal {found.paths.journal} holds {len(entries)}"
    elif entries[counted - 1].digest != mark.digest:  # type: ignore[union-attr]
        text = (
            f"the mark counts {counted} entries and the journal {found.paths.journal} holds {len(entries)},"
            f" with another digest at entry {counted}"
        )
    else:
        return None
    return _refuse(7, JOURNAL_ROLLED_BACK, text)


def _row_8(found: Found) -> Verdict | None:
    entries, counted = found.journal.entries, found.mark.entries  # type: ignore[union-attr]
    # the one entry that a kill leaves ahead of the mark is an ordinary crash's, and counts
    if len(entries) - counted <= int(found.one_past_counts):
        return None
    return _refuse(
        8, MARK_BEHIND, f"the journal {found.paths.journal} holds {len(entries)} entries and the mark counts {counted}"
    )


def _row_9(found: Found) -> Verdict | None:
    if found.catalogue.reason not in (cls.MISSING, cls.EMPTY):
        return None
    return _refuse(9, CATALOGUE_MISSING, f"no catalogue at {found.paths.catalogue}", found.catalogue)


def _row_10(found: Found) -> Verdict | None:
    if found.catalogue.reason is None:
        return None
    text = f"the catalogue {found.paths.catalogue} can't be used"
    return _refuse(10, CATALOGUE_UNUSABLE, text, found.catalogue)


def _end(found: Found) -> int:
    """The journal's end: its entries, the torn tail left out."""
    return len(found.journal.entries)  # type: ignore[union-attr]


def _row_11(found: Found) -> Verdict | None:
    catalogue, position = found.catalogue, found.catalogue.position
    if catalogue.catalogue_id != _init_of(found)["catalogue"]:
        text = f"the catalogue {found.paths.catalogue} has another id than the journal's"
    elif (
        position is not None
        and 0 < position <= _end(found)
        and found.journal.entries[position - 1].digest != catalogue.digest  # type: ignore[union-attr]
    ):
        text = (
            f"the catalogue {found.paths.catalogue} is at position {position} of a journal that ends at"
            f" {_end(found)}, with another digest there"
        )
    else:
        return None
    return _refuse(11, CATALOGUE_FOREIGN, text)


def _row_12(found: Found) -> Verdict | None:
    position = found.catalogue.position
    if position is None or position <= _end(found):
        return None
    return _refuse(
        12,
        CATALOGUE_AHEAD,
        f"the catalogue {found.paths.catalogue} is at position {position} and the journal ends at {_end(found)}",
    )


def _behind(found: Found, row: int, why: str) -> Verdict:
    position = found.catalogue.position
    at = "holds no position" if position is None else f"is at position {position}"
    return _refuse(
        row,
        CATALOGUE_OLD,
        f"the catalogue {found.paths.catalogue} of version {found.catalogue.schema_version} {at} and the"
        f" journal ends at {_end(found)}: {why}",
    )


def _row_13(found: Found) -> Verdict | None:
    catalogue = found.catalogue
    version, position = catalogue.schema_version, catalogue.position
    if version is None or version < SCHEMA or position is None:
        return _behind(found, 13, "it is of an earlier version")
    if _end(found) - position > 1:
        return _behind(found, 13, "it is more than one entry behind")
    return None


def _row_14(found: Found) -> Verdict | None:
    position = found.catalogue.position
    if position is None or _end(found) - position != 1:
        return None
    if found.catalogue.fits is not True:
        return _behind(found, 14, "the last entry does not apply to it")
    return Verdict(14, APPLY_LAST_ENTRY)


def _row_15(found: Found) -> Verdict | None:
    return Verdict(15, START)


# the table: the order is the rule
ROWS: tuple[Row, ...] = (
    _row_0, _row_1, _row_2, _row_3, _row_4, _row_5, _row_6, _row_7,
    _row_8, _row_9, _row_10, _row_11, _row_12, _row_13, _row_14, _row_15,
)


def _for_init(found: Found, verdict: Verdict) -> Verdict:
    """A.3, past the rows that read the mark's own states: `--init` makes stores where none is, answers
    with the id of finished ones that hold nothing but `init`, in the catalogue's rows too, and refuses
    over any other."""
    catalogue = found.catalogue
    nothing = catalogue.reason == cls.MISSING and not catalogue.wal_alone
    if found.mark is None and found.journal is None and nothing:
        return Verdict(verdict.row, INITIALISE)
    if verdict.action == START and _end(found) == 1 and catalogue.initial:
        return Verdict(verdict.row, KEEP)
    if verdict.reason is not None:  # with all that the row compared
        start_says = f"refuses {verdict.reason}: {verdict.detail.removesuffix(UNCHANGED)}"
    elif verdict.action == UPGRADE:
        start_says = f"upgrades the catalogue {found.paths.catalogue} of version {catalogue.schema_version}"
    else:
        start_says = (
            f"takes them: the journal {found.paths.journal} holds {_end(found)} entries and the catalogue"
            f" {found.paths.catalogue} is at position {catalogue.position}"
        )
    text = f"a store exists, and `--init` makes the stores only where none is; a start {start_says}"
    return replace(_refuse(verdict.row, ALREADY_INITIALISED, text), underneath=verdict.underneath)


def decide(found: Found, rows: tuple[Row, ...] = ROWS) -> Verdict:
    """The verdict of the first row of `rows` that matches `found`. `rows` is for the table's tests."""
    for row in rows:
        verdict = row(found)
        if verdict is not None:
            return _for_init(found, verdict) if found.init and verdict.row >= 3 else verdict
    raise AssertionError("row 15 matches whatever was found")


# --- the actions: one function each ------------------------------------------------------------------


def refuse(verdict: Verdict) -> NoReturn:
    assert verdict.reason is not None
    raise Refused(verdict.reason, verdict.detail, verdict.underneath)


def keep_id(found: Found) -> str:
    """The catalogue id of finished stores; it changes nothing."""
    assert found.catalogue.catalogue_id is not None
    return found.catalogue.catalogue_id


def start(found: Found, fs: Filesystem = REAL) -> journal_mod.Reading:
    """What comes before anything acts on a journal that a ready mark counts: cut its torn tail, sync it
    again and move the mark to its end. Returns the reading of what is then there.

    An `OSError` ends the start: nothing rests on what it left, and the next one reads and judges anew.
    """
    reading, mark = found.journal, found.mark
    assert isinstance(reading, journal_mod.Reading) and isinstance(mark, mark_mod.Mark)
    settled = journal_mod.settle(found.paths.journal, reading, mark.entries, fs)
    moved = mark_mod.Mark(mark_mod.READY, mark.journal, len(settled.entries), settled.entries[-1].digest)
    # also where it says so already: the mark that was read may not be durable yet
    mark_mod.replace(found.paths.mark, moved, fs)
    return settled


def set_position(conn: sqlite3.Connection, position: int, digest: str) -> None:
    """The last entry that the catalogue of `conn` holds, in the caller's transaction, if it has one."""
    conn.execute("UPDATE catalogue_meta SET position = ?, digest = ?", (position, digest))


def apply_entry(conn: sqlite3.Connection, entry: journal_mod.Entry) -> None:
    """All statements of `entry`, the excepted ones too, and the catalogue's new position, in one
    transaction of a connection in autocommit mode."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        for statement in entry.statements:
            conn.execute(statement.sql, statement.params)
        set_position(conn, entry.position, entry.digest)
        conn.execute("COMMIT")
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")


def apply_last_entry(found: Found, conn: sqlite3.Connection, fs: Filesystem = REAL) -> journal_mod.Reading:
    """Row 14: `start`, then the journal's last entry applied to the catalogue of `conn`."""
    reading = start(found, fs)
    apply_entry(conn, reading.entries[-1])
    return reading


@dataclass(frozen=True)
class Actions:
    """The function of each action but the refusal's, which is `refuse`. The stores are made and upgraded
    by the modules that give `initialise`, `begin_again`, `upgrade` and `continue_upgrade`."""

    initialise: Callable[[Found], object]
    begin_again: Callable[[Found], object]
    upgrade: Callable[[Found], object]
    continue_upgrade: Callable[[Found], object]
    apply_last_entry: Callable[[Found], object]
    start: Callable[[Found], object]
    keep: Callable[[Found], object] = keep_id


def perform(found: Found, actions: Actions) -> object:
    """Decide, and call the one function of the action; a refusal raises `Refused`."""
    verdict = decide(found)
    if verdict.action == REFUSE:
        refuse(verdict)
    functions = {
        INITIALISE: actions.initialise,
        BEGIN_AGAIN: actions.begin_again,
        UPGRADE: actions.upgrade,
        CONTINUE_UPGRADE: actions.continue_upgrade,
        APPLY_LAST_ENTRY: actions.apply_last_entry,
        START: actions.start,
        KEEP: actions.keep,
    }
    return functions[verdict.action](found)
