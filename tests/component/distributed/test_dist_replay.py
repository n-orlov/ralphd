"""P.2.4's replay check (`testing/distfake/replay.py`) and P.2.1's exceptions.

The check is shown on real stores made by `--init`, over changes that `Journalled` commits as P.2.2
orders them, for the product's ledger writes none that disagrees: a story that agrees, then one
disagreement of each kind. `agreeing_stores`, the fixture that ends every test of this directory, is
the check that judges them here.
"""

from __future__ import annotations

import ast
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist import admin
from ralphd.dist.controller import audit, writes
from ralphd.dist.controller import start as command
from ralphd.dist.controller.controller import Controller, NodeLink
from ralphd.dist.controller.ledger import Decision, Ledger, Records, Write
from ralphd.dist.controller.refusals import Refusals
from ralphd.dist.protocol import codec, counted
from ralphd.dist.protocol.clock import ControllerTime, SystemClock
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import initialise, journal, mark, startup
from ralphd.testing.distfake import manifests, replay
from ralphd.testing.distfake.clock import FakeClock
from tests.component.distributed import journalled, stores_agree
from tests.event_wait import wait_bound

pytestmark = pytest.mark.component

REPO = Path(__file__).resolve().parents[3]
NOW = "2027-01-01T00:00:00Z"
TUPLE = {"assignment": "a-1", "epoch": 1, "outcome": "failed", "evidence": "child", "final": 1}
ANSWER = {"answer": "ok", "result": None}
HASH = "f" * 64


