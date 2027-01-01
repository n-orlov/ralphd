"""The controller's side of commands (PRD P.12, P.3 sends, C.1).

The real admin `command` verb, ledger, hello admission, welcome and frame handling on a seeded
catalogue: run-n is assignment a-n on node-a. The worker is the frames a test writes, and the frames
queued on its link are what it was sent.
"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import admin_server, commands, links
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Decision, Ledger, Write
from ralphd.dist.controller.stop_holds import HoldCause, StopCause, hold_writes, stop_writes
from ralphd.dist.protocol import codec, frames, seam
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import consistency
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from tests.component.distributed import journalled

pytestmark = pytest.mark.component

BINDINGS = (
    "SELECT command_id, run_id, epoch, assignment_id, kind, arguments, answer FROM command_bindings"
    " ORDER BY rowid"
)


class Connection:
    def __init__(self) -> None:
        self.transport = self
        self.cut = False

    def abort(self) -> None:
        self.cut = True

    async def send(self, message, text=None) -> None:
        pass


class Commanding:
    def __init__(self, directory: Path) -> None:
        self.path = directory / "catalogue.db"
        self.path.touch()
        store.create_catalogue(self.path, manifests.CATALOGUE).close()
        conn = sqlite3.connect(self.path, isolation_level=None)
        manifests.seed_catalogue(conn)
        conn.close()
        self.conn = store.open_connection(self.path)
        self.ledger = Ledger(self.conn, die=pytest.fail)
        self.controller = Controller(clock=FakeClock(), node_auth="none")
        self.admin = admin_server.Admin(self.controller, self.ledger, catalogue=str(self.path))
        self.attempt = 0
        self.numbered: dict[str, int] = {}  # by node: the worker's frames on its link

    def replant(self, sql: str) -> None:
        """A state that no change of the ledger's leads to, and a ledger that starts its journal from it."""
        self.conn.close()  # the old ledger's
        journalled.replant(self.path, (sql, ()))
        self.conn = store.open_connection(self.path)
        self.ledger = Ledger(self.conn, die=pytest.fail)
        self.admin = admin_server.Admin(self.controller, self.ledger, catalogue=str(self.path))

    # ---- the links ---------------------------------------------------------------------------------

    async def connect(self, node: str = "node-a", entries=None, **header) -> list[tuple]:
        """A new link of `node`: hello, welcome and what the controller queues after it, returned."""
        await self.relink(node, entries, **header)
        return self.sent(node)

    async def relink(self, node: str = "node-a", entries=None, **header) -> None:
        self.attempt += 1
        if entries is None:
            entries = [manifests.assignment_entry(n) for n in (1, 2, 3)] if node == "node-a" else []
        message = manifests.hello(
            entries, attempt=self.attempt, name=node, identity=manifests.NODES[node], **header
        )
        connection = Connection()
        admission, link = links.accept_hello(self.controller, self.ledger, message, connection)
        assert admission.outcome == "admitted", admission
        await links.admit(self.controller, self.ledger, admission, link, connection)
        self.numbered[node] = 0

    def disconnect(self, node: str = "node-a") -> None:
        installation = manifests.NODES[node]
        links.end_link(self.controller, self.ledger, installation, self.controller.links[installation].link, "closed")

    def sent(self, node: str = "node-a") -> list[tuple]:
        """(type, command id or assignment) of the frames queued on the node's link since the last look."""
        return [(frame.type, frame.fields.get("command", frame.fields.get("assignment"))) for frame in self.taken(node)]

    def taken(self, node: str = "node-a") -> list[frames.Frame]:
        outbox, found = self.controller.links[manifests.NODES[node]].outbox, []
        while not outbox.empty():
            frame = frames.decode_frame(outbox.get_nowait(), sender=frames.CONTROLLER)
            if frame.numbered:
                found.append(frame)
        return found

    def result(
        self, command: str = "c-1", *, answer: str = "ok", result=1, node: str = "node-a", run: str = "run-1",
        epoch: int = 1, assignment: str = "a-1",
    ) -> bool:
        """The worker's next numbered frame: its `result`. False when the controller ends the link."""
        link = self.controller.links[manifests.NODES[node]]
        self.numbered[node] += 1
        message = frames.encode_frame(
            "result", link=link.link, attempt=link.attempt, number=self.numbered[node], command=command, run=run,
            epoch=epoch, assignment=assignment, answer=answer, result=result, source="engine",
        ).decode()
        return links.receive(self.controller, self.ledger, node, manifests.NODES[node], message)

    # ---- the client --------------------------------------------------------------------------------

    async def asking(self, command: str = "c-1", *, run: str = "run-1", kind: str = "note", arguments=None):
        """A `command` request, run as far as it goes without an answer or the timeout."""
        return await self._asked({
            "verb": "command", "id": command, "run": run, "kind": kind,
            "arguments": {} if arguments is None else arguments,
        })

    async def _asked(self, request: dict):
        task = asyncio.create_task(self.admin.handle(socket_line.line(request)))
        await asyncio.sleep(0)
        return task

    async def ask(self, command: str = "c-1", **request) -> dict:
        """The reply of one `command` request, its timeout passing if nothing answers it."""
        return await self._finished(await self.asking(command, **request))

    async def _finished(self, task) -> dict:
        if not task.done():
            self.controller.clock.advance(self.controller.request_timeout)
        return await task

    # ---- the catalogue -----------------------------------------------------------------------------

    def rows(self, sql: str = BINDINGS) -> list:
        return self.ledger.read(lambda view: view.rows(sql))

    def audited(self) -> list[tuple]:
        """The action, outcome and reason of every audit row, in their order."""
        return self.ledger.read(lambda view: view.rows("SELECT action, outcome, reason FROM audit_log ORDER BY number"))

    def generation(self) -> int:
        return self.ledger.read(lambda view: view.generation)

    def write(self, sql: str, params=()) -> None:
        self.ledger.transition(lambda view: Decision([Write(sql, params)]))

    def hold(self, run: str = "run-1") -> None:
        held = [HoldCause(run, "launch_ambiguous", {})]
        self.ledger.transition(lambda view: Decision(hold_writes(view, held)[0]))

    def stop(self) -> None:
        stop = [StopCause("gen_ahead", {})]
        self.ledger.transition(lambda view: Decision(stop_writes(view, stop)))

    def settle(self, n: int = 1) -> None:
        self.write(
            "INSERT INTO verdicts (run_id, epoch, assignment_id, outcome, tuple_json, final_position, committed_generation) VALUES (?, 1, ?, 'failed', ?, 0, 5)",
            (f"run-{n}", f"a-{n}", codec.canonical_dumps(manifests.completion(n, outcome="failed")).decode()),
        )

    def resume(self, n: int = 1, delivery: str = "accepted") -> None:
        self.write(
            "INSERT INTO assignments VALUES (?, ?, ?, 2, 'node-a', 'inst-a', ?, 6, ?, ?, ?)",
            (f"a-{n}-2", f"run-{n}", f"job-{n}", manifests.CATALOGUE, manifests.PAYLOAD, manifests.SHA, delivery),
        )


