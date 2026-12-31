"""The start consistency check (Decision 8, D.3 row 6): every relation the catalogue alone can check.

An ordinary start reads a **private copy** of the quiescent catalogue and its ``-wal``, opened
read-only (see :mod:`ralphd.dist.store.classify`), and refuses ``catalogue_inconsistent`` unless every
relation below holds. The check only reads: the supplied file, its ``-wal`` and its ``-shm`` stay byte
for byte as they were. It finds every violation (up to a bound) rather than the first, each named by its
relation, so the refusal says which one failed.

Relations (:data:`RELATIONS`):

``schema_tables``
    every P.1 table exists.
``types``
    every column holds its declared type and range, and every stored text is valid UTF-8 (the check
    decodes TEXT itself, so bad bytes are this finding, never a driver error); stored JSON (events,
    tuples, command arguments) decodes through the codec, canonical byte for byte.
``references``
    every foreign key resolves; an event, cursor or advertised seq names an assignment's (run, epoch).
``generations``
    no row carries a generation above the catalogue's own; a run is created no earlier than its owner
    job's submission, an assignment is issued no earlier than its run's creation, its job's submission
    and its node's registration, and a hold is no earlier than its run.
``catalogue_id``
    every assignment is stamped with this catalogue's id.
``event_seqs``
    per (run, epoch) the committed seqs are exactly 1..c, each once.
``event_cursors``
    per (run, epoch) the cursor is c (a missing cursor row means c = 0).
``assignment_ids``
    assignment ids are unique, and so is each (run, epoch).
``epoch_sequence``
    a run's epochs are exactly 1..k.
``epoch_after_verdict``
    every epoch below the highest has a committed ``failed`` or ``aborted`` verdict, issued before the
    next epoch's assignment; only the highest may be unsettled.
``payload_digests``
    every job and assignment payload matches its SHA-256.
``completion_pending_tuple``
    each ``completion_pending`` row holds a valid tuple of its own assignment, its columns equal the
    tuple, its final is not below the committed position, and a never-started tuple has no events.
``verdict_tuple``
    the same for a verdict (and equal to the assignment's pending tuple when both exist).
``verdict_history_final``
    a verdict's committed history (count and cursor) equals its final.
``bindings``
    a command binding is on an existing assignment of its own run and epoch, made after that was
    issued, with canonical arguments, and an answer is none or text.
``pins``
    a run's node and installation are its assignments' (a run never moves), its pin is registered,
    and a job's requested node is the run's.
``registrations``
    one name per identity; every assignment's node is registered with its installation; every
    connection attempt, hold installation and pin names a registered installation.
``owners``
    a run's owner is the job of every one of its assignments, that job names the run, and no second
    job names it.
``stop_cause``
    the stop (if any) has evidence and names only stop causes (a comma-separated list).
``hold_cause``
    every hold names a hold cause and has evidence.
``held_run_frozen``
    a hold blocks its run (P.13, P.9): no assignment of a held run is issued, no command bound to it
    and no verdict of it committed, at or after the generation of any of its holds.
``stopped_catalogue_frozen``
    the stop is terminal (P.13): from its generation on the ledger records evidence only, so no job,
    run, node registration, assignment, command binding or verdict carries one at or above it. Holds
    are evidence and may still be raised, each with the ownerless, unpinned run row that a hold of an
    unknown run commits beside itself: such a run without a hold of its own generation is no evidence.

A catalogue is checked by the schema version it stores: a version 2 file against version 2's tables
and types, a1's relations and those :mod:`ralphd.dist.store.relations2` adds.

A version 3 file is checked against version 3's tables and types, the same relations and those of
:mod:`ralphd.dist.store.relations3`. These of the relations above change with it:

``references``
    an outage's covered epoch and a restriction name an assignment's (run, epoch) too; the command
    binding without an assignment is ``queued_abort``'s.
``generations``
    also the generations at which a run ended while queued and an installation was removed; a run
    whose hold was resolved may be older than its job.
``completion_pending_tuple``, ``verdict_tuple``
    the ``uncertain`` form is valid, with outcome ``failed`` and a final that may be below the committed
    position; it is the form of a verdict exactly with the cause ``indeterminate``. A verdict may have
    no tuple, and is then of its assignment's run and epoch.
``verdict_history_final``
    not for the ``uncertain`` form, nor for a final position that is not known.
``pins``, ``registrations``, ``node_keys``
    a machine is its installation: several may have had one name.
``held_run_frozen``
    an abort may be bound under a hold, and a verdict committed by P.10's rules 1 to 4; by rule 3 only
    with an abort's intent, its answer ``aborted`` and the tuple of an epoch that never started.

``classify_with_consistency`` runs :func:`classify_copy` and then this check on one private copy, in
that order, so ``catalogue_inconsistent`` is only ever the answer for a file every earlier row passed.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ralphd.dist.protocol import codec
from ralphd.dist.protocol.causes import HOLD_CAUSES, STOP_CAUSES
from ralphd.dist.protocol.durable import REAL, Filesystem
from ralphd.dist.protocol.frames import TUPLE_FIELDS, tuple_form_cause
from ralphd.dist.store import classify as cls
from ralphd.dist.store import relations2, relations3, schema2, schema3
from ralphd.dist.store.catalogue import MIGRATIONS, V1_TABLES, Migration

INCONSISTENT = "catalogue_inconsistent"

# the start refusal this module raises (the docs check names it)
REFUSAL_REASONS: tuple[str, ...] = (INCONSISTENT,)

RELATIONS: tuple[str, ...] = (
    "schema_tables",
    "types",
    "references",
    "generations",
    "catalogue_id",
    "event_seqs",
    "event_cursors",
    "assignment_ids",
    "epoch_sequence",
    "epoch_after_verdict",
    "payload_digests",
    "completion_pending_tuple",
    "verdict_tuple",
    "verdict_history_final",
    "bindings",
    "pins",
    "registrations",
    "owners",
    "stop_cause",
    "hold_cause",
    "held_run_frozen",
    "stopped_catalogue_frozen",
)

MAX_FINDINGS = 100
_EXIT_FAIL = ("failed", "aborted")


@dataclass(frozen=True)
class Finding:
    """One violated relation and what violated it."""

    relation: str
    detail: str

    def __str__(self) -> str:
        return f"{self.relation}: {self.detail}"


# column -> (python type, nullable, minimum for an integer). Every column of every table.
_S, _I, _B = str, int, bytes
_TYPES: Mapping[str, Mapping[str, tuple[type, bool, int]]] = {
    "catalogue_meta": {
        "id": (_I, False, 1),
        "catalogue_id": (_S, False, 0),
        "schema_version": (_I, False, 0),
        "generation": (_I, False, 0),
    },
    "jobs": {
        "job_id": (_S, False, 0),
        "payload": (_B, False, 0),
        "payload_sha256": (_S, False, 0),
        "node": (_S, True, 0),
        "run_id": (_S, False, 0),
        "submitted_generation": (_I, False, 1),
    },
    "runs": {
        "run_id": (_S, False, 0),
        "owner_job": (_S, True, 0),
        "node": (_S, True, 0),
        "installation": (_S, True, 0),
        "created_generation": (_I, False, 1),
    },
    "queue": {"position": (_I, False, 1), "job_id": (_S, False, 0), "node": (_S, True, 0)},
    "nodes": {"name": (_S, False, 0), "installation": (_S, False, 0), "registered_generation": (_I, False, 1)},
    "assignments": {
        "assignment_id": (_S, False, 0),
        "run_id": (_S, False, 0),
        "job_id": (_S, False, 0),
        "epoch": (_I, False, 1),
        "node": (_S, False, 0),
        "installation": (_S, False, 0),
        "catalogue_id": (_S, False, 0),
        "issue_generation": (_I, False, 1),
        "payload": (_B, False, 0),
        "payload_sha256": (_S, False, 0),
        "delivery": (_S, False, 0),
    },
    "command_bindings": {
        "command_id": (_S, False, 0),
        "run_id": (_S, False, 0),
        "epoch": (_I, False, 1),
        "assignment_id": (_S, False, 0),
        "kind": (_S, False, 0),
        "arguments": (_S, False, 0),
        "bound_generation": (_I, False, 1),
        "answer": (_S, True, 0),
    },
    "events": {"run_id": (_S, False, 0), "epoch": (_I, False, 1), "seq": (_I, False, 1), "content": (_S, False, 0)},
    "event_cursors": {"run_id": (_S, False, 0), "epoch": (_I, False, 1), "cursor": (_I, False, 0)},
    "advertised_seqs": {"run_id": (_S, False, 0), "epoch": (_I, False, 1), "seq": (_I, False, 1)},
    "completion_pending": {
        "assignment_id": (_S, False, 0),
        "run_id": (_S, False, 0),
        "epoch": (_I, False, 1),
        "outcome": (_S, False, 0),
        "evidence": (_S, True, 0),
        "final_position": (_I, False, 0),
        "tuple_json": (_S, False, 0),
    },
    "verdicts": {
        "run_id": (_S, False, 0),
        "epoch": (_I, False, 1),
        "assignment_id": (_S, False, 0),
        "outcome": (_S, False, 0),
        "tuple_json": (_S, False, 0),
        "final_position": (_I, False, 0),
        "committed_generation": (_I, False, 1),
    },
    "holds": {
        "run_id": (_S, False, 0),
        "cause": (_S, False, 0),
        "installation": (_S, True, 0),
        "evidence": (_S, False, 0),
        "generation": (_I, False, 1),
    },
    "stop": {"id": (_I, False, 1), "cause": (_S, False, 0), "evidence": (_S, False, 0), "generation": (_I, False, 1)},
    "connection_attempts": {"installation": (_S, False, 0), "attempt": (_I, False, 1)},
    "run_summaries": {"run_id": (_S, False, 0), "summary": (_S, False, 0)},
    "node_disconnects": {
        "id": (_I, False, 1),
        "node": (_S, False, 0),
        "link": (_I, False, 1),
        "cause": (_S, False, 0),
        "at": (_S, False, 0),
    },
}
assert set(_TYPES) == set(V1_TABLES)
_TYPES_2: Mapping[str, Mapping[str, tuple[type, bool, int]]] = {
    **{table: {**columns, **schema2.ADDED_TYPES.get(table, {})} for table, columns in _TYPES.items()},
    **schema2.TYPES,
}
_TYPES_3: Mapping[str, Mapping[str, tuple[type, bool, int]]] = {
    **{table: {**columns, **schema3.CHANGED_TYPES.get(table, {})} for table, columns in _TYPES_2.items()},
    **schema3.TYPES,
}
# the tables and types that a file of each stored version is checked against
_SCHEMAS: Mapping[int, tuple[tuple[str, ...], Mapping[str, Mapping[str, tuple[type, bool, int]]]]] = {
    1: (V1_TABLES, _TYPES),
    2: ((*V1_TABLES, *schema2.TABLES), _TYPES_2),
    3: ((*V1_TABLES, *schema2.TABLES, *schema3.TABLES), _TYPES_3),
}

# the tables whose rows carry a generation (column name), checked against the catalogue's own
_GENERATIONS: Mapping[str, str] = {
    "jobs": "submitted_generation",
    "runs": "created_generation",
    "nodes": "registered_generation",
    "assignments": "issue_generation",
    "command_bindings": "bound_generation",
    "verdicts": "committed_generation",
    "holds": "generation",
    "stop": "generation",
}


class _Findings:
    def __init__(self) -> None:
        self.items: list[Finding] = []
        self.dropped = 0

    def add(self, relation: str, detail: str) -> None:
        assert relation in (*RELATIONS, *relations2.RELATIONS, *relations3.RELATIONS), relation
        if len(self.items) >= MAX_FINDINGS:
            self.dropped += 1
            return
        self.items.append(Finding(relation, detail))


class _BadText(bytes):
    """A stored TEXT value that is not valid UTF-8: a ``types`` finding, never a driver error."""


def _text(raw: bytes) -> str | _BadText:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return _BadText(raw)


def _rows(conn: sqlite3.Connection, table: str) -> list[dict[str, Any]]:
    cursor = conn.execute(f"SELECT * FROM {table}")  # noqa: S608 - the table names are this module's constants
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


def _check_types(
    table: str, rows: Sequence[Mapping[str, Any]], out: _Findings, types: Mapping[str, tuple[type, bool, int]]
) -> None:
    for column, (kind, nullable, minimum) in types.items():
        for row in rows:
            value = row[column]
            if isinstance(value, _BadText):
                out.add("types", f"{table}.{column} is not valid UTF-8 text in {_ident(table, row)}")
            elif value is None:
                if not nullable:
                    out.add("types", f"{table}.{column} is null in {_ident(table, row)}")
            elif type(value) is not kind:
                out.add("types", f"{table}.{column} is {type(value).__name__}, not {kind.__name__}, in {_ident(table, row)}")
            elif kind is int and value < minimum:
                out.add("types", f"{table}.{column} is {value}, below {minimum}, in {_ident(table, row)}")
            elif kind is int and value >= codec.INT_LIMIT:
                out.add("types", f"{table}.{column} is {value}, not below 2^53, in {_ident(table, row)}")


def _ident(table: str, row: Mapping[str, Any]) -> str:
    for key in ("assignment_id", "command_id", "job_id", "run_id", "name", "installation", "id"):
        if key in row:
            extra = f"/{row['epoch']}" if row.get("epoch") is not None else ""
            return f"{table}[{row[key]}{extra}]"
    return table


def _canonical_json(text: str) -> Any:
    return codec.decode_canonical(text.encode("utf-8"))


def _tuple_of(table: str, row: Mapping[str, Any], out: _Findings) -> dict[str, Any] | None:
    """The row's tuple decoded and typed, or ``None`` after a finding (a ``types`` one for bad JSON)."""
    ident = _ident(table, row)
    try:
        value = _canonical_json(row["tuple_json"])
    except (codec.CodecError, UnicodeEncodeError) as exc:
        out.add("types", f"{ident} tuple is not canonical JSON: {exc}")
        return None
    if not isinstance(value, dict) or set(value) != set(TUPLE_FIELDS):
        out.add("types", f"{ident} tuple does not have exactly the fields {sorted(TUPLE_FIELDS)}")
        return None
    try:
        return codec.decode_object(value, TUPLE_FIELDS)
    except codec.CodecError as exc:
        out.add("types", f"{ident} tuple field invalid: {exc}")
        return None


