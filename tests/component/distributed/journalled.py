"""The journal and the mark of the tests' catalogues (PRD B.6): what `--init` would have made beside a
catalogue that a test made itself, and what a ledger that a test composes keeps. And the grants: the right to
launch, for a worker whose launches a test composes with no controller that gives it.

Their directories are `directories(catalogue)`, which a test's configuration names too, so that a
ledger composed by hand and the product's start over the same catalogue keep one journal.
"""

from __future__ import annotations

import contextlib
import dataclasses
import os
import re
import sqlite3
import uuid

from ralphd.dist.controller import facts as said_facts
from ralphd.dist.protocol import codec
from ralphd.dist.protocol.clock import ControllerTime, SystemClock
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import from_b1, journal, mark, startup


def directories(catalogue: str | os.PathLike[str]) -> dict[str, str]:
    """The `journal_dir` and the `marks_dir` of the configuration of a controller over `catalogue`: beside the
    catalogue's directory, since the mark lies outside it."""
    path = os.path.realpath(os.fspath(catalogue))
    beside = f"{os.path.dirname(path)}.stores-{os.path.basename(path)}"
    return {"journal_dir": os.path.join(beside, "journal"), "marks_dir": os.path.join(beside, "marks")}


# the journals that the tests made themselves. One that the product made is never caught up: what its
# catalogue holds beyond it is a failure of the product's, which the check at a test's end reports
_MADE: set[str] = set()


def _position(conn: sqlite3.Connection) -> tuple[str, int | None]:
    return conn.execute("SELECT catalogue_id, position FROM catalogue_meta WHERE id = 1").fetchone()


def ensure(catalogue: str | os.PathLike[str], conn: sqlite3.Connection | None = None) -> tuple[str, str]:
    """Make the journal and the mark of `catalogue` where it has neither, and apply the entry a kill left it
    without; the paths of the journal and of the mark. `conn` is an open writing connection, if the
    caller has one that no statement is barred on."""
    where = directories(catalogue)
    journal_path, mark_path = journal.path_in(where["journal_dir"]), mark.path_in(where["marks_dir"])
    made = os.path.exists(journal_path)
    if made and os.path.exists(mark_path):
        return journal_path, mark_path
    own = conn is None
    conn = sqlite3.connect(os.fspath(catalogue), isolation_level=None) if own else conn
    try:
        catalogue_id, _ = _position(conn)
        for directory in where.values():
            os.makedirs(directory, mode=0o700, exist_ok=True)
        journal_id = uuid.uuid4().hex
        _MADE.add(journal_id)
        entry, line = journal.encode(1, None, 0, (), [journal.init_fact(journal_id, catalogue_id)])
        journal.make(journal_path, f"{journal_path}.tmp", line)
        startup.set_position(conn, entry.position, entry.digest)
        mark.replace(mark_path, mark.Mark(mark.READY, journal_id, entry.position, entry.digest))
    finally:
        if own:
            conn.close()
    return journal_path, mark_path


def _apply_the_lost_commit(catalogue: str | os.PathLike[str], last: journal.Entry) -> None:
    """Row 14, as a start does it: the catalogue that a process that died left one entry behind takes it."""
    conn = sqlite3.connect(os.fspath(catalogue), isolation_level=None)
    try:
        if _position(conn)[1] == last.position - 1:
            with contextlib.suppress(sqlite3.Error):  # no predecessor of the entry's: the test's to judge
                startup.apply_entry(conn, last)
    finally:
        conn.close()


def records(catalogue: str | os.PathLike[str], conn: sqlite3.Connection | None = None):
    """The `Records` of a ledger over `catalogue`, as a start would give it."""
    from ralphd.dist.controller.ledger import Records

    journal_path, mark_path = ensure(catalogue, conn)
    catch_up(catalogue, conn)
    found = journal.read(journal_path)
    _apply_the_lost_commit(catalogue, found.entries[-1])
    writer = journal.Writer(journal_path, found)
    time = ControllerTime(SystemClock(), found.entries[-1].clock)
    return Records(writer, found.entries[0].facts[0]["journal"], mark_path, time)


def replant(catalogue: str | os.PathLike[str], *statements: tuple[str, tuple]) -> None:
    """Change rows as no journalled change could, an acceptance taken back for one: the journal and the
    mark are removed, so that the next ledger over `catalogue` starts them anew from the rows it then has."""
    with contextlib.closing(sqlite3.connect(os.fspath(catalogue))) as conn, conn:
        for sql, params in statements:
            conn.execute(sql, params)
    where = directories(catalogue)
    for path in (journal.path_in(where["journal_dir"]), mark.path_in(where["marks_dir"])):
        os.unlink(path)