class Journalled:
    """The stores `--init` made below `root`, and changes of them in P.2.2's order."""

    def __init__(self, root: Path) -> None:
        self.root = root
        for name in ("marks", "journal", "state"):
            (root / name).mkdir(mode=0o700, exist_ok=True)
        self.paths = startup.Paths(
            str(root / "marks" / "mark.json"), str(root / "journal" / "journal.jsonl"),
            str(root / "state" / "catalogue.db"),
        )
        initialise.init(self.paths, migrations=store.MIGRATIONS, now=lambda: 7)

    def change(self, counted=(), facts=(), *, excepted=(), live=None) -> None:
        """Append the entry of these statements and facts and commit them to the catalogue and the
        mark; `live` are the statements that the catalogue runs in their place."""
        statements = [journal.Statement(sql, params) for sql, params in counted]
        statements += [journal.Statement(sql, params, counted=False) for sql, params in excepted]
        writer = journal.Writer(self.paths.journal, journal.read(self.paths.journal))
        entry = writer.append(8, statements, facts)
        writer.close()
        ran = [(one.sql, one.params) for one in statements] if live is None else live
        self.run(*ran, (
            "UPDATE catalogue_meta SET position = ?, digest = ?, generation = generation + 1",
            (entry.position, entry.digest),
        ))
        found = mark.read(self.paths.mark)
        mark.replace(self.paths.mark, mark.Mark(mark.READY, found.journal, entry.position, entry.digest))

    def run(self, *statements) -> None:
        """Statements of the catalogue alone: what no entry holds."""
        conn = sqlite3.connect(self.paths.catalogue, isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            for sql, params in statements:
                conn.execute(sql, params)
            conn.execute("COMMIT")
        finally:
            conn.close()

    def ledger(self, act) -> None:
        """What `act` does with the product's ledger, which keeps another journal than this one: what it
        commits is in no entry of these stores."""
        conn = sqlite3.connect(self.paths.catalogue, isolation_level=None)
        held = conn.execute("SELECT position, digest FROM catalogue_meta WHERE id = 1").fetchone()
        try:
            with tempfile.TemporaryDirectory() as scratch:
                act(Ledger(conn, die=pytest.fail, records=elsewhere(Path(scratch), conn)))
        finally:
            conn.close()  # the ledger's, which bars it from writing now
            self.run(("UPDATE catalogue_meta SET position = ?, digest = ?", held))


def elsewhere(scratch: Path, conn: sqlite3.Connection) -> Records:
    """The records of a ledger over `conn` whose journal and mark are in `scratch`, outside the test's."""
    journal_path, mark_path = str(scratch / journal.NAME), str(scratch / "mark.json")
    catalogue_id = store.catalogue_id(conn)
    entry, line = journal.encode(1, None, 0, (), [journal.init_fact("a" * 32, catalogue_id)])
    journal.make(journal_path, f"{journal_path}.tmp", line)
    startup.set_position(conn, entry.position, entry.digest)
    writer = journal.Writer(journal_path, journal.read(journal_path))
    return Records(writer, "a" * 32, mark_path, ControllerTime(SystemClock()))


# a caller's submission: refused as a write, or counted by the counted-refusal writer, it makes one form of row
SUBMIT = audit.Request(audit.LOCAL, "socket", "submit")


def counted_refusal(one: Journalled, request: audit.Request = SUBMIT) -> None:
    one.ledger(lambda ledger: Refusals(SystemClock()).tally(ledger, request, "invalid"))


def refused_write(one: Journalled) -> None:
    one.ledger(lambda ledger: writes.refused(Controller(clock=SystemClock()), ledger, SUBMIT, "invalid"))


def refused_in_its_transition(one: Journalled) -> None:
    def refuse(view, at):
        raise admin.Refused("invalid", "no")

    def act(ledger):
        with pytest.raises(admin.Refused):
            writes.commit(Controller(clock=SystemClock()), ledger, SUBMIT, judge=refuse)

    one.ledger(act)


def node(name: str = "node-a", key: str = "aa", generation: int = 1):
    installation = f"inst-{name[-1]}"
    return [
        ("INSERT INTO nodes (name, installation, registered_generation) VALUES (?, ?, ?)",
         (name, installation, generation)),
        ("INSERT INTO node_keys (key_id, node, public_key, current, created_generation, installation)"
         " VALUES (?, ?, ?, 1, ?, ?)", (f"k-{name}", name, key, generation, installation)),
    ], [{"fact": "node", "installation": installation, "name": name, "public_key": key, "state": "registered"}]


def submission(number: int = 1):
    return [
        ("INSERT INTO jobs (job_id, payload, payload_sha256, node, run_id, submitted_generation)"
         " VALUES (?, ?, ?, ?, ?, ?)",
         (f"job-{number}", b"{}", manifests.SHA, "node-a", f"run-{number}", 2)),
        ("INSERT INTO queue (position, job_id, node) VALUES (?, ?, ?)", (number, f"job-{number}", "node-a")),
    ]


ASSIGNMENT = (
    "INSERT INTO assignments (assignment_id, run_id, job_id, epoch, node, installation, catalogue_id,"
    " issue_generation, payload, payload_sha256, delivery) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'sent')"
)


def reservation(catalogue_id: str, number: int = 1):
    values = (f"a-{number}", f"run-{number}", f"job-{number}", 1, "node-a", "inst-a", catalogue_id, 3, b"{}",
              manifests.SHA)
    fact = dict(zip(
        ("assignment", "run", "job", "epoch", "owner", "installation", "catalogue", "generation", "payload",
         "payload_sha256"),
        (*values[:8], "{}", manifests.SHA), strict=True,
    ))
    return [
        ("INSERT INTO runs (run_id, owner_job, node, installation, created_generation) VALUES (?, ?, ?, ?, ?)",
         (f"run-{number}", f"job-{number}", "node-a", "inst-a", 3)),
        (ASSIGNMENT, values),
        ("DELETE FROM queue WHERE job_id = ?", (f"job-{number}",)),
    ], [{"fact": "reserve", "request": None, "principal": None, **fact}]


def audit_row(number: int, outcome: str = "accepted"):
    return (
        "INSERT INTO audit_log (number, at, interface, outcome, count) VALUES (?, ?, 'socket', ?, 1)",
        (number, NOW, outcome),
    )


def binding(rowid: int = 7):
    return [
        ("INSERT INTO command_bindings (rowid, command_id, run_id, epoch, assignment_id, kind, arguments,"
         " bound_generation, principal, principal_name, legacy) VALUES (?, 'c-1', 'run-1', 1, 'a-1', 'note',"
         " '{}', 4, 'local', 'local', 0)", (rowid,)),
        ("INSERT INTO request_bindings (rowid, request_id, principal, action, target, digest, state,"
         " bound_generation) VALUES (?, 'c-1', 'local', 'note', 'run-1', ?, 'pending', 4)", (rowid, HASH)),
    ]


API_TOKEN = (
    "INSERT INTO api_tokens (token_id, name, role, token_sha256, void, creator, created_at, expires_at,"
    " created_generation) VALUES (?, ?, 'admin', ?, ?, ?, 1, 2, 5)"
)
ENROLMENT = (
    "INSERT INTO enrolment_tokens (token_id, node, token_sha256, void, state, creator, created_at, expires_at,"
    " created_generation) VALUES (?, 'node-c', ?, ?, ?, 'local', 1, 2, 5)"
)
MARK = "UPDATE catalogue_meta SET first_admin_generation = ? WHERE id = 1"
HOLD = "INSERT INTO holds (run_id, cause, installation, evidence, generation) VALUES ('run-1', ?, ?, '{}', 6)"


def held(cause: str, installation: str | None = "inst-a"):
    fact = {"fact": "hold", "run": "run-1", "cause": cause, "installation": installation, "evidence": "{}",
            "epochs": [1]}
    return [(HOLD, (cause, installation))], [fact]


def story(one: Journalled, wrong: dict[str, dict] | None = None) -> str:
    """One change of each kind that b1's writers make, the last entries of which leave a hold and a lifted
    one. `wrong` puts other values into the facts of a name."""
    wrong = wrong or {}

    def change(counted=(), facts=(), **more):
        one.change(counted, [{**fact, **wrong.get(fact["fact"], {})} for fact in facts], **more)

    catalogue_id = journal.read(one.paths.journal).entries[0].facts[0]["catalogue"]
    change(*node())
    change(submission())
    change(*reservation(catalogue_id))
    change(
        [("UPDATE assignments SET delivery = 'accepted' WHERE assignment_id = ?", ("a-1",))],
        [{"fact": "accept", "assignment": "a-1", "run": "run-1", "epoch": 1}],
        excepted=[("UPDATE nodes SET contact_at = ? WHERE name = ?", (NOW, "node-a"))],
    )
    command_fact = {"fact": "command", "command": "c-1", "run": "run-1", "epoch": 1, "assignment": "a-1",
                    "kind": "note", "arguments": "{}", "principal": "local"}
    change([*binding(), audit_row(1)], [command_fact])
    # uncounted changes: a counted refusal's row, whose number stays a gap, and history
    counted_refusal(one)
    one.run(("INSERT INTO events VALUES ('run-1', 1, 1, '{}')", ()))
    change(
        [("UPDATE command_bindings SET answer = ? WHERE command_id = ?",
          (codec.canonical_dumps(ANSWER).decode(), "c-1")),
         ("UPDATE request_bindings SET state = 'final' WHERE request_id = ?", ("c-1",)), audit_row(3)],
        [{"fact": "command_answer", "command": "c-1", "run": "run-1", "epoch": 1, "answer": ANSWER}],
    )
    change(
        [("INSERT INTO verdicts (run_id, epoch, assignment_id, outcome, tuple_json, final_position,"
          " committed_generation, clock) VALUES ('run-1', 1, 'a-1', 'failed', ?, 1, 6, 9)",
          (codec.canonical_dumps(TUPLE).decode(),))],
        [{"fact": "verdict", "run": "run-1", "epoch": 1, "outcome": "failed", "cause": None, "clock": 9,
          "tuple": TUPLE}],
        excepted=[("INSERT INTO event_cursors VALUES ('run-1', 1, 1)", ())],
    )
    change(*held("history_conflict"))
    change(*held("unknown_run", None))
    change(
        [("DELETE FROM holds WHERE run_id = ? AND cause = ?", ("run-1", "history_conflict"))],
        [{"fact": "hold_end", "run": "run-1", "cause": "history_conflict", "installation": "inst-a"}],
    )
    # tokens: the journal's are void, and what follows from that
    change(
        [(API_TOKEN, ("t-1", "first", None, 1, "bootstrap")), (ENROLMENT, ("e-1", None, 1, "closed"))],
        live=[(API_TOKEN, ("t-1", "first", HASH, 0, "bootstrap")), (MARK, (5,)),
              (ENROLMENT, ("e-1", HASH, 0, "open"))],
    )
    return catalogue_id


def test_a_story_of_every_writer_agrees(tmp_path, agreeing_stores):
    one = Journalled(tmp_path)
    story(one)
    assert agreeing_stores.check() == []


# --- what the check finds --------------------------------------------------------------------------------

OTHER_JOB = (
    "INSERT INTO jobs (job_id, payload, payload_sha256, node, run_id, submitted_generation)"
    " VALUES ('job-9', x'7b7d', ?, NULL, 'run-9', {})"
)

DISCONNECT = (
    "INSERT INTO node_disconnects (id, node, link, cause, at) VALUES (?, 'node-a', 1, 'closed', ?)", (None, NOW)
)

def job(generation: str = "7"):
    return (OTHER_JOB.format(generation), (manifests.SHA,))


def reserved_by_computing(one: Journalled, catalogue_id: str) -> None:
    one.change(submission(2))
    writes, facts = reservation(catalogue_id, 2)
    sql, values = writes[1]
    computed = "(SELECT COALESCE(MAX(epoch), 0) + 1 FROM assignments WHERE run_id = ?)"
    sql = sql.replace("(?, ?, ?, ?,", f"(?, ?, ?, {computed},")
    writes[1] = (sql, (*values[:3], values[1], *values[4:]))
    one.change(writes, facts)


# name -> what is done after the story, and words of the problem that the check must report
FINDS = {
    "a-statement-is-missing": (
        lambda one, _: one.change([job()], live=[job(), ("UPDATE nodes SET revoked_generation = 8", ())]),
        "nodes ['name'"),
    "a-row-that-no-entry-has": (lambda one, _: one.run(job()), "jobs ['job_id'"),
    "an-audit-row-that-no-entry-has": (lambda one, _: one.run(audit_row(9)), "audit_log ["),
    "a-refused-row-that-no-entry-has": (lambda one, _: one.run(audit_row(9, "refused")), "audit_log ["),
    "a-refused-write-that-no-entry-has": (lambda one, _: refused_write(one), "audit_log ["),
    "a-write-refused-in-its-transition-that-no-entry-has": (
        lambda one, _: refused_in_its_transition(one), "audit_log ["),
    "an-audit-row-is-lacking": (lambda one, _: one.change([audit_row(9)], live=[]), "audit_log ["),
    "a-clock-value": (
        lambda one, _: one.change([job("CAST(strftime('%s', 'now') AS INTEGER)")]), "asks for a clock"),
    "a-random-value": (lambda one, _: one.change([job("abs(random() % 9) + 1")]), "asks for a clock or a random"),
    "a-read-of-an-excepted-table": (
        lambda one, _: one.change([job("(SELECT COALESCE(MAX(seq), 7) FROM events)")]),
        "reads the excepted ['events.seq']"),
    "a-read-of-an-excepted-column": (
        lambda one, _: one.change([job("(SELECT COUNT(contact_at) + 1 FROM nodes)")]),
        "reads the excepted ['nodes.contact_at']"),
    "a-queue-position-left-to-sqlite": (
        lambda one, _: one.change([job(), ("INSERT INTO queue (job_id, node) VALUES ('job-9', NULL)", ())]),
        "leaves queue.position to SQLite"),
    "a-queue-position-bound-to-null": (
        lambda one, _: one.change([job(), ("INSERT INTO queue (position, job_id) VALUES (?, ?)", (None, "job-9"))]),
        "leaves queue.position to SQLite"),
    "a-queue-position-bound-to-null-after-another-value": (
        lambda one, _: one.change([
            job(), ("INSERT INTO queue (node, job_id, position) VALUES (COALESCE(?, '?'), ?, ?)", (None, "job-9", None)),
        ], live=[job(), ("INSERT INTO queue (position, job_id, node) VALUES (1, 'job-9', '?')", ())]),
        "leaves queue.position to SQLite"),
    "an-audit-number-bound-to-null": (
        lambda one, _: one.change([(audit_row(9)[0], (None, *audit_row(9)[1][1:]))]),
        "leaves audit_log.number to SQLite"),
    "a-rowid-bound-to-null": (
        lambda one, _: one.change([(
            "INSERT INTO request_bindings (rowid, request_id, principal, action, target, digest, state,"
            " bound_generation) VALUES (?, 'r-9', 'local', 'note', 'run-1', ?, 'final', 7)", (None, HASH))]),
        "leaves request_bindings.rowid to SQLite"),
    "the-id-of-an-excepted-row-bound-to-null": (
        lambda one, _: one.change([job()], excepted=[DISCONNECT]), "leaves node_disconnects.id to SQLite"),
    "a-number-computed-in-an-update": (
        lambda one, _: one.change([("UPDATE request_bindings SET rowid = rowid + 1 WHERE request_id = ?", ("c-1",))]),
        "leaves request_bindings.rowid to SQLite"),
    "a-read-of-the-audit-log": (
        lambda one, _: one.change([job("(SELECT MAX(number) + 1 FROM audit_log)")]),
        "reads the excepted ['audit_log.', 'audit_log.number']"),
    "a-read-of-the-generation": (
        lambda one, _: one.change([job("(SELECT generation + 1 FROM catalogue_meta)")]),
        "reads the excepted ['catalogue_meta.generation']"),
    "the-entry's-own-position-in-a-statement": (
        lambda one, _: one.change([("UPDATE catalogue_meta SET position = ?", (99,))]),
        "writes the entry's own position"),
    "an-epoch-computed-in-the-statement": (reserved_by_computing, "leaves assignments.epoch to SQLite"),
    "an-audit-number-computed-in-the-statement": (
        lambda one, _: one.change([(
            "INSERT INTO audit_log (number, at, interface, outcome, count)"
            " VALUES ((SELECT COALESCE(MAX(number), 0) + 1 FROM audit_log), ?, 'socket', 'accepted', 1)", (NOW,))]),
        "leaves audit_log.number to SQLite"),
    "a-rowid-of-a-request-binding-left-to-sqlite": (
        lambda one, _: one.change([(
            "INSERT INTO request_bindings (request_id, principal, action, target, digest, state, bound_generation)"
            " VALUES ('r-9', 'local', 'note', 'run-1', ?, 'final', 7)", (HASH,))]),
        "leaves request_bindings.rowid to SQLite"),
    "another-rowid-of-a-binding": (
        lambda one, _: one.run(("UPDATE command_bindings SET rowid = 8", ())), "command_bindings ['rowid'"),
    "a-row-that-means-a-fact-without-one": (
        lambda one, _: one.change(held("stale_epoch_live")[0]), "of holds has no fact `hold`"),
    "a-verdict-changed-by-a-later-entry-without-a-fact": (
        lambda one, _: one.change([("UPDATE verdicts SET clock = 10", ())]), "fact `verdict`, no longer"),
    "a-hold-ended-by-a-later-entry-without-a-fact": (
        lambda one, _: one.change([("DELETE FROM holds WHERE cause = 'unknown_run'", ())]), "fact `hold`, no longer"),
    "a-hold-that-its-end-leaves": (
        lambda one, _: one.change(
            facts=[{"fact": "hold_end", "run": "run-1", "cause": "unknown_run", "installation": None}]),
        "its row is still in holds"),
    "a-fact-with-a-key-that-no-rule-knows": (
        lambda one, _: one.change(
            held("stale_epoch_live")[0], [{**held("stale_epoch_live")[1][0], "since": 1}]),
        "unknown keys ['since']"),
    "a-fact-that-lacks-a-key": (
        lambda one, _: one.change(facts=[{"fact": "command_answer", "command": "c-1"}]), "lacks ['answer']"),
    "a-fact-without-a-rule": (
        lambda one, _: one.change(facts=[{"fact": "outage", "installation": "inst-a"}]), "no rule for it"),
    "a-row-of-a-table-without-a-rule": (
        lambda one, _: one.change([(
            "INSERT INTO outages (outage_id, installation, started, expiry) VALUES (1, 'inst-a', 1, 2)", ())]),
        "1 rows of outages"),
    "an-excepted-write-marked-counted": (
        lambda one, _: one.change([("UPDATE nodes SET contact_at = ?", (NOW,))]), "writes only what P.2.1 excepts"),
    "a-counted-write-marked-excepted": (
        lambda one, _: one.change(excepted=[job()]), "is marked excepted and writes ['jobs']"),
    "a-credential-in-the-journal": (
        lambda one, _: one.change([(API_TOKEN, ("t-2", "second", HASH, 0, "local"))]),
        "the journal holds a credential of api_tokens"),
    "a-statement-that-cannot-run": (
        lambda one, _: one.change([("INSERT INTO queue (position, job_id) VALUES (1, 'job-0')", ())], live=[]),
        "cannot run in the replay"),
    "a-catalogue-past-the-journal": (
        lambda one, _: one.run(("UPDATE catalogue_meta SET position = 99", ())), "is at entry 99"),
    "another-digest": (
        lambda one, _: one.run(("UPDATE catalogue_meta SET digest = ?", (HASH,))), "another digest"),
}


@pytest.mark.parametrize("case", FINDS)
def test_the_check_finds(tmp_path, agreeing_stores, case):
    plant, words = FINDS[case]
    one = Journalled(tmp_path)
    plant(one, story(one))
    agreeing_stores.damaged(one.paths.catalogue)
    found = agreeing_stores.disagreements(one.paths.catalogue)
    assert any(words in problem for problem in found), found


# for each fact that has a rule: a value that its rows do not have
DISAGREEING = {
    "node": {"public_key": "bb"},
    "reserve": {"owner": "node-b"},
    "accept": {"epoch": 2},
    "verdict": {"outcome": "succeeded"},
    "command": {"kind": "pause"},
    "command_answer": {"answer": {"answer": "refused", "result": None}},
    "hold": {"evidence": '{"other": 1}'},
    "hold_end": {"cause": "unknown_run", "installation": None},
}


def test_every_rule_has_a_disagreeing_fact():
    assert set(DISAGREEING) == set(replay.SAYS)


@pytest.mark.parametrize("name", DISAGREEING)
def test_the_check_finds_a_fact_that_disagrees_with_its_rows(tmp_path, agreeing_stores, name):
    one = Journalled(tmp_path)
    story(one, {name: DISAGREEING[name]})
    agreeing_stores.damaged(one.paths.catalogue)
    found = agreeing_stores.disagreements(one.paths.catalogue)
    assert any(f"fact `{name}`" in problem for problem in found), found


def test_what_the_counted_refusal_writer_makes_is_told_from_an_ordinary_refusal_of_one_form(
        tmp_path, agreeing_stores):
    """P.2.1 knows the rows by their writer: these two differ in the number and the time alone."""
    one = Journalled(tmp_path)
    counted_refusal(one)
    counted_refusal(one, audit.Request(None, "worker", "read", peer="127.0.0.1"))
    assert agreeing_stores.check() == []
    refused_write(one)
    with sqlite3.connect(one.paths.catalogue) as conn:
        rows = [row[2:] for row in conn.execute("SELECT * FROM audit_log ORDER BY number")]
    conn.close()
    assert rows[0] == rows[2] != rows[1]
    agreeing_stores.damaged(one.paths.catalogue)
    [found] = agreeing_stores.disagreements(one.paths.catalogue)
    assert "the catalogue alone [(3," in found


def test_a_minute_of_counted_refusals_written_in_one_transition_is_excepted(tmp_path, agreeing_stores):
    one = Journalled(tmp_path)

    def act(ledger):
        refusals = Refusals(FakeClock())
        for reason in ("invalid", "forbidden") * 3:
            refusals.tally(ledger, SUBMIT, reason)
        refusals.write_counts(ledger)

    one.ledger(act)
    with sqlite3.connect(one.paths.catalogue) as conn:
        assert conn.execute("SELECT SUM(count), COUNT(*) FROM audit_log").fetchone()[0] == 6
    conn.close()
    assert agreeing_stores.check() == []


def test_numbers_written_out_anywhere_in_a_statement_agree(tmp_path, agreeing_stores):
    """As a literal, and as a value bound after other question marks and after one that is text."""
    one = Journalled(tmp_path)
    one.change(*node())
    one.change([
        job(),
        ("INSERT INTO queue (job_id, node, position) VALUES (COALESCE(?, '?'), ?, ?)", ("job-9", None, 4)),
        ("UPDATE queue SET node = ?, position = ? WHERE job_id = ?", ("node-a", 5, "job-9")),
        ("UPDATE queue SET position = 6", ()),
    ])
    assert agreeing_stores.check() == []


def test_a_cause_that_is_held_again_agrees(tmp_path, agreeing_stores):
    one = Journalled(tmp_path)
    story(one)
    one.change(*held("history_conflict"))
    assert agreeing_stores.check() == []


def test_a_reservation_says_whose_request_it_goes_back_to(tmp_path, agreeing_stores):
    one = Journalled(tmp_path)
    catalogue_id = journal.read(one.paths.journal).entries[0].facts[0]["catalogue"]
    one.change(*node())
    asked = (
        "INSERT INTO request_bindings (rowid, request_id, principal, action, target, digest, state, outcome,"
        " bound_generation) VALUES (1, 'r-1', 'local', 'submit', NULL, ?, 'final', '{}', 2)", (HASH,))
    one.change([*submission(), asked])
    statements, [fact] = reservation(catalogue_id)
    one.change(statements, [{**fact, "request": "r-1", "principal": "local"}])
    assert agreeing_stores.check() == []
    one.change(facts=[{**fact, "request": "r-1", "principal": "another"}])
    agreeing_stores.damaged(one.paths.catalogue)
    found = agreeing_stores.disagreements(one.paths.catalogue)
    assert any("its request 'r-1' is by 'another'" in problem for problem in found), found


def test_a_node_fact_says_the_state_of_its_key(tmp_path, agreeing_stores):
    one = Journalled(tmp_path)
    story(one)
    revoked = {"fact": "node", "installation": "inst-a", "name": "node-a", "public_key": "aa", "state": "revoked"}
    one.change(
        [("UPDATE nodes SET revoked_generation = 7", ()), ("UPDATE node_keys SET current = 0", ())], [revoked])
    assert agreeing_stores.check() == []
    one.change(facts=[{**revoked, "state": "registered"}])
    agreeing_stores.damaged(one.paths.catalogue)
    found = agreeing_stores.disagreements(one.paths.catalogue)
    assert any("a key that is registered" in problem for problem in found), found


def test_a_node_fact_says_no_key_only_of_a_registration_without_one(tmp_path, agreeing_stores):
    one = Journalled(tmp_path)
    story(one)
    keyless = {"fact": "node", "installation": "inst-k", "name": "node-k", "public_key": None, "state": "registered"}
    one.change(
        [("INSERT INTO nodes (name, installation, registered_generation) VALUES ('node-k', 'inst-k', 5)", ())],
        [keyless])
    assert agreeing_stores.check() == []
    one.change(facts=[{**keyless, "installation": "inst-a", "name": "node-a"}])  # it has a current key
    agreeing_stores.damaged(one.paths.catalogue)
    found = agreeing_stores.disagreements(one.paths.catalogue)
    assert any("it says no key" in problem for problem in found), found


def test_a_catalogue_declared_damaged_that_agrees_is_a_failure(tmp_path):
    one = Journalled(tmp_path)
    watch = replay.Watch(stores_agree.PRODUCT)
    watch.roots.append(tmp_path)
    watch.damaged(one.paths.catalogue)
    assert any("they agree" in problem for problem in watch.check())


# --- the end of an ordinary scenario -----------------------------------------------------------------

def configured(one: Journalled, short: Path) -> Path:
    """The configuration of a controller on the stores of `one`, whose socket is in `short`."""
    path = one.root / "controller.json"
    path.write_bytes(codec.canonical_dumps({
        "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": one.paths.catalogue,
        "journal_dir": str(one.root / "journal"), "marks_dir": str(one.root / "marks"),
        "admin_socket": str(short / "s"), "heartbeat_interval": 5, "heartbeat_deadline": 15,
        "auth": "none", "node_auth": "none",
    }))
    return path


def scenario(tmp_path: Path, short: Path) -> Journalled:
    """The stores of `--init`, a node and a job, and a start of the controller on them by its command.
    `short` keeps the catalogue as it was at each position."""
    one = Journalled(tmp_path)

    def keep(position: int) -> None:
        shutil.copyfile(one.paths.catalogue, short / f"at-{position}.db")

    keep(1)
    path = configured(one, short)
    served = []

    async def serve(controller, config, ledger) -> None:
        served.append(ledger.read(lambda view: view.one("SELECT COUNT(*) FROM queue"))[0])

    one.change(*node())
    keep(2)
    one.change(submission())
    keep(3)
    assert command.main([str(path)], serve=serve) == 0
    assert served == [1]
    return one


def test_the_end_of_an_ordinary_scenario_reports_a_disagreement(
        agreeing_stores, tmp_path_factory, monkeypatch):
    """What every test of this directory ends with, run here around a scenario that leaves a journal and
    rows that disagree and says nothing about it: its end fails."""
    root = tmp_path_factory.mktemp("ordinary")
    end = stores_agree.to_the_end(root, monkeypatch)
    next(end)
    one = scenario(root, tmp_path_factory.mktemp("s"))
    one.run(("DELETE FROM queue", ()))
    with pytest.raises(AssertionError, match=r"queue \['position', 'job_id', 'node'\] differs"):
        next(end)
    agreeing_stores.damaged(one.paths.catalogue)  # this test's own end sees it too, and is told


def test_the_end_of_a_scenario_reports_a_controller_whose_journal_it_did_not_read(
        tmp_path_factory, monkeypatch):
    """A controller writes a catalogue whose stores lie outside what the scenario's end looks at, and no start
    that it watches reads them: the end says so, and does not pass it over."""
    catalogue = tmp_path_factory.mktemp("elsewhere") / "catalogue.db"
    journalled.init_catalogue(catalogue)
    conn = store.open_connection(catalogue)
    ledger = Ledger(conn, die=pytest.fail)  # composed outside the scenario, which is not told of its journal
    end = stores_agree.to_the_end(tmp_path_factory.mktemp("ordinary"), monkeypatch)
    next(end)
    fact = {"fact": "node", "installation": "inst-a", "name": "node-a", "public_key": None, "state": "registered"}

    ledger.transition(lambda view: Decision([Write(
        "INSERT INTO nodes (name, installation, registered_generation) VALUES ('node-a', 'inst-a', 1)", fact=fact
    )]))

    with pytest.raises(AssertionError, match="a controller ran on the catalogue .* read no journal of it"):
        next(end)
    conn.close()


# a start of the controller by its command, that registers a node while it serves, and then ends
CONTROLLER = """
import sys
from ralphd.dist.controller import start
from ralphd.dist.controller.ledger import Decision, Write

FACT = {"fact": "node", "installation": "inst-c", "name": "node-c", "public_key": None, "state": "registered"}

async def serve(controller, config, ledger):
    ledger.transition(lambda view: Decision([Write(
        "INSERT INTO nodes (name, installation, registered_generation) VALUES ('node-c', 'inst-c', ?)",
        (view.next_generation,), fact=FACT)]))

def run(config):
    return start.main([config], serve=serve)
"""


def in_this_process(config: Path) -> None:
    here: dict = {}
    exec(CONTROLLER, here)
    assert here["run"](str(config)) == 0


def in_a_child(config: Path) -> None:
    done = subprocess.run(
        [sys.executable, "-c", f"{CONTROLLER}\nsys.exit(run(sys.argv[1]))", str(config)],
        capture_output=True, text=True, timeout=wait_bound(), check=False,
    )
    assert done.returncode == 0, done.stderr


def no_stores(one: Journalled) -> None:
    for path in (one.paths.catalogue, one.paths.journal, one.paths.mark):
        os.unlink(path)


# what becomes of a controller's stores, which lie where the scenario's end has no reason to look -> what it says
ELSEWHERE = {
    "left-as-they-are": (lambda one: None, None),
    "gone-before-the-end": (no_stores, "a controller ran on the catalogue .* read no journal of it"),
    "the-journal-gone": (lambda one: os.unlink(one.paths.journal), "no journal that can be read is about this"),
    "the-rows-changed": (lambda one: one.run(("DELETE FROM nodes", ())), "nodes .* differs: the journal alone has"),
    "the-rows-changed-and-their-directory-removed": (
        lambda one: [one.run(("DELETE FROM nodes", ())), shutil.rmtree(one.root)],
        "nodes .* differs: the journal alone has"),
}


@pytest.mark.parametrize("what", ELSEWHERE)
@pytest.mark.parametrize("controller", [in_this_process, in_a_child])
def test_the_end_of_a_scenario_reads_the_journal_of_a_controller_wherever_it_ran(
        agreeing_stores, tmp_path_factory, monkeypatch, controller, what):
    """The product's controller runs by its command on stores that the scenario has told nobody of: its end
    reads their journal all the same, and where there is none left to read says so."""
    becomes, words = ELSEWHERE[what]
    short = tmp_path_factory.mktemp("s")
    one = Journalled(tmp_path_factory.mktemp("elsewhere"))
    with monkeypatch.context() as patch:
        end = stores_agree.to_the_end(tmp_path_factory.mktemp("ordinary"), patch)
        next(end)
        controller(configured(one, short))
        assert len(journal.read(one.paths.journal).entries) == 2
        becomes(one)
        if words is None:
            assert next(end, "passed") == "passed"
            return
        with pytest.raises(AssertionError, match=words):
            next(end)
    if (controller, what) != (in_a_child, "gone-before-the-end"):  # this test's own end watched them too
        agreeing_stores.breaks_on_purpose()


def test_a_controller_that_ran_with_no_test_to_hear_of_it_is_reported(tmp_path_factory, monkeypatch):
    """A module's fixture starts one before any test's watch: unless the module has its own, each test says so."""
    one, short = Journalled(tmp_path_factory.mktemp("elsewhere")), tmp_path_factory.mktemp("s")
    with monkeypatch.context() as patch:
        unheard = next(outside := stores_agree.outside_every_test(patch))
        assert unheard() == []
        in_a_child(configured(one, short))
        [found] = unheard()
        assert one.paths.catalogue in found and "no watch" in found
        outside.close()


def test_a_child_that_was_killed_in_a_change_may_lack_its_commit_and_no_other(tmp_path, agreeing_stores):
    """A child's controller says when a change begins and ends, so a catalogue one entry behind is excused
    only where the change that wrote the entry did not end."""
    one = Journalled(tmp_path)
    one.change(*node())
    watch = replay.Watch(stores_agree.PRODUCT)
    catalogue_id = journal.read(one.paths.journal).entries[0].facts[0]["catalogue"]
    watch.ran(catalogue_id, one.paths.catalogue, one.paths.journal)
    watch.changing(one.paths.catalogue, True)
    watch.changing(one.paths.catalogue, False)
    watch.changing(one.paths.catalogue, True)
    lost_commit(one, submission())
    assert watch.check() == []
    watch.changing(one.paths.catalogue, False)
    assert any("it lacks 1" in problem for problem in watch.check())
    watch.ran(catalogue_id, one.paths.catalogue, one.paths.journal)  # the next start applied the entry, it says
    assert any("it lacks 1" in problem for problem in watch.check())
    agreeing_stores.damaged(one.paths.catalogue)


def an_older_schema(one: Journalled, kept: Path) -> None:
    os.unlink(one.paths.catalogue)
    Path(one.paths.catalogue).touch()
    store.create_catalogue(one.paths.catalogue, manifests.CATALOGUE, store.MIGRATIONS[:2]).close()


def older_stores_beside(one: Journalled, kept: Path) -> None:
    """The first catalogue put back, and a backup of the journal from its time, which agrees with it."""
    shutil.copyfile(kept / "at-1.db", one.paths.catalogue)
    (one.root / "backup").mkdir()
    first = Path(one.paths.journal).read_bytes().splitlines(keepends=True)[0]
    (one.root / "backup" / journal.NAME).write_bytes(first)


def a_wrong_fact_past_the_catalogue(one: Journalled, kept: Path) -> None:
    """The last entry's fact names another key than its rows, and the catalogue is the one before it."""
    statements, facts = node("node-b")
    one.change(statements, [{**facts[0], "public_key": "bb"}])
    shutil.copyfile(kept / "at-3.db", one.paths.catalogue)


# what an ordinary scenario leaves behind of its stores, after a start that took them -> what its end says
LEAVES = {
    "a-catalogue-two-behind": (
        lambda one, kept: shutil.copyfile(kept / "at-1.db", one.paths.catalogue),
        r"at entry 1, and the journal has 3: it lacks 2(.|\n)*jobs \[(.|\n)*queue \["),
    "a-catalogue-one-behind": (
        lambda one, kept: shutil.copyfile(kept / "at-2.db", one.paths.catalogue),
        r"at entry 2, and the journal has 3: it lacks 1(.|\n)*jobs \[(.|\n)*queue \["),
    "a-catalogue-behind-and-a-journal-as-old": (older_stores_beside, "at entry 1, and the journal has 3"),
    "a-wrong-fact-past-the-catalogue": (a_wrong_fact_past_the_catalogue, r"entry 4, fact `node`: a key that is"),
    "a-catalogue-of-an-older-schema": (an_older_schema, "no catalogue that can be compared with the 3 entries"),
    "no-catalogue": (
        lambda one, kept: os.unlink(one.paths.catalogue), "no catalogue that can be compared with the 3 entries"),
    "no-journal": (lambda one, kept: os.unlink(one.paths.journal), "no journal that can be read"),
    "a-journal-with-a-bad-line-before-its-end": (
        lambda one, kept: Path(one.paths.journal).write_bytes(
            Path(one.paths.journal).read_bytes().replace(b'"position":2', b'"position":7')),
        "no journal that can be read"),
}


@pytest.mark.parametrize("what", LEAVES)
def test_the_end_of_an_ordinary_scenario_looks_at_every_entry_of_the_journal(
        agreeing_stores, tmp_path_factory, monkeypatch, what):
    """What a start took and the scenario then loses or puts back hides no committed entry."""
    leave, words = LEAVES[what]
    root, short = tmp_path_factory.mktemp("ordinary"), tmp_path_factory.mktemp("s")
    end = stores_agree.to_the_end(root, monkeypatch)
    watch = next(end)
    one = scenario(root, short)
    assert watch.check() == []
    leave(one, short)
    with pytest.raises(AssertionError, match=words):
        next(end)
    agreeing_stores.damaged(one.paths.catalogue)


def lost_commit(one: Journalled, *change) -> None:
    """What a kill between the mark and the catalogue's commit leaves of this change."""
    before = Path(one.paths.catalogue).read_bytes()
    one.change(*change)
    Path(one.paths.catalogue).write_bytes(before)


def test_a_commit_that_a_crash_lost_is_judged_with_the_entry_that_the_next_start_applies(tmp_path, agreeing_stores):
    one = Journalled(tmp_path)
    one.change(*node())
    agreeing_stores.crashed(one.paths.catalogue)
    assert agreeing_stores.check() == []  # the crash may have come before the change, or after all of it
    lost_commit(one, submission())
    assert agreeing_stores.check() == []


def test_an_init_that_a_crash_ended_may_have_named_its_journal_alone(tmp_path, agreeing_stores):
    one = Journalled(tmp_path)
    os.unlink(one.paths.catalogue)
    [found] = agreeing_stores.check()
    assert "no catalogue that can be compared with the 1 entries" in found
    agreeing_stores.crashed(one.paths.catalogue)
    assert agreeing_stores.check() == []


def test_a_journal_whose_controller_ran_elsewhere_misses_its_catalogue(tmp_path, agreeing_stores):
    """No start of this process read these stores, so only the journal says that there was a catalogue."""
    one = Journalled(tmp_path)
    one.change(*node())
    watch = replay.Watch(stores_agree.PRODUCT)
    watch.roots.append(tmp_path)
    assert watch.check() == []
    os.unlink(one.paths.catalogue)
    agreeing_stores.damaged(one.paths.catalogue)
    [found] = watch.check()
    assert "no catalogue that can be compared with the 2 entries of this journal" in found
    watch.journals_alone = True
    assert watch.check() == []


CRASHED = {
    "a-wrong-fact": (
        lambda one: lost_commit(one, node("node-b")[0], [{**node("node-b")[1][0], "public_key": "bb"}]),
        "entry 3, fact `node`"),
    "a-row-that-no-entry-has": (lambda one: [lost_commit(one, submission()), one.run(job())], "jobs ['job_id'"),
    "an-entry-that-does-not-apply": (
        lambda one: [lost_commit(one, submission()), one.run(submission()[0])], "entry 3 cannot run in the catalogue"),
    "no-catalogue-beside-more-than-the-first-entry": (
        lambda one: os.unlink(one.paths.catalogue), "no catalogue that can be compared with the 2 entries"),
    "two-entries-lost": (
        lambda one: lost_commit(one, submission()) or lost_commit(one, [job()]), "it lacks 2"),
}


@pytest.mark.parametrize("case", CRASHED)
def test_a_crash_excuses_no_more_than_the_lost_commit(tmp_path, agreeing_stores, case):
    leave, words = CRASHED[case]
    one = Journalled(tmp_path)
    one.change(*node())
    agreeing_stores.crashed(one.paths.catalogue)
    leave(one)
    agreeing_stores.damaged(one.paths.catalogue)
    found = agreeing_stores.disagreements(one.paths.catalogue)
    assert any(words in problem for problem in found), found


def test_an_older_copy_of_a_catalogue_is_judged_at_its_own_position(tmp_path, agreeing_stores):
    """A backup that a test makes says so, and then only what its entries do not say is a difference."""
    one = Journalled(tmp_path)
    one.change(*node())
    copy = tmp_path / "backup.db"
    shutil.copyfile(one.paths.catalogue, copy)
    one.change(submission())
    [found] = [problem for problem in agreeing_stores.check() if "it lacks" in problem]
    assert str(copy) in found
    agreeing_stores.older(copy)
    assert agreeing_stores.check() == []
    with sqlite3.connect(copy) as conn:
        conn.execute(*job())
    conn.close()
    assert any("jobs ['job_id'" in problem for problem in agreeing_stores.disagreements(copy))
    copy.unlink()
    agreeing_stores.older(one.paths.catalogue)  # which `--init` read
    assert agreeing_stores.disagreements(one.paths.catalogue) != []
    agreeing_stores.damaged(one.paths.catalogue)


# --- a running controller ----------------------------------------------------------------------------


def live_catalogue(path: Path, migrations) -> sqlite3.Connection:
    path.touch()
    conn = store.create_catalogue(path, manifests.CATALOGUE, migrations)
    manifests.seed_catalogue(conn)
    return conn


def uncovered(found: list[str]) -> list[str]:
    return sorted({problem.split()[1] for problem in found})


def test_a_live_epoch_without_a_link_is_looked_for_after_each_transition(tmp_path, monkeypatch, agreeing_stores):
    monkeypatch.setattr(replay, "LIVE_WITHOUT_LINK_ON", True)
    watch = stores_agree.watch(monkeypatch)
    conn = live_catalogue(tmp_path / "c.db", store.MIGRATIONS)
    controller, ledger = Controller(clock=SystemClock()), Ledger(conn)
    every = [f"run-{n}" for n in range(1, manifests.RUNS + 1)]

    def commit() -> list[str]:
        watch.found.clear()
        ledger.transition(lambda view: Decision([Write("UPDATE catalogue_meta SET first_admin_generation = 1")]))
        return uncovered(watch.found)

    assert commit() == sorted(every)
    controller.links["inst-a"] = NodeLink(1, True, installation="inst-a", node="node-a")
    assert commit() == []
    del controller.links["inst-a"]

    def cover(view) -> Decision:
        return Decision([
            Write("INSERT INTO outages (outage_id, installation, started, expiry) VALUES (1, 'inst-a', 1, 2)"),
            *[Write("INSERT INTO outage_epochs VALUES (1, ?, 1, 2)", (run,)) for run in every[1:]],
        ])

    watch.found.clear()
    agreeing_stores.damaged(tmp_path / "c.db")  # no writer of outages is there yet, and none says their fact
    ledger.transition(cover)
    assert uncovered(watch.found) == every[:1]
    ledger.transition(lambda view: Decision([Write("UPDATE outages SET ended = 2")]))
    assert commit() == sorted(every)  # an ended outage is none
    conn.close()


@pytest.mark.parametrize("on", [True, False], ids=["switched-on", "as-it-is"])
def test_a_live_epoch_without_a_link_is_looked_for_after_the_start(tmp_path, monkeypatch, tmp_path_factory, on):
    assert replay.LIVE_WITHOUT_LINK_ON is False  # until outages are written
    monkeypatch.setattr(replay, "LIVE_WITHOUT_LINK_ON", on)
    watch = stores_agree.watch(monkeypatch)
    catalogue = tmp_path / "c.db"
    live_catalogue(catalogue, store.MIGRATIONS).close()
    journalled.ensure(catalogue)
    config = {
        "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": str(catalogue),
        **journalled.directories(catalogue),
        "admin_socket": str(tmp_path_factory.mktemp("s") / "s"), "heartbeat_interval": 5,
        "heartbeat_deadline": 15, "auth": "none", "node_auth": "none",
    }
    (tmp_path / "controller.json").write_bytes(codec.canonical_dumps(config))
    at_serve = []

    async def serve(controller, config, ledger) -> None:
        at_serve.extend(watch.found)

    assert command.main([str(tmp_path / "controller.json")], serve=serve) == 0
    assert uncovered(at_serve) == (sorted(f"run-{n}" for n in range(1, manifests.RUNS + 1)) if on else [])


# --- P.2.1 --------------------------------------------------------------------------------------------

_VERB = re.compile(r"\s*(INSERT|UPDATE|DELETE|REPLACE|CREATE|DROP|ALTER)\b")
# a1's generation, which the ledger raises in every writing transition and which counts for nothing
LEDGERS_OWN = "UPDATE catalogue_meta SET generation = ? WHERE id = 1"


def strays(sources: dict[str, str], conn: sqlite3.Connection) -> list[str]:
    """What the transitions of `sources` (name -> source text) may write that is neither counted nor
    listed by P.2.1: a statement that is not the literal of a `Write`, so that no entry holds it, or one
    that writes a table which is no table of the catalogue."""
    listing = "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    kept = {name for (name,) in conn.execute(listing)} - counted.EXCEPTIONS.tables
    found = []
    for name, text in sources.items():
        tree = ast.parse(text)
        written = set()
        for call in ast.walk(tree):
            if not isinstance(call, ast.Call) or getattr(call.func, "id", None) != "Write":
                continue
            sql = call.args[0]
            if not isinstance(sql, ast.Constant):
                found.append(f"{name}:{call.lineno}: a Write whose statement cannot be read")
                continue
            written.add(id(sql))
            try:
                seen = replay.touched(conn, sql.value, (None,) * sql.value.count("?"))
            except sqlite3.Error as exc:
                found.append(f"{name}:{call.lineno}: {exc}")
                continue
            beyond = [what for what in replay.unlisted(seen) if what.split(".")[0] not in kept]
            if beyond or not any(action in replay.WRITES for action, _, _ in seen):
                found.append(f"{name}:{call.lineno}: writes {beyond}, neither counted nor listed")
        found += [
            f"{name}:{one.lineno}: a statement outside a Write: {one.value}"
            for one in ast.walk(tree)
            if isinstance(one, ast.Constant) and isinstance(one.value, str) and id(one) not in written
            and _VERB.match(one.value) and " " in one.value.strip() and one.value != LEDGERS_OWN
        ]
    return found


@pytest.fixture
def schema3_conn(tmp_path):
    (tmp_path / "empty.db").touch()
    conn = store.create_catalogue(tmp_path / "empty.db", manifests.CATALOGUE, store.MIGRATIONS, connect=replay.connect)
    yield conn
    conn.close()


def test_the_exceptions_are_those_of_p_2_1():
    assert counted.EXCEPTIONS == counted.Exceptions(
        tables=frozenset(("events event_cursors advertised_seqs node_disconnects connection_attempts").split()),
        columns={"nodes": frozenset("contact_at manifest_bytes manifest_limit manifest_refused".split())},
        writer="ralphd.dist.controller.refusals",
    )


def test_no_transition_writes_what_is_neither_counted_nor_listed(schema3_conn):
    controller = REPO / "src" / "ralphd" / "dist" / "controller"
    sources = {path.name: path.read_text() for path in sorted(controller.glob("*.py"))}
    assert strays(sources, schema3_conn) == []
    # the excepted writer makes no statement of its own: its rows are a refused write's
    writer = REPO / "src" / Path(*counted.EXCEPTIONS.writer.split("."))
    text = writer.with_suffix(".py").read_text()
    assert "Write(" not in text and "audit.refusal_rows(" in text


@pytest.mark.parametrize("source, words", [
    ('Write("INSERT INTO scratch VALUES (1)")', "no such table"),
    ('Write("CREATE TEMP TABLE scratch (x)")', "neither counted nor listed"),
    ('Write("SELECT 1")', "neither counted nor listed"),
    ('Write(f"DELETE FROM {table}")', "cannot be read"),
    ('view.execute("DELETE FROM queue")', "outside a Write"),
], ids=["an-unknown-table", "a-table-of-its-own", "no-write", "a-composed-statement", "a-write-beside-the-entry"])
def test_the_structural_test_sees_a_stray_write(schema3_conn, source, words):
    found = strays({"planted.py": f"def decide(view):\n    return [{source}]\n"}, schema3_conn)
    assert any(words in problem for problem in found), found