def _check_tuple(
    table: str,
    relation: str,
    row: Mapping[str, Any],
    tup: Mapping[str, Any],
    assignment: Mapping[str, Any] | None,
    committed: int,
    uncertain: bool,
    out: _Findings,
) -> None:
    """`uncertain`: the tuple is schema 3's form that does not wait for the history."""
    ident = _ident(table, row)
    if assignment is None:
        out.add(relation, f"{ident} names assignment {row['assignment_id']}, which does not exist")
        return
    if (row["run_id"], row["epoch"]) != (assignment["run_id"], assignment["epoch"]):
        out.add(relation, f"{ident} is not the run and epoch of its assignment")
    if tup["assignment"] != row["assignment_id"] or tup["epoch"] != row["epoch"] or tup["epoch"] != assignment["epoch"]:
        out.add(relation, f"{ident} tuple names another assignment or epoch")
    cause = tuple_form_cause(tup)
    if cause is not None and not (uncertain and tup["outcome"] == "failed"):
        out.add(relation, f"{ident} tuple is not a valid completion tuple ({cause})")
    if row["outcome"] != tup["outcome"]:
        out.add(relation, f"{ident} outcome differs from its tuple's")
    if "evidence" in row and row["evidence"] != tup["evidence"]:
        out.add(relation, f"{ident} evidence differs from its tuple's")
    if row["final_position"] != tup["final"]:
        out.add(relation, f"{ident} final differs from its tuple's")
    if committed > row["final_position"] and not uncertain:
        out.add(relation, f"{ident} final {row['final_position']} is below the committed position {committed}")
    if tup["evidence"] in ("cancelled", "refused") and (committed or tup["final"]):
        out.add(relation, f"{ident} is a never-started tuple with committed events or a final above 0")


