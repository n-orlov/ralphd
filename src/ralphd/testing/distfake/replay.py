"""P.2.4's replay: the journal repeats the catalogue, and its facts agree with the rows.

The harness takes nothing of the product's store or controller (the import boundary): the test side
hands in how a journal is read and how an empty schema 3 catalogue is made (`Product`), and hooks the
watch to the product (`tests/component/distributed/stores_agree.py`).

`judge` runs the statements of all entries of a journal, from the first, into an empty schema 3 catalogue
and compares the counted tables (`counted.EXCEPTIONS` says which writes are not counted). A catalogue that
lacks entries is reported, and so is one whose journal is gone: the position it says is no excuse.
Credentials are void in the replay, and a1's generation is not compared. While it runs it judges each
statement: its mark, what it reads, that it asks for no clock or random value, and that it writes out the
numbers SQLite would else choose. After each entry it looks up what the entry's facts say in the rows. At
the end the last facts still agree with them, and every row that means a fact has had one.

An audit row that no entry has is excepted only when the counted-refusal writer made it
(`counted.EXCEPTIONS.writer`): an ordinary refused write makes such rows too. So the watch stands in
the ledger's transitions, tells that writer by the module of its decision, and keeps its rows
(`Watch.decided`). Those of a controller in another process have to be told with `Watch.refused`; until
then they are reported.

`Watch` stands at the end of every distributed component test (the directory's `conftest.py`): it
judges every journal and catalogue the test leaves, so a scenario asks for nothing. A test that leaves
another state on purpose says so, and its stores are judged still: `crashed` (the last commit may be
lost), `older` (a copy from before) and `damaged` (the two disagree). It also asks, of a running
controller, that a live epoch without a link has an outage (`live_without_link`).
"""

from __future__ import annotations

import contextlib
import functools
import os
import re
import shutil
import sqlite3
import stat
import tempfile
from collections import Counter
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple

from ralphd.dist.protocol import codec
from ralphd.dist.protocol.counted import EXCEPTIONS

# a running controller is asked for the outage of a live epoch without a link: on with package 15, which
# brings the writer of outages
LIVE_WITHOUT_LINK_ON = False

