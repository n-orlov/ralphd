"""The ordinary cases of epochs, ownership and assignment (PRD E.1, P.4).

The single decisions are driven on their own: the controller's on a real ledger with links the test
sets up, the worker's with frames the test writes, and the engine's with the fake engine stepped in
process. No resume exists yet, so a later epoch is planted in the catalogue with its predecessor's
verdict. The whole paths are the real submission, controller link, worker, launcher and fake engine,
and faults on the link go through the frame relay.

Run as a program (``<config> <dir>``), this module is one worker process stopped before it records
an assignment.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import sqlite3
import sys
import tempfile
import threading
from pathlib import Path

import pytest

from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import admin_server, assignments, manifest_entries, manifest_transition
from ralphd.dist.controller import start as controller_start
from ralphd.dist.controller.ledger import Decision, Ledger
from ralphd.dist.protocol import codec, engine_records, frames, seam, transport
from ralphd.dist.protocol.clock import SystemClock
from ralphd.dist.protocol.durable import Filesystem, read_record, write_record
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import consistency
from ralphd.dist.worker import start as worker_start
from ralphd.dist.worker.records import ASSIGNMENT_FIELDS, ASSIGNMENTS_DIR, WorkerRecords
from ralphd.dist.worker.session import Unacceptable
from ralphd.dist.worker.worker import Worker
from ralphd.testing.distfake import manifests, opening
from ralphd.testing.distfake.children import REACHED_FILE, RELEASE_FIFO, Barrier
from ralphd.testing.distfake.engine import read_counter, read_oracle
from ralphd.testing.distfake.proxy import FrameProxy, of_type
from ralphd.testing.distfake.relay import FrameRelay
from tests.component.distributed.test_dist_dispatch import (
    ENGINE,
    SCRIPT,
    Controlling,
    Working,
    ask,
    engine_state,
    rows,
)
from tests.component.distributed.test_dist_ledger import Watched
from tests.component.distributed.test_dist_worker_start import Admitting, Node
from tests.component.distributed.test_distfake_engine_commands import answer, drive, make_engine, send
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

REPOSITORY = Path(__file__).resolve().parents[3]
WORKER = [sys.executable, "-m", "tests.component.distributed.test_dist_assignment"]
ASSIGNMENTS = "SELECT assignment_id, run_id, epoch, node, delivery FROM assignments ORDER BY run_id, epoch"


@pytest.fixture(autouse=True)
def fresh_hits():
    seam.reset_hits()


@pytest.fixture
def controlling(tmp_path):
    one = Controlling(tmp_path)
    yield one
    one.conn.close()


@pytest.fixture
def working(tmp_path):
    return Working(tmp_path)


def later_epoch(controlling: Controlling, older: str, epoch: int = 2, *, verdict: bool = True) -> str:
    """Plant run-1's assignment of `epoch`, a copy of `older`, after `older`'s failed verdict."""
    newer = f"a-{epoch}"
    if verdict:
        controlling.write("INSERT INTO verdicts (run_id, epoch, assignment_id, outcome, tuple_json, final_position, committed_generation) VALUES ('run-1', ?, ?, 'failed', '{}', 0, 2)", (epoch - 1, older))
    controlling.write(
        "INSERT INTO assignments SELECT ?, run_id, job_id, ?, node, installation, catalogue_id, 3,"
        " payload, payload_sha256, 'sent' FROM assignments WHERE assignment_id = ?",
        (newer, epoch, older),
    )
    return newer


async def one_assignment(controlling: Controlling) -> str:
    """run-1, assigned to node-a's welcomed link, its frame already taken off the queue."""
    controlling.welcome("node-a")
    await controlling.submit("run-1")
    controlling.sent()
    return controlling.assignment("run-1")


def accepted_message(assignment: str, **changes) -> str:
    fields = {"link": 1, "attempt": 1, "number": 1, "run": "run-1", "epoch": 1, "assignment": assignment}
    return frames.encode_frame("accepted", **{**fields, **changes}).decode()


def received(controlling: Controlling, message: str, node: str = "node-a") -> str:
    return assignments.receive_frame(
        controlling.controller, controlling.ledger, node, manifests.NODES[node], message
    ).kind


def without_epoch(message: str, value: object = ...) -> str:
    """The frame or command with its epoch left out, or replaced by `value`."""
    fields = codec.decode(message)
    del fields["epoch"]
    if value is not ...:
        fields["epoch"] = value
    return codec.canonical_dumps(fields).decode()