def check_consistency(conn: sqlite3.Connection) -> list[Finding]:
    """Every violated relation in the catalogue ``conn`` reads (read only), in a stable order.

    TEXT is read as bytes and decoded here for the duration of the check (the connection's own
    ``text_factory`` is restored after), so a value that is not UTF-8 is a ``types`` finding.
    """
    previous = conn.text_factory
    conn.text_factory = _text
    try:
        return _check(conn)
    finally:
        conn.text_factory = previous


def _stored_version(conn: sqlite3.Connection) -> int:
    """The version whose tables the file is checked against: 2 or 3 when it says so, else 1."""
    try:
        row = conn.execute("SELECT schema_version FROM catalogue_meta WHERE id = 1").fetchone()
    except sqlite3.OperationalError:  # no such table or column: version 1's check names what is missing
        return 1
    return row[0] if row is not None and row[0] in (2, 3) else 1


def _check(conn: sqlite3.Connection) -> list[Finding]:
    out = _Findings()
    version = _stored_version(conn)
    tables, types = _SCHEMAS[version]
    existing = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    missing = [t for t in tables if t not in existing]
    if missing:
        out.add("schema_tables", f"missing tables {missing}")
        return out.items
    data = {table: _rows(conn, table) for table in tables}
    for table, rows in data.items():
        columns = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]  # noqa: S608 - this module's constants
        absent = [c for c in types[table] if c not in columns]
        if absent:
            out.add("types", f"{table} has no column {', '.join(absent)}")
            continue
        _check_types(table, rows, out, types[table])
    meta_rows = data["catalogue_meta"]
    if out.items or len(meta_rows) != 1:
        return out.items  # the later relations compare values; a mistyped one cannot be compared
    cid, top = meta_rows[0]["catalogue_id"], meta_rows[0]["generation"]

    _check_references(conn, data, out)
    generations, marks = _GENERATIONS, {}
    if version >= 2:
        generations, marks = {**_GENERATIONS, **schema2.GENERATIONS}, schema2.MARKS
    if version == 3:
        generations = {**generations, **relations3.GENERATIONS}
        marks = {table: (*marks.get(table, ()), *relations3.MARKS.get(table, ())) for table in {*marks, *relations3.MARKS}}
    _check_generations(data, top, out, generations)
    for table, columns in marks.items():
        for column in columns:
            _check_generations(data, top, out, {table: column})
    # a registration is found by the name that schema 3 lets several installations have over time
    by = "installation" if version == 3 else "name"
    nodes = {r[by]: r for r in data["nodes"]}
    _check_registrations(data, out)
    jobs = {r["job_id"]: r for r in data["jobs"]}
    runs = {r["run_id"]: r for r in data["runs"]}
    by_run: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_id: dict[str, dict[str, Any]] = {}
    for a in data["assignments"]:
        by_run[a["run_id"]].append(a)
        by_id.setdefault(a["assignment_id"], a)
    _check_assignments(data, cid, nodes, by, jobs, runs, by_run, out)
    counts = _check_events(data, by_run, out)
    _check_epochs(data, by_run, out)
    _check_completions(data, by_id, counts, version, out)
    _check_owners_and_pins(data, nodes, by, jobs, runs, by_run, out)
    _check_bindings(data, by_id, out)
    _check_causes(data, out)
    _check_frozen(data, runs, relations3.permitted_under_a_hold(data) if version == 3 else None, out)
    if version >= 2:
        for relation, detail in relations2.check(data, by_installation=version == 3):
            out.add(relation, detail)
    if version == 3:
        for relation, detail in relations3.check(data):
            out.add(relation, detail)
    return out.items


