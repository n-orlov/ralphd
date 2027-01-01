"""The facts of the controller's writers (B.2, P.1.2): every statement on an authority table comes with its
fact, and the facts of the product's writers agree with the rows they leave (P.2.4).

The ledger with journal and mark is that of `test_crash_points.py`; the product does not build it so yet.
`agreeing_stores` replays each journal and holds its facts against the rows.
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import sqlite3
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import (
    admin_server,
    assignments,
    audit,
    classification,
    commands,
    enrolment,
    manifest_transition,
)
from ralphd.dist.controller.controller import Controller, NodeLink
from ralphd.dist.controller.ledger import Decision, View, Write
from ralphd.dist.protocol import codec, frames
from ralphd.dist.protocol.counted import EXCEPTIONS
from ralphd.dist.protocol.manifest import record_digest
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import schema3
from ralphd.dist.worker import keys
from ralphd.testing.distfake import manifests, replay
from ralphd.testing.distfake.clock import FakeClock
from tests.component.distributed.test_crash_points import Disk, register

pytestmark = pytest.mark.component

CONTROLLER = Path(__file__).resolve().parents[3] / "src" / "ralphd" / "dist" / "controller"
PAYLOAD = {"task": "one"}
BYTES = codec.canonical_dumps(PAYLOAD)
SHA = hashlib.sha256(BYTES).hexdigest()


# --- the structure: no statement on an authority table without its fact ----------------------------------

AUTHORITY = {"assignments", "verdicts", "nodes", "node_keys", "holds", "command_bindings", *schema3.TABLES}


@pytest.fixture
def schema3_conn(tmp_path):
    (tmp_path / "empty.db").touch()
    conn = store.create_catalogue(tmp_path / "empty.db", manifests.CATALOGUE, store.MIGRATIONS, connect=replay.connect)
    yield conn
    conn.close()


def controller_sources() -> dict[str, str]:
    return {path.name: path.read_text() for path in sorted(CONTROLLER.glob("*.py"))}


def without_fact(sources: dict[str, str], conn) -> list[str]:
    """The `Write`s that change an authority table and give no fact."""
    found = []
    for name, text in sources.items():
        for call in ast.walk(ast.parse(text)):
            if not isinstance(call, ast.Call) or getattr(call.func, "id", None) != "Write":
                continue
            where, sql = f"{name}:{call.lineno}", call.args[0]
            if not isinstance(sql, ast.Constant):
                found.append(f"{where}: a Write whose statement cannot be read")
                continue
            written = {
                table
                for action, table, column in replay.touched(conn, sql.value, (None,) * sql.value.count("?"))
                if action in replay.WRITES and table in AUTHORITY
                and not (action == sqlite3.SQLITE_UPDATE and column in EXCEPTIONS.columns.get(table, ()))
            }
            given = [one.value for one in call.keywords if one.arg == "fact"]
            if written and (not given or isinstance(given[0], ast.Constant)):
                found.append(f"{where} writes {sorted(written)} without a fact")
    return found


def test_every_statement_on_an_authority_table_comes_with_its_fact(schema3_conn):
    assert without_fact(controller_sources(), schema3_conn) == []


@pytest.mark.parametrize("sql", [
    "UPDATE assignments SET delivery = 'accepted'",
    "DELETE FROM verdicts",
    "INSERT INTO nodes (name, installation, registered_generation) VALUES (?, ?, ?)",
    "UPDATE nodes SET contact_at = ?, revoked_generation = ?",
    "UPDATE node_keys SET current = 0",
    "DELETE FROM holds",
    "UPDATE command_bindings SET answer = ?",
    *(f"DELETE FROM {table}" for table in schema3.TABLES),
])
def test_the_structural_test_sees_a_statement_without_its_fact(schema3_conn, sql):
    for planted in (f"Write({sql!r})", f"Write({sql!r}, fact=None)"):
        assert len(without_fact({"planted.py": f"def decide(view):\n    return [{planted}]\n"}, schema3_conn)) == 1
    assert without_fact({"planted.py": f"def decide(view):\n    return [Write({sql!r}, fact=said)]\n"}, schema3_conn) == []


@pytest.mark.parametrize("sql", [
    *(f"UPDATE nodes SET {column} = ?" for column in sorted(EXCEPTIONS.columns["nodes"])),
    "INSERT INTO jobs (job_id) VALUES (?)",
])
def test_the_excepted_columns_of_nodes_and_other_tables_need_no_fact(schema3_conn, sql):
    assert without_fact({"planted.py": f"def decide(view):\n    return [Write({sql!r})]\n"}, schema3_conn) == []


# --- the facts of the product's writers agree with the rows ----------------------------------------------


@pytest.fixture
def disk(tmp_path):
    one = Disk(tmp_path)
    yield one
    one.gone()


class Made:
    """The product's writers on a ledger with a journal."""

    def __init__(self, disk: Disk) -> None:
        self.disk = disk
        self.controller = Controller(clock=FakeClock(), node_auth="none")
        self.ledger = disk.ledger()
        self.admin = admin_server.Admin(self.controller, self.ledger, catalogue=disk.paths.catalogue)
        self.number = 0

    def asked(self, action: str, target: str, request: str, **given) -> audit.Request:
        arguments = codec.canonical_dumps(given)
        return audit.Request(audit.LOCAL, "socket", action, target, arguments, request, given=given)

    async def perform(self, action: str, target: str, request: str, **given) -> dict:
        return await self.admin.perform(action, self.asked(action, target, request, **given))

    def link(self, node: str) -> None:
        identity = manifests.NODES[node]
        self.controller.links[identity] = NodeLink(
            len(self.controller.links) + 1, eligible=True, attempt=1, installation=identity, node=node
        )

    def frame(self, node: str, installation: str, kind: str, **fields) -> str:
        """Deliver one numbered frame of `node`'s link; its class."""
        self.number += 1
        link = self.controller.links[installation]
        message = frames.encode_frame(kind, link=link.link, attempt=link.attempt, number=self.number, **fields)
        return assignments.receive_frame(self.controller, self.ledger, node, installation, message.decode()).kind

    def row(self, sql: str, params=()) -> tuple:
        return self.ledger.read(lambda view: view.one(sql, params))

    def current(self, run: str) -> dict:
        sql = "SELECT assignment_id, epoch, job_id FROM assignments WHERE run_id = ? ORDER BY epoch DESC"
        assignment, epoch, job = self.row(sql, (run,))
        return {"assignment": assignment, "epoch": epoch, "job": job}

    def named(self, run: str) -> dict:
        current = self.current(run)
        return {"run": run, "epoch": current["epoch"], "assignment": current["assignment"]}

    def facts(self, name: str) -> list[dict]:
        return [fact for entry in self.disk.entries() for fact in entry.facts if fact["fact"] == name]