# ---- epochs: the controller ------------------------------------------------------------------------


@pytest.mark.parametrize("kind", [assignments.ASSIGNMENT, assignments.RESEND])
async def test_the_controller_sends_no_assignment_of_an_older_epoch(controlling, kind: str) -> None:
    older = await one_assignment(controlling)
    newer = later_epoch(controlling, older, verdict=False)

    def send_both() -> list[str]:
        sent = []
        for assignment in (older, newer):
            assignments.hand_out(controlling.controller, controlling.ledger, "node-a", assignment, kind)
            sent += [assignment for _ in controlling.sent()]
        return sent

    assert send_both() == [newer]
    assert seam.hits()["epoch_check"] > 0
    with seam.disabled("epoch_check"):
        assert send_both() == [older, newer]


async def test_a_welcome_reissues_the_current_epoch_alone_after_a_settled_one(controlling) -> None:
    older = await one_assignment(controlling)
    newer = later_epoch(controlling, older)
    manifest = {
        "identity": "inst-a",
        "entries": [
            {"entry": "assignment", "catalogue": manifests.CATALOGUE, "assignment": one, "state": "pending"}
            for one in (older, newer)
        ],
    }

    def chosen() -> list[str]:
        return controlling.ledger.read(lambda view: assignments.resends_for(view, manifest))

    assert chosen() == [newer]
    # the older one's verdict bars it too: the epoch alone does, and the verdict alone does
    with seam.disabled("resend_only_if_assignable"):
        assert chosen() == [newer]
    with seam.disabled("epoch_check"):
        assert chosen() == [newer]
    with seam.disabled("resend_only_if_assignable", "epoch_check"):
        assert chosen() == [older, newer]


@pytest.mark.parametrize("epoch", [..., None, 0], ids=["left-out", "null", "zero"])
async def test_the_controller_refuses_a_frame_with_no_epoch(controlling, epoch: object) -> None:
    assignment = await one_assignment(controlling)

    assert received(controlling, without_epoch(accepted_message(assignment), epoch)) == "codec"

    assert rows(controlling.ledger, "SELECT delivery FROM assignments") == [("sent",)]
    assert rows(controlling.ledger, "SELECT * FROM holds") == []


async def test_the_controller_takes_no_older_epoch_for_the_current_assignment(controlling) -> None:
    older = await one_assignment(controlling)
    newer = later_epoch(controlling, older)

    assert received(controlling, accepted_message(newer, epoch=1)) == "contradiction"

    assert rows(controlling.ledger, "SELECT run_id, cause FROM holds") == [("run-1", "execution_mismatch")]
    assert rows(controlling.ledger, "SELECT delivery FROM assignments ORDER BY epoch") == [("sent",), ("sent",)]


async def test_a_live_frame_is_judged_as_an_accepted_one_and_writes_nothing(controlling) -> None:
    older = await one_assignment(controlling)
    before = state(controlling.ledger)

    assert received(controlling, naming("live", older, 1)) == "ordinary"
    assert state(controlling.ledger) == before

    newer = later_epoch(controlling, older)
    assert received(controlling, naming("live", newer, 1)) == "contradiction"
    assert rows(controlling.ledger, "SELECT run_id, cause FROM holds") == [("run-1", "execution_mismatch")]
    assert received(controlling, naming("live", newer, 2)) == "held"


# what each worker frame that names an epoch carries besides its link's envelope
NAMING_AN_EPOCH = {
    "accepted": {},
    "live": {},
    "events": {"events": [{"seq": 1, "content": {}}]},
    "finished": {"launcher": manifests.launcher("exited", outcome="succeeded", evidence="child")},
    "result": {"command": "c-1", "answer": "ok", "result": 1, "source": "engine"},
    "position_query": {},
}
STATE = ("assignments", "events", "event_cursors", "completion_pending", "verdicts", "command_bindings")


def naming(kind: str, assignment: str, epoch: int, run: str = "run-1") -> str:
    fields = {"link": 1, "attempt": 1, "run": run, **NAMING_AN_EPOCH[kind]}
    if frames.is_numbered(kind):
        fields["number"] = 1
    if kind == "finished":
        fields["tuple"] = {**manifests.completion(), "assignment": assignment, "epoch": epoch}
    else:
        fields["epoch"] = epoch
        if kind != "position_query":
            fields["assignment"] = assignment
    if kind == "result":
        fields["command"] = f"c-{epoch}"  # one id to an epoch: `bind` binds it
    return frames.encode_frame(kind, **fields).decode()


