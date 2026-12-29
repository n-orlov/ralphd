"""A legal resume, from the admin verb to the engine of the next epoch (PRD P.4 resume, E.1, E.4).

The controller's verbs, ledger and link handling, the worker's start and the launcher are the real
ones, joined by a loopback websocket, and each engine is the fake one in its own process
(``test_dist_assignment``'s harness). The worker's and the launcher's clock is the test's. A run is
resumed after each way an epoch can end badly, and exactly one engine runs at epoch 2; an epoch-2
assignment that never reaches the worker's records is sent again; a command sent under the first epoch
that reaches the worker only after the resume executes nothing.
"""

from __future__ import annotations

import asyncio
import os

import pytest

from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.launcher.launcher import MAX_ARGUMENT_BYTES
from ralphd.dist.protocol import codec, engine_records, frames, seam, transport
from ralphd.dist.worker.ingest import INGEST_PAUSE
from ralphd.dist.worker.records import WorkerRecords
from ralphd.testing.distfake.children import REACHED_FILE, RELEASE_FIFO
from ralphd.testing.distfake.engine import read_counter, read_oracle
from ralphd.testing.distfake.proxy import Data, FrameProxy, of_type
from ralphd.testing.distfake.relay import FrameRelay
from tests.component.distributed.test_dist_assignment import (  # noqa: F401  (`world` is a fixture)
    ASSIGNMENTS,
    REPOSITORY,
    WORKER,
    ask,
    rows,
    stops,
    world,
)
from tests.component.distributed.test_dist_worker_start import Admitting, Node
from tests.event_wait import wait_for_event_async

pytestmark = pytest.mark.component

# an engine that emits its one event and holds until it is released
HELD = {"events": 1, "hold_at": 1, "hold_timeout": 120}
FAILS = {"events": 1, "outcome": "failed"}
# too long to start an engine with: the launcher refuses it (`invalid_payload`)
UNSTARTABLE = {"events": 1, "padding": "x" * MAX_ARGUMENT_BYTES}


@pytest.fixture(autouse=True)
def fresh_hits():
    seam.reset_hits()


async def driven(node: Node, found, *, what: str):
    """`found`'s first value, the launcher looking at its engines and the worker's time passing."""

    def look():
        node.launcher.poll()
        value = found()
        if value is None:
            node.clock.advance(INGEST_PAUSE)
        return value

    return await wait_for_event_async(look, what=what)


async def replied(node: Node, asked: asyncio.Future) -> dict:
    """A command's reply. The worker looks for its answer as its time passes, and the run's verdict may
    be committed before that look."""
    await driven(node, lambda: asked.done() or None, what="the command's reply")
    return asked.result()


def verdicts(controller: Admitting) -> list:
    return [
        (epoch, outcome, codec.decode(tup)["evidence"])
        for epoch, outcome, tup in rows(
            controller.ledger, "SELECT epoch, outcome, tuple_json FROM verdicts ORDER BY epoch"
        )
    ]


def assignments_of(controller: Admitting) -> list:
    return rows(controller.ledger, ASSIGNMENTS)


def starts(node: Node, epoch: int) -> int:
    """How many engines were started for run-1's `epoch`."""
    return sum((one["record"], one["epoch"]) == ("start", epoch) for one in read_oracle(node.run_root / "run-1"))


async def submitted(admin, payload: dict) -> None:
    await ask(admin, "register", node="node-a", identity="inst-a")
    await ask(admin, "submit", run="run-1", payload=payload)


async def verdict_of_epoch(node: Node, controller: Admitting, epoch: int) -> list:
    return await driven(
        node,
        lambda: verdicts(controller) if len(verdicts(controller)) == epoch else None,
        what=f"the verdict of epoch {epoch}",
    )


