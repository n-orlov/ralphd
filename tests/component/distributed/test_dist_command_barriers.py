"""The ledger's command binding boundary across a controller killed with SIGKILL (PRD D.2, C.1, P.12).

The controller, the worker, the launcher and the engine are real processes; the link runs through the
frame relay, which records the commands the controller sends. One run is running and holding when a
client asks for a ``note``, and the controller is killed at one of these points:

* ``before_binding_commit``: the binding transition has written and not committed;
* ``after_binding_commit``: it has committed, and no `command` has left the controller;
* ``after_forward``: the `command` has left, and the controller reads nothing more.

Each point is a named barrier: the controller writes the name and waits, and the test kills it only
once it has read it. The client then asks again under the same id. How often the note was applied is
read from the engine's durable note record, never from an answer.

Run as a program, this module is the controller (``controller <dir> <point> <config>``) or the worker
(``worker <dir> <point>``), which is that of ``test_dist_ledger_barriers``. The launcher and the engine
are those of ``test_dist_redelivery_processes``.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import start
from ralphd.dist.protocol import codec, transport
from ralphd.dist.worker.records import WorkerRecords
from ralphd.testing.distfake.engine import read_counter
from ralphd.testing.distfake.proxy import Data
from tests.component.distributed import journalled
from tests.component.distributed import test_dist_ledger_barriers as ledger
from tests.component.distributed.test_dist_ledger_barriers import Node, node
from tests.component.distributed.test_dist_redelivery_processes import FAULTED, SCRIPTS, Armed
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

MODULE = [sys.executable, "-m", "tests.component.distributed.test_dist_command_barriers"]

BEFORE_BINDING = "before_binding_commit"
AFTER_BINDING = "after_binding_commit"
AFTER_FORWARD = "after_forward"
NO_BARRIER = "none"

ID = "c-1"
ARGUMENTS = {"b": [1, 2], "a": "x"}
REQUEST = {"id": ID, "run": FAULTED, "kind": "note", "arguments": ARGUMENTS}
ANSWERED = {"ok": True, "id": ID, "state": "answered", "answer": "ok", "result": 1}

BINDINGS = (
    "SELECT command_id, run_id, epoch, assignment_id, kind, arguments, bound_generation, answer"
    " FROM command_bindings"
)


# --- the processes ----------------------------------------------------------------------------------


def controller_process(directory: str, point: str, config: str) -> int:
    """``python -m ralphd.dist.controller`` over its binding and forward barriers."""
    barrier = Armed(directory, point)

    class Trapped(sqlite3.Connection):
        binding = False  # the running transaction binds a command id

        def execute(self, sql, *parameters):
            if sql.startswith("BEGIN"):
                self.binding = False
            elif sql.startswith("INSERT OR REPLACE INTO command_bindings"):
                self.binding = True
            if journalled.at_decision(self, sql) and self.binding:
                barrier.reach(BEFORE_BINDING)
            if sql != "COMMIT":
                return super().execute(sql, *parameters)
            done = super().execute(sql, *parameters)
            if self.binding:
                barrier.reach(AFTER_BINDING)
            return done

    send = transport.send_text

    async def send_text(connection: Any, data: Any) -> None:
        await send(connection, data)
        if codec.decode(data)["type"] == "command":
            barrier.reach(AFTER_FORWARD)

    transport.send_text = send_text
    connect = functools.partial(sqlite3.connect, factory=Trapped, check_same_thread=False)
    journalled.say_decisions()
    return start.main([config], connect=connect)


# --- the test's side --------------------------------------------------------------------------------


class Noting(Node):
    """node-a's processes and its controller, keeping every `command` given to the relay."""

    module = MODULE

    def __init__(self, directory: Path, identity: str, point: str) -> None:
        self.forwarded: list[dict] = []
        super().__init__(directory, identity, point)

    def _tap(self, data: Data) -> bool:
        frame = codec.decode(data)
        if frame["type"] == "command":
            self.forwarded.append(frame)
        return super()._tap(data)

    def sever(self) -> None:
        """Cut the link; the worker's dials are refused until `restore`."""
        self.proxy.set_mode("cut")

    def restore(self) -> None:
        self.proxy.set_mode("pass")  # lifts every rule, the tap's too
        self.proxy.set_mode("drop", match=self._tap)

    def sends(self) -> list[tuple]:
        """Each `command` sent, once however often it was retransmitted, as the binding it carries."""
        found = {
            (frame["link"], frame["attempt"], frame["number"]): (
                frame["command"], frame["run"], frame["epoch"], frame["assignment"], frame["kind"],
                frame["arguments"], frame["generation"],
            )
            for frame in self.forwarded
        }
        return list(found.values())

    async def restarted(self, port: int) -> None:
        """Restart the controller and wait for it to welcome the node."""
        welcomed = len(self.welcomes)
        await self.start_controller(NO_BARRIER, port)
        await wait_for_event_async(lambda: len(self.welcomes) > welcomed or None, what="the next welcome")

    async def reply(self, reader: asyncio.StreamReader) -> dict:
        return codec.decode(await asyncio.wait_for(reader.readline(), wait_bound()))

    async def settled(self, reader: asyncio.StreamReader) -> dict:
        """The reply to a request already made of the client's. While it is ``pending``, the controller's
        request timeout having passed with no answer yet, it is asked for again under the same id; any
        other reply, a refusal included, is returned as it is."""

        async def asked() -> dict:
            reply = await self.reply(reader)
            while (reply["ok"], reply.get("state")) == (True, "pending"):
                reply = await self.reply(await self.request("command", **REQUEST))
            return reply

        return await asyncio.wait_for(asked(), wait_bound())

    async def retry(self) -> dict:
        """The settled reply to the client's request under the same id, asked again while the node,
        welcomed as the relay saw, is not yet eligible at the controller (which binds nothing)."""

        async def asked() -> dict:
            while True:
                reply = await self.settled(await self.request("command", **REQUEST))
                if reply.get("reason") != "node_unreachable":
                    return reply

        return await asyncio.wait_for(asked(), wait_bound())

    def logged(self) -> dict | None:
        """The worker's log of the id."""
        return WorkerRecords(self.directory / "state").command(ID)

    def binding(self) -> tuple:
        """The row an unanswered binding of the id has, at whatever generation it was committed."""
        [row] = self.rows(BINDINGS)
        assert row[:6] == (ID, FAULTED, 1, self.assignment(FAULTED), "note", '{"a":"x","b":[1,2]}')
        assert row[7] is None
        return row

    def notes(self) -> list[tuple[str, int]]:
        """The engine's durable note records: the id and the count each made."""
        return [(one["command"], one["count"]) for one in self.oracle(FAULTED, "command") if one["kind"] == "note"]

    async def assert_applied_once(self) -> None:
        """The note counter reads 1, and still does once the engine, which takes every waiting command
        before it exits, has exited."""
        assert read_counter(self.run_dir(FAULTED)) == 1 and self.notes() == [(ID, 1)]
        await self.finish(FAULTED)
        assert read_counter(self.run_dir(FAULTED)) == 1 and self.notes() == [(ID, 1)]
        assert len(self.oracle(FAULTED, "start")) == 1
        assert self.rows("SELECT * FROM holds") == [] and self.rows("SELECT * FROM stop") == []