def bind(controlling: Controlling, assignment: str, epoch: int) -> None:
    """The binding of the id a `result` of this assignment and epoch names."""
    made = manifests.bound(f"c-{epoch}", run="run-1", assignment=assignment, generation=3, epoch=epoch)
    for statement in made:
        controlling.write(*statement)


def future_causes(kind: str) -> str:
    """The stop a frame of `kind` at a never issued epoch raises: a result also names a binding, and
    the catalogue has none there."""
    return "unknown_assignment,unknown_binding" if kind == "result" else "unknown_assignment"


def state(ledger: Ledger) -> list:
    return [rows(ledger, f"SELECT * FROM {table}") for table in STATE]


def test_every_worker_frame_that_names_an_epoch_is_listed() -> None:
    """A frame type added to the protocol with an epoch of its own joins the cases below."""
    naming_one = {
        name
        for name, spec in frames.SPECS.items()
        if spec.sender != frames.CONTROLLER and name != "hello" and {"epoch", "tuple"} & set(spec.fields)
    }
    assert naming_one == set(NAMING_AN_EPOCH)


@pytest.mark.parametrize("kind", NAMING_AN_EPOCH)
async def test_a_frame_at_a_future_epoch_stops_the_controller(controlling, kind: str) -> None:
    assignment = await one_assignment(controlling)
    before = state(controlling.ledger)

    assert received(controlling, naming(kind, assignment, epoch=2)) == "stop_evidence"

    assert rows(controlling.ledger, "SELECT cause FROM stop") == [(future_causes(kind),)]
    assert rows(controlling.ledger, "SELECT * FROM holds") == []
    assert state(controlling.ledger) == before


@pytest.mark.parametrize("kind", NAMING_AN_EPOCH)
async def test_a_future_epoch_is_one_past_the_latest_issued(controlling, kind: str) -> None:
    older = await one_assignment(controlling)
    newer = later_epoch(controlling, older)
    bind(controlling, older, 1)
    bind(controlling, newer, 2)

    for assignment, epoch in ((older, 1), (newer, 2)):  # each at its own
        assert received(controlling, naming(kind, assignment, epoch)) != "stop_evidence"
    assert rows(controlling.ledger, "SELECT cause FROM stop") == []

    assert received(controlling, naming(kind, newer, epoch=3)) == "stop_evidence"


@pytest.mark.parametrize("kind", NAMING_AN_EPOCH)
async def test_a_frame_at_a_future_epoch_of_a_held_run_still_stops(controlling, kind: str) -> None:
    assignment = await one_assignment(controlling)
    controlling.hold("run-1")

    assert received(controlling, naming(kind, assignment, epoch=2)) == "stop_evidence"


async def test_a_future_epoch_of_the_run_a_frame_names_stops_beside_anothers_assignment(controlling) -> None:
    """run-1 is at epoch 2 and run-2 at 1: a frame that joins run-1's assignment to run-2's epoch 2."""
    older = await one_assignment(controlling)
    await controlling.submit("run-2")
    newer = later_epoch(controlling, older)

    assert received(controlling, naming("live", newer, 2, run="run-2")) == "stop_evidence"


@pytest.mark.parametrize("kind", NAMING_AN_EPOCH)
async def test_a_future_epoch_over_a_real_link_stops_the_controller(world, kind: str) -> None:
    """Over the real link, from the welcome of a worker the test plays."""
    _, controller, admin = world
    await ask(admin, "register", node="node-a", identity="inst-a")
    await ask(admin, "submit", run="run-1", payload=SCRIPT)
    async with controller.listening() as url, transport.dial(url) as connection:
        await opening.say_hello(connection, manifests.hello(catalogue=None, generation=None))
        welcome = codec.decode(await transport.recv_text(connection))
        assigned = codec.decode(await transport.recv_text(connection))
        assert (welcome["type"], assigned["type"], assigned["epoch"]) == ("welcome", "assignment", 1)

        message = codec.decode(naming(kind, assigned["assignment"], epoch=2)) | {"link": welcome["link"]}
        await transport.send_text(connection, codec.canonical_dumps(message).decode())
        await wait_for_event_async(lambda: stops(controller) or None, what="the stop")

    assert stops(controller) == [(future_causes(kind),)]
    assert rows(controller.ledger, ASSIGNMENTS) == [(assigned["assignment"], "run-1", 1, "node-a", "sent")]


