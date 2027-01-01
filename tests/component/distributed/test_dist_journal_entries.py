"""What a journal entry of the controller's writers holds (P.2.1, P.2.4, P.2.5): all the statements of a
mixed change, numbers that the decision chose, and credentials only as void ones.

The ledger with journal and mark is that of `test_crash_points.py`; the product does not build it so yet.
Where a fact has no writer yet, the test adds it to the product's decision (`adding`). `agreeing_stores`
replays every journal at the end of each test.
"""

from __future__ import annotations

import ast
import dataclasses
import functools
import hashlib
import re
import sqlite3
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import audit, delivery, enrolment, first_admin, manifest_transition, tokens, writes
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Decision, Write
from ralphd.dist.controller.refusals import Refusals
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import journal, startup
from ralphd.testing.distfake import manifests, replay
from ralphd.testing.distfake.clock import FakeClock
from tests.component.distributed.test_crash_points import Died, Disk, Failing, register

pytestmark = pytest.mark.component

REPO = Path(__file__).resolve().parents[3]
CONTROLLER = REPO / "src" / "ralphd" / "dist" / "controller"
NODE = "inst-node-a"  # the installation that `register` gives node-a


@pytest.fixture
def disk(tmp_path):
    one = Disk(tmp_path)
    yield one
    one.gone()


def adding(monkeypatch, ledger, writes_of=lambda view: [], facts=()) -> None:
    """Every later decision of `ledger` also makes the writes of `writes_of` and says `facts`."""
    real = ledger.transition

    def transition(decide):
        def added(view):
            made = decide(view)
            return dataclasses.replace(made, writes=[*made.writes, *writes_of(view)], facts=list(facts))

        return real(added)

    monkeypatch.setattr(ledger, "transition", transition)


def last_marks(disk: Disk) -> list[tuple[str, bool]]:
    """The last entry's statements: the verb and table of each, and whether it is counted."""
    found = disk.entries()[-1].statements
    return [(re.match(r"(\w+)(?: INTO| OR REPLACE INTO)? (\w+)", one.sql).group(1, 2), one.counted) for one in found]


def lost_commit(disk: Disk, change) -> None:
    """`change` of a ledger whose catalogue fails to commit, after the mark, and the start after it."""
    ledger = disk.ledger(connect=functools.partial(sqlite3.connect, factory=Failing))
    disk.connections[-1].fails = "COMMIT"
    with pytest.raises(Died):
        change(ledger)
    assert disk.start() == startup.APPLY_LAST_ENTRY


# --- P.2.1: an entry of both kinds --------------------------------------------------------------------


def revocation(view) -> list[Write]:
    return [
        Write("UPDATE nodes SET revoked_generation = ? WHERE installation = ?", (view.next_generation, NODE)),
        Write("UPDATE node_keys SET current = 0 WHERE installation = ?", (NODE,)),
    ]


REVOKED = {"fact": "node", "installation": NODE, "name": "node-a", "public_key": "public-node-a", "state": "revoked"}


@pytest.mark.parametrize("commit", ["kept", "lost"])
def test_a_disconnect_with_a_counted_change_is_one_entry_of_all_its_statements(disk, monkeypatch, commit):
    disk.send(disk.ledger(), register())
    clock = FakeClock()
    before = len(disk.entries())

    def change(ledger):
        adding(monkeypatch, ledger, revocation, [REVOKED])
        delivery.record_disconnect(
            Controller(clock=clock), ledger, "node-a", 1, "closed", heard=clock.time(), installation=NODE
        )

    if commit == "kept":
        change(disk.ledger())
    else:
        lost_commit(disk, change)

    assert len(disk.entries()) == before + 1
    assert last_marks(disk) == [
        (("INSERT", "node_disconnects"), False),
        (("UPDATE", "nodes"), False),  # the contact
        (("UPDATE", "nodes"), True),
        (("UPDATE", "node_keys"), True),
        (("UPDATE", "catalogue_meta"), True),
    ]
    # applied to the catalogue one entry behind, it leaves what the lost commit would have left
    assert disk.row("SELECT COUNT(*), MAX(id) FROM node_disconnects") == (1, 1)
    assert disk.row("SELECT contact_at IS NOT NULL, revoked_generation IS NOT NULL FROM nodes") == (1, 1)


