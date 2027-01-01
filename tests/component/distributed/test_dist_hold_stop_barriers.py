"""The ledger's hold and stop boundaries across a controller killed with SIGKILL (PRD D.2, P.2).

The controller, the worker, the launcher and the engine are real processes; the link runs through the
frame relay. The evidence is one the worker logs and reports: the test sends the worker, as the
controller, an `event_ack` of a position it cannot have produced. It logs an `ack_refusal` and sends
it in an `evidence` frame. A position of the run's one epoch holds the run `history_conflict`; one of
an epoch never issued stops the catalogue, `unknown_assignment`. The controller is killed just before
or just after the commit that records it:

* before it, the catalogue has nothing and the worker's log delivers the evidence again, in the next
  `hello`, also when the worker was killed too, before any `evidence_ack`;
* after it, the restarted controller is held, or stopped, before any worker reaches it.

Each point is a named barrier: the process writes the name and waits, and the test kills it only once
it has read it.

Run as a program, this module is the controller (``controller <dir> <point> <config>``) or the worker
(``worker <dir> <point>``). The launcher and the engine are those of
``test_dist_redelivery_processes``.
"""

from __future__ import annotations

import asyncio
import functools
import os
import sqlite3
import sys

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import start
from ralphd.dist.lock import try_lock
from ralphd.dist.protocol import codec, frames, manifest, transport
from ralphd.dist.worker import start as worker_start
from ralphd.dist.worker.records import EVIDENCE_DIR, WorkerRecords
from ralphd.dist.worker.worker import Worker
from ralphd.testing.distfake import children as fake
from ralphd.testing.distfake import manifests, opening
from ralphd.testing.distfake.proxy import Data
from ralphd.testing.distfake.relay import own_host
from tests.component.distributed import journalled
from tests.component.distributed import test_dist_redelivery_processes as processes
from tests.component.distributed.test_dist_ledger_barriers import Node, node
from tests.component.distributed.test_dist_redelivery_processes import (
    FAULTED,
    HEALTHY,
    SCRIPTS,
    Armed,
    HeldPending,
    Quick,
)
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

MODULE = [sys.executable, "-m", "tests.component.distributed.test_dist_hold_stop_barriers"]

BEFORE_HOLD = "before_hold_commit"
AFTER_HOLD = "after_hold_commit"
BEFORE_STOP = "before_stop_commit"
AFTER_STOP = "after_stop_commit"
AFTER_OBSERVATION = "after_observation"
NO_BARRIER = "none"

# the epoch and position the forged `event_ack` names
FORGED = {"hold": (1, 99), "stop": (2, 1)}
HELD = [(FAULTED, "history_conflict")]
STOPPED = "unknown_assignment"


# --- the processes ----------------------------------------------------------------------------------


def controller_process(directory: str, point: str, config: str) -> int:
    """``python -m ralphd.dist.controller`` over its hold and stop barriers."""
    barrier = Armed(directory, point)

    class Trapped(sqlite3.Connection):
        writing: str | None = None  # which boundary the running transaction is

        def execute(self, sql, *parameters):
            if sql.startswith("BEGIN"):
                self.writing = None
            elif sql.startswith("INSERT INTO holds"):
                self.writing = "hold"
            elif sql.startswith("INSERT INTO stop"):
                self.writing = "stop"
            if journalled.at_decision(self, sql) and self.writing is not None:
                barrier.reach(f"before_{self.writing}_commit")
            if sql != "COMMIT":
                return super().execute(sql, *parameters)
            done = super().execute(sql, *parameters)
            if self.writing is not None:
                barrier.reach(f"after_{self.writing}_commit")
            return done

    connect = functools.partial(sqlite3.connect, factory=Trapped, check_same_thread=False)
    journalled.say_decisions()
    return start.main([config], connect=connect)


def worker_process(directory: str, point: str) -> int:
    """The worker's start, stopping once its first observation is logged and before it says it."""
    barrier = Armed(directory, point)

    class Observing(HeldPending):
        def _log_evidence(self, kind, body):
            identity = super()._log_evidence(kind, body)
            barrier.reach(AFTER_OBSERVATION)
            return identity

    config = worker_start.load_config(os.path.join(directory, "worker.json"))
    with worker_start.sole_worker(config["state_dir"]):
        installation = worker_start.check_installation(config["state_dir"], config["run_root"])
        worker = Worker(clock=Quick(), store=Observing(directory))
        asyncio.run(worker_start.serve_forever(worker, config, installation))
    return 0


# --- the test's side --------------------------------------------------------------------------------