@pytest.mark.parametrize("kind", NAMING_AN_EPOCH)
async def test_a_frame_that_joins_the_current_assignment_to_an_older_epoch_changes_nothing(
    controlling, kind: str
) -> None:
    older = await one_assignment(controlling)
    newer = later_epoch(controlling, older)
    before = state(controlling.ledger)

    received(controlling, naming(kind, newer, epoch=1))

    assert state(controlling.ledger) == before
    # a result names a binding too, and one the catalogue lacks stops it
    stopped = [("unknown_binding",)] if kind == "result" else []
    assert rows(controlling.ledger, "SELECT cause FROM stop") == stopped


@pytest.fixture
def seeded(tmp_path):
    """node-a's three accepted assignments of epoch 1, and node-b."""
    path = tmp_path / "catalogue.db"
    path.touch()
    store.create_catalogue(path, manifests.CATALOGUE).close()
    conn = sqlite3.connect(path, isolation_level=None)
    manifests.seed_catalogue(conn)
    conn.close()
    conn = store.open_connection(path)
    yield Ledger(conn, die=pytest.fail)
    conn.close()


def entries(epoch: object) -> list[dict]:
    """The three seeded entries of a healthy worker, the first naming `epoch`, or none."""
    first = manifests.assignment_entry(1)
    if epoch is ...:
        del first["epoch"]
    else:
        first["epoch"] = epoch
        first["lock"] = {"reading": "own", "holder": {"assignment": "a-1", "epoch": epoch}}
    return [first, manifests.assignment_entry(2), manifests.assignment_entry(3)]


def test_a_manifest_entry_at_a_future_epoch_stops_the_controller(seeded) -> None:
    manifest_transition.apply_hello(seeded, manifests.hello(entries(2)))

    assert rows(seeded, "SELECT cause FROM stop") == [("unknown_assignment",)]


def test_a_manifests_tuple_at_a_future_epoch_stops_the_controller(seeded) -> None:
    ahead = manifests.finished_entry(1, completion={**manifests.completion(1), "epoch": 2})

    manifest_transition.apply_hello(seeded, manifests.hello([ahead, *entries(1)[1:]]))

    assert rows(seeded, "SELECT cause FROM stop") == [("unknown_assignment",)]
    assert rows(seeded, "SELECT * FROM completion_pending") == rows(seeded, "SELECT * FROM holds") == []


@pytest.mark.parametrize(("position", "cause"), [(0, "unknown_assignment"), (1, "watermark_ahead")])
def test_a_watermark_at_a_future_epoch_stops_the_controller(seeded, position: int, cause: str) -> None:
    ahead = {"run": "run-1", "epoch": 2, "position": position}

    manifest_transition.apply_hello(seeded, manifests.hello(entries(1), watermarks=[ahead]))

    assert rows(seeded, "SELECT cause FROM stop") == [(cause,)]


def test_a_manifest_entry_with_no_epoch_is_refused(seeded) -> None:
    admission = manifest_transition.apply_hello(seeded, manifests.hello(entries(...)))

    assert admission.outcome == "unreadable" and admission.welcome is None  # refused by its schema
    assert rows(seeded, "SELECT * FROM stop") == [] and rows(seeded, "SELECT * FROM holds") == []


# ---- epochs: the worker ----------------------------------------------------------------------------


async def test_the_worker_refuses_an_assignment_of_an_older_epoch(working) -> None:
    await working.welcomed()
    with seam.disabled("worker_refuses_live_predecessor"):  # no epoch before it, and no launcher
        await working.session.handle(working.frame(epoch=2, assignment="a-2"))
    older = working.frame(number=2)

    with pytest.raises(Unacceptable, match="older epoch"):
        await working.session.handle(older)

    assert [record["assignment"] for record in working.records.assignments()] == ["a-2"]
    assert working.happened == [("accepted", 1, "pending")]
    assert seam.hits()["epoch_check"] > 0
    with seam.disabled("epoch_check"):
        await working.session.handle(older)
    assert sorted(record["assignment"] for record in working.records.assignments()) == ["a-1", "a-2"]


