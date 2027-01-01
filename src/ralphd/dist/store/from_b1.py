"""The upgrade of b1's catalogue (B.5): the mark (``upgrading``), the migration, the journal, the
catalogue's position and the mark (``ready``).

The start table gives it for b1's drained catalogue beside no mark and no journal (`upgrade`), and again
while the mark says ``upgrading`` (`continue_upgrade`). The caller holds the controller's locks, as for
every action of the table.

Each step is durable before the next one rests on it, and each can be done again. The migration records
the journal's id in its own transaction. The journal is made whole under a temporary name that carries
that id and only then named: `init`, then one entry that inserts every row of every counted table as the
catalogue has it, credentials void, with the facts that those rows mean. What b1 never recorded, a request
id, a principal or a clock reading, is unknown there (`null`), and nothing is made up for it. A journal
that an earlier try named is taken only where it is, byte for byte, the one that this catalogue gives.
"""

from __future__ import annotations

import os
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ralphd.dist.protocol import codec
from ralphd.dist.protocol.counted import EXCEPTIONS
from ralphd.dist.protocol.durable import REAL, Filesystem
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import classify as cls
from ralphd.dist.store import initialise, startup, upgrading
from ralphd.dist.store import journal as journal_mod
from ralphd.dist.store import mark as mark_mod

# the counted tables of schema 3 that hold rows, each after those its rows refer to. The one row of
# `catalogue_meta` is there already in a new catalogue: it is updated
TABLES: tuple[str, ...] = (
    "jobs", "runs", "nodes", "assignments", "queue", "command_bindings", "completion_pending", "verdicts",
    "holds", "stop", "run_summaries", "node_keys", "api_tokens", "enrolment_tokens", "request_bindings",
    "audit_log", "outages", "outage_epochs", "intents", "restrictions", "orphans", "hold_resolutions",
)
_META = ("generation", "first_admin_generation", "upgraded_generation")


@dataclass(frozen=True)
class _Making:
    migrations: Any
    now: Callable[[], int]  # the controller's time, for the journal's entries
    fs: Filesystem
    connect: store.Connect


def upgrade(
    found: startup.Found,
    *,
    migrations: Any,
    now: Callable[[], int],
    fs: Filesystem = REAL,
    connect: store.Connect = sqlite3.connect,
) -> None:
    """Upgrade b1's catalogue. An `OSError`, or a failure of SQLite or of the migration, leaves what
    `continue_upgrade` finishes at the next start, or b1's stores where the mark was not written."""
    mark = mark_mod.Mark(mark_mod.UPGRADING, uuid.uuid4().hex)
    _finish(found.paths, mark, None, _Making(migrations, now, fs, connect))


def continue_upgrade(
    found: startup.Found,
    *,
    migrations: Any,
    now: Callable[[], int],
    fs: Filesystem = REAL,
    connect: store.Connect = sqlite3.connect,
) -> None:
    """Finish the upgrade that the mark says is unfinished, with its journal id. `startup.Refused`, with
    nothing changed, where the journal that is there is not the one of this catalogue."""
    mark, reading = found.mark, found.journal
    assert isinstance(mark, mark_mod.Mark)
    assert reading is None or isinstance(reading, journal_mod.Reading)
    making = _Making(migrations, now, fs, connect)
    if reading is not None:
        _check_repeats(found.paths, mark, reading, making)
    _finish(found.paths, mark, reading, making)


def _finish(paths: startup.Paths, mark: mark_mod.Mark, reading: journal_mod.Reading | None, making: _Making) -> None:
    fs = making.fs
    # an ordinary start makes them where they are missing, which also makes durable what an earlier try made
    initialise.make_directories(os.path.dirname(paths.journal), os.path.dirname(paths.mark), fs=fs)
    # also where the mark says so already: the one that was read may not be durable yet
    initialise.write_mark(paths, mark, fs)
    if reading is not None:  # its name, too, may not be
        reading = journal_mod.settle(paths.journal, reading, 0, fs)
    conn = store.open_connection(paths.catalogue, connect=making.connect)
    try:
        _migrate(conn, mark.journal, making)
        if reading is None:
            reading = _write_journal(conn, paths, mark, making)
        last = reading.entries[-1]
        startup.set_position(conn, last.position, last.digest)
    finally:
        conn.close()
    mark_mod.replace(paths.mark, mark_mod.Mark(mark_mod.READY, mark.journal, last.position, last.digest), fs)