def test_the_facts_of_registration_enrolment_key_change_and_revocation_agree(disk, agreeing_stores):
    made = Made(disk)
    first, later, again = keys.generate(), keys.generate(), keys.generate()

    async def registrations() -> None:
        await made.perform("register", "node-a", "r-1", identity="inst-a", public_key=keys.generate().public_key)
        await made.perform("register", "node-k", "r-2", identity="inst-k")
        await made.perform("register", "node-k", "r-3", identity="inst-k", public_key=keys.generate().public_key)

    asyncio.run(registrations())

    def enrol(key: keys.NodeKey, request: str) -> None:
        issued = enrolment.issue(
            made.controller, made.ledger, made.asked("enrolment_token", "node-b", request, node="node-b")
        )
        catalogue, random = made.ledger.read(lambda view: view.catalogue_id), "ab" * 32
        signature = key.sign_enrol(version=frames.PROTOCOL_VERSION, catalogue=catalogue, random=random, stage1="join")
        offer = enrolment.Offer(
            "node-b", "inst-b", key.key_id, key.public_key, signature, issued["token"], catalogue=catalogue,
            random=random, stage1="join",
        )
        assert enrolment.enrol(made.controller, made.ledger, offer) is None

    enrol(first, "t-1")
    enrol(later, "t-2")
    enrolment.revoke(made.controller, made.ledger, made.asked("node_revoke", "node-b", "r-4"))
    enrol(again, "t-3")  # a revoked node takes a new key, and has none to call dead

    said = [(fact["name"], fact["state"], fact["public_key"] is None) for fact in made.facts("node")]
    assert said == [
        ("node-a", "registered", False),
        ("node-k", "registered", True),
        ("node-k", "registered", False),
        ("node-b", "registered", False),
        ("node-b", "dead", False),
        ("node-b", "rotated", False),
        ("node-b", "revoked", False),
        ("node-b", "rotated", False),
    ]
    assert [fact["public_key"] for fact in made.facts("node")[3:]] == [
        first.public_key, first.public_key, later.public_key, later.public_key, again.public_key,
    ]
    assert agreeing_stores.disagreements(disk.paths.catalogue) == []