async def test_the_worker_starts_no_assignment_a_later_epoch_has_superseded(working) -> None:
    await working.welcomed()
    await working.session.handle(working.frame())
    with seam.disabled("worker_refuses_live_predecessor"):  # epoch 1 is not over, and no launcher
        await working.session.handle(working.frame(number=2, epoch=2, assignment="a-2"))

    assert await working.launches.start_pending()

    assert [event for event in working.happened if event[0] == "start"] == [("start", "a-2")]
    assert seam.hits()["epoch_check"] > 0
    with seam.disabled("epoch_check"):
        assert await working.launches.start_pending()
    assert [event for event in working.happened if event[0] == "start"] == [("start", "a-2"), ("start", "a-1")]


@pytest.mark.parametrize("epoch", [..., None, 0], ids=["left-out", "null", "zero"])
async def test_the_worker_refuses_a_frame_with_no_epoch(working, epoch: object) -> None:
    await working.welcomed()

    with pytest.raises(Unacceptable):
        await working.session.handle(without_epoch(working.frame(), epoch))

    assert working.records.assignments() == [] and working.happened == []


# ---- epochs: the engine ----------------------------------------------------------------------------


def test_the_engine_applies_a_command_of_its_own_epoch_alone(tmp_path) -> None:
    engine = make_engine(tmp_path, epoch=2, assignment="a-2")
    drive(engine)

    def command(name: str, epoch: int) -> tuple | None:
        send(tmp_path, name, assignment="a-2", epoch=epoch, inbox=2)
        drive(engine)
        return answer(tmp_path, name, epoch=2)

    assert command("c-old", 1) == ("refused", "other_epoch")
    assert command("c-ahead", 3) == ("refused", "other_epoch")
    unnumbered = {"command": "c-none", "assignment": "a-2", "kind": "note", "arguments": "{}"}
    write_record(
        os.path.join(engine_records.inbox_dir(tmp_path, 2), engine_records.command_name("c-none")), unnumbered
    )
    drive(engine)
    assert answer(tmp_path, "c-none", epoch=2) is None
    assert read_counter(tmp_path) == 0
    assert command("c-now", 2) == ("ok", 1)
    assert seam.hits()["epoch_check"] > 0
    with seam.disabled("epoch_check"):
        assert command("c-older", 1) == ("ok", 2)


# ---- one owner -------------------------------------------------------------------------------------


async def test_overlapping_dispatches_leave_one_assignment(controlling, tmp_path, monkeypatch) -> None:
    await controlling.submit("run-1")
    controlling.welcome("node-a")
    conn = controller_start.open_catalogue(str(tmp_path / "catalogue.db"))  # one that threads may share
    ledger = Ledger(conn, die=pytest.fail)
    inside, release, moved = threading.Event(), threading.Event(), threading.Event()
    Watched(ledger).waiting.append(moved)
    generation = ledger.read(lambda view: view.generation)
    real = assignments._assign
    decided: list[Decision] = []

    def assign(view, eligible):
        first = not inside.is_set()
        decision = real(view, eligible)
        decided.append(decision)
        if first:
            inside.set()
            assert release.wait(wait_bound())  # found the job, not yet committed
        return decision

    monkeypatch.setattr(assignments, "_assign", assign)
    threads = [
        threading.Thread(target=assignments.dispatch, args=(controlling.controller, ledger)) for _ in range(2)
    ]
    try:
        threads[0].start()
        assert inside.wait(wait_bound())
        threads[1].start()
        assert moved.wait(wait_bound())  # the second waits for the first's commit
        assert len(decided) == 1
    finally:
        release.set()
        for thread in threads:
            if thread.ident is not None:
                thread.join(wait_bound())
    try:
        assert [len(decision.effects) for decision in decided] == [1, 0]
        assert ledger.read(lambda view: view.rows("SELECT run_id, epoch FROM assignments")) == [("run-1", 1)]
        assert controlling.sent() == [("assignment", 1, "run-1")]
        assert ledger.read(lambda view: view.generation) == generation + 1  # one commit between the two
    finally:
        conn.close()


async def test_a_second_submission_for_a_run_is_refused(controlling) -> None:
    await controlling.submit("run-1")

    reply = await controlling.admin.handle(socket_line.line({"verb": "submit", "run": "run-1", "payload": {}}))

    assert (reply["ok"], reply["reason"]) == (False, "run_owned")
    assert len(rows(controlling.ledger, "SELECT * FROM jobs")) == 1
    assert seam.hits()["owner_check"] > 0


