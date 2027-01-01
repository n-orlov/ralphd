"""What a finite history read answers around an assignment's acceptance (PRD E.1, E.5): the controller
judges it from its catalogue, and with no welcomed link to the node that rule comes first.

The controller, its API, node-a's worker and launcher are the real ones in this process, their link a
loopback websocket through the fault proxy, which holds or loses the frames that carry an acceptance. No
engine is started: the run directory holds what the fake engine writes, and a resumed assignment is taken
as it is given, without the proof that its predecessor is over (PRD P.4), which is not the subject here.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import threading
from typing import Any

import pytest

from ralphd.dist.protocol import codec
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import api, assignments
from ralphd.dist.controller.ledger import Decision, Write
from ralphd.dist.protocol import frames
from ralphd.dist.protocol.durable import Filesystem
from ralphd.dist.worker import history, launch, session
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.history import History, Shape
from ralphd.testing.distfake.proxy import FrameProxy, of_type
from ralphd.testing.distfake.relay import FrameRelay
from ralphd.log_merge import OUTPUT_FILENAME
from tests.component.distributed.test_dist_api_gate import listening
from tests.component.distributed.test_dist_history_reads import Reading, world, written  # noqa: F401 - a fixture
from tests.component.distributed.test_dist_worker_start import node  # noqa: F401 - a fixture
from tests.event_wait import scaled, wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

# each finite history route of the API, and what is asked of it
OPERATIONS = {
    "/api/v1/runs/{id}/status": "status",
    "/api/v1/runs/{id}/tasks": "tasks",
    "/api/v1/runs/{id}/documents": "documents",
    "/api/v1/runs/{id}/documents/{name:any}": "documents/notes.md",
    "/api/v1/runs/{id}/iterations": "iterations",
    "/api/v1/runs/{id}/cost": "cost",
    "/api/v1/runs/{id}/logs": "logs",
    "/api/v1/runs/{id}/artifacts": "artifacts",
    "/api/v1/runs/{id}/artifacts/{name:any}": "artifacts/report.txt",
}
SEEDED = ("a-1", "a-2", "a-3")
REAL_RESENDS = assignments.resends_for  # `world` puts its own in place
# the frames that give an assignment to a worker
GIVEN = of_type("assignment", "resend")


def test_the_operations_are_the_finite_history_routes_of_the_route_table() -> None:
    assert set(OPERATIONS) == {route.path for route in api.ROUTES if route.history}


class Around(Reading):
    """`Reading` through the fault proxy, with what each call's open named."""

    def __init__(self, world, node, port: int, proxy: FrameProxy, named: list) -> None:
        super().__init__(world, node, port)
        self.proxy = proxy
        self.named = named

    def delivery(self, assignment: str) -> str:
        [delivery] = self.world.ledger.read(
            lambda view: view.one("SELECT delivery FROM assignments WHERE assignment_id = ?", (assignment,))
        )
        return delivery

    async def accepted(self, assignment: str) -> None:
        await wait_for_event_async(
            lambda: self.delivery(assignment) == "accepted" or None, what="the acceptance in the catalogue"
        )

    def lose_record(self, assignment: str) -> None:
        os.unlink(self.node.records._assignment_path(assignment))
        assert self.node.records.assignment(assignment) is None

    async def answers(self, run: str, epochs: list[str]) -> None:
        """Every operation gives what the run directory holds, its open naming `epochs`."""
        run_dir = self.node.run_root / run
        for path, asked in OPERATIONS.items():
            del self.named[:]
            status, _, body = await self.get(asked, run=run)
            assert status == 200, (path, body)
            if asked == "documents":
                assert "notes.md" in [one["name"] for one in codec.decode(body)["items"]]
            elif asked == "logs":
                logs = [(run_dir / "iterations" / f"{n:04d}" / OUTPUT_FILENAME) for n in self.iterations(run, epochs)]
                assert body == b"".join(log.read_bytes() for log in logs)
            elif asked == "artifacts":
                assert "report.txt" in [one["name"] for one in codec.decode(body)["items"]]
            elif asked.startswith("artifacts/"):
                assert body == (run_dir / asked).read_bytes()
            elif asked in ("iterations", "cost"):
                assert [one["number"] for one in json.loads(body)["items"]] == self.iterations(run, epochs), path
            else:
                file = asked.removeprefix("documents/") if "/" in asked else f"{asked}.json"
                assert body == (run_dir / file).read_bytes(), path
            assert self.named == [epochs], path

    def iterations(self, run: str, epochs: list[str]) -> list[int]:
        """The numbers of the iterations that the run directory holds of `epochs`."""
        records = [json.loads(one.read_bytes()) for one in (self.node.run_root / run).glob("iterations/*/meta.json")]
        return sorted(one["number"] for one in records if one["assignment"] in epochs)

    async def all_refused(self, run: str, status: int, reason: str) -> None:
        for asked in OPERATIONS.values():
            assert await self.refused(asked, run=run) == (status, reason), asked

    async def cut(self) -> None:
        self.proxy.set_mode("cut", name="node-a")
        await wait_for_event_async(lambda: not self.world.eligible() or None, what="the link to be gone")

    async def welcomed_again(self) -> None:
        self.proxy.set_mode("pass", name="node-a")

        def look():
            if self.world.eligible():
                return True
            self.node.clock.advance(1)  # the worker's backoff
            return None

        await wait_for_event_async(look, what="the worker to be welcomed again")