@pytest.fixture(autouse=True)
def fresh_hits():
    seam.reset_hits()


@pytest.fixture
def commanding(tmp_path):
    one = Commanding(tmp_path)
    yield one
    one.conn.close()


def refused(reason: str, status: int) -> dict:
    return {"ok": False, "status": status, "reason": reason}


def pending(command: str = "c-1") -> dict:
    return {"ok": True, "id": command, "state": "pending"}


def answer(command: str = "c-1", answered: str = "ok", result=1) -> dict:
    return {"ok": True, "id": command, "state": "answered", "answer": answered, "result": result}


# ---- binding and the waiting request --------------------------------------------------------------


async def test_a_new_command_is_bound_to_the_current_assignment_and_sent(commanding) -> None:
    assert await commanding.connect() == []

    task = await commanding.asking(arguments={"b": [1, 2], "a": "x"})

    assert commanding.rows() == [("c-1", "run-1", 1, "a-1", "note", '{"a":"x","b":[1,2]}', None)]
    [frame] = commanding.taken()
    assert frame.type == "command"
    assert {name: frame[name] for name in ("command", "run", "epoch", "assignment", "kind", "arguments")} == {
        "command": "c-1", "run": "run-1", "epoch": 1, "assignment": "a-1", "kind": "note",
        "arguments": '{"a":"x","b":[1,2]}',
    }
    assert frame["generation"] == commanding.generation()  # the binding's commit, the last one
    assert consistency.classify_with_consistency(commanding.path).ok
    assert not task.done()
    assert commanding.result(result={"count": 1})
    assert await task == answer(result={"count": 1})
    assert commanding.controller.awaited == {}