def reserved(view) -> Decision:
    generation = view.next_generation
    made = [
        Write(
            "INSERT INTO jobs (job_id, payload, payload_sha256, node, run_id, submitted_generation)"
            " VALUES ('job-1', ?, ?, 'node-a', 'run-1', ?)", (manifests.PAYLOAD, manifests.SHA, generation),
        ),
        Write(
            "INSERT INTO runs (run_id, owner_job, node, installation, created_generation)"
            " VALUES ('run-1', 'job-1', 'node-a', ?, ?)", (NODE, generation),
        ),
        Write(
            "INSERT INTO assignments (assignment_id, run_id, job_id, epoch, node, installation, catalogue_id,"
            " issue_generation, payload, payload_sha256, delivery)"
            " VALUES ('a-1', 'run-1', 'job-1', ?, 'node-a', ?, ?, ?, ?, ?, 'sent')",
            (
                view.number("assignments", "epoch", run_id="run-1"), NODE, view.catalogue_id, generation,
                manifests.PAYLOAD, manifests.SHA,
            ),
        ),
    ]
    fact = {
        "fact": "reserve", "assignment": "a-1", "job": "job-1", "run": "run-1", "epoch": 1, "owner": "node-a",
        "installation": NODE, "payload": "{}", "payload_sha256": manifests.SHA, "catalogue": view.catalogue_id,
        "generation": generation, "request": None, "principal": None,
    }
    return Decision(made, facts=[fact])


@pytest.mark.parametrize("commit", ["kept", "lost"])
def test_an_inventory_with_an_acceptance_is_one_entry_of_all_its_statements(disk, monkeypatch, commit):
    disk.send(disk.ledger(), register())
    disk.ledger().transition(reserved)
    catalogue, generation = disk.row("SELECT catalogue_id, generation FROM catalogue_meta")
    entry = manifests.assignment_entry(1, installation=NODE, catalogue=catalogue, generation=generation)
    hello = manifests.hello([entry], identity=NODE, catalogue=catalogue, generation=generation)
    proven = manifest_transition.Proven("key-node-a", "keys")
    before = len(disk.entries())
    admitted = []

    def change(ledger):
        adding(monkeypatch, ledger, facts=[{"fact": "accept", "assignment": "a-1", "run": "run-1", "epoch": 1}])
        admitted.append(manifest_transition.apply_hello(ledger, hello, proven, 1.0).outcome)

    if commit == "kept":
        change(disk.ledger())
        assert admitted == ["admitted"]
    else:
        lost_commit(disk, change)

    assert len(disk.entries()) == before + 1
    assert last_marks(disk) == [
        (("INSERT", "connection_attempts"), False),
        (("UPDATE", "assignments"), True),
        (("UPDATE", "nodes"), False),  # the contact
        (("UPDATE", "nodes"), False),  # the manifest's size
        (("UPDATE", "catalogue_meta"), True),
    ]
    assert disk.row("SELECT delivery FROM assignments") == ("accepted",)
    assert disk.row("SELECT attempt FROM connection_attempts") == (1,)
    assert disk.row("SELECT contact_at IS NOT NULL, manifest_bytes FROM nodes") == (1, len(hello.encode()))


# --- P.2.4: counted refusals between counted changes ----------------------------------------------------


def asked(action: str, request_id: str, **given) -> audit.Request:
    return audit.Request(
        audit.LOCAL, "socket", action, target=given.get("name", given.get("node")),
        arguments=repr(sorted(given.items())).encode(), request_id=request_id, given=given,
    )


