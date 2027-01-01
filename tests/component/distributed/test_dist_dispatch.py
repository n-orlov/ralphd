"""Dispatch and launch authority (PRD P.3 sends, P.4).

The first tests run a submitted job through the whole path: the real admin verbs, ledger and link
handling on a new catalogue, a loopback websocket, the real worker start and records, the real
launcher on its socket and the fake engine it spawns (the harness of ``test_dist_worker_start``).
The rest drive one decision at a time: the controller's on a ledger with links the test sets up, the
worker's with frames and launcher replies the test writes.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import tempfile
from pathlib import Path

import pytest

from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import admin_server, assignments
from ralphd.dist.controller.controller import Controller, NodeLink
from ralphd.dist.controller.ledger import Decision, Ledger, Write
from ralphd.dist.controller.stop_holds import HoldCause, StopCause, hold_writes, stop_writes
from ralphd.dist.protocol import codec, frames, seam
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import consistency
from ralphd.dist.worker.launch import Launches
from ralphd.dist.worker.link import backoff
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.session import Session, Unacceptable
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from tests.component.distributed.test_dist_worker_start import Admitting, Node
from tests.event_wait import wait_for_event_async

pytestmark = pytest.mark.component

ENGINE = (sys.executable, "-m", "ralphd.testing.distfake.engine")
SCRIPT = {"events": 1, "hold_at": 1, "hold_timeout": 120}
ASSIGNED = "SELECT run_id, epoch, node, installation, delivery FROM assignments ORDER BY run_id"


@pytest.fixture(autouse=True)
def fresh_hits():
    seam.reset_hits()


# ---- the whole path ------------------------------------------------------------------------------


@pytest.fixture
def world(tmp_path, monkeypatch):
    """node-a's installation, not yet bound to any catalogue, and a new catalogue that knows it."""
    with tempfile.TemporaryDirectory(prefix="ws-") as short:
        node = Node(tmp_path, Path(short), engine_command=ENGINE)
        controller = Admitting(tmp_path, monkeypatch, seed=False)
        admin = admin_server.Admin(
            controller.controller, controller.ledger, catalogue=str(tmp_path / "catalogue.db")
        )
        try:
            yield node, controller, admin
        finally:
            for launcher in node.launchers:
                for child in launcher.children.values():
                    child.process.kill()
                    child.process.wait()
                launcher.close()
            controller.conn.close()
            assert consistency.classify_with_consistency(tmp_path / "catalogue.db").ok


async def ask(admin, verb: str, **arguments) -> dict:
    reply = await admin.handle(socket_line.line({"verb": verb, **arguments}))
    assert reply["ok"], reply
    return reply


def rows(ledger: Ledger, sql: str) -> list:
    return ledger.read(lambda view: view.rows(sql))


def engine_state(node: Node, assignment: str) -> str:
    query = {"verb": "query", "run": "run-1", "assignment": assignment}
    return node.launcher.handle(query)["state"]


async def test_a_submitted_job_is_recorded_accepted_and_started(world, monkeypatch) -> None:
    node, controller, admin = world
    await ask(admin, "register", node="node-a", identity="inst-a")
    at_accepted: list = []
    receive = assignments.receive_frame

    def receiving(*arguments):
        # what the worker held durably when the controller got its `accepted`
        if codec.decode(arguments[-1])["type"] == "accepted":
            at_accepted.extend(record["state"] for record in node.records.assignments())
        return receive(*arguments)

    monkeypatch.setattr(assignments, "receive_frame", receiving)

    async with node.launching(), controller.listening() as url, node.running(url):
        await controller.welcomed()
        await ask(admin, "submit", run="run-1", payload=SCRIPT)
        [(assignment, payload)] = rows(controller.ledger, "SELECT assignment_id, payload FROM assignments")
        await wait_for_event_async(
            lambda: engine_state(node, assignment) == "live" or None, what="the engine to run"
        )
        await wait_for_event_async(
            lambda: rows(controller.ledger, ASSIGNED)[0][4] == "accepted" or None, what="the acceptance"
        )
        [start] = [request for request in node.asked if request["verb"] == "start"]

    assert rows(controller.ledger, ASSIGNED) == [("run-1", 1, "node-a", "inst-a", "accepted")]
    assert rows(controller.ledger, "SELECT * FROM queue") == []
    assert at_accepted == ["pending"]
    record = node.records.assignment(assignment)
    assert record["payload"].encode() == bytes(payload) == codec.canonical_dumps(SCRIPT)
    assert (start["assignment"], start["epoch"], start["payload"]) == (assignment, 1, record["payload"])
    assert node.records.binding()["catalogue"] == manifests.CATALOGUE


