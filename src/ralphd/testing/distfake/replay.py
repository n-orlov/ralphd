"""P.2.4's replay: the journal repeats the catalogue, and its facts agree with the rows.

The harness takes nothing of the product's store or controller (the import boundary): the test side
hands in how a journal is read and how an empty schema 3 catalogue is made (`Product`), and hooks the
watch to the product (`tests/component/distributed/stores_agree.py`).

`judge` runs the statements of a journal's entries, from the first to the one the catalogue says it
holds, into an empty schema 3 catalogue and compares the counted tables (`counted.EXCEPTIONS` says
which writes are not counted). Credentials are void in the replay, and a1's generation is not
compared. While it runs it judges each statement: its mark, what it reads, that it asks for no clock
or random value, and that it writes out the numbers SQLite would else choose. After each entry it
looks up what the entry's facts say in the rows, and at the end every row that means a fact has had
one.

`Watch` stands at the end of every distributed component test (the directory's `conftest.py`): it
judges every journal and catalogue the test leaves, so a scenario asks for nothing. Its `damaged` is for the
tests of the stores that make them disagree on purpose. It also asks, of a running controller, that a
live epoch without a link has an outage (`live_without_link`).
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import stat
import tempfile
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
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


def _left_to_sqlite(sql: str, table: str) -> bool:
    """Whether the insert `sql` leaves the number of its row in `table` to be chosen when it runs."""
    found = _INSERT.match(sql)
    if found is None:
        return True
    columns = [column.strip() for column in found[1].split(",")]
    values = _values(sql[found.end():])
    if len(values) != len(columns) or NUMBERED[table] not in columns:
        return True
    given = values[columns.index(NUMBERED[table])]
    return not (given == "?" or given.isdigit())


def statement_problems(one: Any, seen: Touched) -> list[str]:
    """What is wrong with a statement of an entry, of which SQLite says `seen`."""
    problems = []
    beyond = unlisted(seen)
    if one.counted and not beyond:
        problems.append("is marked counted and writes only what P.2.1 excepts")
    if not one.counted and beyond:
        problems.append(f"is marked excepted and writes {beyond}, which P.2.1 does not list")
    if one.counted:
        read = sorted({
            f"{table}.{column}" for action, table, column in seen
            if action == sqlite3.SQLITE_READ and _excepted(table, column)
        })
        if read:
            problems.append(f"is counted and reads the excepted {read}")
    unstable = sorted({name for action, _, name in seen if action == sqlite3.SQLITE_FUNCTION and name in UNSTABLE})
    if unstable:
        problems.append(f"asks for a clock or a random value: {unstable}")
    for table in sorted({table for action, table, _ in seen if action == sqlite3.SQLITE_INSERT and table in NUMBERED}):
        if _left_to_sqlite(one.sql, table):
            problems.append(f"leaves {table}.{NUMBERED[table]} to SQLite")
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
        unchecked=frozenset({"request", "principal"}), converted={"payload": _payload},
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
        {"run": "run_id", "epoch": "epoch", "kind": "kind", "assignment": "assignment_id", "arguments": "arguments"},
        may=frozenset({"assignment", "arguments"}), unchecked=frozenset({"principal"}),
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

Named = dict[str, set[tuple[Any, ...]]]  # fact name -> the columns of `MEANT` of the rows it found


def _rows(conn: sqlite3.Connection, table: str, columns: Sequence[str], where: Mapping[str, Any]) -> list[tuple]:
    asked = " AND ".join(f"{column} IS ?" for column in where) or "1"
    return conn.execute(f"SELECT {', '.join(columns)} FROM {table} WHERE {asked}", tuple(where.values())).fetchall()


def _node_problems(conn: sqlite3.Connection, fact: Mapping[str, Any]) -> list[str]:
    state, key = fact.get("state"), fact.get("public_key")
    if state not in NODE_STATES:
        return [f"its state is {state!r}"]
    installation = fact["installation"]
    if key is not None:
        current = int(state in ("registered", "rotated"))
        found = _rows(conn, "node_keys", ("current",), {"installation": installation, "public_key": key})
        if found != [(current,)]:
            return [f"a key that is {state} is not that of the rows, which say current {found}"]
    revoked = _rows(conn, "nodes", ("revoked_generation",), {"installation": installation})
    if state == "revoked" and revoked == [(None,)]:
        return ["the rows do not have the node revoked"]
    return []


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

    where = {column: value(key) for key, column in says.by.items() if key in fact}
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


# --- the replay and the comparison ----------------------------------------------------------------------


def _replay(conn: sqlite3.Connection, entries: Sequence[Entry]) -> list[str]:
    """Run the counted statements of `entries` into `conn` and judge them and the facts."""
    problems: list[str] = []
    named: Named = {}
    for entry in entries:
        conn.execute("BEGIN IMMEDIATE")
        for number, one in enumerate(entry.statements, 1):
            at = f"entry {entry.position}, statement {number}"
            try:
                seen = touched(conn, one.sql, one.params)
                if one.counted:
                    conn.execute(one.sql, one.params)
            except sqlite3.Error as exc:
                conn.execute("ROLLBACK")
                return [*problems, f"{at} cannot run in the replay: {exc}: {one.sql}"]
            problems += [f"{at} {problem}: {one.sql}" for problem in statement_problems(one, seen)]
        conn.execute("COMMIT")
        for fact in entry.facts:
            problems += [
                f"entry {entry.position}, fact `{fact['fact']}`: {problem}"
                for problem in fact_problems(conn, fact, named)
            ]
    return problems + unmeant(conn, named)


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def _records(conn: sqlite3.Connection, table: str, columns: Sequence[str]) -> list[dict[str, Any]]:
    return [dict(zip(columns, row, strict=True)) for row in _rows(conn, table, columns, {})]


def _compare(replayed: sqlite3.Connection, live: sqlite3.Connection) -> list[str]:
    """Where the counted tables of the catalogue differ from the replay's."""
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
        if table == "audit_log":
            # the numbers that counted refusals took are gaps in the replay
            taken = {row[columns.index("number")] for row in want}
            extra = [
                row for row in extra
                if row[columns.index("outcome")] != "refused" or row[columns.index("number")] in taken
            ]
        if lacking or extra:
            problems.append(
                f"{table} {columns} differs: the journal alone has {lacking[:3]}, the catalogue alone {extra[:3]}"
            )
    return problems