def test_counted_refusals_between_counted_changes_leave_gaps_that_the_replay_takes(disk, agreeing_stores):
    controller = Controller(clock=FakeClock())
    refusals = Refusals(controller.clock)
    ledger = disk.ledger()
    for turn in (1, 2):
        tokens.create(controller, ledger, asked("token_create", f"r-{turn}", name=f"ops-{turn}", role="viewer"))
        for reason in ("invalid", "forbidden", "invalid"):  # the third waits for the minute's end
            refusals.tally(ledger, asked("submit", f"x-{turn}", name="run-1"), reason)
        writes.refused(controller, ledger, asked("submit", f"y-{turn}", name="run-1"), "invalid")
    refusals.write_counts(ledger)
    tokens.create(controller, ledger, asked("token_create", "r-3", name="ops-3", role="viewer"))

    journalled = [
        one.params[0] for entry in disk.entries() for one in entry.statements if "INTO audit_log" in one.sql
    ]
    # the numbers of the counted-refusal writer's rows are gaps, and its changes are no entries
    assert len(journalled) == 5  # those of the three tokens and the two refused writes
    assert disk.row("SELECT COUNT(*), MAX(number) FROM audit_log") == (9, 9)
    assert journalled == [1, 4, 5, 6, 9]
    assert disk.left() == (6, 6, 6)
    assert agreeing_stores.disagreements(disk.paths.catalogue) == []


def test_the_numbers_of_one_view_follow_one_another(disk):
    def decide(view):
        assert [view.number("queue", "position") for _ in range(3)] == [8, 9, 10]
        assert view.number("assignments", "epoch", run_id="run-1") == 1
        assert view.number("command_bindings", "rowid") == 1
        return Decision()

    def had(view):
        # a position that a row has had and that is gone is not given again (`AUTOINCREMENT`)
        return Decision([
            Write(
                "INSERT INTO jobs (job_id, payload, payload_sha256, run_id, submitted_generation)"
                " VALUES ('job-1', ?, ?, 'run-1', 1)", (manifests.PAYLOAD, manifests.SHA),
            ),
            Write("INSERT INTO queue (position, job_id) VALUES (?, 'job-1')", (7,)),
            Write("DELETE FROM queue"),
        ])

    ledger = disk.ledger()
    ledger.transition(had)
    ledger.transition(decide)


# --- P.2.5: the journal's tokens are void ----------------------------------------------------------------


def make(kind: str, controller, ledger, directory: Path) -> str:
    """One token of `kind` through the product's writer; the token where the writer hands it out."""
    if kind == "api":
        return tokens.create(controller, ledger, asked("token_create", "r-api", name="ops", role="viewer"))["token"]
    if kind == "enrolment":
        return enrolment.issue(controller, ledger, asked("enrolment_token", "r-node", node="node-a"))["token"]
    directory.mkdir(mode=0o700, exist_ok=True)
    path = directory / kind
    if kind == "first-admin":
        first_admin.start_step(controller, ledger, str(path))
    else:
        first_admin.recover(controller, ledger, str(path))
    return path.read_text().strip()


KINDS = ("api", "enrolment", "first-admin", "new-admin-token")


def table_of(kind: str) -> str:
    return "enrolment_tokens" if kind == "enrolment" else "api_tokens"


def test_no_token_and_no_digest_of_one_is_journalled(disk, tmp_path):
    controller = Controller(clock=FakeClock())
    ledger = disk.ledger()
    made = {kind: make(kind, controller, ledger, tmp_path / "tokens") for kind in KINDS}

    written = Path(disk.paths.journal).read_text()

    for kind, token in made.items():
        digest = hashlib.sha256(token.encode()).hexdigest()
        assert token not in written and digest not in written, kind
        token_id = token.split("_")[-2]
        assert disk.row(f"SELECT token_sha256, void FROM {table_of(kind)} WHERE token_id = '{token_id}'") == (digest, 0)
    assert disk.row("SELECT first_admin_generation IS NOT NULL FROM catalogue_meta") == (1,)