def _migrate(conn: sqlite3.Connection, journal_id: str, making: _Making) -> None:
    """The migrations that are still to run, the last one's transaction recording the journal's id."""

    def record(conn: sqlite3.Connection) -> None:
        conn.execute("UPDATE catalogue_meta SET journal_id = ?", (journal_id,))

    store.migrate(conn, making.migrations, check=upgrading.check_migrated, record=record)


def _temporary(paths: startup.Paths, mark: mark_mod.Mark) -> str:
    return os.path.join(os.path.dirname(paths.journal), f".journal-upgrade.{mark.journal}.tmp")


def _write_journal(
    conn: sqlite3.Connection, paths: startup.Paths, mark: mark_mod.Mark, making: _Making
) -> journal_mod.Reading:
    """The journal of the migrated catalogue of `conn`, written whole, synced and only then named."""
    statements, facts = entry_of(conn)
    init = [journal_mod.init_fact(mark.journal, store.catalogue_id(conn))]
    first, first_line = journal_mod.encode(1, None, making.now(), (), init)
    second, second_line = journal_mod.encode(2, first.digest, making.now(), statements, facts)
    temporary = _temporary(paths, mark)
    initialise.remove(making.fs, temporary)  # of an earlier try
    journal_mod.make(paths.journal, temporary, first_line + second_line, making.fs)
    return journal_mod.Reading((first, second), len(first_line) + len(second_line))


def _check_repeats(
    paths: startup.Paths, mark: mark_mod.Mark, reading: journal_mod.Reading, making: _Making
) -> None:
    """Refuse a journal that does not repeat this catalogue, on a private copy of it: one of b1's put back
    over the migrated one need not hold what the journal was made from."""
    first, second = reading.entries
    try:
        with cls.private_copy(paths.catalogue, fs=making.fs) as copy:
            conn = store.open_connection(copy, connect=making.connect)
            try:
                _migrate(conn, mark.journal, making)
                statements, facts = entry_of(conn)
                given, _ = journal_mod.encode(2, first.digest, second.clock, statements, facts)
                same = given.digest == second.digest and first.facts[0]["catalogue"] == store.catalogue_id(conn)
            finally:
                conn.close()
    except cls._Refused as refused:
        raise startup.Refused(
            startup.UPGRADE_UNFINISHED,
            f"the catalogue {paths.catalogue} can't be copied to compare it with the journal: {refused.reason}:"
            f" {refused.detail}{startup.UNCHANGED}",
        ) from None
    if not same:
        raise startup.Refused(
            startup.UPGRADE_UNFINISHED,
            f"the journal {paths.journal} was made from another catalogue than the one at {paths.catalogue}:"
            f" the upgrade needs that one{startup.UNCHANGED}",
        )


# --- the one entry with every row ---------------------------------------------------------------------


def entry_of(conn: sqlite3.Connection) -> tuple[list[journal_mod.Statement], list[dict[str, Any]]]:
    """The statements that put every row of every counted table of the schema 3 catalogue of `conn` into a
    new one, credentials void, and the facts that those rows mean."""
    meta = conn.execute(f"SELECT {', '.join(_META)} FROM catalogue_meta WHERE id = 1").fetchone()
    assignments = ", ".join(f"{name} = ?" for name in _META)
    statements = [journal_mod.Statement(f"UPDATE catalogue_meta SET {assignments} WHERE id = 1", tuple(meta))]
    for table in TABLES:
        assert table not in EXCEPTIONS.tables
        statements += _inserts(conn, table)
    return statements, _facts(conn)


def _inserts(conn: sqlite3.Connection, table: str) -> list[journal_mod.Statement]:
    """One insert for each row of `table`, its rowid written out where the table has one (P.2.4)."""
    info = conn.execute(f"PRAGMA table_info({table})").fetchall()  # cid, name, type, notnull, default, pk
    columns = [row[1] for row in info]
    keys = [row[1] for row in sorted(info, key=lambda row: row[5]) if row[5]]
    [without_rowid] = [row[4] for row in conn.execute(f"PRAGMA table_list({table})") if row[0] == "main"]
    alias = len(keys) == 1 and any(row[1] == keys[0] and row[2] == "INTEGER" for row in info)
    if without_rowid:
        order = keys
    else:
        order = ["rowid"]
        if not alias:
            columns = ["rowid", *columns]
    sql = f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})"
    rows = conn.execute(f"SELECT {', '.join(columns)} FROM {table} ORDER BY {', '.join(order)}").fetchall()
    return [journal_mod.Statement(sql, tuple(_void(table, dict(zip(columns, row, strict=True))))) for row in rows]