async def test_a_job_waits_for_its_nodes_welcome_and_is_dispatched_then(world) -> None:
    node, controller, admin = world
    await ask(admin, "register", node="node-a", identity="inst-a")
    await ask(admin, "submit", run="run-1", payload=SCRIPT, node="node-a")
    assert rows(controller.ledger, ASSIGNED) == []

    async with node.launching(), controller.listening() as url, node.running(url):
        await wait_for_event_async(
            lambda: any(request["verb"] == "start" for request in node.asked) or None, what="the start"
        )

    assert [row[:4] for row in rows(controller.ledger, ASSIGNED)] == [("run-1", 1, "node-a", "inst-a")]


# ---- the controller's decisions ------------------------------------------------------------------


class Controlling:
    """A new catalogue with node-a and node-b registered, and the links a test gives them."""

    def __init__(self, path: Path) -> None:
        database = path / "catalogue.db"
        database.touch()
        store.create_catalogue(database, manifests.CATALOGUE).close()
        self.conn = store.open_connection(database)
        self.ledger = Ledger(self.conn, die=pytest.fail)
        self.controller = Controller(clock=FakeClock(), node_auth="none")
        self.admin = admin_server.Admin(self.controller, self.ledger, catalogue=str(database))
        for name, identity in manifests.NODES.items():
            self.write("INSERT INTO nodes (name, installation, registered_generation) VALUES (?, ?, 1)", (name, identity))
        self.write("UPDATE catalogue_meta SET generation = 1")

    def write(self, sql: str, params=()) -> None:
        self.ledger.transition(lambda view: Decision([Write(sql, params)]))

    def welcome(self, *nodes: str) -> None:
        for number, name in enumerate(nodes, 1):
            identity = manifests.NODES[name]
            self.controller.links[identity] = NodeLink(number, eligible=True, attempt=1, installation=identity, node=name)

    def sent(self, node: str = "node-a") -> list[tuple]:
        """The frames queued on the node's link since the last look."""
        outbox, found = self.controller.links[manifests.NODES[node]].outbox, []
        while not outbox.empty():
            frame = frames.decode_frame(outbox.get_nowait(), sender=frames.CONTROLLER)
            found.append((frame.type, frame["number"], frame["run"]))
        return found

    async def submit(self, run: str, node: str | None = None) -> None:
        await ask(self.admin, "submit", run=run, payload=SCRIPT, node=node)

    def assigned(self) -> list[tuple[str, str]]:
        return rows(self.ledger, "SELECT run_id, node FROM assignments ORDER BY run_id")

    def assignment(self, run: str) -> str:
        return self.ledger.read(
            lambda view: view.one("SELECT assignment_id FROM assignments WHERE run_id = ?", (run,))[0]
        )

    def hold(self, run: str) -> None:
        held = [HoldCause(run, "launch_ambiguous", {})]
        self.ledger.transition(lambda view: Decision(hold_writes(view, held)[0]))

    def stop(self) -> None:
        stop = [StopCause("gen_ahead", {})]
        self.ledger.transition(lambda view: Decision(stop_writes(view, stop)))


@pytest.fixture
def controlling(tmp_path):
    one = Controlling(tmp_path)
    yield one
    one.conn.close()


async def test_a_job_goes_to_the_node_it_names_or_to_the_first_eligible(controlling) -> None:
    controlling.welcome("node-b")
    await controlling.submit("run-1", "node-a")
    await controlling.submit("run-2")
    controlling.welcome("node-a", "node-b")
    await controlling.submit("run-3")
    await controlling.submit("run-4", "node-b")

    assert controlling.assigned() == [
        ("run-1", "node-a"), ("run-2", "node-b"), ("run-3", "node-a"), ("run-4", "node-b")
    ]
    assert [(kind, run) for kind, _, run in controlling.sent("node-a")] == [
        ("assignment", "run-1"), ("assignment", "run-3")
    ]
    assert controlling.sent("node-b") == [("assignment", 1, "run-4")]