@pytest.fixture
def around(world, node, monkeypatch):
    """A context manager of `Around`, node-a's worker welcomed. A welcome resends what a test assigned
    and not the seeded assignments, which would start engines."""
    named: list = []
    opened = history.Run.__init__

    def kept(run, run_root, store, arguments, fs):
        named.append(arguments["assignments"])
        opened(run, run_root, store, arguments, fs)

    async def proven(self, frame):
        return True, None

    def resends(view, manifest):
        return [one for one in REAL_RESENDS(view, manifest) if one not in SEEDED]

    monkeypatch.setattr(assignments, "resends_for", resends)
    monkeypatch.setattr(history.Run, "__init__", kept)
    monkeypatch.setattr(session.Session, "_predecessor", proven)
    monkeypatch.setattr(launch.Launches, "grant", lambda self, assignment: None)

    @contextlib.asynccontextmanager
    async def made():
        """Run-1's first epoch was cancelled before it started, so the welcome's manifest settles it
        `aborted` and the run may be resumed."""
        proxy = FrameProxy(clock=FakeClock())
        async with node.launching(), world.listening() as url, FrameRelay(proxy, url, name="node-a") as relay:
            await node.take_assignments()
            node.launcher.handle(
                {"verb": "cancel", "run": "run-1", "assignment": "a-1", "epoch": 1, "command": "c-9"}
            )
            await node.records.never_start("a-1", manifests.completion(1, outcome="aborted", evidence="cancelled"))
            async with node.running(relay.url), listening(world) as port:
                await world.welcomed()
                assert world.holds() == []
                yield Around(world, node, port, proxy, named)

    return made


def first_assignment(world, node) -> tuple[str, str]:
    """A job of a new run, dispatched to node-a: the run, whose directory holds history, and its
    assignment."""
    (node.run_root / "run-q").mkdir()
    written(node, "run-q")
    world.ledger.transition(lambda view: Decision([
        Write("INSERT INTO jobs VALUES ('job-q', ?, ?, 'node-a', 'run-q', 1)", (manifests.PAYLOAD, manifests.SHA)),
        Write("INSERT INTO queue (job_id, node) VALUES ('job-q', 'node-a')"),
    ]))
    assignments.dispatch(world.controller, world.ledger)
    [made] = world.ledger.read(lambda view: view.one("SELECT assignment_id FROM assignments WHERE run_id = 'run-q'"))
    return "run-q", made


def resumed(world, latest: int = 2) -> tuple[str, str]:
    """Run-1's epoch `latest` committed and handed to node-a: the run and the new assignment."""
    decided = world.ledger.transition(
        lambda view: assignments.resume_decision(view, frozenset({"inst-a"}), "run-1", None)
    )
    [(installation, made, epoch)] = decided.effects
    assert epoch == latest
    assignments.hand_out(world.controller, world.ledger, installation, made, assignments.ASSIGNMENT)
    return "run-1", made


async def lost_in_transit(api_: Around, *types: str) -> None:
    await wait_for_event_async(
        lambda: any(of_type(*types)(one.data) for one in api_.proxy.lost) or None, what=f"a lost {types}"
    )


# --- committed, and not yet accepted --------------------------------------------------------------------