def _first_admin_mark(replayed: sqlite3.Connection, ours: list[dict], theirs: list[dict]) -> None:
    """The first admin's token is void in the replay, and a void one sets no mark (P.2.5)."""
    void = replayed.execute("SELECT 1 FROM api_tokens WHERE creator = 'bootstrap' AND void = 1").fetchone()
    if void and ours and theirs and ours[0]["first_admin_generation"] is None:
        theirs[0]["first_admin_generation"] = None


def judge(
    product: Product, entries: Sequence[Entry], live: sqlite3.Connection, scratch: str | os.PathLike[str]
) -> list[str]:
    """What is wrong between the journal `entries` and the catalogue `live`, which holds a position in it.
    `scratch` is an empty directory for the replay's catalogue."""
    position, digest, catalogue_id = live.execute(
        "SELECT position, digest, catalogue_id FROM catalogue_meta WHERE id = 1"
    ).fetchone()
    if position > len(entries):
        return [f"the catalogue is at entry {position}, and the journal has {len(entries)}"]
    if entries[position - 1].digest != digest:
        return [f"the catalogue has another digest than the journal at entry {position}"]
    path = Path(scratch) / "replay.db"
    path.touch()
    replayed = product.empty(path, catalogue_id, connect)
    try:
        replayed.execute("PRAGMA synchronous=OFF")
        problems = _replay(replayed, entries[:position])
        if any("cannot run in the replay" in problem for problem in problems):
            return problems
        return problems + _compare(replayed, live)
    finally:
        replayed.close()


# --- the stores a test leaves ---------------------------------------------------------------------------


def _is_database(path: str) -> bool:
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return False
        with open(path, "rb") as file:
            return file.read(len(_SQLITE_HEADER)) == _SQLITE_HEADER
    except OSError:
        return False