async def live_at_epoch(node: Node, controller: Admitting, epoch: int) -> str:
    """The id of the epoch's assignment, once it is `accepted`, the launcher reads its engine ``live``
    and the worker records that: a command is applied to a ``live`` record alone, and an abort acts on
    no engine that is still ``starting``."""

    def found() -> str | None:
        made = assignments_of(controller)
        if len(made) < epoch or made[epoch - 1][4] != "accepted":
            return None
        assignment = made[epoch - 1][0]
        query = {"verb": "query", "run": "run-1", "assignment": assignment}
        record = node.records.assignment(assignment)
        running = record["state"] == "live" and node.launcher.handle(query)["state"] == "live"
        return assignment if running else None

    return await driven(node, found, what=f"the epoch-{epoch} engine to run")


def one_engine_at_epoch_2(node: Node, controller: Admitting, assignment: str) -> None:
    first, second = assignments_of(controller)
    assert first[1:4] == ("run-1", 1, "node-a") and second[:4] == (assignment, "run-1", 2, "node-a")
    assert rows(controller.ledger, "SELECT COUNT(DISTINCT installation), COUNT(DISTINCT job_id) FROM assignments") == [
        (1, 1)
    ]
    assert rows(controller.ledger, "SELECT node, installation FROM runs") == [("node-a", "inst-a")]
    assert starts(node, 2) == 1
    assert controller.holds() == [] and stops(controller) == []


async def finished_at_epoch_2(node: Node, controller: Admitting, admin) -> None:
    """The epoch-2 engine is released and its run settles, the first epoch's verdict unchanged."""
    before = verdicts(controller)
    release = asyncio.ensure_future(ask(admin, "command", id="c-release", run="run-1", kind="release", arguments={}))
    await verdict_of_epoch(node, controller, 2)
    assert (await replied(node, release))["answer"] == "ok"
    assert verdicts(controller)[:1] == before and verdicts(controller)[1][:2] == (2, "succeeded")
    assert starts(node, 2) == 1
    assert controller.holds() == [] and stops(controller) == []


# ---- a legal resume ---------------------------------------------------------------------------------


async def test_a_failed_run_is_resumed_with_a_corrected_payload(world) -> None:
    node, controller, admin = world
    await submitted(admin, FAILS)

    async with node.launching(), controller.listening() as url, node.running(url):
        [first] = await verdict_of_epoch(node, controller, 1)
        assert first[:2] == (1, "failed")

        resumed = await ask(admin, "resume", run="run-1", payload=HELD)
        assignment = await live_at_epoch(node, controller, 2)

        assert (resumed["assignment"], resumed["epoch"]) == (assignment, 2)
        one_engine_at_epoch_2(node, controller, assignment)
        assert node.records.assignment(assignment)["payload"].encode() == codec.canonical_dumps(HELD)
        # the engine runs, so there is nothing to resume yet
        again = await admin.handle(socket_line.line({"verb": "resume", "run": "run-1"}))
        assert again == {"ok": False, "status": 409, "reason": "not_settled"}
        await finished_at_epoch_2(node, controller, admin)


async def test_an_aborted_run_is_resumed_with_the_same_payload(world) -> None:
    node, controller, admin = world
    await submitted(admin, HELD)

    async with node.launching(), controller.listening() as url, node.running(url):
        await live_at_epoch(node, controller, 1)
        aborting = asyncio.ensure_future(ask(admin, "abort", id="c-abort", run="run-1"))
        [first] = await verdict_of_epoch(node, controller, 1)
        assert (await replied(node, aborting))["answer"] == "stopped"
        assert first[:2] == (1, "aborted")

        await ask(admin, "resume", run="run-1")
        assignment = await live_at_epoch(node, controller, 2)

        one_engine_at_epoch_2(node, controller, assignment)
        assert node.records.assignment(assignment)["payload"].encode() == codec.canonical_dumps(HELD)
        await finished_at_epoch_2(node, controller, admin)