def _check_references(conn: sqlite3.Connection, data: Mapping[str, list[dict[str, Any]]], out: _Findings) -> None:
    try:
        violations = conn.execute("PRAGMA foreign_key_check").fetchall()
    except sqlite3.OperationalError as exc:  # a parent key that is not unique cannot be matched at all
        out.add("references", f"the foreign keys cannot be checked: {exc}")
        violations = []
    for table, rowid, parent, _fk in violations:
        out.add("references", f"{table} row {rowid} names a missing {parent}")
    keys = {(a["run_id"], a["epoch"]) for a in data["assignments"]}
    for table in ("events", "event_cursors", "advertised_seqs", "outage_epochs", "restrictions"):
        if table not in data:  # schema 3's
            continue
        for key in sorted({(r["run_id"], r["epoch"]) for r in data[table]} - keys):
            out.add("references", f"{table} for run {key[0]} epoch {key[1]} has no assignment")
    ids = {a["assignment_id"] for a in data["assignments"]}
    for table in ("completion_pending", "verdicts", "command_bindings"):
        for r in data[table]:
            # schema 3's one binding without an assignment is judged by `queued_abort`
            if r["assignment_id"] is not None and r["assignment_id"] not in ids:
                out.add("references", f"{_ident(table, r)} names a missing assignment {r['assignment_id']}")