async def test_a_retry_of_an_answered_id_gets_the_answer_and_nothing_is_sent(commanding) -> None:
    await commanding.connect()
    task = await commanding.asking()
    commanding.sent()
    commanding.result(answer="engine_gone", result=None)
    assert await task == answer(answered="engine_gone", result=None)
    before = commanding.generation()

    assert await commanding.ask() == answer(answered="engine_gone", result=None)

    # the replay's audit row is all it commits
    assert (commanding.generation(), commanding.sent()) == (before + 1, [])
    assert commanding.audited()[-1] == ("note", "replayed", None)


async def test_a_retry_of_an_unanswered_id_waits_the_request_timeout_then_is_pending(commanding) -> None:
    await commanding.connect()
    assert await commanding.ask() == pending()
    commanding.taken()

    task = await commanding.asking()
    commanding.controller.clock.advance(commanding.controller.request_timeout - 1)
    await asyncio.sleep(0)
    assert not task.done()
    commanding.controller.clock.advance(1)

    assert await task == pending()
    assert commanding.controller.awaited == {}
    assert len(commanding.rows()) == 1


async def test_concurrent_requests_of_one_id_bind_and_send_once_and_are_all_answered(commanding) -> None:
    await commanding.connect()

    first, second = await commanding.asking(), await commanding.asking()

    assert commanding.sent() == [("command", "c-1")]
    commanding.result()
    assert [await first, await second] == [answer(), answer()]


async def test_an_answer_a_manifest_brings_releases_the_waiting_request(commanding) -> None:
    await commanding.connect()
    task = await commanding.asking()
    done = manifests.command_entry("c-1", result=5)
    entries = [manifests.assignment_entry(1, commands=[done]), *map(manifests.assignment_entry, (2, 3))]

    sent = await commanding.connect(entries=entries)

    assert await task == answer(result=5)
    assert sent == []  # answered: nothing to deliver


@pytest.mark.parametrize(
    "other", [{"run": "run-2"}, {"kind": "release"}, {"arguments": {"n": 2}}], ids=["run", "kind", "arguments"]
)
async def test_a_bound_id_is_refused_for_anything_else_and_no_worker_hears_of_it(commanding, other) -> None:
    await commanding.connect()
    await commanding.connect("node-b")
    assert await commanding.ask(arguments={"n": 1}) == pending()
    commanding.taken()
    bound, before = commanding.rows(), commanding.generation()

    reply = await commanding.ask(**{"arguments": {"n": 1}, **other})

    assert reply == refused("command_id_reused", 409)
    assert (commanding.rows(), commanding.generation()) == (bound, before + 1)
    assert commanding.audited()[-1][1:] == ("refused", "command_id_reused")
    assert commanding.sent() == [] and commanding.sent("node-b") == []
    assert seam.hits()["id_bound_once"] > 0


@pytest.mark.parametrize("state", ["offline", "held", "stopped", "resumed"])
async def test_a_retry_is_checked_before_anything_a_new_id_would_meet(commanding, state) -> None:
    await commanding.connect()
    assert await commanding.ask() == pending()
    bound = commanding.rows()
    if state == "offline":
        commanding.disconnect()
    elif state == "held":
        commanding.hold()
    elif state == "stopped":
        commanding.stop()
    else:
        commanding.settle()
        commanding.resume()

    assert await commanding.ask() == pending()
    assert await commanding.ask(kind="release") == refused("command_id_reused", 409)
    assert commanding.rows() == bound