async def test_a_second_dispatch_makes_no_second_assignment(controlling) -> None:
    await controlling.submit("run-1")
    controlling.welcome("node-a")
    assignments.dispatch(controlling.controller, controlling.ledger)
    assignments.dispatch(controlling.controller, controlling.ledger)

    assert controlling.assigned() == [("run-1", "node-a")]
    assert controlling.sent() == [("assignment", 1, "run-1")]


@pytest.mark.parametrize("barred", ["held", "stopped", "not_eligible", "owned_by_another_job"])
async def test_what_is_not_dispatched_stays_queued(controlling, barred: str) -> None:
    await controlling.submit("run-1", "node-a")
    controlling.welcome("node-a")
    if barred == "held":
        controlling.hold("run-1")
    elif barred == "stopped":
        controlling.stop()
    elif barred == "not_eligible":
        controlling.controller.links["inst-a"].eligible = False
    else:  # a planted row naming another owner
        controlling.write("INSERT INTO jobs VALUES ('job-x', x'7b7d', 'sha', NULL, 'run-1', 1)")
        controlling.write("INSERT INTO runs (run_id, owner_job, node, installation, created_generation) VALUES ('run-1', 'job-x', 'node-a', 'inst-a', 1)")

    assignments.dispatch(controlling.controller, controlling.ledger)

    assert controlling.assigned() == [] and controlling.sent() == []
    assert len(rows(controlling.ledger, "SELECT * FROM queue")) == 1


def reported(controlling, *entries: tuple[str, str], identity: str = "inst-a") -> dict:
    """A manifest listing the assignment of each (run, record state)."""
    return {
        "identity": identity,
        "entries": [
            {
                "entry": "assignment",
                "catalogue": manifests.CATALOGUE,
                "assignment": controlling.assignment(run),
                "state": state,
            }
            for run, state in entries
        ],
    }


def resends(controlling, manifest: dict) -> list[str]:
    chosen = controlling.ledger.read(lambda view: assignments.resends_for(view, manifest))
    of_run = {controlling.assignment(run): run for run, _ in controlling.assigned()}
    return [of_run[assignment] for assignment in chosen]


async def test_a_welcome_reissues_what_may_be_lost(controlling) -> None:
    controlling.welcome("node-a")
    for n in range(1, 6):
        await controlling.submit(f"run-{n}")
    controlling.write("UPDATE assignments SET delivery = 'accepted' WHERE run_id > 'run-1'")

    manifest = reported(controlling, ("run-2", "pending"), ("run-3", "live"), ("run-4", "finished"))

    # run-1 is still `sent` and unlisted; run-5 is accepted and unlisted, which is a hold's to judge
    assert resends(controlling, manifest) == ["run-1", "run-2"]
    assert resends(controlling, {"identity": "inst-b", "entries": []}) == []


ENDED = "INSERT INTO verdicts (run_id, epoch, assignment_id, outcome, tuple_json, final_position, committed_generation) VALUES ('run-1', 1, ?, 'failed', '{}', 0, 2)"


@pytest.mark.parametrize(
    ("barred", "guard"),
    [
        ("held", "resend_only_if_assignable"),
        ("stopped", "resend_only_if_assignable"),
        ("verdicted", "resend_only_if_assignable"),
        ("abort_bound", "abort_bars_launch"),
    ],
)
async def test_authority_is_reissued_only_for_an_assignable_assignment(controlling, barred, guard) -> None:
    controlling.welcome("node-a")
    await controlling.submit("run-1")
    await controlling.submit("run-2")
    controlling.sent()
    manifest = reported(controlling, ("run-1", "pending"), ("run-2", "pending"))
    if barred == "held":
        controlling.hold("run-1")
    elif barred == "stopped":
        controlling.stop()
    else:
        assignment = controlling.assignment("run-1")
        if barred == "verdicted":
            controlling.write(ENDED, (assignment,))
        else:
            for statement in manifests.bound("c-1", run="run-1", assignment=assignment, generation=9, kind="abort"):
                controlling.write(*statement)

    assert resends(controlling, manifest) == ([] if barred == "stopped" else ["run-2"])
    assert seam.hits()[guard] > 0
    with seam.disabled(guard):
        assert resends(controlling, manifest) == ["run-1", "run-2"]