def plant(catalogue: str | os.PathLike[str], *statements: tuple[str, tuple]) -> None:
    """Change rows of `catalogue`, whose controller is stopped, in one journalled change that says their facts:
    what an earlier version left, beside what the controller wrote."""
    from ralphd.dist.controller.ledger import Decision, Ledger, Write

    conn = store.open_connection(os.fspath(catalogue))
    kept = records(catalogue, conn)
    try:
        ledger = Ledger(conn, records=kept)
        ledger.transition(lambda view: Decision([Write(sql, params) for sql, params in statements]))
    finally:
        kept.journal.close()
        conn.close()


def opened(records):
    """`records`, a worker's, as its start leaves them once the format mark is judged: what an earlier
    process left is read and made durable. A failure of that is owed, as ever."""
    records._open()
    return records


def launch_grant(launches, *assignments: str) -> None:
    """The right to launch each of `assignments`, in the form that the product's own launch path takes it:
    what its worker holds once the frames of a welcomed link gave it. A test of those frames does not use
    it. Nothing else gives this right to a test, so a change of the launch path is followed here."""
    for assignment in assignments:
        launches.grant(assignment)


DECIDE = "SELECT 'the change is about to be decided'"


def say_decisions() -> None:
    """In a controller that is to die around a change: have each change that the journal is to take say
    `DECIDE` on the ledger's connection, ahead of the entry. The journal and the mark decide a change
    (P.2.2), so a death "before" it comes here, not at the catalogue's `COMMIT`: what dies between the
    two is a crash point's own test."""
    from ralphd.dist.controller.ledger import Ledger

    append = Ledger._journal

    def said(ledger, *args):
        ledger._conn.execute(DECIDE)
        return append(ledger, *args)

    Ledger._journal = said


def at_decision(conn: sqlite3.Connection, sql: str) -> bool:
    """Whether `sql` is where a death "before" the change of the running transaction comes: at its
    `DECIDE`, or at the `COMMIT` of a change that the journal does not take."""
    if sql.startswith("BEGIN"):
        conn.decided = False
    if sql == DECIDE:
        conn.decided = True
        return True
    return sql == "COMMIT" and not getattr(conn, "decided", False)


def init_catalogue(catalogue: str | os.PathLike[str]) -> str:
    """A fresh catalogue at `catalogue` with its journal and mark; its id."""
    path = os.fspath(catalogue)
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    catalogue_id = uuid.uuid4().hex
    store.create_catalogue(path, catalogue_id).close()
    ensure(path)
    return catalogue_id


def catch_up(catalogue: str | os.PathLike[str], conn: sqlite3.Connection | None = None) -> None:
    """Journal the rows that a test planted into a catalogue whose journal still holds `init` alone, in one
    entry of the form the upgrade writes (B.5): every row of every counted table, with its facts. Rows that
    are planted once the journal has grown are the test's to declare."""
    where = directories(catalogue)
    journal_path, mark_path = journal.path_in(where["journal_dir"]), mark.path_in(where["marks_dir"])
    if not all(os.path.isfile(path) for path in (journal_path, mark_path, catalogue)):
        return
    found = journal.read(journal_path)
    if found is None or found.bad is not None or len(found.entries) != 1:
        return
    if found.entries[0].facts[0]["journal"] not in _MADE:
        return
    own = conn is None
    conn = sqlite3.connect(os.fspath(catalogue), isolation_level=None) if own else conn
    try:
        _, position = _position(conn)
        planted = any(conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() for table in from_b1.TABLES)
        if position != 1 or not planted:
            return
        statements, facts = from_b1.entry_of(conn)
        writer = journal.Writer(journal_path, found)
        try:
            entry = writer.append(found.entries[0].clock, statements, facts)
        finally:
            writer.close()
        startup.set_position(conn, entry.position, entry.digest)
        journal_id = found.entries[0].facts[0]["journal"]
        mark.replace(mark_path, mark.Mark(mark.READY, journal_id, entry.position, entry.digest))
    finally:
        if own:
            conn.close()


# the modules whose own transitions are what is judged: they say their facts themselves, or leave them out
JUDGED = frozenset({
    "test_crash_points", "test_dist_journal_entries", "test_dist_writer_facts", "test_dist_replay",
    "test_dist_guards_ledger",
})