def test_the_facts_of_a_run_s_writers_agree(disk, agreeing_stores):
    made = Made(disk)
    failed = {"outcome": "failed", "evidence": "child"}

    def finished(run: str, final: int) -> str:
        named = made.named(run)
        tup = {"assignment": named["assignment"], "epoch": named["epoch"], "final": final, **failed}
        launcher = manifests.launcher("exited", outcome="failed", evidence="child")
        return made.frame("node-a", "inst-a", "finished", run=run, tuple=tup, launcher=launcher)

    def bind(command: str) -> None:
        asked = audit.Request(audit.LOCAL, "socket", "note", "run-1", b"{}", command)
        commands.bind(made.controller, made.ledger, asked)

    async def story() -> None:
        for name, identity in manifests.NODES.items():
            await made.perform("register", name, f"r-{name}", identity=identity)
        made.link("node-a")
        made.link("node-b")
        # epoch 1, reported in frames
        await made.perform("submit", "run-1", "s-1", payload=PAYLOAD, node="node-a")
        assert made.frame("node-a", "inst-a", "accepted", **made.named("run-1")) == "ordinary"
        bind("c-1")
        reply = {"answer": "ok", "result": None, "source": "engine"}
        assert made.frame("node-a", "inst-a", "result", **made.named("run-1"), command="c-1", **reply) == "ordinary"
        assert finished("run-1", 0) == "ordinary"
        # epoch 2, whose acceptance, answer and verdict an inventory brings
        await made.perform("resume", "run-1", "resume-1")
        bind("c-2")
        inventory(made)
        # epoch 3, whose verdict falls due with its last event
        await made.perform("resume", "run-1", "resume-2")
        assert made.frame("node-a", "inst-a", "accepted", **made.named("run-1")) == "ordinary"
        assert finished("run-1", 1) == "ordinary"
        assert len(made.facts("verdict")) == 2  # the tuple waits for the history
        events = [{"seq": 1, "content": {"n": 1}}]
        assert made.frame("node-a", "inst-a", "events", **made.named("run-1"), events=events) == "ordinary"
        # a second machine's word about node-a's assignment holds the run
        assert made.frame("node-b", "inst-b", "accepted", **made.named("run-1")) == "contradiction"

    asyncio.run(story())

    reserved = made.facts("reserve")
    assert [(one["epoch"], one["request"], one["principal"]) for one in reserved] == [
        (1, "s-1", "local"), (2, "resume-1", "local"), (3, "resume-2", "local"),
    ]
    assert [one["epoch"] for one in made.facts("accept")] == [1, 2, 3]
    assert [(one["command"], one["epoch"]) for one in made.facts("command")] == [("c-1", 1), ("c-2", 2)]
    assert [one["command"] for one in made.facts("command_answer")] == ["c-1", "c-2"]
    verdicts = made.facts("verdict")
    assert [(one["epoch"], one["outcome"], one["cause"]) for one in verdicts] == [
        (1, "failed", None), (2, "failed", None), (3, "failed", None),
    ]
    clocks = [entry.clock for entry in disk.entries() for fact in entry.facts if fact["fact"] == "verdict"]
    assert [one["clock"] for one in verdicts] == clocks
    [held] = made.facts("hold")
    assert (held["cause"], held["installation"], held["epochs"]) == ("conflicting_copy", "inst-b", [1, 2, 3])
    assert agreeing_stores.disagreements(disk.paths.catalogue) == []