def _check_generations(
    data: Mapping[str, list[dict[str, Any]]], top: int, out: _Findings, generations: Mapping[str, str]
) -> None:
    for table, column in generations.items():
        for r in data[table]:
            if r[column] is not None and r[column] > top:
                out.add("generations", f"{_ident(table, r)} {column} {r[column]} is above the catalogue's {top}")


def _check_registrations(data: Mapping[str, list[dict[str, Any]]], out: _Findings) -> None:
    for installation, n in Counter(r["installation"] for r in data["nodes"]).items():
        if n > 1:
            out.add("registrations", f"installation {installation} is registered under {n} names")
    known = {r["installation"] for r in data["nodes"]}
    for r in data["connection_attempts"]:
        if r["installation"] not in known:
            out.add("registrations", f"a connection attempt of unregistered installation {r['installation']}")
    for r in data["holds"]:
        if r["installation"] is not None and r["installation"] not in known:
            out.add("registrations", f"{_ident('holds', r)} names unregistered installation {r['installation']}")


def _check_assignments(
    data: Mapping[str, list[dict[str, Any]]],
    cid: str,
    nodes: Mapping[str, Any],
    by: str,
    jobs: Mapping[str, Any],
    runs: Mapping[str, Any],
    by_run: Mapping[str, list[dict[str, Any]]],
    out: _Findings,
) -> None:
    for aid, n in Counter(a["assignment_id"] for a in data["assignments"]).items():
        if n > 1:
            out.add("assignment_ids", f"assignment id {aid} appears {n} times")
    for key, n in Counter((a["run_id"], a["epoch"]) for a in data["assignments"]).items():
        if n > 1:
            out.add("assignment_ids", f"run {key[0]} epoch {key[1]} has {n} assignments")
    for a in data["assignments"]:
        ident = _ident("assignments", a)
        if a["catalogue_id"] != cid:
            out.add("catalogue_id", f"{ident} is stamped with catalogue {a['catalogue_id']}")
        if hashlib.sha256(a["payload"]).hexdigest() != a["payload_sha256"]:
            out.add("payload_digests", f"{ident} payload does not match its digest")
        node = nodes.get(a["installation" if by == "installation" else "node"])
        if node is None:
            out.add("registrations", f"{ident} is on unregistered node {a['node']}")
        elif (node["name"], node["installation"]) != (a["node"], a["installation"]):
            out.add("registrations", f"{ident} installation is not node {a['node']}'s registered one")
        elif node["registered_generation"] > a["issue_generation"]:
            out.add("registrations", f"{ident} was issued before its node was registered")
        job = jobs.get(a["job_id"])
        if job is not None and job["submitted_generation"] > a["issue_generation"]:
            out.add("generations", f"{ident} was issued before its job was submitted")
        run = runs.get(a["run_id"])
        if run is not None and run["created_generation"] > a["issue_generation"]:
            out.add("generations", f"{ident} was issued before its run was created")
    # schema 3: an id whose hold was resolved is free, so its run row may be older than the job
    resolved = {r["run_id"] for r in data.get("hold_resolutions", ())}
    for run in data["runs"]:
        owner = jobs.get(run["owner_job"]) if run["owner_job"] is not None else None
        if run["run_id"] in resolved:
            owner = None
        if owner is not None and owner["submitted_generation"] > run["created_generation"]:
            out.add("generations", f"run {run['run_id']} was created before its job {owner['job_id']} was submitted")
    for h in data["holds"]:
        run = runs.get(h["run_id"])
        if run is not None and run["created_generation"] > h["generation"]:
            out.add("generations", f"run {h['run_id']} hold {h['cause']} is older than the run")
    for job in data["jobs"]:
        if hashlib.sha256(job["payload"]).hexdigest() != job["payload_sha256"]:
            out.add("payload_digests", f"{_ident('jobs', job)} payload does not match its digest")


