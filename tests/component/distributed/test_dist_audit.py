"""B.7, D.3: the audit writer, the rows beside a request binding and `backup`'s journal, on their own tables.

Each catalogue is a version 1 one migrated by migration 2, written through a `Ledger`; nothing in the
package calls these writers yet. After the writes the version 2 consistency check finds nothing.
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from ralphd.dist.controller import audit
from ralphd.dist.controller.ledger import Decision, Ledger
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import consistency, schema2

pytestmark = pytest.mark.component

AT = "2027-01-01T00:00:00+00:00"
TOKEN = audit.Principal("a" * 32, "ops", "operator")


def _catalogue(directory: Path) -> Path:
    path = directory / "catalogue.db"
    path.touch()
    store.create_catalogue(path, "0" * 32).close()
    conn = store.open_connection(path)
    store.migrate(conn, store.MIGRATIONS)
    conn.execute(
        "INSERT INTO api_tokens (token_id, name, role, actions, token_sha256, creator, created_at, expires_at, revoked_at, created_generation) VALUES (?, 'ops', 'operator', NULL, ?, 'local', 1, 2, NULL, 1)", (TOKEN.id, "0" * 64)
    )
    conn.execute("UPDATE catalogue_meta SET generation = 1")
    conn.close()
    return path


class _Catalogue:
    def __init__(self, directory: Path) -> None:
        self.path = _catalogue(directory)
        self.conn = store.open_connection(self.path)
        self.ledger = Ledger(self.conn, die=pytest.fail)

    def commit(self, decide) -> None:
        self.ledger.transition(lambda view: Decision(decide(view)))

    def rows(self, table: str, *columns: str) -> list[tuple]:
        return self.ledger.read(lambda view: view.rows(f"SELECT {', '.join(columns)} FROM {table} ORDER BY rowid"))

    def findings(self) -> list[str]:
        result, findings = consistency.inspect(self.path, migrations=store.MIGRATIONS)
        assert result.ok == (not findings), result
        return [str(f) for f in findings]


@pytest.fixture
def made(tmp_path):
    catalogue = _Catalogue(tmp_path)
    yield catalogue
    catalogue.conn.close()


def _submit(request_id: str = "r-1", **changes) -> audit.Request:
    fields = {"principal": TOKEN, "interface": "api", "action": "submit", "target": "run-1",
              "arguments": b'{"payload":{"secret":"text"}}', "request_id": request_id, "peer": "127.0.0.1"}
    return audit.Request(**{**fields, **changes})


def _backup(request_id: str = "b-1") -> audit.Request:
    return audit.Request(audit.LOCAL, "socket", "backup", arguments=b'{"path":"/tmp/b"}', request_id=request_id)


def test_an_accepted_write_has_a_binding_and_a_row_that_match(made):
    request = _submit()
    made.commit(lambda view: audit.acceptance_rows(view, request, at=AT, outcome={"run": "run-1"}))
    assert made.rows("request_bindings", "request_id", "principal", "action", "target", "digest", "state", "outcome",
                     "bound_generation") == [
        ("r-1", TOKEN.id, "submit", "run-1", hashlib.sha256(request.arguments).hexdigest(), "final",
         '{"run":"run-1"}', 2),
    ]
    assert made.rows("audit_log", "*") == [
        (1, AT, TOKEN.id, "ops", "operator", "api", "127.0.0.1", "submit", "run-1", "r-1", "accepted", None, "final",
         None, None, None, 1, None),
    ]
    assert made.findings() == []


def test_a_command_is_pending_and_its_row_holds_its_digest_not_its_arguments(made):
    arguments = b'{"text":"do not record me"}'
    made.commit(lambda view: audit.acceptance_rows(view, _submit(action="steer", arguments=arguments), at=AT))
    assert made.rows("request_bindings", "state", "outcome") == [("pending", None)]
    assert made.rows("audit_log", "state", "kind", "arguments_sha256", "arguments_length") == [
        ("pending", "steer", hashlib.sha256(arguments).hexdigest(), len(arguments)),
    ]
    assert not any("record me" in str(row) for row in made.rows("audit_log", "*"))


def test_a_write_without_a_request_id_has_its_row_alone(made):
    request = audit.Request(audit.Principal("bootstrap", "bootstrap", None), "offline", "first_admin", target=TOKEN.id)
    made.commit(lambda view: audit.acceptance_rows(view, request, at=AT))
    assert made.rows("request_bindings", "*") == []
    assert made.rows("audit_log", "action", "request_id", "outcome") == [("first_admin", None, "accepted")]
    assert made.findings() == []


@pytest.mark.parametrize("request_, outcome", [
    (_submit(), None),  # a final write needs what its retry is answered with
    (_submit(action="note"), {"ok": True}),  # a command's answer is its command binding's
    (_backup(), {"ok": True}),  # backup has its journal
    (_submit(principal=None), {"ok": True}),
    (_submit(request_id=None), {"ok": True}),
])
def test_a_binding_that_would_not_fit_is_refused_before_a_row(made, request_, outcome):
    with pytest.raises(ValueError):
        made.commit(lambda view: audit.acceptance_rows(view, request_, at=AT, outcome=outcome))
    assert made.rows("audit_log", "*") == []


def test_replays_and_refusals_are_rows_that_bind_nothing(made):
    made.commit(lambda view: audit.acceptance_rows(view, _submit(), at=AT, outcome={}))
    made.commit(lambda view: audit.replay_rows(view, _submit(), at=AT, state="final"))
    made.commit(lambda view: audit.refusal_rows(view, _submit("r-2"), at=AT, reason="stopped"))
    assert len(made.rows("request_bindings", "*")) == 1
    assert made.rows("audit_log", "number", "outcome", "reason", "state", "request_id") == [
        (1, "accepted", None, "final", "r-1"),
        (2, "replayed", None, "final", "r-1"),
        (3, "refused", "stopped", None, "r-2"),
    ]
    assert made.findings() == []


def test_a_caller_who_was_not_authenticated_leaves_nothing_it_claimed(made):
    claimed = audit.Request(None, "api", "submit", target="x" * 300, request_id="free text", peer="127.0.0.1")
    named = audit.Request(None, "worker", "connect", target="node-a", peer="127.0.0.1")
    a_run = audit.Request(None, "api", "resume", target="run-1", peer="127.0.0.1")
    too_long = audit.Request(None, "worker", "connect", target="n" * 256, peer="127.0.0.1")
    made.commit(lambda view: [*audit.refusal_rows(view, claimed, at=AT, reason="invalid", count=7),
                              *audit.refusal_rows(view, named, at=AT, reason="node_unknown"),
                              *audit.refusal_rows(view, a_run, at=AT, reason="invalid"),
                              *audit.refusal_rows(view, too_long, at=AT, reason="node_unknown")])
    assert made.rows("audit_log", "principal", "name", "role", "target", "request_id", "kind", "arguments_sha256",
                     "count") == [
        (None, None, None, None, None, None, None, 7),
        (None, None, None, "node-a", None, None, None, 1),
        (None, None, None, None, None, None, None, 1),
        (None, None, None, None, None, None, None, 1),
    ]
    assert made.findings() == []


def test_a_long_id_and_target_are_held_as_digests(made):
    long = "i" * 300
    made.commit(lambda view: audit.acceptance_rows(view, _submit(long, target=long), at=AT, outcome={}))
    held = f"sha256:{hashlib.sha256(long.encode()).hexdigest()}"
    assert made.rows("audit_log", "request_id", "target") == [(held, held)]
    assert made.rows("request_bindings", "request_id", "target") == [(long, long)]
    assert made.findings() == []


def test_ids_that_look_like_anothers_digest_are_held_apart(made):
    long = "i" * 300
    looks_so = f"sha256:{hashlib.sha256(long.encode()).hexdigest()}"
    for request_id in (long, looks_so):
        made.commit(lambda view, i=request_id: audit.acceptance_rows(view, _submit(i), at=AT, outcome={}))
        made.commit(lambda view, i=request_id: audit.backup_started(view, _backup(f"{i}-b"), at=AT))
    held = [row for (row,) in made.rows("audit_log", "request_id")]
    assert len(set(held)) == 4
    assert held[0] == looks_so
    assert made.findings() == []


@pytest.mark.parametrize("outcome", ["succeeded", "failed", "indeterminate"])
def test_a_binding_that_disagrees_with_its_backups_journal_is_refused(made, agreeing_stores, outcome):
    made.commit(lambda view: audit.backup_started(view, _backup(), at=AT))
    made.commit(lambda view: audit.backup_finished(view, "b-1", at=AT, outcome=outcome))
    assert made.findings() == []
    agreeing_stores.damaged(made.path)  # on purpose, which is what the check is to find
    conn = sqlite3.connect(made.path, isolation_level=None)  # the ledger's own lets no one else write
    conn.execute("UPDATE request_bindings SET state = 'pending', outcome = NULL WHERE request_id = 'b-1'")
    conn.close()
    assert made.findings() == ["request_states: request b-1 is pending, and its backup's journal has 1 outcomes"]


@pytest.mark.parametrize("outcome, reason", [("succeeded", None), ("failed", "backup_target")])
def test_a_backup_is_journalled_started_then_its_outcome(made, outcome, reason):
    made.commit(lambda view: audit.backup_started(view, _backup(), at=AT))
    assert made.ledger.read(lambda view: audit.backup_record(view, "b-1")) == {"outcome": "pending", "reason": None}
    assert made.rows("request_bindings", "state", "outcome", "target") == [("pending", None, None)]
    assert made.findings() == []
    made.commit(lambda view: audit.backup_finished(view, "b-1", at=AT, outcome=outcome, reason=reason))
    assert made.ledger.read(lambda view: audit.backup_record(view, "b-1")) == {"outcome": outcome, "reason": reason}
    assert made.rows("audit_log", "outcome", "reason", "principal", "interface", "action", "request_id", "target") == [
        ("started", None, "local", "socket", "backup", "b-1", None),
        (outcome, reason, "local", "socket", "backup", "b-1", None),
    ]
    assert made.findings() == []
    # an outcome is recorded once
    made.commit(lambda view: audit.backup_finished(view, "b-1", at=AT, outcome="indeterminate"))
    assert len(made.rows("audit_log", "*")) == 2


def test_an_unfinished_backup_is_recorded_indeterminate(made):
    for request_id in ("b-1", "b-2", "b-3"):
        made.commit(lambda view, i=request_id: audit.backup_started(view, _backup(i), at=AT))
    made.commit(lambda view: audit.backup_finished(view, "b-2", at=AT, outcome="succeeded"))
    made.commit(lambda view: audit.backups_unfinished(view, at=AT))
    assert made.ledger.read(lambda view: [audit.backup_record(view, i)["outcome"] for i in ("b-1", "b-2", "b-3")]) == [
        "indeterminate", "succeeded", "indeterminate",
    ]
    assert made.rows("audit_log", "number", "outcome", "request_id")[-2:] == [
        (5, "indeterminate", "b-1"), (6, "indeterminate", "b-3"),
    ]
    assert made.findings() == []
    made.commit(lambda view: audit.backups_unfinished(view, at=AT))
    assert len(made.rows("audit_log", "*")) == 6


def test_a_backup_asks_for_no_target_and_no_other_outcome(made):
    with pytest.raises(ValueError):
        made.commit(lambda view: audit.backup_started(view, _submit(action="backup"), at=AT))
    with pytest.raises(ValueError):
        made.commit(lambda view: audit.backup_finished(view, "b-1", at=AT, outcome="done"))
    assert made.ledger.read(lambda view: audit.backup_record(view, "b-1")) is None


@pytest.mark.parametrize("statement", [
    "UPDATE audit_log SET reason = 'x'",
    "DELETE FROM audit_log",
    "INSERT OR REPLACE INTO audit_log (number, at, interface, outcome, count) VALUES (1, 'x', 'api', 'refused', 1)",
    "INSERT INTO audit_log (number, at, interface, outcome, count) VALUES (1, 'x', 'api', 'refused', 1)",
])
def test_an_audit_row_is_never_changed(made, statement):
    made.commit(lambda view: audit.refusal_rows(view, _submit(), at=AT, reason="stopped"))
    before = made.rows("audit_log", "*")
    made.conn.close()
    conn = sqlite3.connect(made.path, isolation_level=None)
    try:
        with pytest.raises(sqlite3.IntegrityError, match="audit rows are never"):
            conn.execute(statement)
        assert conn.execute("SELECT * FROM audit_log").fetchall() == before
    finally:
        conn.close()


def test_the_rows_commit_with_their_effect_or_not_at_all(made):
    made.commit(lambda view: audit.acceptance_rows(view, _submit(), at=AT, outcome={}))

    def decide(view):
        rows = audit.acceptance_rows(view, _submit("r-2"), at=AT, outcome={})
        raise RuntimeError(f"the effect of {len(rows)} rows cannot be made")

    with pytest.raises(RuntimeError):
        made.commit(decide)
    assert made.rows("request_bindings", "request_id") == [("r-1",)]
    assert len(made.rows("audit_log", "*")) == 1