@contextlib.asynccontextmanager
async def stopped_at(point: str):
    """A run holding in its engine and a `command` request whose controller stands at `point`."""
    async with node(point, kind=Noting) as (one, port):
        await one.admin("submit", run=FAULTED, payload=SCRIPTS[FAULTED], node="node-a")
        await one.at_hold(FAULTED)
        await one.let_live()
        await one.request("command", **REQUEST)
        await one.at_barrier()
        yield one, port


async def test_kill_immediately_before_binding_commit() -> None:
    async with stopped_at(BEFORE_BINDING) as (one, port):
        assert one.rows(BINDINGS) == []
        one.kill_controller()

        await one.restarted(port)
        assert one.rows(BINDINGS) == []
        assert one.logged() is None and one.sends() == [] and one.notes() == []

        assert await one.retry() == ANSWERED
        assert [sent[:2] for sent in one.sends()] == [(ID, FAULTED)]
        await one.assert_applied_once()


async def test_kill_immediately_after_binding_commit() -> None:
    async with stopped_at(AFTER_BINDING) as (one, port):
        committed = one.binding()
        one.kill_controller()
        assert one.logged() is None and one.sends() == [] and one.notes() == []

        # the link is held down until the retry waits at the restarted controller
        one.sever()
        await one.start_controller(NO_BARRIER, port)
        assert one.binding() == committed
        retry = await one.request("command", **REQUEST)
        await one.admin("nodes")  # a later request is answered: the retry has been taken
        assert one.logged() is None and one.sends() == []
        one.restore()

        assert await one.settled(retry) == ANSWERED
        assert one.sends() == [committed[:7]]
        assert one.logged()["state"] == "done"
        await one.assert_applied_once()


async def test_kill_after_forward() -> None:
    async with stopped_at(AFTER_FORWARD) as (one, port):
        committed = one.binding()

        def done() -> dict | None:
            entry = one.logged()
            return entry if entry is not None and entry["state"] == "done" else None

        logged = await wait_for_event_async(done, what="the worker's logged result")
        assert (logged["reply"]["answer"], logged["reply"]["result"]) == ("ok", 1)
        assert one.sends() == [committed[:7]] and one.binding() == committed  # no answer is committed
        one.kill_controller()

        await one.restarted(port)
        reply = await one.retry()
        assert reply == ANSWERED  # never `indeterminate`
        assert (reply["answer"], reply["result"]) == (logged["reply"]["answer"], logged["reply"]["result"])
        # the `hello` brought the logged answer, so nothing was forwarded again
        assert one.sends() == [committed[:7]]
        assert one.logged() == logged
        await one.assert_applied_once()


def main(argv: list[str]) -> int:
    role, arguments = argv[0], argv[1:]
    return {"controller": controller_process, "worker": ledger.worker_process}[role](*arguments)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