@pytest.mark.parametrize("kind", [assignments.ASSIGNMENT, assignments.RESEND])
async def test_a_send_is_checked_again_as_it_is_queued(controlling, kind: str) -> None:
    """A hold that commits after a frame was chosen keeps it off the link."""
    controlling.welcome("node-a")
    await controlling.submit("run-1")
    controlling.sent()
    assignment = controlling.assignment("run-1")
    controlling.hold("run-1")

    assignments.hand_out(controlling.controller, controlling.ledger, "inst-a", assignment, kind)

    assert controlling.sent() == [] and controlling.controller.links["inst-a"].numbered == 1
    assert seam.hits()["send_revalidates"] > 0
    with seam.disabled("send_revalidates"):
        assignments.hand_out(controlling.controller, controlling.ledger, "inst-a", assignment, kind)
    assert controlling.sent() == [(kind, 2, "run-1")]


def accepted(controlling, assignment: str, *, node: str = "node-a", run: str = "run-1", link: int = 1) -> str:
    message = frames.encode_frame(
        "accepted", link=link, attempt=1, number=1, run=run, epoch=1, assignment=assignment
    )
    installation = manifests.NODES[node]
    return assignments.receive_frame(
        controlling.controller, controlling.ledger, node, installation, message.decode()
    ).kind


async def test_accepted_moves_the_delivery_once(controlling) -> None:
    controlling.welcome("node-a")
    await controlling.submit("run-1")
    assignment = controlling.assignment("run-1")

    assert accepted(controlling, assignment, link=9) == "stale"
    assert rows(controlling.ledger, "SELECT delivery FROM assignments") == [("sent",)]
    assert accepted(controlling, assignment) == "ordinary"
    assert accepted(controlling, assignment) == "duplicate"
    assert rows(controlling.ledger, "SELECT delivery FROM assignments") == [("accepted",)]


@pytest.mark.parametrize(
    ("wrong", "kind", "causes"),
    [
        ("held_run", "held", []),
        ("another_installation", "contradiction", [("run-1", "conflicting_copy")]),
        ("another_run", "contradiction", [("run-1", "execution_mismatch")]),
        ("unknown_assignment", "stop_evidence", []),
    ],
)
async def test_an_accepted_that_cannot_apply(controlling, wrong: str, kind: str, causes: list) -> None:
    controlling.welcome("node-a", "node-b")
    await controlling.submit("run-1", "node-a")
    assignment = controlling.assignment("run-1")
    if wrong == "held_run":
        controlling.hold("run-1")
        causes = [("run-1", "launch_ambiguous")]
    arguments = {
        "another_installation": {"node": "node-b", "link": 2},
        "another_run": {"run": "run-9"},
    }.get(wrong, {})
    if wrong == "unknown_assignment":
        assignment = "a-nowhere"

    assert accepted(controlling, assignment, **arguments) == kind

    assert rows(controlling.ledger, "SELECT delivery FROM assignments") == [("sent",)]
    assert rows(controlling.ledger, "SELECT run_id, cause FROM holds") == causes
    stopped = rows(controlling.ledger, "SELECT cause FROM stop")
    assert stopped == ([("unknown_assignment",)] if wrong == "unknown_assignment" else [])


# ---- the worker's decisions ----------------------------------------------------------------------