def _check_events(
    data: Mapping[str, list[dict[str, Any]]], by_run: Mapping[str, list[dict[str, Any]]], out: _Findings
) -> dict[tuple[str, int], int]:
    """Committed event count per (run, epoch); checks seqs, cursors and content."""
    seqs: dict[tuple[str, int], list[int]] = defaultdict(list)
    for e in data["events"]:
        seqs[(e["run_id"], e["epoch"])].append(e["seq"])
        try:
            _canonical_json(e["content"])
        except (codec.CodecError, UnicodeEncodeError) as exc:
            out.add("types", f"{_ident('events', e)} seq {e['seq']} content is not canonical JSON: {exc}")
    cursors: dict[tuple[str, int], int] = {}
    for c in data["event_cursors"]:
        cursors[(c["run_id"], c["epoch"])] = c["cursor"]
    counts: dict[tuple[str, int], int] = {}
    for key in sorted(set(seqs) | set(cursors)):
        found = sorted(seqs.get(key, []))
        count = len(found)
        counts[key] = count
        if found != list(range(1, count + 1)):
            out.add("event_seqs", f"run {key[0]} epoch {key[1]} committed seqs are not exactly 1..{count}: {found[:8]}")
        if cursors.get(key, 0) != count:
            out.add("event_cursors", f"run {key[0]} epoch {key[1]} cursor {cursors.get(key, 0)} but {count} events")
    return counts


def _check_epochs(
    data: Mapping[str, list[dict[str, Any]]], by_run: Mapping[str, list[dict[str, Any]]], out: _Findings
) -> None:
    verdicts = {(v["run_id"], v["epoch"]): v for v in data["verdicts"]}
    for run, items in by_run.items():
        epochs = sorted(a["epoch"] for a in items)
        if epochs != list(range(1, len(epochs) + 1)):
            out.add("epoch_sequence", f"run {run} epochs are {epochs}, not 1..{len(epochs)}")
            continue
        by_epoch = {a["epoch"]: a for a in items}
        for epoch in range(1, len(epochs)):
            verdict = verdicts.get((run, epoch))
            if verdict is None:
                out.add("epoch_after_verdict", f"run {run} epoch {epoch} has a later epoch but no verdict")
            elif verdict["outcome"] not in _EXIT_FAIL:
                out.add("epoch_after_verdict", f"run {run} epoch {epoch} was {verdict['outcome']}, yet epoch {epoch + 1} exists")
            elif by_epoch[epoch + 1]["issue_generation"] <= verdict["committed_generation"]:
                out.add("epoch_after_verdict", f"run {run} epoch {epoch + 1} was issued before epoch {epoch}'s verdict")


def _check_completions(
    data: Mapping[str, list[dict[str, Any]]],
    by_id: Mapping[str, dict[str, Any]],
    counts: Mapping[tuple[str, int], int],
    version: int,
    out: _Findings,
) -> None:
    pending: dict[str, str] = {}  # each valid pending tuple's canonical text, equal when the tuples are
    for row in data["completion_pending"]:
        tup = _tuple_of("completion_pending", row, out)
        if tup is not None:
            pending[row["assignment_id"]] = row["tuple_json"]
            _check_tuple(
                "completion_pending", "completion_pending_tuple", row, tup,
                by_id.get(row["assignment_id"]), counts.get((row["run_id"], row["epoch"]), 0),
                version == 3 and tup["evidence"] == schema3.UNCERTAIN, out,
            )
    cursors = {(c["run_id"], c["epoch"]): c["cursor"] for c in data["event_cursors"]}
    for row in data["verdicts"]:
        key = (row["run_id"], row["epoch"])
        count = counts.get(key, 0)
        assignment = by_id.get(row["assignment_id"])
        uncertain = False
        if row["tuple_json"] is None:  # schema 3 alone: the types of the others refuse it
            if assignment is not None and key != (assignment["run_id"], assignment["epoch"]):
                out.add("verdict_tuple", f"{_ident('verdicts', row)} is not the run and epoch of its assignment")
        else:
            tup = _tuple_of("verdicts", row, out)
            if tup is None:
                continue
            uncertain = version == 3 and tup["evidence"] == schema3.UNCERTAIN
            _check_tuple("verdicts", "verdict_tuple", row, tup, assignment, count, uncertain, out)
            if version == 3 and uncertain != (row["cause"] == schema3.INDETERMINATE):
                out.add("verdict_tuple", f"{_ident('verdicts', row)} has cause {row['cause']} and evidence {tup['evidence']}")
        # the history of the uncertain form is not waited for, and a final position may be unknown
        if not uncertain and row["final_position"] is not None and (
            count != row["final_position"] or cursors.get(key, 0) != row["final_position"]
        ):
            out.add(
                "verdict_history_final",
                f"{_ident('verdicts', row)} final {row['final_position']} but {count} committed events"
                f" and cursor {cursors.get(key, 0)}",
            )
        other = pending.get(row["assignment_id"])
        if other is not None and row["tuple_json"] is not None and other != row["tuple_json"]:
            out.add("verdict_tuple", f"{_ident('verdicts', row)} tuple differs from the assignment's pending tuple")
        if assignment is not None and row["committed_generation"] <= assignment["issue_generation"]:
            out.add("verdict_tuple", f"{_ident('verdicts', row)} was committed before its assignment was issued")