@pytest.mark.parametrize("epoch", ["first", "resumed"])
@pytest.mark.parametrize("transit", ["held_in_transit", "across_a_reconnect"])
async def test_an_assignment_not_yet_accepted_is_not_read(world, node, around, transit: str, epoch: str) -> None:
    async with around() as api_:
        if transit == "held_in_transit":
            api_.proxy.set_mode("delay", sender=frames.CONTROLLER, match=GIVEN, seconds=3600)
        else:
            api_.proxy.set_mode("drop", sender=frames.CONTROLLER, match=GIVEN)
        if epoch == "first":
            run, assignment = first_assignment(world, node)
        else:
            written(node)
            run, assignment = resumed(world)
        if transit == "held_in_transit":
            await wait_for_event_async(lambda: api_.proxy.held() or None, what="the assignment in transit")
        else:
            await lost_in_transit(api_, "assignment")
            await api_.cut()
            await api_.welcomed_again()
            await lost_in_transit(api_, "resend")
        assert api_.delivery(assignment) == "sent" and node.records.assignment(assignment) is None

        if epoch == "first":
            await api_.all_refused(run, 404, "not_assigned")
            assert api_.link.calls.issued == 0
        else:
            await api_.answers(run, ["a-1"])
        await api_.freed()


@pytest.mark.parametrize("recorded_by", ["accepted", "admitted_manifest"])
async def test_the_catalogue_s_acceptance_names_the_new_epoch(world, node, around, recorded_by: str) -> None:
    async with around() as api_:
        written(node)
        if recorded_by == "accepted":
            api_.proxy.set_mode("delay", sender=frames.WORKER, match=of_type("accepted"), seconds=3600)
        else:  # no frame but the hello's manifest tells the controller
            api_.proxy.set_mode("drop", sender=frames.WORKER, match=of_type("accepted"))
            api_.proxy.set_mode("drop", sender=frames.CONTROLLER, match=of_type("resend"))
        run, assignment = resumed(world)
        await wait_for_event_async(lambda: node.records.assignment(assignment), what="the worker's record")
        # the worker has the record and the catalogue no acceptance: the catalogue is what counts
        assert api_.delivery(assignment) == "sent"
        await api_.answers(run, ["a-1"])

        if recorded_by == "accepted":
            holding = api_.proxy.held()  # the worker may have repeated the frame behind a gap
            assert len({(one.data, one.link) for one in holding}) == 1  # at least one, all alike
            held = holding[0]
            api_.proxy.release(held)
        else:
            await lost_in_transit(api_, "accepted")
            await api_.cut()
            await api_.welcomed_again()
        await api_.accepted(assignment)

        await api_.answers(run, ["a-1", assignment])
        api_.lose_record(assignment)
        assert node.records.assignment("a-1") is not None
        await api_.all_refused(run, 502, "history_incomplete")
        await api_.freed()


async def test_iterations_the_new_epoch_wrote_are_listed_once_it_is_accepted(world, node, around) -> None:
    """The engine of the resumed epoch may write before the controller knows of the acceptance."""
    async with around() as api_:
        written(node, finished=True)
        api_.proxy.set_mode("delay", sender=frames.WORKER, match=of_type("accepted"), seconds=3600)
        run, assignment = resumed(world)
        await wait_for_event_async(lambda: node.records.assignment(assignment), what="the worker's record")
        engine = History(
            api_.run_dir, assignment=assignment, epoch=2, clock=FakeClock(), fs=Filesystem(),
            shape=Shape(events=2, iterations=2),
        )
        engine.start()
        engine.event(1)
        engine.event(2)
        engine.close()
        assert (api_.iterations(run, ["a-1"]), api_.iterations(run, [assignment])) == ([1, 2], [3, 4])

        assert api_.delivery(assignment) == "sent"
        await api_.answers(run, ["a-1"])
        listed, cost, (first, second) = await _listed(api_)
        assert [one["epoch"] for one in listed] == [1, 1]
        assert cost["total"] == _tokens([one["usage"] for one in listed])
        # a page that ends with the epoch cannot tell, so the next one is empty
        assert ([one["number"] for one in first["items"]], second) == ([1, 2], {"items": [], "cursor": None})

        holding = api_.proxy.held()  # the worker may have repeated the frame behind a gap
        assert len({(one.data, one.link) for one in holding}) == 1  # at least one, all alike
        held = holding[0]
        api_.proxy.release(held)
        await api_.accepted(assignment)

        await api_.answers(run, ["a-1", assignment])
        listed, cost, (_, second) = await _listed(api_)
        assert [one["epoch"] for one in listed] == [1, 1, 2, 2]
        assert cost["total"] == _tokens([one["usage"] for one in listed])
        assert ([one["number"] for one in second["items"]], second["cursor"]) == ([3, 4], None)
        await api_.freed()