@pytest.mark.parametrize("kind", KINDS)
def test_the_entry_of_a_lost_commit_leaves_a_void_token_with_its_audit_row(disk, tmp_path, kind):
    controller = Controller(clock=FakeClock())

    lost_commit(disk, lambda ledger: make(kind, controller, ledger, tmp_path / "tokens"))

    assert disk.row(f"SELECT COUNT(*), token_sha256, void FROM {table_of(kind)}") == (1, None, 1)
    assert disk.row("SELECT COUNT(*) FROM audit_log") == (1,)
    assert disk.row("SELECT first_admin_generation FROM catalogue_meta") == (None,)
    if kind == "enrolment":
        assert disk.row("SELECT state FROM enrolment_tokens") == ("closed",)


# --- the structure: what the source's statements may not do ---------------------------------------------

# every column whose name could be a credential's, and whether it holds one
SENSITIVE = re.compile(r"token|sha256|secret|password|private|key|digest")
HOLDS_NO_CREDENTIAL = {
    ("api_tokens", "token_id"), ("enrolment_tokens", "token_id"), ("enrolment_tokens", "key_id"),
    ("node_keys", "key_id"), ("node_keys", "public_key"), ("jobs", "payload_sha256"),
    ("assignments", "payload_sha256"), ("audit_log", "arguments_sha256"), ("request_bindings", "digest"),
    ("catalogue_meta", "digest"),
}
CREDENTIALS = {("api_tokens", "token_sha256"), ("enrolment_tokens", "token_sha256")}


@pytest.fixture
def schema3_conn(tmp_path):
    (tmp_path / "empty.db").touch()
    conn = store.create_catalogue(tmp_path / "empty.db", manifests.CATALOGUE, store.MIGRATIONS, connect=replay.connect)
    yield conn
    conn.close()


def controller_sources() -> dict[str, str]:
    return {path.name: path.read_text() for path in sorted(CONTROLLER.glob("*.py"))}


def statements_of(sources: dict[str, str], conn):
    """Each `Write` of `sources`: where it is, the call, its SQL and what SQLite says it writes."""
    for name, text in sources.items():
        for call in ast.walk(ast.parse(text)):
            if isinstance(call, ast.Call) and getattr(call.func, "id", None) == "Write":
                sql = call.args[0]
                where = f"{name}:{call.lineno}"
                assert isinstance(sql, ast.Constant), f"{where}: a Write whose statement cannot be read"
                yield where, call, sql.value, replay.touched(conn, sql.value, (None,) * sql.value.count("?"))


def left_to_sqlite(sources: dict[str, str], conn) -> list[str]:
    found = []
    for where, _, sql, seen in statements_of(sources, conn):
        bound = journal.Statement(sql, (1,) * sql.count("?"), bool(replay.unlisted(seen)))
        found += [
            f"{where} {problem}" for problem in replay.statement_problems(bound, seen) if problem.startswith("leaves ")
        ]
    return found


def value_of(sql: str, column: str) -> str | None:
    """What the insert `sql` gives `column`, as it stands in the SQL."""
    found = replay._INSERT.match(sql)
    if found is None:
        return None
    columns = [one.strip() for one in found[1].split(",")]
    values = replay._values(sql[found.end():])
    return values[columns.index(column)] if column in columns and len(values) == len(columns) else None


def without_second_form(sources: dict[str, str], conn) -> list[str]:
    """The `Write`s that store a credential, or may, and give no void second form."""
    tables = {table for table, _ in CREDENTIALS}
    found = []
    for where, call, sql, seen in statements_of(sources, conn):
        stores = any(
            table in tables and (
                action == sqlite3.SQLITE_INSERT and value_of(sql, "token_sha256") != "NULL"
                or action == sqlite3.SQLITE_UPDATE and (table, column) in CREDENTIALS
            )
            for action, table, column in seen
        )
        second = [one.value for one in call.keywords if one.arg == "void"]
        if stores and (not second or isinstance(second[0], ast.Constant)):
            found.append(f"{where} stores a credential and gives no void form")
    return found