class Barred(Node):
    """node-a's processes, keeping every `hello` the relay was given."""

    module = MODULE

    def __init__(self, directory, identity: str, point: str) -> None:
        self.hellos: list[dict] = []
        super().__init__(directory, identity, point)

    def _tap(self, data: Data) -> bool:
        frame = codec.decode(data)
        if frame["type"] == "hello":
            self.hellos.append(frame)
        return super()._tap(data)

    def cut(self) -> None:
        self.proxy.set_mode("cut")

    def restore(self) -> None:
        self.proxy.set_mode("pass")
        self.proxy.set_mode("drop", match=self._tap)

    def forge_ack(self, epoch: int, position: int) -> None:
        """An `event_ack` of the worker's latest welcomed link, as its controller would send it."""
        welcome = self.welcomes[-1]
        message = frames.encode_frame(
            "event_ack", link=welcome["link"], attempt=welcome["attempt"], run=FAULTED, epoch=epoch,
            position=position, generation=welcome["generation"],
        )
        self.proxy.latest("node-a").send(frames.CONTROLLER, message.decode())

    def holds(self) -> list[tuple]:
        return self.rows("SELECT run_id, cause FROM holds ORDER BY run_id, cause")

    def stop(self) -> list[tuple]:
        return self.rows("SELECT cause FROM stop")

    def unacked(self) -> list[dict]:
        return WorkerRecords(self.directory / "state").evidence()

    def logged(self) -> int:
        """Every evidence entry the worker ever wrote."""
        return len(list((self.directory / "state" / EVIDENCE_DIR).glob("*.json")))

    async def acknowledged(self) -> None:
        await wait_for_event_async(lambda: not self.unacked() or None, what="the evidence_ack")

    async def said_again(self, after: int) -> dict:
        """The first `hello` with evidence past the first `after` hellos."""
        return await wait_for_event_async(
            lambda: next((one for one in self.hellos[after:] if one["evidence"]), None), what="the logged evidence"
        )

    async def standing_at_the_socket(self) -> dict:
        """What the admin verb `catalogue` says."""
        return await self.admin("catalogue")

    async def refused(self, verb: str, **arguments) -> dict:
        reader = await self.request(verb, **arguments)
        reply = codec.decode(await asyncio.wait_for(reader.readline(), wait_bound()))
        assert not reply["ok"], reply
        return reply

    async def held_pending(self) -> None:
        """One run, accepted, its engine at its hold and its record kept ``pending``."""
        await self.admin("submit", run=FAULTED, payload=SCRIPTS[FAULTED], node="node-a")
        await wait_for_event_async(
            lambda: self.rows("SELECT delivery FROM assignments") == [("accepted",)] or None, what="accepted"
        )
        await self.at_hold(FAULTED)

    async def worker_reached(self) -> None:
        path = self.directory / fake.REACHED_FILE

        def reached() -> str | None:
            assert self.worker.poll() is None, self.log("worker")
            return (path.exists() and path.read_text(encoding="ascii")) or None

        assert await wait_for_event_async(reached, what="the worker's barrier") == AFTER_OBSERVATION
        path.unlink()


KILLS = [BEFORE_HOLD, AFTER_HOLD, BEFORE_STOP, AFTER_STOP]


@pytest.mark.parametrize("worker_too", [False, True], ids=["worker-lives", "worker-too"])
@pytest.mark.parametrize("point", KILLS)
async def test_a_controller_killed_at_a_hold_or_stop_commit(point: str, worker_too: bool) -> None:
    before, kind = point.startswith("before"), point.split("_")[1]
    async with node(point, kind=Barred, engine=processes.MODULE) as (one, port):
        await one.held_pending()
        assert one.holds() == [] and one.stop() == [] and one.unacked() == []
        one.forge_ack(*FORGED[kind])
        await one.at_barrier()
        [logged] = one.unacked()  # written before it was sent, and nothing has acknowledged it
        epoch, position = FORGED[kind]
        assert (logged["kind"], logged["body"]["epoch"], logged["body"]["position"]) == (
            manifest.ACK_REFUSAL_KIND, epoch, position,
        )
        recorded = one.holds() if kind == "hold" else one.stop()
        assert recorded == ([] if before else HELD if kind == "hold" else [(STOPPED,)])

        one.kill_controller()
        if worker_too:
            one.kill(one.worker)
        one.cut()  # no worker reaches the restarted controller until it has been read
        await one.start_controller(NO_BARRIER, port)
        at_start = await one.standing_at_the_socket()
        if before:
            assert at_start["holds"] == [] and at_start["stop"] is None
        elif kind == "hold":
            assert [(h["run"], h["cause"]) for h in at_start["holds"]] == HELD and at_start["stop"] is None
        else:
            assert at_start["stop"]["causes"] == [STOPPED] and at_start["holds"] == []
            reply = await one.refused("submit", run=HEALTHY, payload=SCRIPTS[HEALTHY], node="node-a")
            assert (reply["status"], reply["reason"]) == (503, "stopped")
        assert one.unacked() == [logged]

        heard, welcomed = len(one.hellos), len(one.welcomes)
        one.restore()
        if worker_too:
            one.start_worker(NO_BARRIER)
        hello = await one.said_again(heard)
        assert hello["evidence"] == [logged]

        if kind == "stop":
            await wait_for_event_async(lambda: one.stop() or None, what="the stop")
            assert one.stop() == [(STOPPED,)] and one.holds() == []
            # refused, and dialling again: never welcomed, so never acknowledged
            await wait_for_event_async(lambda: len(one.hellos) > heard + 2 or None, what="more refused dials")
            assert len(one.welcomes) == welcomed and one.unacked() == [logged]
            return

        await one.acknowledged()
        assert one.holds() == HELD and one.stop() == [] and len(one.welcomes) > welcomed

        # acknowledged, the same refusal is not logged or said again; another one is
        entries = one.logged()
        one.forge_ack(1, position)
        one.forge_ack(1, position + 1)
        await wait_for_event_async(lambda: one.logged() > entries or None, what="the other refusal")
        await one.acknowledged()
        assert one.logged() == entries + 1 and one.holds() == HELD

        heard = len(one.hellos)
        one.cut()
        one.restore()
        await wait_for_event_async(lambda: len(one.hellos) > heard or None, what="a later hello")
        assert one.hellos[heard]["evidence"] == []