async def _listed(api_: Around) -> tuple[list, dict, tuple[dict, dict]]:
    """Run-1's iterations, its cost, and its first two pages of two iterations."""
    async def said(path: str) -> dict:
        status, _, body = await api_.get(path)
        assert status == 200, body
        return json.loads(body)

    first = await said("iterations?limit=2")
    second = await said(f"iterations?limit=2&cursor={first['cursor']}")
    return (await said("iterations"))["items"], await said("cost"), (first, second)


def _tokens(usages: list[dict]) -> dict:
    return {
        "input": sum(one["input"] for one in usages), "output": sum(one["output"] for one in usages),
        "cost": {"total": math.fsum(one["cost"]["total"] for one in usages)},
    }


# --- accepted, and the record lost ----------------------------------------------------------------------


@pytest.mark.parametrize("lost", ["under_the_link", "before_the_hello"])
@pytest.mark.parametrize("epoch", ["first", "resumed"])
async def test_an_accepted_epoch_whose_record_is_lost_is_incomplete(
    world, node, around, epoch: str, lost: str
) -> None:
    async with around() as api_:
        written(node)
        run, assignment = ("run-1", "a-1") if epoch == "first" else resumed(world)
        await api_.accepted(assignment)
        if lost == "under_the_link":
            api_.lose_record(assignment)
        else:
            await api_.cut()
            api_.lose_record(assignment)
            await api_.welcomed_again()
        # the files are all there, and with `resumed` the first epoch's record is too
        assert (api_.run_dir / "status.json").stat().st_size and (api_.run_dir / "notes.md").stat().st_size
        assert epoch == "first" or node.records.assignment("a-1") is not None

        await api_.all_refused(run, 502, "history_incomplete")
        await api_.freed()


# --- with no welcomed link ------------------------------------------------------------------------------


async def brought_to(api_: Around, state: str) -> str:
    """The run that stands in `state`."""
    world, node = api_.world, api_.node
    if state.startswith("awaiting"):
        api_.proxy.set_mode("drop", sender=frames.CONTROLLER, match=GIVEN)
    if state == "awaiting_first":
        run, _ = first_assignment(world, node)
    else:
        written(node)
        run = "run-1"
        if state == "awaiting_resumed":
            resumed(world)
        elif state == "record_lost":
            api_.lose_record("a-1")
    if state.startswith("awaiting"):
        await lost_in_transit(api_, "assignment")
    return run


@pytest.mark.parametrize("state", ["awaiting_first", "awaiting_resumed", "accepted", "record_lost"])
async def test_with_no_welcomed_link_the_node_is_unreachable_first(world, node, around, state: str) -> None:
    async with around() as api_:
        run = await brought_to(api_, state)
        await api_.cut()

        for asked in OPERATIONS.values():
            read = asyncio.wait_for(api_.refused(asked, run=run), scaled(2))  # E.5's two seconds
            assert await read == (503, "node_unreachable"), asked


# a first assignment not yet accepted has no call, so no head to lose the link before
@pytest.mark.parametrize("state", ["awaiting_resumed", "accepted", "record_lost"])
async def test_a_link_lost_before_the_head_is_said(world, node, around, monkeypatch, state: str) -> None:
    gate, waiting = threading.Event(), []
    recording = history.Run.recording

    def hung(run):
        waiting.append(run)
        gate.wait(wait_bound())
        return (yield from recording(run))

    async with around() as api_:
        run = await brought_to(api_, state)
        monkeypatch.setattr(history.Run, "recording", hung)
        try:
            link = api_.link
            reads = [asyncio.ensure_future(api_.refused(asked, run=run)) for asked in OPERATIONS.values()]
            await wait_for_event_async(
                lambda: (link.calls.issued == len(OPERATIONS) and waiting) or None, what="the reads at the worker"
            )

            api_.proxy.set_mode("cut", name="node-a")

            assert await asyncio.gather(*reads) == [(503, "link_lost")] * len(OPERATIONS)
        finally:
            gate.set()