async def test_a_refused_start_is_resumed_with_a_startable_payload(world) -> None:
    node, controller, admin = world
    await submitted(admin, UNSTARTABLE)

    async with node.launching(), controller.listening() as url, node.running(url):
        [first] = await verdict_of_epoch(node, controller, 1)
        assert first == (1, "failed", "refused") and starts(node, 1) == 0

        await ask(admin, "resume", run="run-1", payload=HELD)
        assignment = await live_at_epoch(node, controller, 2)

        one_engine_at_epoch_2(node, controller, assignment)
        await finished_at_epoch_2(node, controller, admin)


# ---- welcome scoping of a resumed assignment --------------------------------------------------------


class Resumed:
    """The epoch-2 `assignment` and `resend` frames the controller sent, the first one lost if `lose`,
    and the welcomes."""

    def __init__(self, proxy: FrameProxy, *, lose: bool) -> None:
        self.seen: list[dict] = []
        self.welcomes: list[dict] = []
        wanted = of_type("assignment", "resend")

        def match(data: Data) -> bool:
            if of_type("welcome")(data):
                self.welcomes.append(codec.decode(data))
            if not wanted(data) or (frame := codec.decode(data))["epoch"] != 2:
                return False
            self.seen.append(frame)
            return lose and len(self.seen) == 1

        proxy.set_mode("drop", sender=frames.CONTROLLER, match=match)

    def assert_resent_the_same(self, node: Node, controller: Admitting, assignment: str) -> None:
        sent, resent = self.seen
        assert (sent["type"], resent["type"]) == ("assignment", "resend")
        same = ("run", "assignment", "job", "epoch", "node", "installation", "catalogue", "generation")
        assert all(sent[name] == resent[name] for name in (*same, "payload", "sha256"))
        assert (sent["assignment"], sent["payload"].encode()) == (assignment, codec.canonical_dumps(HELD))
        # the welcome that brought it again had a position for the settled epoch alone
        assert {position["epoch"] for position in self.welcomes[-1]["positions"]} == {1}
        assert node.records.assignment(assignment)["payload"] == sent["payload"]
        one_engine_at_epoch_2(node, controller, assignment)  # no history_conflict, no other cause


async def test_a_resumed_assignment_lost_before_the_worker_receives_it_is_resent(world) -> None:
    node, controller, admin = world
    await submitted(admin, FAILS)
    proxy = FrameProxy(seed=71)
    spy = Resumed(proxy, lose=True)

    async with node.launching(), controller.listening() as url, FrameRelay(proxy, url, name="node-a") as relay:
        async with node.running(relay.url):
            await verdict_of_epoch(node, controller, 1)
            await ask(admin, "resume", run="run-1", payload=HELD)
            await wait_for_event_async(lambda: proxy.lost or None, what="the assignment to be lost")
            assert [record["epoch"] for record in node.records.assignments()] == [1]
            assert [row[4] for row in assignments_of(controller)] == ["accepted", "sent"]

            transport.abort(controller.controller.links["node-a"].connection)
            assignment = await live_at_epoch(node, controller, 2)

    spy.assert_resent_the_same(node, controller, assignment)


async def test_a_worker_killed_before_recording_its_resumed_assignment_is_resent_it(world, tmp_path) -> None:
    node, controller, admin = world
    await submitted(admin, FAILS)
    directory = tmp_path / "barrier"
    directory.mkdir()
    os.mkfifo(directory / RELEASE_FIFO)
    proxy = FrameProxy(seed=71)
    spy = Resumed(proxy, lose=False)

    async with node.launching(), controller.listening() as url, FrameRelay(proxy, url, name="node-a") as relay:
        async with node.running(url):
            await verdict_of_epoch(node, controller, 1)
        await wait_for_event_async(lambda: not controller.controller.links or None, what="the link to end")
        node.config(relay.url)
        # its first rename of an assignment record is the resumed one's: the first is settled
        child = await asyncio.create_subprocess_exec(
            *WORKER, str(node.config_file), str(directory), cwd=REPOSITORY, stdout=asyncio.subprocess.DEVNULL
        )
        try:
            await controller.welcomed()
            await ask(admin, "resume", run="run-1", payload=HELD)
            await wait_for_event_async(lambda: (directory / REACHED_FILE).exists() or None, what="the barrier")
        finally:
            child.kill()
            await child.wait()
        assert [record["epoch"] for record in WorkerRecords(node.state).assignments()] == [1]
        assert starts(node, 2) == 0
        assert [row[4] for row in assignments_of(controller)] == ["accepted", "sent"]

        node.records = WorkerRecords(node.state)  # the next process
        async with node.running(relay.url):
            assignment = await live_at_epoch(node, controller, 2)

    spy.assert_resent_the_same(node, controller, assignment)