@pytest.mark.parametrize("held", [False, True], ids=["nothing-committed", "held-while-away"])
async def test_a_resend_revalidates_after_a_hold_committed_while_the_holder_was_away(held: bool) -> None:
    """The record stays ``pending``, so a later link resends it, unless its run has been held since."""
    async with node(NO_BARRIER, kind=Barred, engine=processes.MODULE) as (one, port):
        await one.held_pending()
        one.cut()
        if held:
            # another installation reports the run's lock held: the run is held for a copy
            await one.admin("register", node="node-b", identity="inst-b")
            catalogue = await one.standing_at_the_socket()
            lock = {"entry": "lock", "run": FAULTED, "lock": {"reading": "unidentified", "holder": None}}
            connection = await transport.dial(f"ws://{own_host()}:{port}")
            try:
                await opening.say_hello(connection, manifests.hello(
                    [lock], name="node-b", identity="inst-b", catalogue=catalogue["id"],
                    generation=catalogue["generation"],
                ))
                assert codec.decode(await transport.recv_text(connection))["type"] == "welcome"
            finally:
                await connection.close()
            assert one.holds() == [(FAULTED, "conflicting_copy")]

        sent, welcomed = len(one.sent), len(one.welcomes)
        one.restore()
        await wait_for_event_async(lambda: len(one.welcomes) > welcomed or None, what="the next welcome")
        # queued behind whatever the welcome called for, on a link that keeps its order
        await one.admin("submit", run=HEALTHY, payload=SCRIPTS[HEALTHY], node="node-a")
        await wait_for_event_async(
            lambda: any(f["run"] == HEALTHY for f in one.sent[sent:]) or None, what="the other run's assignment"
        )
        resent = [f["run"] for f in one.sent[sent:] if f["type"] == "resend"]
        assert resent == ([] if held else [FAULTED])


async def test_transient_evidence_survives_both_crashes() -> None:
    """A lock seen held once: the holder is gone before any `hello` that reaches a commit, the worker
    dies between logging and saying it, and the controller dies before committing what it was told."""
    async with node(AFTER_OBSERVATION, kind=Barred, engine=processes.MODULE) as (one, port):
        run_dir = one.directory / "runs" / "run-9"
        run_dir.mkdir()
        intruder = try_lock(run_dir)
        assert intruder is not None
        try:
            heard = len(one.hellos)
            one.cut()
            one.restore()
            await one.worker_reached()
            one.kill(one.worker)
        finally:
            intruder.release()
        [logged] = one.unacked()
        assert (logged["kind"], logged["body"]["run"]) == (manifest.OBSERVATION_KIND, "run-9")
        assert all(hello["evidence"] == [] for hello in one.hellos[heard:]) and one.holds() == []

        one.kill_controller()
        one.point = BEFORE_HOLD
        await one.start_controller(BEFORE_HOLD, port)
        heard = len(one.hellos)
        one.start_worker(NO_BARRIER)
        await one.at_barrier()
        hello = await one.said_again(heard)
        assert hello["evidence"] == [logged] and hello["entries"] == []  # the lock is free by now
        one.kill_controller()
        one.kill(one.worker)  # before any evidence_ack
        assert one.holds() == [] and one.unacked() == [logged]

        await one.start_controller(NO_BARRIER, port)
        heard = len(one.hellos)
        one.start_worker(NO_BARRIER)
        assert (await one.said_again(heard))["evidence"] == [logged]
        await one.acknowledged()
        assert one.holds() == [("run-9", "unknown_run")]

        heard = len(one.hellos)
        one.cut()
        one.restore()
        await wait_for_event_async(lambda: len(one.hellos) > heard or None, what="a later hello")
        assert one.hellos[heard]["evidence"] == []


if __name__ == "__main__":
    role, directory, point, *rest = sys.argv[1:]
    sys.exit({"controller": controller_process, "worker": worker_process}[role](directory, point, *rest))