async def test_a_planted_non_owner_row_is_not_dispatched(controlling) -> None:
    await controlling.submit("run-1", "node-a")
    controlling.welcome("node-a")
    # the run belongs to another job than the queued one
    controlling.write("INSERT INTO jobs VALUES ('job-x', x'7b7d', 'sha', NULL, 'run-1', 1)")
    controlling.write("INSERT INTO runs (run_id, owner_job, node, installation, created_generation) VALUES ('run-1', 'job-x', 'node-a', 'inst-a', 1)")

    assignments.dispatch(controlling.controller, controlling.ledger)

    assert controlling.assigned() == [] and controlling.sent() == []
    assert rows(controlling.ledger, "SELECT owner_job FROM runs") == [("job-x",)]
    assert seam.hits()["owner_check"] > 0
    with seam.disabled("owner_check"):
        assignments.dispatch(controlling.controller, controlling.ledger)
    assert controlling.assigned() == [("run-1", "node-a")]


def identity_of(ledger: Ledger) -> tuple:
    return (
        rows(ledger, "SELECT run_id, owner_job, node, installation FROM runs"),
        rows(
            ledger,
            "SELECT assignment_id, run_id, job_id, epoch, node, installation, catalogue_id, issue_generation,"
            " payload, payload_sha256 FROM assignments",
        ),
    )


async def test_assignment_identity_is_immutable(controlling, working) -> None:
    """Owner, node and installation stay as they were first committed, and what was delivered to the
    worker is never taken back."""
    controlling.welcome("node-a")
    await controlling.submit("run-1")
    message = controlling.controller.links["node-a"].outbox.get_nowait()
    assignment = controlling.assignment("run-1")
    working.replies = [OSError("the launcher is restarting")]
    await working.welcomed()
    await working.session.handle(message)
    assert not await working.launches.start_pending()
    before = identity_of(controlling.ledger)
    [(run, job, node, installation)] = before[0]
    assert (run, node, installation) == ("run-1", "node-a", "inst-a") and job

    async def refused(verb: str, **arguments) -> str:
        reply = await controlling.admin.handle(socket_line.line({"verb": verb, **arguments}))
        assert not reply["ok"]
        return reply["reason"]

    assert await refused("submit", run="run-1", payload={}, node="node-b") == "run_owned"
    assert await refused("register", node="node-a", identity="inst-z") == "node_registered"
    assert await refused("register", node="node-c", identity="inst-a") == "identity_registered"

    controlling.welcome("node-b")  # another node, and node-a gone
    del controlling.controller.links["node-a"]
    assignments.dispatch(controlling.controller, controlling.ledger)
    assert identity_of(controlling.ledger) == before and controlling.sent("node-b") == []

    # the other node answers for the assignment: the run is held, and moves nowhere
    link = controlling.controller.links["node-b"].link
    assert received(controlling, accepted_message(assignment, link=link), "node-b") == "contradiction"
    controlling.stop()
    controlling.welcome("node-a", "node-b")
    assignments.dispatch(controlling.controller, controlling.ledger)
    assert identity_of(controlling.ledger) == before

    # no frame recalls the authority: the start the launcher did not take is asked again
    assert controlling.sent("node-a") == [] and controlling.sent("node-b") == []
    assert await working.launches.start_pending()
    starts = [event for event in working.happened if event[0] == "start"]
    assert starts == [("start", assignment)] * 2

    # and the worker takes no other identity for what it holds
    [record] = working.records.assignments()
    original = codec.decode(message)
    for change in ({"node": "node-b"}, {"installation": "inst-b"}, {"job": "job-other"}):
        with pytest.raises(Unacceptable):
            await working.session.handle(codec.canonical_dumps({**original, **change, "number": 2}).decode())
    assert working.records.assignments() == [record]


# ---- each epoch's positions ------------------------------------------------------------------------


@pytest.mark.parametrize("epoch", [1, 2, 3])
async def test_each_epochs_watermark_starts_at_0(controlling, tmp_path, epoch: int) -> None:
    assignment = await one_assignment(controlling)
    (tmp_path / "worker").mkdir()
    records = WorkerRecords(tmp_path / "worker")
    for number in range(2, epoch + 1):
        # the epoch before has 5 events at the controller and at the worker
        controlling.write("INSERT INTO event_cursors VALUES ('run-1', ?, 5)", (number - 1,))
        await records.move_watermark("run-1", number - 1, 5)
        assignment = later_epoch(controlling, assignment, number)

    manifest = {
        "identity": "inst-a",
        "entries": [{"entry": "assignment", "catalogue": manifests.CATALOGUE, "assignment": assignment}],
    }
    welcomed = controlling.ledger.read(lambda view: manifest_entries.welcome_positions(view, manifest))

    assert welcomed == [{"run": "run-1", "epoch": epoch, "position": 0}]
    assert records.watermark("run-1", epoch) == 0 and records.buffer("run-1", epoch) == []