class Working:
    """A provisioned installation's records, session and starts, with the frames a test writes."""

    def __init__(self, path: Path) -> None:
        self.records = WorkerRecords(path)
        self.clock = FakeClock()
        self.happened: list[tuple] = []
        self.replies: list = []
        self.launches = Launches(
            store=self.records, request=self.request, clock=self.clock, delay=backoff(1, 4)
        )
        self.session = Session(
            store=self.records, launches=self.launches, send=self.send, node="node-a", identity="inst-a",
            clock=FakeClock(), retransmit_interval=5,  # no link acks here: its own clock
        )

    async def send(self, message: str) -> None:
        frame = frames.decode_frame(message, sender=frames.WORKER)
        if not frame.numbered:
            return  # the link's own acks
        record = self.records.assignment(frame["assignment"])
        self.happened.append((frame.type, frame["number"], record and record["state"]))

    async def request(self, message) -> dict:
        self.happened.append((message["verb"], message["assignment"]))
        reply = self.replies.pop(0) if self.replies else {"ok": True, "state": "starting", "reason": None}
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def welcomed(self, catalogue: str = manifests.CATALOGUE) -> None:
        await self.session.handle(frames.encode_frame(
            "welcome", link=1, attempt=1, version=1, catalogue=catalogue, generation=5, positions=[]
        ).decode())

    def frame(self, kind: str = "assignment", n: int = 1, **changes) -> str:
        fields = {**manifests.assignment_frame(n), "link": 1, "attempt": 1, "number": 1, **changes}
        return frames.encode_frame(kind, **fields).decode()


@pytest.fixture
def working(tmp_path):
    return Working(tmp_path)


async def test_the_record_comes_before_accepted_and_accepted_before_the_start(working) -> None:
    await working.welcomed()
    await working.session.handle(working.frame())
    await working.session.handle(working.frame("resend", number=2))
    assert await working.launches.start_pending()
    assert await working.launches.start_pending()

    assert working.happened == [("accepted", 1, "pending"), ("accepted", 2, "pending"), ("start", "a-1")]


@pytest.mark.parametrize(
    "changes",
    [
        {"node": "node-b"},
        {"installation": "inst-b"},
        {"catalogue": "cat-9999"},
        {"sha256": "0" * 64},
    ],
    ids=lambda changes: next(iter(changes)),
)
async def test_a_frame_that_is_not_this_installations_ends_the_link(working, changes: dict) -> None:
    await working.welcomed()

    with pytest.raises(Unacceptable):
        await working.session.handle(working.frame(**changes))

    assert working.records.assignments() == [] and working.happened == []
    assert await working.launches.start_pending() and working.happened == []


async def test_nothing_is_taken_before_the_welcome_or_from_another_link(working) -> None:
    with pytest.raises(Unacceptable):
        await working.session.handle(working.frame())
    with pytest.raises(Unacceptable):
        await working.session.handle("{")
    await working.records.bind(manifests.CATALOGUE, 5)
    with pytest.raises(Unacceptable):
        await working.welcomed("cat-9999")  # it is bound to another catalogue
    await working.welcomed()

    await working.session.handle(working.frame(link=7))

    assert working.records.assignments() == [] and working.happened == []


async def test_a_start_the_launcher_did_not_take_is_asked_again_after_a_backoff(working) -> None:
    working.replies = [OSError("no launcher"), {"ok": False, "reason": "io_error"}]
    await working.welcomed()
    await working.session.handle(working.frame())
    running = asyncio.ensure_future(working.launches.run())
    try:
        for waited, asked in ((1, 1), (2, 2)):
            await wait_for_event_async(
                lambda: working.happened.count(("start", "a-1")) == asked or None, what="a refused start"
            )
            due = await wait_for_event_async(working.clock.next_deadline, what="the backoff")
            assert due - working.clock.monotonic() == waited
            working.clock.advance(waited)
        await wait_for_event_async(
            lambda: working.happened.count(("start", "a-1")) == 3 or None, what="the start taken"
        )
        assert working.clock.next_deadline() is None
    finally:
        running.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await running


async def test_a_record_that_cannot_be_read_ends_the_link_and_is_left_as_it_is(working) -> None:
    await working.welcomed()
    await working.session.handle(working.frame())
    [record] = (Path(working.records.state_dir) / "assignments").iterdir()
    record.write_bytes(b'{"run":')

    with pytest.raises(Unacceptable):
        await working.session.handle(working.frame("resend", number=2))

    assert record.read_bytes() == b'{"run":'
    assert [event[0] for event in working.happened] == ["accepted"]