def _check_owners_and_pins(
    data: Mapping[str, list[dict[str, Any]]],
    nodes: Mapping[str, Any],
    by: str,
    jobs: Mapping[str, Any],
    runs: Mapping[str, Any],
    by_run: Mapping[str, list[dict[str, Any]]],
    out: _Findings,
) -> None:
    for run_id, n in Counter(j["run_id"] for j in data["jobs"]).items():
        if n > 1:
            out.add("owners", f"run {run_id} is named by {n} jobs")
    installations = {r["installation"]: r["name"] for r in data["nodes"]}
    for job in data["jobs"]:
        run = runs.get(job["run_id"])
        if run is not None and run["owner_job"] is not None and run["owner_job"] != job["job_id"]:
            out.add("owners", f"job {job['job_id']} names run {job['run_id']}, owned by job {run['owner_job']}")
    for run in data["runs"]:
        rid = run["run_id"]
        owner = run["owner_job"]
        if owner is not None:
            job = jobs.get(owner)
            if job is not None and job["run_id"] != rid:
                out.add("owners", f"run {rid} is owned by job {owner}, which names run {job['run_id']}")
        if (run["node"] is None) != (run["installation"] is None):
            out.add("pins", f"run {rid} pins a node without an installation or the reverse")
        elif run["node"] is not None:
            node = nodes.get(run["installation" if by == "installation" else "node"])
            if node is None or node["installation"] != run["installation"] or installations.get(run["installation"]) != run["node"]:
                out.add("pins", f"run {rid} is pinned to a node and installation that are not registered together")
        items = by_run.get(rid, [])
        if not items:
            continue
        if owner is None:
            out.add("owners", f"run {rid} has assignments but no owner")
        for a in items:
            if owner is not None and a["job_id"] != owner:
                out.add("owners", f"{_ident('assignments', a)} is of job {a['job_id']}, not run {rid}'s owner {owner}")
            if (a["node"], a["installation"]) != (run["node"], run["installation"]):
                out.add("pins", f"{_ident('assignments', a)} is not on run {rid}'s pinned node and installation")
        job = jobs.get(owner) if owner is not None else None
        if job is not None and job["node"] is not None and job["node"] != run["node"]:
            out.add("pins", f"run {rid} is pinned to {run['node']}, not its job's requested node {job['node']}")
    for rid in sorted(set(by_run) - set(runs)):
        out.add("references", f"assignments name run {rid}, which does not exist")


def _check_bindings(data: Mapping[str, list[dict[str, Any]]], by_id: Mapping[str, dict[str, Any]], out: _Findings) -> None:
    for b in data["command_bindings"]:
        ident = _ident("command_bindings", b)
        assignment = by_id.get(b["assignment_id"])
        if assignment is not None and (assignment["run_id"], assignment["epoch"]) != (b["run_id"], b["epoch"]):
            out.add("bindings", f"{ident} is not the run and epoch of assignment {b['assignment_id']}")
        if assignment is not None and b["bound_generation"] <= assignment["issue_generation"]:
            out.add("bindings", f"{ident} was bound before its assignment was issued")
        if not b["kind"]:
            out.add("bindings", f"{ident} has no kind")
        try:
            codec.decode_arguments(b["arguments"].encode("utf-8"))
        except (codec.CodecError, UnicodeEncodeError) as exc:
            out.add("types", f"{ident} arguments are not canonical JSON arguments: {exc}")
        if b["answer"] is not None and not b["answer"]:
            out.add("bindings", f"{ident} has an empty answer")