def inventory(made: Made) -> None:
    """node-a's hello for run-1's current assignment: exited, with its tuple and the answer of c-2."""
    named = made.named("run-1")
    epoch, assignment = named["epoch"], named["assignment"]
    catalogue, generation = made.row("SELECT catalogue_id, generation FROM catalogue_meta")
    [issued] = made.row("SELECT issue_generation FROM assignments WHERE assignment_id = ?", (assignment,))
    completion = {"assignment": assignment, "epoch": epoch, "outcome": "failed", "evidence": "child", "final": 0}
    binding = {
        "run": "run-1", "epoch": epoch, "assignment": assignment, "kind": "note", "arguments": "{}",
        "principal": {"id": "local", "name": "local"},
    }
    reply = {"answer": "ok", "result": None, "source": "engine"}
    entry = manifests.assignment_entry(
        assignment=assignment, run="run-1", epoch=epoch, job=made.current("run-1")["job"], catalogue=catalogue,
        generation=issued, sha256=record_digest(BYTES, SHA), state="finished", completion=completion,
        launcher=manifests.launcher("exited", outcome="failed", evidence="child"),
        lock={"reading": "free", "holder": None},
        commands=[{"command": "c-2", "state": "done", "binding": binding, "reply": reply}],
    )
    message = manifests.hello([entry], catalogue=catalogue, generation=generation)
    admitted = manifest_transition.apply_hello(made.ledger, message, manifest_transition.Proven(None, "none"), 1.0)
    assert admitted.outcome == "admitted"


# --- what passes a Decision on passes its facts on -------------------------------------------------------


def seeded(view) -> Decision:
    """One assignment of node-a, sent."""
    generation = view.next_generation
    return Decision(
        [
            Write(
                "INSERT INTO jobs (job_id, payload, payload_sha256, run_id, submitted_generation)"
                " VALUES ('job-1', ?, ?, 'run-1', ?)", (manifests.PAYLOAD, manifests.SHA, generation),
            ),
            Write("INSERT INTO runs (run_id, owner_job, created_generation) VALUES ('run-1', 'job-1', ?)", (generation,)),
            Write(
                "INSERT INTO assignments (assignment_id, run_id, job_id, epoch, node, installation, catalogue_id,"
                " issue_generation, payload, payload_sha256, delivery)"
                " VALUES ('a-1', 'run-1', 'job-1', 1, 'node-a', 'inst-node-a', ?, ?, ?, ?, 'sent')",
                (view.catalogue_id, generation, manifests.PAYLOAD, manifests.SHA),
            ),
        ],
        facts=[{
            "fact": "reserve", "assignment": "a-1", "job": "job-1", "run": "run-1", "epoch": 1, "owner": "node-a",
            "installation": "inst-node-a", "payload": "{}", "payload_sha256": manifests.SHA,
            "catalogue": view.catalogue_id, "generation": generation, "request": None, "principal": None,
        }],
    )


def test_classification_passes_on_the_facts_and_the_second_change_of_an_ordinary_frame(disk, agreeing_stores):
    ledger = disk.ledger()
    ledger.transition(register())
    ledger.transition(seeded)
    accepted = {"fact": "accept", "assignment": "a-1", "run": "run-1", "epoch": 1}

    def ordinary(view, frame) -> Decision:
        update = Write("UPDATE assignments SET delivery = 'accepted' WHERE assignment_id = 'a-1'")
        return Decision([update], facts=[accepted], then=register("node-b"))

    message = frames.encode_frame(
        "accepted", link=1, attempt=1, number=1, run="run-1", epoch=1, assignment="a-1"
    ).decode()
    classification.receive(
        ledger, message, is_current=lambda view, link, attempt: True,
        judges=classification.Judges(lambda *_: (), lambda *_: (), lambda *_: False),
        ordinary=ordinary, record=lambda decided: None,
    )

    *_, first, second = disk.entries()
    assert list(first.facts) == [accepted]
    assert [fact["name"] for fact in second.facts] == ["node-b"]
    assert agreeing_stores.disagreements(disk.paths.catalogue) == []


def test_a_number_chosen_again_is_chosen_again_in_the_statement_s_fact(schema3_conn):
    first = View(schema3_conn, 0)
    epoch = first.number("assignments", "epoch", run_id="run-1")
    decision = Decision([Write("SELECT ?, ?", (epoch, 1), fact={"epoch": epoch, "other": 1})])
    later = View(schema3_conn, 0)
    later.number("assignments", "epoch", run_id="run-1")

    [write] = later.renumbered(decision).writes

    assert write.params == (2, 1)
    assert write.fact == {"epoch": 2, "other": 1}