def test_each_epochs_engine_numbers_its_events_from_1(tmp_path) -> None:
    for epoch in (1, 2, 3):
        engine = make_engine(tmp_path, '{"events":2}', epoch=epoch, assignment=f"a-{epoch}")
        drive(engine)
        assert engine.done

    produced = [(one["epoch"], one["seq"]) for one in read_oracle(tmp_path) if one["record"] == "event"]
    assert produced == [(epoch, seq) for epoch in (1, 2, 3) for seq in (1, 2)]
    for epoch in (1, 2, 3):
        lines = Path(engine_records.source_path(tmp_path, epoch)).read_bytes().splitlines()
        assert [codec.decode(line)["n"] for line in lines] == [1, 2]


# ---- whole paths ---------------------------------------------------------------------------------


@pytest.fixture
def world(tmp_path, monkeypatch):
    """node-a's installation, not yet bound, and a new catalogue that knows it."""
    with tempfile.TemporaryDirectory(prefix="ws-") as short:
        (tmp_path / "node").mkdir()
        node = Node(tmp_path / "node", Path(short), engine_command=ENGINE)
        controller = Admitting(tmp_path, monkeypatch, seed=False)
        admin = admin_server.Admin(controller.controller, controller.ledger, catalogue=str(tmp_path / "catalogue.db"))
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


def stops(controller: Admitting) -> list:
    return rows(controller.ledger, "SELECT cause FROM stop")


async def running_engine(node: Node, controller: Admitting) -> str:
    """The one assignment's id, once its delivery is `accepted` and its engine runs."""

    def found() -> str | None:
        made = rows(controller.ledger, ASSIGNMENTS)
        if not made or made[0][4] != "accepted" or engine_state(node, made[0][0]) != "live":
            return None
        return made[0][0]

    return await wait_for_event_async(found, what="the accepted assignment's engine to run")


def engine_starts(node: Node) -> int:
    return sum(one["record"] == "start" for one in read_oracle(node.run_root / "run-1"))


async def test_an_absent_nodes_job_starts_when_it_joins(world) -> None:
    node, controller, admin = world
    await ask(admin, "register", node="node-a", identity="inst-a")
    await ask(admin, "submit", run="run-1", payload=SCRIPT, node="node-a")
    assert rows(controller.ledger, ASSIGNMENTS) == []
    assert rows(controller.ledger, "SELECT node FROM queue") == [("node-a",)]

    async with node.launching(), controller.listening() as url, node.running(url):
        assignment = await running_engine(node, controller)

    assert rows(controller.ledger, ASSIGNMENTS) == [(assignment, "run-1", 1, "node-a", "accepted")]
    assert engine_starts(node) == 1


async def test_a_changed_payload_under_a_known_id_is_an_unknown_assignment(world) -> None:
    node, controller, admin = world
    await ask(admin, "register", node="node-a", identity="inst-a")
    await ask(admin, "submit", run="run-1", payload=SCRIPT)

    async with node.launching(), controller.listening() as url:
        async with node.running(url):
            await running_engine(node, controller)
        [path] = (node.state / ASSIGNMENTS_DIR).iterdir()
        record = read_record(path, ASSIGNMENT_FIELDS)
        changed = codec.canonical_dumps({**SCRIPT, "events": 2}).decode()
        write_record(path, {**record, "payload": changed})  # the stored digest is kept
        assert read_record(path, ASSIGNMENT_FIELDS)["sha256"] == hashlib.sha256(record["payload"].encode()).hexdigest()
        node.records = WorkerRecords(node.state)

        async with node.running(url):
            await wait_for_event_async(lambda: stops(controller) or None, what="the stop")

    assert stops(controller) == [("unknown_assignment",)]
    assert seam.hits()["payload_digest_check"] > 0


# ---- welcome scoping on a first assignment ---------------------------------------------------------