def _void(table: str, row: dict[str, Any]) -> list[Any]:
    """The values of `row` as the journal holds them: no credential's hash (P.2.5). A void token is closed."""
    if table in ("api_tokens", "enrolment_tokens"):
        row["token_sha256"], row["void"] = None, 1
        if row.get("state") == "open":
            row["state"] = "closed"
    return list(row.values())


def _facts(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """The facts of the rows: every registration with its keys, every reservation, acceptance and verdict,
    every command with its answer, and every hold."""
    facts = _node_facts(conn)
    catalogue_id = store.catalogue_id(conn)
    accepted = []
    for assignment, run, epoch, job, node, installation, issued, payload, payload_sha256, delivery in conn.execute(
        "SELECT assignment_id, run_id, epoch, job_id, node, installation, issue_generation, payload,"
        " payload_sha256, delivery FROM assignments ORDER BY run_id, epoch"
    ):
        facts.append({
            "fact": "reserve", "assignment": assignment, "job": job, "run": run, "epoch": epoch, "owner": node,
            "installation": installation, "payload": payload.decode("utf-8"), "payload_sha256": payload_sha256,
            "catalogue": catalogue_id, "generation": issued, "request": None, "principal": None,
        })
        if delivery == "accepted":
            accepted.append({"fact": "accept", "assignment": assignment, "run": run, "epoch": epoch})
    facts += accepted
    for run, epoch, outcome, cause, clock, completion in conn.execute(
        "SELECT run_id, epoch, outcome, cause, clock, tuple_json FROM verdicts ORDER BY run_id, epoch"
    ):
        fact = {"fact": "verdict", "run": run, "epoch": epoch, "outcome": outcome, "cause": cause, "clock": clock}
        if completion is not None:
            fact["tuple"] = codec.decode(completion)
        facts.append(fact)
    answers = []
    for command, run, epoch, kind, assignment, arguments, principal, answer in conn.execute(
        "SELECT command_id, run_id, epoch, kind, assignment_id, arguments, principal, answer"
        " FROM command_bindings ORDER BY rowid"
    ):
        facts.append({
            "fact": "command", "command": command, "run": run, "epoch": epoch, "kind": kind,
            "assignment": assignment, "arguments": arguments, "principal": principal,
        })
        if answer is not None:
            answers.append({
                "fact": "command_answer", "command": command, "run": run, "epoch": epoch,
                "answer": codec.decode(answer),
            })
    facts += answers
    # b1's drain check refuses a held run; the entry still says every hold there is
    for run, cause, installation, evidence in conn.execute(
        "SELECT run_id, cause, installation, evidence FROM holds ORDER BY rowid"
    ):
        epochs = [row[0] for row in conn.execute(
            "SELECT epoch FROM assignments WHERE run_id = ? ORDER BY epoch", (run,))]
        facts.append({
            "fact": "hold", "run": run, "cause": cause, "installation": installation, "evidence": evidence,
            "epochs": epochs,
        })
    return facts


def _node_facts(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """For each registration its dead keys, then what stands: its current key, or the revoked one, which is
    the last it was given, or that it has none."""
    facts = []
    nodes = conn.execute("SELECT name, installation, revoked_generation FROM nodes ORDER BY rowid").fetchall()
    for name, installation, revoked in nodes:
        keys = conn.execute(
            "SELECT public_key, current FROM node_keys WHERE installation = ? ORDER BY rowid", (installation,)
        ).fetchall()
        standing = next((at for at, (_, current) in enumerate(keys) if current), None)
        if standing is None and revoked is not None and keys:
            standing = len(keys) - 1
        said = [(key, "dead") for at, (key, _) in enumerate(keys) if at != standing]
        said.append((None if standing is None else keys[standing][0], "registered" if revoked is None else "revoked"))
        facts += [
            {"fact": "node", "installation": installation, "name": name, "public_key": key, "state": state}
            for key, state in said
        ]
    return facts