def _entries(product: Product, path: str) -> Sequence[Entry]:
    """The entries of the journal at `path`, none of what a start would not read."""
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return ()
        return product.entries(path)
    except Exception:  # an unreadable journal is refused by a start, and judged by the start's tests
        return ()


def _judge_file(product: Product, path: str, journals: Mapping[str, list[Sequence[Entry]]]) -> list[str]:
    """What is wrong between the database at `path` and every journal of its catalogue; empty when one
    of them agrees with it, and for a file that no journal is about."""
    with tempfile.TemporaryDirectory() as scratch:
        copy = os.path.join(scratch, "live.db")
        try:
            shutil.copyfile(path, copy)
            if os.path.isfile(f"{path}-wal"):
                shutil.copyfile(f"{path}-wal", f"{copy}-wal")
            live = sqlite3.connect(copy)
        except (OSError, sqlite3.Error):
            return []
        try:
            try:
                version, catalogue_id, position = live.execute(
                    "SELECT schema_version, catalogue_id, position FROM catalogue_meta WHERE id = 1"
                ).fetchone()
            except (sqlite3.Error, TypeError):
                return []  # not a catalogue that holds a position in a journal
            if version != 3 or position is None:
                return []
            found: list[str] = []
            for number, entries in enumerate(journals.get(catalogue_id, ())):
                beside = os.path.join(scratch, str(number))
                os.mkdir(beside)
                problems = judge(product, entries, live, beside)
                if not problems:
                    return []
                found = found or problems
            return found
        finally:
            live.close()


def _disagreements(product: Product, path: str, journals: Mapping[str, list[Sequence[Entry]]]) -> list[str]:
    # no journal: nothing to replay, and no file is opened
    return _judge_file(product, path, journals) if journals and _is_database(path) else []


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
        self._pairs: set[tuple[str, str]] = set()  # the journal and catalogue a start or `--init` read
        self._damaged: set[str] = set()

    def note(self, journal_path: str | os.PathLike[str], catalogue: str | os.PathLike[str]) -> None:
        """A start or `--init` read these stores."""
        self._pairs.add((os.fspath(journal_path), os.fspath(catalogue)))

    def look(self, controller: Any, ledger: Any) -> None:
        """A running controller, after its start or after a complete transition."""
        self.found += live_without_link(controller, ledger)

    def damaged(self, catalogue: str | os.PathLike[str]) -> None:
        """The test makes this catalogue and its journal disagree on purpose. It is judged still, and it
        is a failure when the two agree at the end."""
        self._damaged.add(os.path.realpath(catalogue))

    def _stores(self) -> tuple[dict[str, list[Sequence[Entry]]], set[str]]:
        """The entries of the journals there are, by their catalogue, and the databases there are."""
        journals = {os.path.realpath(path) for path, _ in self._pairs}
        databases = {os.path.realpath(path) for _, path in self._pairs}
        for root in self.roots:
            for directory, _, files in os.walk(root):
                for name in files:
                    path = os.path.realpath(os.path.join(directory, name))
                    if name == self.product.journal_name:
                        journals.add(path)
                    elif not name.endswith(("-wal", "-shm")):
                        databases.add(path)
        of_catalogue: dict[str, list[Sequence[Entry]]] = {}
        for path in sorted(journals):
            if entries := _entries(self.product, path):
                of_catalogue.setdefault(entries[0].facts[0]["catalogue"], []).append(entries)
        return of_catalogue, databases

    def disagreements(self, catalogue: str | os.PathLike[str]) -> list[str]:
        """What is wrong now between the catalogue at this path and its journal."""
        return _disagreements(self.product, os.path.realpath(catalogue), self._stores()[0])

    def check(self) -> list[str]:
        """What is wrong with the running controllers looked at so far and with the stores as they are."""
        journals, databases = self._stores()
        problems = list(dict.fromkeys(self.found))
        for path in sorted(databases | self._damaged):
            found = _disagreements(self.product, path, journals)
            if path not in self._damaged:
                problems += [f"{path}: {problem}" for problem in found]
            elif not found:
                problems.append(f"{path}: the test says that it and its journal disagree, and they agree")
        return problems