# ---- the settled epoch's commands -------------------------------------------------------------------


def commands_held(proxy: FrameProxy) -> list[tuple[str, int]]:
    """The command frames the proxy holds: their kind and epoch."""
    found = [codec.decode(one.data) for one in proxy.held()]
    return [(one["kind"], one["epoch"]) for one in found if one["type"] == "command"]


async def test_older_epoch_execution_after_resume_is_refused(world) -> None:
    node, controller, admin = world
    await submitted(admin, HELD)
    proxy = FrameProxy(seed=73)
    note = {"id": "c-note", "run": "run-1", "kind": "note", "arguments": {}}
    abort = {"id": "c-abort", "run": "run-1"}
    run_dir = node.run_root / "run-1"
    history = "SELECT epoch, seq, content FROM events ORDER BY epoch, seq"

    async with node.launching(), controller.listening() as url, FrameRelay(proxy, url, name="node-a") as relay:
        async with node.running(relay.url):
            first = await live_at_epoch(node, controller, 1)
            # what the controller sends from here on reaches the worker late, in the order sent
            proxy.set_mode("stall", sender=frames.CONTROLLER)
            noted = asyncio.ensure_future(ask(admin, "command", **note))
            await wait_for_event_async(lambda: commands_held(proxy) or None, what="the command to be sent")
            aborted = asyncio.ensure_future(ask(admin, "abort", **abort))
            await wait_for_event_async(lambda: len(commands_held(proxy)) == 2 or None, what="the abort to be sent")
            node.launcher.children[first].process.kill()
            assert [one[:2] for one in await verdict_of_epoch(node, controller, 1)] == [(1, "failed")]
            await ask(admin, "resume", run="run-1")
            settled = verdicts(controller), rows(controller.ledger, history)
            assert commands_held(proxy) == [("note", 1), ("abort", 1)]
            assert node.records.command("c-note") is None and node.records.command("c-abort") is None

            proxy.set_mode("pass", sender=frames.CONTROLLER)
            assignment = await live_at_epoch(node, controller, 2)

            assert (await replied(node, noted))["answer"] == "engine_gone"
            assert (await replied(node, aborted))["answer"] == "already_exited"
            answers = [node.records.command(one)["reply"] for one in ("c-note", "c-abort")]
            assert [(one["answer"], one["source"]) for one in answers] == [
                ("engine_gone", "record"), ("already_exited", "record")
            ]
            one_engine_at_epoch_2(node, controller, assignment)

        linked = len(controller.hellos)
        node.records = WorkerRecords(node.state)  # the next process
        async with node.running(relay.url):
            await wait_for_event_async(
                lambda: (len(controller.hellos) > linked and controller.eligible()) or None, what="the next link"
            )
            assert (await ask(admin, "command", **note))["answer"] == "engine_gone"
            assert (await ask(admin, "abort", **abort))["answer"] == "already_exited"

            # nothing of either epoch was given a command, and the launcher was asked to end nothing
            assert not any(os.path.exists(engine_records.inbox_dir(run_dir, epoch)) for epoch in (1, 2))
            assert read_counter(run_dir) == 0 and node.verbs() <= {"root", "start", "query"}
            assert (verdicts(controller), rows(controller.ledger, history)[: len(settled[1])]) == settled
            one_engine_at_epoch_2(node, controller, assignment)
            await finished_at_epoch_2(node, controller, admin)