def _check_causes(data: Mapping[str, list[dict[str, Any]]], out: _Findings) -> None:
    for h in data["holds"]:
        if h["cause"] not in HOLD_CAUSES:
            out.add("hold_cause", f"run {h['run_id']} is held for {h['cause']!r}, which is not a hold cause")
        if not h["evidence"]:
            out.add("hold_cause", f"run {h['run_id']} hold {h['cause']} has no evidence")
    for s in data["stop"]:
        causes = s["cause"].split(",")
        bad = [c for c in causes if c not in STOP_CAUSES]
        if bad or len(set(causes)) != len(causes):
            out.add("stop_cause", f"the stop names {s['cause']!r}, not a list of distinct stop causes")
        if not s["evidence"]:
            out.add("stop_cause", "the stop has no evidence")


def _check_frozen(
    data: Mapping[str, list[dict[str, Any]]],
    runs: Mapping[str, Any],
    permitted: Callable[[str, Mapping[str, Any]], bool] | None,
    out: _Findings,
) -> None:
    """`permitted`: what schema 3 lets be written under a hold; before it, nothing."""
    held: dict[str, dict[str, Any]] = {}
    for h in data["holds"]:
        if h["run_id"] not in held or h["generation"] < held[h["run_id"]]["generation"]:
            held[h["run_id"]] = h
    for table in ("assignments", "command_bindings", "verdicts"):
        column = _GENERATIONS[table]
        for r in data[table]:
            h = held.get(r["run_id"])
            if h is not None and r[column] >= h["generation"] and not (permitted and permitted(table, r)):
                out.add(
                    "held_run_frozen",
                    f"{_ident(table, r)} {column} {r[column]} is at or after run {r['run_id']}'s"
                    f" {h['cause']} hold at generation {h['generation']}",
                )
    raised = {(h["run_id"], h["generation"]) for h in data["holds"]}
    for s in data["stop"]:
        for table, column in _GENERATIONS.items():
            if table in ("stop", "holds"):
                continue
            for r in data[table]:
                if table == "runs" and (r["run_id"], r[column]) in raised:
                    if r["owner_job"] is None and r["node"] is None and r["installation"] is None:
                        continue  # committed with a hold, only so that the hold has a run to name: evidence
                if r[column] >= s["generation"]:
                    out.add(
                        "stopped_catalogue_frozen",
                        f"{_ident(table, r)} {column} {r[column]} is at or after the stop at generation {s['generation']}",
                    )


def summarise(findings: Sequence[Finding], limit: int = 3) -> str:
    """The refusal's one-line detail: the first findings, and how many more there are."""
    shown = "; ".join(str(f) for f in findings[:limit])
    more = len(findings) - limit
    return shown + (f" (and {more} more)" if more > 0 else "")


def inspect(
    path: str | os.PathLike[str],
    *,
    migrations: Sequence[Migration] = MIGRATIONS,
    connect: Callable[..., sqlite3.Connection] = sqlite3.connect,
    copier: cls.Copier | None = None,
    scratch_dir: str | os.PathLike[str] | None = None,
    then: Callable[[sqlite3.Connection, cls.Classification], cls.Classification] | None = None,
    fs: Filesystem = REAL,
) -> tuple[cls.Classification, list[Finding]]:
    """Classify the catalogue at ``path`` (rows 2-5, 7-9), then check its relations (row 6), on one private copy.

    The original, its ``-wal`` and its ``-shm`` are only ever read. Returns the classification (reason
    ``catalogue_inconsistent`` when a relation fails) and every finding. `then` judges further a file
    that passed both, reading the same copy. ``fs`` is what the originals are looked at and read through.
    """
    try:
        with cls.private_copy(path, copier=copier, scratch_dir=scratch_dir, fs=fs) as copy:
            first = cls.classify_copy(copy, migrations=migrations, connect=connect)
            if not first.ok:
                return first, []
            try:
                conn = connect(f"{copy.absolute().as_uri()}?mode=ro", uri=True, isolation_level=None, timeout=0.0)
                try:
                    conn.execute("PRAGMA query_only=ON")
                    conn.execute("BEGIN")
                    findings = check_consistency(conn)
                    if then is not None and not findings:
                        first = then(conn, first)
                finally:
                    conn.close()
            except sqlite3.Error as exc:
                refused = cls._driver_refusal(exc, "checking the private copy")
                return cls.Classification(refused.reason, refused.detail), []
            except OSError as exc:
                return cls.Classification(cls.UNREADABLE, f"cannot read the private copy: {exc}"), []
            if findings:
                verdict = cls.Classification(
                    INCONSISTENT, summarise(findings), first.catalogue_id, first.schema_version, first.generation
                )
                return verdict, findings
            return first, []
    except cls._Refused as refused:
        return cls.Classification(refused.reason, refused.detail), []


def classify_with_consistency(path: str | os.PathLike[str], **kwargs: Any) -> cls.Classification:
    """:func:`inspect`'s classification alone: ``catalogue_inconsistent`` only for a file every earlier row passed."""
    return inspect(path, **kwargs)[0]