def says(catalogue: str, decide):
    """`decide`, a transition that a test plants rows with, saying the facts that the rows it changes mean,
    as the upgrade would say them of a catalogue that holds them (B.5). The product's own writers pass their
    facts themselves and are left as they are."""
    module = getattr(decide, "__module__", "") or ""
    name = module.rpartition(".")[2]
    if not (module.startswith("tests.") or name.startswith("test_")) or name in JUDGED:
        return decide

    def planting(view):
        decision = decide(view)
        if not getattr(decision, "writes", None):
            return decision
        writes, meant = _meant(catalogue, decision.writes)
        return dataclasses.replace(decision, writes=writes, facts=(*decision.facts, *meant))

    return planting


# the number of a new row that SQLite would else choose (P.2.4)
_NUMBERS = {"queue": "position", "command_bindings": "rowid", "request_bindings": "rowid", "node_disconnects": "id"}
_NEXT_AUDIT = "(SELECT COALESCE(MAX(number), 0) + 1 FROM audit_log)"
_META_READ = re.compile(r"\(SELECT [^()]* FROM catalogue_meta\)")
_INSERT = re.compile(r"INSERT (OR \w+ )?INTO (\w+)\s*(?:\(([^)]*)\))?\s*VALUES\s*\(")


def _written_out(copy: sqlite3.Connection, write):
    """`write` with its columns named and the row's number written out, as P.2.4 has every journalled
    statement."""
    sql = write.sql
    if _NEXT_AUDIT in sql:
        [number] = copy.execute(f"SELECT {_NEXT_AUDIT[len('(SELECT '):-1]}").fetchone()
        sql = sql.replace(_NEXT_AUDIT, str(number))
    for read in _META_READ.findall(sql):  # a statement on a counted table reads counted tables only
        [value] = copy.execute(f"SELECT {read[len('(SELECT '):-1]}").fetchone()
        sql = sql.replace(read, str(value))
    if inserted := _INSERT.match(sql):
        either, table, named = inserted.groups()
        columns = (
            [name.strip() for name in named.split(",")] if named is not None
            else [row[1] for row in copy.execute(f"PRAGMA table_info({table})")]
        )
        values = sql[inserted.end():]
        if (chosen := _NUMBERS.get(table)) and chosen not in columns:
            [number] = copy.execute(f"SELECT COALESCE(MAX({chosen}), 0) + 1 FROM {table}").fetchone()
            columns, values = [chosen, *columns], f"{number}, {values}"
        sql = f"INSERT {either or ''}INTO {table} ({', '.join(columns)}) VALUES ({values}"
        return dataclasses.replace(write, sql=sql)
    selected = re.match(r"INSERT INTO (\w+) (SELECT .*)\Z", sql, re.S)
    if selected:  # a row made from another: its values, so that its numbers are written out
        table, select = selected.groups()
        [row] = copy.execute(select, write.params).fetchall()
        columns = [column[1] for column in copy.execute(f"PRAGMA table_info({table})")]
        marks = ", ".join("?" * len(row))
        return dataclasses.replace(
            write, sql=f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({marks})", params=tuple(row)
        )
    return dataclasses.replace(write, sql=sql)


def _meant(catalogue: str, writes) -> tuple[list, list[dict]]:
    """`writes` with their numbers written out, and the facts of the rows that they add or change."""
    source, copy = sqlite3.connect(catalogue), sqlite3.connect(":memory:", isolation_level=None)
    try:
        source.backup(copy)
        before = {codec.canonical_dumps(fact): fact for fact in from_b1.entry_of(copy)[1]}
        written = []
        for write in writes:
            written.append(_written_out(copy, write))
            copy.execute(written[-1].sql, written[-1].params)
        after = {codec.canonical_dumps(fact): fact for fact in from_b1.entry_of(copy)[1]}
        facts = [fact for said, fact in after.items() if said not in before]
        taken = [fact for said, fact in before.items() if said not in after]
        return written, [*_superseding(taken, after.values(), facts), *facts]
    finally:
        source.close()
        copy.close()


# what a fact that the rows no longer bear out is superseded by: the fact of the same row that still holds
_ROW_OF = {"accept": ("reserve", "assignment"), "command_answer": ("command", "command")}


def _superseding(taken: list[dict], standing, said: list[dict]) -> list[dict]:
    """The facts that say of each row that a planted write took something from what it is now: a
    reservation that is no longer accepted, a command with no answer, a hold that has ended."""
    found = []
    for fact in taken:
        if fact["fact"] == "hold":
            found.append(said_facts.hold_end(fact["run"], fact["cause"]))
        elif row := _ROW_OF.get(fact["fact"]):
            name, key = row
            found += [one for one in standing if one["fact"] == name and one[key] == fact[key] and one not in said]
    return found