def test_no_statement_of_the_controller_leaves_a_number_to_sqlite(schema3_conn):
    assert left_to_sqlite(controller_sources(), schema3_conn) == []


def test_the_numbers_that_are_chosen_are_those_of_p_2_4():
    assert replay.NUMBERED == {
        "queue": "position", "command_bindings": "rowid", "request_bindings": "rowid", "node_disconnects": "id",
        "audit_log": "number", "assignments": "epoch",
    }


AUDIT = "INSERT INTO audit_log (number, at, interface, outcome, count) VALUES ({}, '', 'socket', 'x', 1)"


@pytest.mark.parametrize("sql", [
    "INSERT INTO queue (job_id, node) VALUES (?, ?)",
    "INSERT INTO command_bindings (command_id, run_id) VALUES (?, ?)",
    "INSERT OR REPLACE INTO request_bindings (request_id) VALUES (?)",
    "INSERT INTO node_disconnects (node, link, cause, at) VALUES (?, ?, ?, ?)",
    AUDIT.format("(SELECT COALESCE(MAX(number), 0) + 1 FROM audit_log)"),
    AUDIT.format("NULL"),
    "INSERT INTO assignments (assignment_id, epoch) VALUES (?, (SELECT MAX(epoch) + 1 FROM assignments))",
    "UPDATE assignments SET epoch = epoch + 1",
], ids=[
    "queue-position", "command-rowid", "request-rowid", "disconnect-id", "audit-by-an-expression", "audit-null",
    "epoch-by-an-expression", "epoch-in-an-update",
])
def test_the_structural_test_sees_a_number_left_to_sqlite(schema3_conn, sql):
    planted = {"planted.py": f"def decide(view):\n    return [Write({sql!r})]\n"}
    assert len(left_to_sqlite(planted, schema3_conn)) == 1


def test_only_the_queue_of_the_tables_that_never_reuse_a_number_loses_rows(schema3_conn):
    """Elsewhere the highest row says the highest number there has been, which `View.number` takes."""
    listing = "SELECT name FROM sqlite_master WHERE type = 'table' AND sql LIKE '%AUTOINCREMENT%'"
    never_again = {name for (name,) in schema3_conn.execute(listing)}
    deleted = {
        table for _, _, _, seen in statements_of(controller_sources(), schema3_conn)
        for action, table, _ in seen if action == sqlite3.SQLITE_DELETE
    }
    assert never_again == {"queue", "node_disconnects"}
    assert never_again & deleted == {"queue"}


def test_the_tables_that_hold_a_credential(schema3_conn):
    listing = "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    sensitive = {
        (table, row[1])
        for (table,) in schema3_conn.execute(listing).fetchall()
        for row in schema3_conn.execute(f"PRAGMA table_info({table})").fetchall()
        if SENSITIVE.search(row[1])
    }
    assert sensitive == CREDENTIALS | HOLDS_NO_CREDENTIAL
    assert {table for table, _ in CREDENTIALS} == set(replay.TOKEN_TABLES)


def test_every_write_of_a_credential_gives_its_void_form(schema3_conn):
    assert without_second_form(controller_sources(), schema3_conn) == []


@pytest.mark.parametrize("source", [
    'Write("INSERT INTO api_tokens (token_id, token_sha256) VALUES (?, ?)")',
    'Write("INSERT INTO enrolment_tokens (token_id, token_sha256) VALUES (?, ?)", void=None)',
    'Write("UPDATE api_tokens SET token_sha256 = ? WHERE token_id = ?")',
    'Write("INSERT INTO api_tokens VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)")',
], ids=["api", "enrolment", "an-update", "without-a-column-list"])
def test_the_structural_test_sees_a_credential_without_a_void_form(schema3_conn, source):
    planted = {"planted.py": f"def decide(view):\n    return [{source}]\n"}
    assert len(without_second_form(planted, schema3_conn)) == 1