# ---- a new id -------------------------------------------------------------------------------------


@pytest.mark.parametrize("linked", [False, True], ids=["no-link", "not-welcomed"])
async def test_a_command_for_a_node_not_welcomed_is_refused_before_any_binding(commanding, linked) -> None:
    if linked:
        await commanding.connect()
        commanding.controller.links["inst-a"].eligible = False
    before = commanding.generation()

    assert await commanding.ask() == refused("node_unreachable", 503)

    assert (commanding.rows(), commanding.generation()) == ([], before + 1)
    assert commanding.audited() == [("note", "refused", "node_unreachable")]
    assert seam.hits()["command_refused_offline"] > 0
    assert await commanding.connect() == []  # nothing was kept to deliver


@pytest.mark.parametrize(
    ("set_up", "request_", "reply"),
    [
        (Commanding.hold, {}, refused("held", 409)),
        (Commanding.stop, {}, refused("stopped", 503)),
        (None, {"run": "run-9"}, refused("run_not_found", 404)),
        (None, {"run": "../x"}, refused("bad_run", 400)),
        (None, {"kind": "abort"}, refused("bad_request", 400)),
        (None, {"kind": ""}, refused("bad_request", 400)),
        (None, {"command": ""}, refused("bad_request", 400)),
        (None, {"arguments": [1]}, refused("bad_request", 400)),
        (None, {"arguments": {"n": "x" * commands.MAX_COMMAND_BYTES}}, refused("bad_request", 400)),
    ],
    ids=["held", "stopped", "unassigned", "bad-run", "abort", "no-kind", "no-id", "not-an-object", "too-long"],
)
async def test_what_is_refused_binds_and_sends_nothing(commanding, set_up, request_, reply) -> None:
    await commanding.connect()
    if set_up is not None:
        set_up(commanding)
    before = commanding.generation()

    assert await commanding.ask(**request_) == reply

    assert (commanding.rows(), commanding.generation(), commanding.sent()) == ([], before + 1, [])
    assert [row[1:] for row in commanding.audited()] == [("refused", reply["reason"])]


# ---- what is sent ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("set_up", "sent"),
    [
        (lambda one: None, [("command", "c-1")]),
        (Commanding.settle, [("lookup", "c-1")]),
        (lambda one: (one.settle(), one.resume()), [("lookup", "c-1")]),
        (lambda one: one.write("UPDATE command_bindings SET answer = '{\"answer\":\"ok\",\"result\":1}'"), []),
        (Commanding.hold, []),
        (Commanding.stop, []),
    ],
    ids=["current", "settled", "resumed-past", "answered", "held", "stopped"],
)
async def test_the_frame_of_a_binding_is_chosen_as_it_is_sent(commanding, set_up, sent) -> None:
    await commanding.connect()
    await commanding.ask()
    commanding.taken()
    set_up(commanding)

    commands.hand_out(commanding.controller, commanding.ledger, "c-1")

    assert commanding.sent() == sent
    assert ("command_state_at_send" in seam.hits()) == (sent == [("lookup", "c-1")])


async def test_a_new_command_of_a_settled_run_is_sent_as_a_lookup(commanding) -> None:
    await commanding.connect()
    commanding.settle()

    await commanding.asking()

    assert commanding.sent() == [("lookup", "c-1")]


async def test_each_welcome_delivers_the_unanswered_bindings_of_its_installation_alone(commanding) -> None:
    await commanding.connect()
    for command, run in (("c-2", "run-2"), ("c-1", "run-1"), ("c-3", "run-1")):
        await commanding.ask(command, run=run)
    commanding.result("c-3")

    assert await commanding.connect("node-b") == []
    # in the order they were bound, the answered one left out
    assert await commanding.connect() == [("command", "c-2"), ("command", "c-1")]