# the functions of SQLite whose value is not of the statement and the rows
UNSTABLE = frozenset({
    "random", "randomblob", "date", "time", "datetime", "julianday", "unixepoch", "strftime", "timediff",
    "current_date", "current_time", "current_timestamp", "changes", "total_changes", "last_insert_rowid",
})
# table -> the number of a new row that SQLite, or the statement itself, would choose
NUMBERED: Mapping[str, str] = {
    "queue": "position",
    "command_bindings": "rowid",
    "request_bindings": "rowid",
    "node_disconnects": "id",
    "audit_log": "number",
    "assignments": "epoch",
}
ORDERED = ("command_bindings", "request_bindings")  # their rowid is read: it orders the deliveries
# of the one row of `catalogue_meta`: a1's generation, the entry's own place, and what the upgrade's
# migration writes by itself
UNCOMPARED_META = frozenset({"generation", "position", "digest", "journal_id"})
# what of it no statement of an entry may write, and what none may read: the replay has other values there
ENTRYS_OWN = frozenset({"position", "digest"})
UNREPEATED_META = ENTRYS_OWN | {"generation"}
TOKEN_TABLES = ("api_tokens", "enrolment_tokens")
WRITES = (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
_INSERT = re.compile(r"\s*INSERT\s+(?:OR\s+\w+\s+)?INTO\s+\w+\s*\(([^()]*)\)\s*VALUES\s*\(", re.IGNORECASE)
_SQLITE_HEADER = b"SQLite format 3\x00"

Touched = list[tuple[int, str, str]]  # what SQLite's authorizer says of one statement
Entry = Any  # a journal's entry: `position`, `digest`, `statements` (`sql`, `params`, `counted`), `facts`


class Product(NamedTuple):
    """What of the product the check runs on."""

    journal_name: str  # of a journal's file
    entries: Callable[[str], Sequence[Entry]]  # those of the journal at a path
    # a new schema 3 catalogue at a path where an empty file is, with a catalogue id and a connect
    empty: Callable[[Path, str, Callable[..., sqlite3.Connection]], sqlite3.Connection]


def connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
    # no prepared statement is kept, so the authorizer is asked for every one
    return sqlite3.connect(*args, cached_statements=0, **kwargs)


# --- one statement -------------------------------------------------------------------------------------


def touched(conn: sqlite3.Connection, sql: str, params: Sequence[Any]) -> Touched:
    """What `sql` would do on `conn`'s catalogue, without running it."""
    seen: Touched = []

    def note(action: int, first: str, second: str, *_: object) -> int:
        seen.append((action, first, second))
        return sqlite3.SQLITE_OK

    conn.set_authorizer(note)
    try:
        conn.execute(f"EXPLAIN {sql}", params).close()
    finally:
        conn.set_authorizer(lambda *_: sqlite3.SQLITE_OK)
    return seen


def _excepted(table: str, column: str | None) -> bool:
    return table in EXCEPTIONS.tables or column in EXCEPTIONS.columns.get(table, ())


def unlisted(seen: Touched) -> list[str]:
    """What a statement writes that P.2.1 does not list: empty for one that is not counted."""
    return sorted({
        f"{table}.{column}" if action == sqlite3.SQLITE_UPDATE else table
        for action, table, column in seen
        if action in WRITES and not _excepted(table, column if action == sqlite3.SQLITE_UPDATE else None)
    })


def _unrepeated(table: str, column: str, written: Collection[str]) -> bool:
    """Whether a replay finds other values there: what is excepted, the audit log with the rows of the
    counted refusals, and what the entry itself or a1's ledger writes of the metadata. In the tables
    `written` by the statement, SQLite reads the new row for its constraints."""
    return (
        _excepted(table, column)
        or table == "audit_log" and table not in written
        or table == "catalogue_meta" and column in UNREPEATED_META and table not in written
    )


def _values(rest: str) -> list[str]:
    """The values of the one row that `rest` begins with, after its opening parenthesis; empty when it
    cannot be told, or when another row follows."""
    values, depth, begin, quote = [], 0, 0, ""
    for at, char in enumerate(rest):
        if quote:
            quote = "" if char == quote else quote
        elif char in "'\"":
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")" and depth:
            depth -= 1
        elif char == ")":
            return [] if rest[at + 1:].lstrip().startswith(",") else [*values, rest[begin:at].strip()]
        elif char == "," and not depth:
            values.append(rest[begin:at].strip())
            begin = at + 1
    return []


def _written_out(value: str, before: str, params: Sequence[Any]) -> bool:
    """Whether the SQL `value` is a whole number that stands there or is bound; `before` is the SQL before
    it, which says which of `params` a question mark takes."""
    if value != "?":
        return value.isdigit()
    if re.search(r"\?\d|--|/\*", before):  # the parameter cannot be told
        return False
    place = re.sub(r"'[^']*'|\"[^\"]*\"", "", before).count("?")
    return place < len(params) and type(params[place]) is int


def _insert_writes_out(sql: str, column: str, params: Sequence[Any]) -> bool:
    """Whether the insert `sql` gives the row's number, `column`, itself."""
    found = _INSERT.match(sql)
    if found is None:
        return False
    columns = [name.strip() for name in found[1].split(",")]
    values = _values(sql[found.end():])
    if len(values) != len(columns) or column not in columns:
        return False
    at = columns.index(column)
    return _written_out(values[at], sql[:found.end()] + ",".join(values[:at]), params)


def _update_writes_out(sql: str, column: str, params: Sequence[Any]) -> bool:
    """Whether the update `sql` gives the row's new number, `column`, itself."""
    found = re.search(rf"(?:\bSET|,)\s+{column}\s*=\s*(\?|\d+)\s*(?:,|\bWHERE\b|;?\s*$)", sql, re.IGNORECASE)
    return found is not None and _written_out(found[1], sql[:found.start(1)], params)


def statement_problems(one: Any, seen: Touched) -> list[str]:
    """What is wrong with a statement of an entry, of which SQLite says `seen`."""
    problems = []
    beyond = unlisted(seen)
    if one.counted and not beyond:
        problems.append("is marked counted and writes only what P.2.1 excepts")
    if not one.counted and beyond:
        problems.append(f"is marked excepted and writes {beyond}, which P.2.1 does not list")
    if one.counted:
        written = {table for action, table, _ in seen if action in WRITES}
        read = sorted({
            f"{table}.{column}" for action, table, column in seen
            if action == sqlite3.SQLITE_READ and _unrepeated(table, column, written)
        })
        if read:
            problems.append(f"is counted and reads the excepted {read}")
    if any(action == sqlite3.SQLITE_UPDATE and table == "catalogue_meta" and column in ENTRYS_OWN
           for action, table, column in seen):
        problems.append("writes the entry's own position or digest")
    unstable = sorted({name for action, _, name in seen if action == sqlite3.SQLITE_FUNCTION and name in UNSTABLE})
    if unstable:
        problems.append(f"asks for a clock or a random value: {unstable}")
    for table in sorted({table for action, table, _ in seen if action == sqlite3.SQLITE_INSERT and table in NUMBERED}):
        if not _insert_writes_out(one.sql, NUMBERED[table], one.params):
            problems.append(f"leaves {table}.{NUMBERED[table]} to SQLite")
    changed = {(table, column.lower()) for action, table, column in seen if action == sqlite3.SQLITE_UPDATE}
    for table, number in sorted(changed & set(NUMBERED.items())):
        if not _update_writes_out(one.sql, number, one.params):
            problems.append(f"leaves {table}.{number} to SQLite")
    return problems


# --- the facts ------------------------------------------------------------------------------------------


def _canonical(value: Any) -> str | None:
    return None if value is None else codec.canonical_dumps(value).decode("utf-8")


def _payload(value: Any) -> bytes | None:
    return value.encode("utf-8") if isinstance(value, str) else value


class Says(NamedTuple):
    """What a fact of one name says of one row."""

    table: str
    by: Mapping[str, str]  # key of the fact -> column: together they find the row
    holds: Mapping[str, str] = {}  # key -> column: the row holds what the fact says
    may: frozenset[str] = frozenset()  # keys of `by` and `holds` that a fact may leave out
    unchecked: frozenset[str] = frozenset()  # keys that no row holds
    converted: Mapping[str, Callable[[Any], Any]] = {}
    fixed: Mapping[str, Any] = {}  # column -> what the row holds, said by the fact's name
    absent: bool = False  # the fact says that the row is not there


SAYS: Mapping[str, Says] = {
    "node": Says(
        "nodes", {"installation": "installation"}, {"name": "name"},
        unchecked=frozenset({"public_key", "state"}),
    ),
    "reserve": Says(
        "assignments", {"assignment": "assignment_id"},
        {
            "job": "job_id", "run": "run_id", "epoch": "epoch", "owner": "node", "installation": "installation",
            "payload": "payload", "payload_sha256": "payload_sha256", "catalogue": "catalogue_id",
            "generation": "issue_generation",
        },
        unchecked=frozenset({"request", "principal"}),  # of another table: `_request_problems`
        converted={"payload": _payload},
    ),
    "accept": Says(
        "assignments", {"assignment": "assignment_id"}, {"run": "run_id", "epoch": "epoch"},
        may=frozenset({"run", "epoch"}), fixed={"delivery": "accepted"},
    ),
    "verdict": Says(
        "verdicts", {"run": "run_id", "epoch": "epoch"},
        {"outcome": "outcome", "cause": "cause", "clock": "clock", "tuple": "tuple_json"},
        may=frozenset({"tuple"}), converted={"tuple": _canonical},
    ),
    "command": Says(
        "command_bindings", {"command": "command_id"},
        {
            "run": "run_id", "epoch": "epoch", "kind": "kind", "assignment": "assignment_id", "arguments": "arguments",
            "principal": "principal",
        },
        may=frozenset({"assignment", "arguments", "principal"}),
    ),
    "command_answer": Says(
        "command_bindings", {"command": "command_id"}, {"run": "run_id", "epoch": "epoch", "answer": "answer"},
        may=frozenset({"run", "epoch"}), converted={"answer": _canonical},
    ),
    "hold": Says(
        "holds", {"run": "run_id", "cause": "cause", "installation": "installation", "evidence": "evidence"},
        unchecked=frozenset({"epochs"}),
    ),
    "hold_end": Says(
        "holds", {"run": "run_id", "cause": "cause", "installation": "installation"},
        may=frozenset({"installation"}), unchecked=frozenset({"epochs"}), absent=True,
    ),
}
WITHOUT_ROWS = ("init", "schema")
NODE_STATES = ("registered", "rotated", "revoked", "dead")
# the tables whose rows mean a fact: each row has had one, found by these columns
MEANT: Mapping[str, Mapping[str, tuple[str, ...]]] = {
    "nodes": {"node": ("installation",)},
    "assignments": {"reserve": ("assignment_id",)},
    "verdicts": {"verdict": ("run_id", "epoch")},
    "command_bindings": {"command": ("command_id",)},
    "holds": {"hold": ("run_id", "cause", "installation", "evidence")},
    # no rule yet: the package that writes such a row brings the rule of its fact
    "hold_resolutions": {}, "outages": {}, "intents": {}, "restrictions": {}, "orphans": {},
}
# and the rows of a table that mean one more
ALSO_MEANT = (
    ("assignments", "delivery = 'accepted'", "accept", ("assignment_id",)),
    ("command_bindings", "answer IS NOT NULL", "command_answer", ("command_id",)),
)

Standing = dict[tuple[Any, ...], tuple[int, Mapping[str, Any]]]  # the last fact of each row, and its entry
Named = dict[str, set[tuple[Any, ...]]]  # fact name -> the columns of `MEANT` of the rows it found


def _rows(conn: sqlite3.Connection, table: str, columns: Sequence[str], where: Mapping[str, Any]) -> list[tuple]:
    asked = " AND ".join(f"{column} IS ?" for column in where) or "1"
    return conn.execute(f"SELECT {', '.join(columns)} FROM {table} WHERE {asked}", tuple(where.values())).fetchall()


def _node_problems(conn: sqlite3.Connection, fact: Mapping[str, Any]) -> list[str]:
    state, key = fact.get("state"), fact.get("public_key")
    if state not in NODE_STATES:
        return [f"its state is {state!r}"]
    installation = fact["installation"]
    if key is None and state == "registered":  # a registration without a key, under `node_auth: none`
        keyless = not _rows(conn, "node_keys", ("1",), {"installation": installation, "current": 1})
        revoked = _rows(conn, "nodes", ("revoked_generation",), {"installation": installation})
        return [] if keyless and revoked == [(None,)] else ["it says no key, and the rows have one or a revocation"]
    if key is None and state != "revoked":
        return [f"it says no key that is {state}"]
    if key is not None:
        current = int(state in ("registered", "rotated"))
        found = _rows(conn, "node_keys", ("current",), {"installation": installation, "public_key": key})
        if found != [(current,)]:
            return [f"a key that is {state} is not that of the rows, which say current {found}"]
    revoked = _rows(conn, "nodes", ("revoked_generation",), {"installation": installation})
    if state == "revoked" and revoked == [(None,)]:
        return ["the rows do not have the node revoked"]
    return []


def _request_problems(conn: sqlite3.Connection, fact: Mapping[str, Any]) -> list[str]:
    """Of the request that a reservation goes back to, if it had an id."""
    request, principal = fact.get("request"), fact.get("principal")
    if request is None:
        return []
    found = _rows(conn, "request_bindings", ("principal",), {"request_id": request})
    return [] if found == [(principal,)] else [f"its request {request!r} is by {principal!r}, and the rows say {found}"]


def _where(says: Says, fact: Mapping[str, Any]) -> dict[str, Any]:
    return {
        column: says.converted.get(key, lambda one: one)(fact[key]) for key, column in says.by.items() if key in fact
    }


def stand(standing: Standing, position: int, fact: Mapping[str, Any]) -> None:
    """Keep `fact` of the entry at `position` as what its row is from now on, in the place of what earlier
    facts said of it: a hold is ended, and a cause is held again."""
    says = SAYS.get(fact["fact"])
    if says is None:
        return
    where = _where(says, fact)
    for key, (_, earlier) in list(standing.items()):
        other = SAYS[earlier["fact"]]
        if other.table != says.table or other.absent == says.absent:
            continue
        theirs = _where(other, earlier)
        ending, held = (where, theirs) if says.absent else (theirs, where)
        if all(held.get(column) == value for column, value in ending.items()):
            del standing[key]
    standing[(fact["fact"], *where.items())] = position, fact


def fact_problems(conn: sqlite3.Connection, fact: Mapping[str, Any], named: Named) -> list[str]:
    """Where `fact` and the rows of `conn` disagree, which the statements of its entry have just written."""
    name = fact["fact"]
    if name in WITHOUT_ROWS:
        return []
    says = SAYS.get(name)
    if says is None:
        return ["the check has no rule for it: the package that brings its writer brings the rule"]
    keys = {**says.by, **says.holds}
    unknown = sorted(set(fact) - set(keys) - says.unchecked - {"fact"})
    missing = sorted(set(keys) - set(fact) - says.may)
    if unknown or missing:
        return [f"it has the unknown keys {unknown} and lacks {missing}"]

    def value(key: str) -> Any:
        return says.converted.get(key, lambda one: one)(fact.get(key))

    where = _where(says, fact)
    if says.absent:
        there = _rows(conn, says.table, ("1",), where)
        return [f"its row is still in {says.table}"] if there else []
    held = {column: value(key) for key, column in says.holds.items() if key in fact or key == "tuple"}
    held.update(says.fixed)
    found = _rows(conn, says.table, [*held, "1"], where)
    if not found:
        return [f"{says.table} has no row {where}"]
    differs = [
        f"{says.table}.{column} is {have!r} and the fact says {want!r}"
        for (column, want), have in zip(held.items(), found[0], strict=False)
        if have != want
    ]
    for columns in (columns for of in MEANT.values() for meant, columns in of.items() if meant == name):
        named.setdefault(name, set()).update(_rows(conn, says.table, columns, where))
    for table, _, meant, columns in ALSO_MEANT:
        if meant == name:
            named.setdefault(name, set()).update(_rows(conn, table, columns, where))
    if name == "node":
        differs += _node_problems(conn, fact)
    if name == "reserve":
        differs += _request_problems(conn, fact)
    return differs


def unmeant(conn: sqlite3.Connection, named: Named) -> list[str]:
    """The rows that mean a fact and have had none."""
    problems = []
    for table, facts in MEANT.items():
        if not facts:
            if count := len(_rows(conn, table, ("1",), {})):
                problems.append(f"{count} rows of {table}, and no fact is known to say them")
        for name, columns in facts.items():
            for row in _rows(conn, table, columns, {}):
                if row not in named.get(name, set()):
                    problems.append(f"the row {row} of {table} has no fact `{name}`")
    for table, condition, name, columns in ALSO_MEANT:
        for row in conn.execute(f"SELECT {', '.join(columns)} FROM {table} WHERE {condition}").fetchall():
            if row not in named.get(name, set()):
                problems.append(f"the row {row} of {table} has no fact `{name}`")
    return problems


# how a catalogue stands to the journal's last entry: it holds it, or the test says that the file is a copy
# from before it, or that a crash came between the commit of the mark and the catalogue's
CURRENT, OLDER, CRASHED = "current", "older", "crashed"


# --- the replay and the comparison ----------------------------------------------------------------------


def _replay(conn: sqlite3.Connection, entries: Sequence[Entry]) -> list[str]:
    """Run the counted statements of `entries` into `conn` and judge them and the facts."""
    problems: list[str] = []
    named: Named = {}
    standing: Standing = {}
    for entry in entries:
        conn.execute("BEGIN IMMEDIATE")
        for number, one in enumerate(entry.statements, 1):
            at = f"entry {entry.position}, statement {number}"
            try:
                seen = touched(conn, one.sql, one.params)
                problems += [f"{at} {problem}: {one.sql}" for problem in statement_problems(one, seen)]
                if one.counted:
                    conn.execute(one.sql, one.params)
            except sqlite3.Error as exc:
                conn.execute("ROLLBACK")
                return [*problems, f"{at} cannot run in the replay: {exc}: {one.sql}"]
        try:
            conn.execute("COMMIT")
        except sqlite3.Error as exc:  # a check that was deferred to here
            conn.execute("ROLLBACK")
            return [*problems, f"entry {entry.position} cannot be committed in the replay: {exc}"]
        for fact in entry.facts:
            found = fact_problems(conn, fact, named)
            problems += [f"entry {entry.position}, fact `{fact['fact']}`: {problem}" for problem in found]
            if not found:
                stand(standing, entry.position, fact)
    for position, fact in standing.values():  # no later entry changed its row without a fact
        problems += [
            f"entry {position}, fact `{fact['fact']}`, no longer: {problem}"
            for problem in fact_problems(conn, fact, named)
        ]
    return problems + unmeant(conn, named)


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def _records(conn: sqlite3.Connection, table: str, columns: Sequence[str]) -> list[dict[str, Any]]:
    return [dict(zip(columns, row, strict=True)) for row in _rows(conn, table, columns, {})]


def _compare(
    replayed: sqlite3.Connection, live: sqlite3.Connection, refused: Collection[tuple[Any, ...]]
) -> list[str]:
    """Where the counted tables of the catalogue differ from the replay's. `refused` are the audit rows
    that the counted-refusal writer made."""
    problems: list[str] = []
    listing = "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    for (table,) in replayed.execute(listing).fetchall():
        if table in EXCEPTIONS.tables:
            continue
        excepted = EXCEPTIONS.columns.get(table, frozenset())
        if table == "catalogue_meta":
            excepted = UNCOMPARED_META
        columns = [column for column in _columns(replayed, table) if column not in excepted]
        if missing := sorted(set(columns) - set(_columns(live, table))):
            problems.append(f"the catalogue's {table} lacks {missing}")
            continue
        if table in ORDERED:
            columns = ["rowid", *columns]
        ours, theirs = _records(replayed, table, columns), _records(live, table, columns)
        if table in TOKEN_TABLES:
            if any(row["token_sha256"] is not None or not row["void"] for row in ours):
                problems.append(f"the journal holds a credential of {table}")
            closed = {row["token_id"] for row in ours if row.get("state") == "closed"}
            for row in (*ours, *theirs):
                row.pop("token_sha256")
                row.pop("void")
                if row["token_id"] in closed and row.get("state") == "open":
                    row["state"] = "closed"  # a void token is closed
        if table == "catalogue_meta":
            _first_admin_mark(replayed, ours, theirs)
        have, want = (Counter(tuple(row.values()) for row in rows) for rows in (theirs, ours))
        lacking, extra = list((want - have).elements()), list((have - want).elements())
        if table == "audit_log":  # the numbers that counted refusals took are gaps in the replay
            extra = [row for row in extra if row not in refused]
        if lacking or extra:
            problems.append(
                f"{table} {columns} differs: the journal alone has {lacking[:3]}, the catalogue alone {extra[:3]}"
            )
    return problems


def _first_admin_mark(replayed: sqlite3.Connection, ours: list[dict], theirs: list[dict]) -> None:
    """The first admin's token, and one of the offline recovery, is void in the replay, and a void one sets
    no mark (P.2.5)."""
    void = replayed.execute(
        "SELECT 1 FROM api_tokens WHERE creator IN ('bootstrap', 'offline') AND void = 1"
    ).fetchone()
    if void and ours and theirs and ours[0]["first_admin_generation"] is None:
        theirs[0]["first_admin_generation"] = None


def _rest(entries: Sequence[Entry], live: sqlite3.Connection, position: int) -> list[str]:
    """Write the entry that a crash kept from the catalogue into `live`, a private copy of it, as the next
    start does: what its statements say, the excepted ones too, and its place."""
    for entry in entries[position:]:
        try:
            for one in entry.statements:
                live.execute(one.sql, one.params)
        except sqlite3.Error as exc:
            return [f"entry {entry.position} cannot run in the catalogue, which lacks it: {exc}"]
    return []


@functools.cache
def empty(product: Product) -> sqlite3.Connection:
    """The product's empty catalogue in memory, made once: a test may leave many catalogues, and making each
    replay's on the disk would wait for it time and again."""
    made = connect(":memory:", isolation_level=None, check_same_thread=False)
    with _scratch() as scratch:
        path = Path(scratch) / "empty.db"
        path.touch()
        conn = product.empty(path, "none", connect)
        try:
            conn.execute("PRAGMA journal_mode=DELETE")  # in memory there is no write-ahead log
            conn.backup(made)
        finally:
            conn.close()
    return made


def _replayed(
    product: Product, catalogue_id: str, entries: Sequence[Entry]
) -> tuple[sqlite3.Connection, list[str]]:
    conn = connect(":memory:", isolation_level=None)
    empty(product).backup(conn)
    conn.execute("UPDATE catalogue_meta SET catalogue_id = ?", (catalogue_id,))
    conn.execute("PRAGMA foreign_keys=ON")  # as the product's connections have it
    return conn, _replay(conn, entries)


def judge(
    product: Product, entries: Sequence[Entry], live: sqlite3.Connection,
    refused: Collection[tuple[Any, ...]] = (), stands: str = CURRENT,
) -> list[str]:
    """What is wrong between the whole journal `entries` and `live`, a private copy of the catalogue. It holds
    the last entry, unless it is said to stand otherwise (`OLDER`, `CRASHED`); the entries past it are judged
    in every case. `refused` are the rows of `audit_log` that the counted-refusal writer made."""
    position, digest, catalogue_id = live.execute(
        "SELECT position, digest, catalogue_id FROM catalogue_meta WHERE id = 1"
    ).fetchone()
    if position > len(entries):
        return [f"the catalogue is at entry {position}, and the journal has {len(entries)}"]
    if position < 1 or entries[position - 1].digest != digest:
        return [f"the catalogue has another digest than the journal at entry {position}"]
    behind = len(entries) - position
    replayed, problems = _replayed(product, catalogue_id, entries)
    try:
        if any("cannot run in the replay" in problem for problem in problems):
            return problems
        if stands == OLDER and behind:
            replayed.close()
            replayed, _ = _replayed(product, catalogue_id, entries[:position])
        elif stands == CRASHED and behind == 1:
            problems += _rest(entries, live, position)
        elif behind:
            problems.append(f"the catalogue is at entry {position}, and the journal has {len(entries)}: it lacks"
                            f" {behind}")
        return problems + _compare(replayed, live, refused)
    finally:
        live.rollback()  # of `_rest`
        replayed.close()


# --- the stores a test leaves ---------------------------------------------------------------------------

Refused = Mapping[str, Collection[tuple[Any, ...]]]  # catalogue id -> the counted-refusal writer's audit rows


_SCRATCH: set[str] = set()  # the check's own directories, of every watch of this process


@contextlib.contextmanager
def _scratch() -> Iterator[str]:
    """A directory for the check's private copies, which no watch takes for a test's stores."""
    with tempfile.TemporaryDirectory() as directory:
        _SCRATCH.add(directory)
        yield directory
    _SCRATCH.discard(directory)


def _is_database(path: str) -> bool:
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return False
        with open(path, "rb") as file:
            return file.read(len(_SQLITE_HEADER)) == _SQLITE_HEADER
    except OSError:
        return False


def _entries(product: Product, path: str) -> Sequence[Entry]:
    """The entries of the journal at `path`, none where a start reads none."""
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return ()
        return product.entries(path)
    except Exception:  # unreadable: a catalogue that holds a position in it is reported
        return ()


def _catalogue_of(entries: Sequence[Entry]) -> str:
    return entries[0].facts[0]["catalogue"]


def _heads(journals: Sequence[Sequence[Entry]]) -> list[Sequence[Entry]]:
    """Those of `journals`, all of one catalogue, that no other one continues: of an older copy and the
    journal it is from, the journal."""
    def continues(one: Sequence[Entry], other: Sequence[Entry]) -> bool:
        return len(other) > len(one) and other[len(one) - 1].digest == one[-1].digest

    return [one for one in journals if not any(continues(one, other) for other in journals)]


@contextlib.contextmanager
def _opened(path: str) -> Iterator[sqlite3.Connection | None]:
    """A private copy of the schema 3 catalogue at `path` that holds a position in a journal; None for
    any other file."""
    if not _is_database(path):
        yield None
        return
    with _scratch() as scratch:
        copy = os.path.join(scratch, "live.db")
        try:
            shutil.copyfile(path, copy)
            if os.path.isfile(f"{path}-wal"):
                shutil.copyfile(f"{path}-wal", f"{copy}-wal")
        except OSError:
            yield None
            return
        live = sqlite3.connect(copy)
        try:
            try:
                # a copy that is removed again waits for no disk; of a corrupt file this is refused too
                live.execute("PRAGMA synchronous=OFF")
                version, position = live.execute(
                    "SELECT schema_version, position FROM catalogue_meta WHERE id = 1"
                ).fetchone()
            except (sqlite3.Error, TypeError):
                version = position = None
            yield live if version == 3 and position is not None else None
        finally:
            live.close()


def _judge_file(
    product: Product, live: sqlite3.Connection, journals: Sequence[Sequence[Entry]], refused: Refused, stands: str
) -> list[str]:
    """What is wrong between the catalogue `live` and those of `journals` that are about it; empty when one
    of them agrees with it."""
    [catalogue_id] = live.execute("SELECT catalogue_id FROM catalogue_meta WHERE id = 1").fetchone()
    found: list[str] = []
    for entries in _heads([one for one in journals if _catalogue_of(one) == catalogue_id]):
        problems = judge(product, entries, live, refused.get(catalogue_id, ()), stands)
        if not problems:
            return []
        found = found or problems
    return found or ["no journal that can be read is about this catalogue, which holds a position in one"]


def audit_rows(view: Any, writes: Sequence[Any]) -> list[tuple[Any, ...]]:
    """The rows that `writes`, of the transition that sees `view`, add to the audit log. They are run on the
    log's last row, in memory, so they are known before the commit, which a kill may follow."""
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(view.one("SELECT sql FROM sqlite_master WHERE name = 'audit_log'")[0])
        last = view.one("SELECT * FROM audit_log ORDER BY number DESC LIMIT 1")
        if last is not None:
            conn.execute(f"INSERT INTO audit_log VALUES ({', '.join('?' * len(last))})", last)
        for write in writes:
            conn.execute(write.sql, write.params)
        return [row for row in conn.execute("SELECT * FROM audit_log").fetchall() if row != last]
    finally:
        conn.close()


def live_without_link(controller: Any, ledger: Any) -> list[str]:
    """The live epochs of a running controller's catalogue whose holder has no link and no outage."""

    def look(view: Any) -> list[str]:
        outages = view.one("SELECT 1 FROM sqlite_master WHERE name = 'outage_epochs'") is not None
        current = " WHERE removed_generation IS NULL" if outages else ""  # schema 3 keeps the removed ones
        linked = {
            installation for name, installation in view.rows(f"SELECT name, installation FROM nodes{current}")
            if name in controller.links
        }
        covered = set(view.rows(
            "SELECT e.run_id, e.epoch FROM outage_epochs e JOIN outages o USING (outage_id) WHERE o.ended IS NULL"
        )) if outages else set()
        live = view.rows(
            "SELECT a.run_id, a.epoch, a.installation FROM assignments a WHERE NOT EXISTS"
            " (SELECT 1 FROM verdicts v WHERE v.run_id = a.run_id AND v.epoch = a.epoch)"
        )
        return [
            f"run {run} epoch {epoch} is live, its holder {installation} has no link and no outage"
            for run, epoch, installation in live
            if installation not in linked and (run, epoch) not in covered
        ]

    return ledger.read(look)


class Watch:
    """The stores and running controllers of one test."""

    def __init__(self, product: Product) -> None:
        self.product = product
        self.found: list[str] = []  # of the running controllers
        self.roots: list[Path] = []  # whose journals and catalogues are judged at the end
        self.journals_alone = False  # a test of the journal itself says that it makes no catalogue beside one
        self._pairs: dict[str, str] = {}  # a catalogue -> the journal that the last start or `--init` read with it
        self._damaged: set[str] = set()
        self._stands: dict[str, str] = {}  # the catalogues that are not said to hold the journal's last entry
        self._refused: dict[str, set[tuple[Any, ...]]] = {}
        self._ran: set[str] = set()  # the ids of the catalogues that a controller ran on, in any process
        self._changing: dict[str, int] = {}  # a child's catalogue -> its transitions that have not ended
        self._left: set[str] = set()  # of the catalogues judged as their directory was removed
        self._connections: dict[Any, str | None] = {}  # a connection of a ledger -> its catalogue's id
        self._on_purpose = False  # a disabled guard's breakage is what the test leaves disagreeing

    def note(self, journal_path: str | os.PathLike[str], catalogue: str | os.PathLike[str]) -> None:
        """A start or `--init` read these stores."""
        self._pairs[os.path.realpath(catalogue)] = os.path.realpath(journal_path)

    def look(self, controller: Any, ledger: Any) -> None:
        """A running controller, after its start or after a complete transition."""
        self.found += live_without_link(controller, ledger)

    def refused(self, catalogue_id: str, rows: Collection[tuple[Any, ...]]) -> None:
        """The counted-refusal writer makes these rows of this catalogue's audit log, which no entry has."""
        self._refused.setdefault(catalogue_id, set()).update(rows)

    def began(self, view: Any) -> None:
        """A ledger of this process is composed on the catalogue of `view`: the end of the test has to read
        its journal."""
        if (catalogue := self._written(view)) is not None:
            self._ran.add(catalogue)

    def ran(self, catalogue_id: str, catalogue: str, journal_path: str) -> None:
        """A controller in a child process runs on these stores, wherever they are."""
        self._ran.add(catalogue_id)
        self.note(journal_path, catalogue)
        self._changing[os.path.realpath(catalogue)] = 0

    def changing(self, catalogue: str, begins: bool) -> None:
        """A transition of the child's controller on this catalogue begins or has ended. One that was killed
        in between may have come after the mark's commit and before the catalogue's."""
        self._changing[os.path.realpath(catalogue)] += 1 if begins else -1

    def decided(self, decide: Callable[[Any], Any]) -> Callable[[Any], Any]:
        """The decision function of a transition that is about to run, which notes the catalogue it writes,
        whose journal the end of the test then has to read, and keeps the rows it writes if it is the
        counted-refusal writer's. No other module's rows are excepted, whatever they look like."""
        writer = getattr(decide, "__module__", None) == EXCEPTIONS.writer

        @functools.wraps(decide)  # its module too, which another watch over the same ledger asks for
        def noted(view: Any) -> Any:
            decision = decide(view)
            if getattr(decision, "writes", None) and (catalogue := self._written(view)) is not None:
                self._ran.add(catalogue)
                if writer:
                    self.refused(catalogue, audit_rows(view, decision.writes))
            return decision

        return noted

    def _written(self, view: Any) -> str | None:
        """The id of the schema 3 catalogue of `view`, asked once of each connection: a test may watch the
        statements that its own transitions run."""
        conn = view._conn
        if conn not in self._connections:
            journalled = view.one("SELECT 1 FROM sqlite_master WHERE name = 'outages'")
            self._connections[conn] = view.catalogue_id if journalled else None
        return self._connections[conn]

    def damaged(self, catalogue: str | os.PathLike[str]) -> None:
        """The test makes this catalogue and its journal disagree on purpose. It is judged still, and it
        is a failure when the two agree at the end."""
        self._damaged.add(os.path.realpath(catalogue))

    def older(self, catalogue: str | os.PathLike[str]) -> None:
        """The test made this copy of a catalogue before later entries. It agrees with the journal up to its
        own position. A catalogue that a start reads is no such copy, whatever is said of it."""
        self._stands[os.path.realpath(catalogue)] = OLDER

    def crashed(self, catalogue: str | os.PathLike[str]) -> None:
        """The test may end between the commit of the mark and this catalogue's: it may lack the last entry, and
        agrees with the journal once that is applied, as the next start does. Or within `--init`: beside a
        journal of its first entry alone there may be no catalogue yet."""
        self._stands[os.path.realpath(catalogue)] = CRASHED

    def _stores(self) -> tuple[dict[str, Sequence[Entry]], set[str]]:
        """The entries of each journal there is, by its path, and the databases there are."""
        journals, databases = set(self._pairs.values()), set(self._pairs)
        for root in self.roots:
            for directory, _, files in os.walk(root):
                for name in files:
                    path = os.path.realpath(os.path.join(directory, name))
                    if name == self.product.journal_name:
                        journals.add(path)
                    elif not name.endswith(("-wal", "-shm")):
                        databases.add(path)
        found = {path: _entries(self.product, path) for path in sorted(journals)}
        return {path: entries for path, entries in found.items() if entries}, databases

    def _judged(self, path: str, journals: Mapping[str, Sequence[Entry]]) -> list[str]:
        """What is wrong with the database at `path`: with the journal that was read with it, or with one of
        all there are, where no start of this process read it."""
        stands = self._stands.get(path, CRASHED if self._changing.get(path) else CURRENT)
        if path not in self._pairs:
            theirs = list(journals.values())
        elif stands == OLDER:
            return ["the test says that it is an older copy, and a start reads it"]
        else:
            theirs = [entries for own, entries in journals.items() if own == self._pairs[path]]
        with _opened(path) as live:
            if live is not None:
                return _judge_file(self.product, live, theirs, self._refused, stands)
        unfinished = stands == CRASHED and not os.path.lexists(path) and all(len(one) == 1 for one in theirs)
        if path in self._pairs and theirs and not unfinished:
            return [f"no catalogue that can be compared with the {len(theirs[0])} entries of its journal"]
        return []

    def leaving(self, directory: str | os.PathLike[str]) -> None:
        """`directory` is about to be removed, which a test may do before it ends: the catalogues in it are
        judged now, with their journals."""
        if directory in _SCRATCH:
            return
        below = os.path.join(os.path.realpath(directory), "")
        journals, databases = self._stores()
        for path in sorted(databases | set(self._pairs) | self._damaged):
            if not path.startswith(below) or not os.path.exists(path):
                continue
            found = self._judged(path, journals)
            if path not in self._damaged:
                self.found += [f"{path}: {problem}" for problem in found]
            elif not found:
                self.found.append(f"{path}: the test says that it and its journal disagree, and they agree")
            with _opened(path) as live:
                if live is not None:
                    self._left.update(live.execute("SELECT catalogue_id FROM catalogue_meta WHERE id = 1").fetchone())
            self._pairs.pop(path, None)
            self._damaged.discard(path)

    def disagreements(self, catalogue: str | os.PathLike[str]) -> list[str]:
        """What is wrong now between the catalogue at this path and its journal."""
        return self._judged(os.path.realpath(catalogue), self._stores()[0])

    def breaks_on_purpose(self) -> None:
        """What the test breaks is the agreement of a journal and its catalogue, by a disabled guard of the
        product or around another watch: nothing of it is reported, and it is a failure when nothing
        disagrees."""
        self._on_purpose = True

    def check(self) -> list[str]:
        """What is wrong with the running controllers looked at so far and with the stores as they are."""
        journals, databases = self._stores()
        problems = list(dict.fromkeys(self.found))
        for path in sorted(databases | self._damaged):
            found = self._judged(path, journals)
            if path not in self._damaged:
                problems += [f"{path}: {problem}" for problem in found]
            elif not found:
                problems.append(f"{path}: the test says that it and its journal disagree, and they agree")
        # of a catalogue that is there, what is wrong is told above
        unread = self._ran - {_catalogue_of(entries) for entries in journals.values()}
        unread = unread and unread - self._about(databases)
        problems += [
            f"a controller ran on the catalogue {catalogue}, and the check read no journal of it"
            for catalogue in sorted(unread)
        ]
        problems += [] if self.journals_alone else self._bereft(journals, databases)
        if not self._on_purpose:
            return problems
        return [] if problems else ["the test says that it leaves the stores disagreeing, and it does not"]

    def _about(self, databases: Collection[str]) -> set[str]:
        """The ids of the catalogues that are judged: those there are, and those whose directory was removed."""
        about = set(self._left)
        for path in databases:
            with _opened(path) as live:
                if live is not None:
                    about.update(live.execute("SELECT catalogue_id FROM catalogue_meta WHERE id = 1").fetchone())
        return about

    def _bereft(self, journals: Mapping[str, Sequence[Entry]], databases: Collection[str]) -> list[str]:
        """The journals that no start of this process read and that no catalogue there is belongs to: their
        controller ran in another process, and its catalogue is gone. Of the others `_judged` tells."""
        unread = {path: entries for path, entries in journals.items() if path not in self._pairs.values()}
        about = self._about(databases) if unread else set()
        return [
            f"{path}: no catalogue that can be compared with the {len(entries)} entries of this journal"
            for path, entries in unread.items() if _catalogue_of(entries) not in about
        ]