class Spy:
    """The `assignment` and `resend` frames the controller sent, the first one lost if `lose`."""

    def __init__(self, proxy: FrameProxy, *, lose: bool) -> None:
        self.seen: list[dict] = []
        self.welcomes: list[dict] = []
        wanted = of_type("assignment", "resend")

        def match(data) -> bool:
            if of_type("welcome")(data):
                self.welcomes.append(codec.decode(data))
            if not wanted(data):
                return False
            self.seen.append(codec.decode(data))
            return lose and len(self.seen) == 1

        proxy.set_mode("drop", sender=frames.CONTROLLER, match=match)

    def assert_resent_the_same(self, node: Node, controller: Admitting, assignment: str) -> None:
        sent, resent = self.seen
        assert (sent["type"], resent["type"]) == ("assignment", "resend")
        same = ("run", "assignment", "job", "epoch", "node", "installation", "catalogue", "generation")
        assert all(sent[name] == resent[name] for name in (*same, "payload", "sha256"))
        assert (sent["assignment"], sent["payload"].encode()) == (assignment, codec.canonical_dumps(SCRIPT))
        assert [welcome["positions"] for welcome in self.welcomes] == [[], []]
        assert [hello["entries"] for hello in controller.hellos] == [[], []]
        assert node.records.assignment(assignment)["payload"] == sent["payload"]
        assert controller.holds() == [] and stops(controller) == []  # no history_conflict, no other cause
        assert rows(controller.ledger, ASSIGNMENTS) == [(assignment, "run-1", 1, "node-a", "accepted")]
        assert engine_starts(node) == 1


async def test_a_sent_assignment_lost_before_the_worker_receives_it_is_resent(world) -> None:
    node, controller, admin = world
    await ask(admin, "register", node="node-a", identity="inst-a")
    await ask(admin, "submit", run="run-1", payload=SCRIPT)
    proxy = FrameProxy(seed=40)
    spy = Spy(proxy, lose=True)

    async with node.launching(), controller.listening() as url, FrameRelay(proxy, url, name="node-a") as relay:
        async with node.running(relay.url):
            await wait_for_event_async(lambda: proxy.lost or None, what="the assignment to be lost")
            assert node.records.assignments() == []
            transport.abort(controller.controller.links["node-a"].connection)
            assert await node.backoff() == 1
            node.clock.advance(1)
            assignment = await running_engine(node, controller)

    spy.assert_resent_the_same(node, controller, assignment)


class BeforeTheRecord(Filesystem):
    """The real filesystem, telling `barrier` that an assignment record is about to get its name."""

    def __init__(self, barrier: Barrier) -> None:
        self.barrier = barrier

    def rename(self, source: str, target: str) -> None:
        if os.path.basename(os.path.dirname(target)) == ASSIGNMENTS_DIR:
            self.barrier.reach("unrecorded")
        super().rename(source, target)


async def test_a_worker_killed_before_recording_its_assignment_is_resent_it(world, tmp_path) -> None:
    node, controller, admin = world
    await ask(admin, "register", node="node-a", identity="inst-a")
    await ask(admin, "submit", run="run-1", payload=SCRIPT)
    directory = tmp_path / "barrier"
    directory.mkdir()
    os.mkfifo(directory / RELEASE_FIFO)
    proxy = FrameProxy(seed=40)
    spy = Spy(proxy, lose=False)

    async with node.launching(), controller.listening() as url, FrameRelay(proxy, url, name="node-a") as relay:
        node.config(relay.url)
        child = await asyncio.create_subprocess_exec(
            *WORKER, str(node.config_file), str(directory), cwd=REPOSITORY, stdout=asyncio.subprocess.DEVNULL
        )
        try:
            await wait_for_event_async(lambda: (directory / REACHED_FILE).exists() or None, what="the barrier")
        finally:
            child.kill()
            await child.wait()
        assert node.records.assignments() == [] and "start" not in node.verbs()
        assert [row[4] for row in rows(controller.ledger, ASSIGNMENTS)] == ["sent"]

        node.records = WorkerRecords(node.state)  # the next process
        async with node.running(relay.url):
            assignment = await running_engine(node, controller)

    spy.assert_resent_the_same(node, controller, assignment)


def main(argv: list[str]) -> None:
    """The worker's start, as ``python -m ralphd.dist.worker`` makes it, over the barrier."""
    config_path, directory = argv
    config = worker_start.load_config(config_path)
    with worker_start.sole_worker(config["state_dir"]):
        installation = worker_start.check_installation(config["state_dir"], config["run_root"])
        store_ = WorkerRecords(config["state_dir"], fs=BeforeTheRecord(Barrier(directory, "unrecorded")))
        worker = Worker(clock=SystemClock(), store=store_)
        asyncio.run(worker_start.serve_forever(worker, config, installation))


if __name__ == "__main__":
    main(sys.argv[1:])