@pytest.mark.parametrize(
    ("entry", "sent"),
    [(manifests.assignment_entry, "command"), (manifests.finished_entry, "lookup")],
    ids=["command", "lookup"],
)
async def test_a_binding_sent_again_carries_the_generation_of_its_own_commit(commanding, entry, sent) -> None:
    await commanding.connect()
    await commanding.asking("c-1")
    bound = commanding.generation()
    await commanding.asking("c-2", run="run-2")
    first = commanding.taken()
    assert [(frame["command"], frame["generation"]) for frame in first] == [("c-1", bound), ("c-2", bound + 1)]

    commanding.disconnect()  # a commit of its own, as the hello after it is
    await commanding.relink(entries=[entry(1), *map(manifests.assignment_entry, (2, 3))])

    assert commanding.generation() > bound + 2
    again = commanding.taken()
    assert [(frame.type, frame["command"], frame["generation"]) for frame in again] == [
        (sent, "c-1", bound), ("command", "c-2", bound + 1)
    ]


async def test_a_command_follows_the_resend_of_its_assignment(commanding) -> None:
    await commanding.connect()
    await commanding.ask()
    entries = [manifests.assignment_entry(1, state="pending", launcher=manifests.launcher("none"),
                                          lock={"reading": "free", "holder": None}),
               *map(manifests.assignment_entry, (2, 3))]

    assert await commanding.connect(entries=entries) == [("resend", "a-1"), ("command", "c-1")]


async def test_an_unacknowledged_command_is_sent_again_byte_for_byte(commanding) -> None:
    await commanding.connect()
    await commanding.asking()
    outbox = commanding.controller.links["inst-a"].outbox
    first = outbox.get_nowait()

    commanding.controller.clock.advance(commanding.controller.retransmit_interval)

    assert outbox.get_nowait() == first


async def test_a_command_whose_authority_ended_unacknowledged_is_not_sent_again(commanding) -> None:
    await commanding.connect()
    await commanding.asking()
    link = commanding.controller.links["inst-a"]
    commanding.sent()
    commanding.settle()

    commanding.controller.clock.advance(commanding.controller.retransmit_interval)

    # the link ends, and the welcome of the next one chooses again
    assert link.connection.cut and "inst-a" not in commanding.controller.links
    assert link.outbox.empty()


# ---- results --------------------------------------------------------------------------------------


async def test_the_first_result_is_the_answer_and_an_equal_one_changes_nothing(commanding) -> None:
    await commanding.connect()
    await commanding.ask()
    commanding.result(result=1)
    answered, before = commanding.rows(), commanding.generation()

    assert commanding.result(result=1)

    assert (commanding.rows(), commanding.generation()) == (answered, before)
    assert answered[0][-1] == '{"answer":"ok","result":1}'


@pytest.mark.parametrize(
    ("changes", "held", "stopped"),
    [
        ({"node": "node-b"}, [("run-1", "conflicting_copy")], []),
        ({"run": "run-2"}, [], [("unknown_binding",)]),
        ({"assignment": "a-2", "run": "run-2"}, [], [("unknown_binding",)]),
        ({"command": "c-9"}, [], [("unknown_binding",)]),
    ],
    ids=["another-installation", "another-run", "another-binding", "unbound"],
)
async def test_a_result_that_is_not_its_bindings_answers_nothing(commanding, changes, held, stopped) -> None:
    await commanding.connect()
    await commanding.connect("node-b")
    await commanding.ask()

    assert commanding.result(**{"command": "c-1", **changes})

    assert [row[-1] for row in commanding.rows()] == [None]
    assert commanding.rows("SELECT run_id, cause FROM holds") == held
    assert commanding.rows("SELECT cause FROM stop") == stopped


async def test_a_result_of_a_held_run_is_not_committed(commanding) -> None:
    await commanding.connect()
    await commanding.ask()
    commanding.hold()

    assert commanding.result()

    assert [row[-1] for row in commanding.rows()] == [None]
