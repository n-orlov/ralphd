"""D.3, A.4: the controller is killed on either side of the commit of each write of the admin socket,
and the restart answers a retry with the one recorded outcome.

The controller, the worker, the launcher and the fake engine are real processes. For the write under
test the controller is started as this module run as a script: ``start.main`` over a connection that
stops for good before or after the ``COMMIT`` of the transaction that binds the write's request id, or,
for backup's second transition, records its outcome. No reply reaches the client; an ordinary
controller then takes the same catalogue, and the client sends the same line again, twice.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import sqlite3
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import start
from ralphd.testing.distfake import children as fake
from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake.engine import read_counter
from tests.component.distributed import journalled
from tests.component.distributed.test_dist_admin import AFTER_COMMIT, BEFORE_COMMIT
from tests.component.distributed.test_dist_loopback import (
    EVENTS,
    HELD,
    HOLD_AT,
    NODE,
    RUN,
    Loopback,
    loopback,
)
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

SELF = [sys.executable, "-m", "tests.component.distributed.test_dist_version2_crashes"]
BOUND = "bound"  # the transaction that binds the request id
FINISHED = "finished"  # backup's: the one that records what became of the copy
BARRIERS = (BEFORE_COMMIT, AFTER_COMMIT)


def _trapped_controller(directory: str, barrier_name: str, point: str, ident: str, config: str) -> int:
    """A controller that stops for good at `barrier_name` of the commit of `point` for request `ident`."""
    barrier = fake.Barrier(directory, barrier_name)

    class Trapped(sqlite3.Connection):
        marked = False  # whether the running transaction is the one to stop at

        def execute(self, sql, *parameters):
            if sql.startswith("BEGIN"):
                self.marked = False
            elif point == BOUND and sql.startswith("INSERT OR REPLACE INTO request_bindings"):
                self.marked = self.marked or parameters[0][0] == ident
            elif point == FINISHED and sql.startswith("UPDATE request_bindings SET state = 'final', outcome"):
                self.marked = self.marked or parameters[0][1] == ident
            if journalled.at_decision(self, sql) and self.marked:
                barrier.reach(BEFORE_COMMIT)
            if sql != "COMMIT" or not self.marked:
                return super().execute(sql, *parameters)
            done = super().execute(sql, *parameters)
            barrier.reach(AFTER_COMMIT)
            return done

    def connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        return sqlite3.connect(*args, **{**kwargs, "factory": Trapped, "check_same_thread": False})

    journalled.say_decisions()
    return start.main([config], connect=connect)


def _rows(one: Loopback, sql: str) -> list[tuple]:
    path = one.directory / "catalogue.db"
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as conn:
        return conn.execute(sql).fetchall()


def _replays(sent: int, barrier: str) -> int:
    return sent if barrier == AFTER_COMMIT else sent - 1


def _bound_as(one: Loopback, ident: str) -> list[tuple]:
    return _rows(one, f"SELECT principal, action, state FROM request_bindings WHERE request_id = '{ident}'")


def _outcomes(one: Loopback, ident: str) -> list[str]:
    return [found for (found,) in _rows(one, f"SELECT outcome FROM audit_log WHERE request_id = '{ident}' ORDER BY number")]


async def _crash(one: Loopback, barrier: str, ident: str, line: dict[str, Any], *, point: str = BOUND) -> None:
    """Restart the controller trapped, send `line` to it, kill it at the barrier and start an ordinary
    one. The client hears nothing."""
    one.kill("controller")
    os.mkfifo(one.directory / fake.RELEASE_FIFO)
    config = str(one.directory / "controller.json")
    one.command_line = lambda role, *options: [*SELF, str(one.directory), barrier, point, ident, config]
    try:
        await one.start_controller()
    finally:
        del one.command_line
    if "worker" in one.processes:
        await one.linked()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(wait_bound())
        client.connect(one.admin)
        client.sendall(socket_line.line({**line, "id": ident}) + b"\n")
        await wait_for_event_async(
            lambda: (one.directory / fake.REACHED_FILE).exists() or None, what=f"the {barrier} barrier"
        )
        one.kill("controller")
        assert client.recv(1) == b""  # no reply: the client cannot know what became of it


async def _recover(one: Loopback) -> None:
    await one.start_controller()
    if "worker" in one.processes:
        await one.linked()


async def _retried(one: Loopback, ident: str, line: dict[str, Any]) -> tuple[dict, int]:
    """The reply to the same line sent again, once it has its outcome, which a second retry repeats,
    and how often it was sent."""
    arguments = {name: value for name, value in line.items() if name != "verb"}
    sent = 0

    async def ask() -> dict:
        nonlocal sent
        sent += 1
        return await one.ask(line["verb"], id=ident, **arguments)

    async def settled() -> dict:
        while True:
            reply = await ask()
            if (reply["ok"], reply.get("state")) != (True, "pending"):
                return reply

    first = await asyncio.wait_for(settled(), wait_bound())
    assert await ask() == first
    return first, sent


async def _the_one_binding(one: Loopback, ident: str, action: str, *, replays: int) -> None:
    """One binding, one acceptance row and a row for each of the `replays` retries that found it, in a
    catalogue a start accepts. The attempt that was killed has a row only if its commit was made."""
    assert _bound_as(one, ident) == [("local", action, "final")]
    assert _outcomes(one, ident) == ["accepted", *["replayed"] * replays]
    one.kill("controller")
    await one.start_controller()


@contextlib.asynccontextmanager
async def _running_run() -> AsyncIterator[Loopback]:
    async with loopback() as one:
        await one.join()
        await one.linked()
        await one.ask("submit", id="seed", run=RUN, payload=HELD, node=NODE)
        await one.held()
        yield one


async def _verdicts(one: Loopback, count: int) -> None:
    def settled() -> bool | None:
        return _rows(one, "SELECT count(*) FROM verdicts")[0][0] >= count or None

    await wait_for_event_async(settled, what=f"{count} verdicts")


@pytest.mark.parametrize("barrier", BARRIERS)
async def test_a_register_across_a_controller_kill_registers_once(barrier: str) -> None:
    async with loopback() as one:
        status, identity = await one.run(*one.command_line("worker", "--init"))
        assert status == 0, identity
        line = {"verb": "register", "node": NODE, "identity": identity.strip()}

        await _crash(one, barrier, "r-1", line)
        assert bool(_bound_as(one, "r-1")) is (barrier == AFTER_COMMIT)
        assert len(_rows(one, "SELECT name FROM nodes")) == (barrier == AFTER_COMMIT)
        await _recover(one)

        reply, sent = await _retried(one, "r-1", line)
        assert reply == {"ok": True, "node": NODE}
        assert _rows(one, "SELECT name, installation FROM nodes") == [(NODE, identity.strip())]
        await _the_one_binding(one, "r-1", "register", replays=_replays(sent, barrier))


@pytest.mark.parametrize("barrier", BARRIERS)
async def test_a_submit_across_a_controller_kill_makes_one_job_that_runs_once(barrier: str) -> None:
    async with loopback() as one:
        await one.join()
        await one.linked()
        line = {"verb": "submit", "run": RUN, "payload": {"events": EVENTS}, "node": NODE}

        await _crash(one, barrier, "s-1", line)
        kept = _rows(one, "SELECT job_id FROM jobs")
        assert len(kept) == (barrier == AFTER_COMMIT) and bool(_bound_as(one, "s-1")) is bool(kept)
        assert _rows(one, "SELECT assignment_id FROM assignments") == []  # dispatch is after the commit
        await _recover(one)

        reply, sent = await _retried(one, "s-1", line)
        [(job,)] = _rows(one, "SELECT job_id FROM jobs")
        assert reply == {"ok": True, "job": job, "run": RUN}
        assert kept in ([], [(job,)])
        await one.completed(final=EVENTS)
        assert one.starts() == [("start", 1), ("lock", 1)]
        await _the_one_binding(one, "s-1", "submit", replays=_replays(sent, barrier))


@pytest.mark.parametrize("barrier", BARRIERS)
async def test_a_command_across_a_controller_kill_is_applied_once(barrier: str) -> None:
    async with _running_run() as one:
        line = {"verb": "command", "run": RUN, "kind": "note", "arguments": {}}

        await _crash(one, barrier, "c-1", line)
        assert bool(_bound_as(one, "c-1")) is (barrier == AFTER_COMMIT)
        assert read_counter(one.run_dir) == 0  # the frame goes out after the commit
        await _recover(one)

        reply, sent = await _retried(one, "c-1", line)
        assert reply == {"ok": True, "id": "c-1", "state": "answered", "answer": "ok", "result": 1}
        assert read_counter(one.run_dir) == 1
        await one.command("release", "release")
        await one.completed(final=EVENTS)
        assert read_counter(one.run_dir) == 1
        await _the_one_binding(one, "c-1", "note", replays=_replays(sent, barrier))


@pytest.mark.parametrize("barrier", BARRIERS)
async def test_an_abort_across_a_controller_kill_stops_the_run_once(barrier: str) -> None:
    async with _running_run() as one:
        line = {"verb": "abort", "run": RUN}

        await _crash(one, barrier, "a-1", line)
        assert bool(_bound_as(one, "a-1")) is (barrier == AFTER_COMMIT)
        assert one.identity()["exit"] is None
        await _recover(one)

        reply, sent = await _retried(one, "a-1", line)
        assert (reply["ok"], reply["state"], reply["answer"]) == (True, "answered", "stopped")
        await _verdicts(one, 1)
        assert _rows(one, "SELECT epoch, outcome FROM verdicts") == [(1, "aborted")]
        assert _rows(one, "SELECT command_id FROM command_bindings") == [("a-1",)]
        await _the_one_binding(one, "a-1", "abort", replays=_replays(sent, barrier))


@pytest.mark.parametrize("barrier", BARRIERS)
async def test_a_resume_across_a_controller_kill_issues_one_epoch(barrier: str) -> None:
    async with _running_run() as one:
        assert (await one.ask("abort", id="end", run=RUN))["ok"]
        await _verdicts(one, 1)
        line = {"verb": "resume", "run": RUN}
        issued = "SELECT assignment_id, epoch FROM assignments ORDER BY epoch"
        first = _rows(one, issued)

        await _crash(one, barrier, "m-1", line)
        kept = _rows(one, issued)[1:]
        assert len(kept) == (barrier == AFTER_COMMIT) and bool(_bound_as(one, "m-1")) is bool(kept)
        await _recover(one)

        reply, sent = await _retried(one, "m-1", line)
        [assignment] = _rows(one, issued)[1:]
        assert reply == {"ok": True, "run": RUN, "assignment": assignment[0], "epoch": 2}
        assert _rows(one, issued) == [*first, assignment] and kept in ([], [assignment])

        def resumed() -> bool | None:
            epoch_2 = [event for event in one.items("events", run=RUN) if event["epoch"] == 2]
            return len(epoch_2) >= HOLD_AT or None

        await wait_for_event_async(resumed, what="the resumed engine at its hold point")
        await one.command("release", "release")
        await _verdicts(one, 2)
        assert _rows(one, "SELECT epoch, outcome FROM verdicts ORDER BY epoch") == [(1, "aborted"), (2, "succeeded")]
        assert one.starts() == [("start", 1), ("lock", 1), ("start", 2), ("lock", 2)]
        await _the_one_binding(one, "m-1", "resume", replays=_replays(sent, barrier))


def _made(path: Path) -> dict:
    return {"ok": True, "path": str(path)}


INDETERMINATE = {"ok": True, "state": "indeterminate"}


# by transition and side: what the retry is told, the backup's outcome and whether a file is there
@pytest.mark.parametrize(
    ("point", "barrier", "outcome", "file"),
    [
        (BOUND, BEFORE_COMMIT, "succeeded", True),  # nothing was bound: the retry makes the copy
        (BOUND, AFTER_COMMIT, "indeterminate", False),
        (FINISHED, BEFORE_COMMIT, "indeterminate", True),  # the copy is there, and nothing says so
        (FINISHED, AFTER_COMMIT, "succeeded", True),
    ],
    ids=["started-before", "started-after", "finished-before", "finished-after"],
)
async def test_a_backup_across_a_controller_kill_has_one_outcome(
    point: str, barrier: str, outcome: str, file: bool
) -> None:
    async with loopback() as one:
        target = one.directory / "copy.db"
        line = {"verb": "backup", "path": str(target)}
        held: Callable[[], list[tuple]] = lambda: _bound_as(one, "b-1")

        await _crash(one, barrier, "b-1", line, point=point)
        if point == BOUND:
            assert held() == ([] if barrier == BEFORE_COMMIT else [("local", "backup", "pending")])
            assert not target.exists()
        else:
            assert held() == [("local", "backup", "pending" if barrier == BEFORE_COMMIT else "final")]
            assert target.is_file()
        await _recover(one)

        expected = _made(target) if outcome == "succeeded" else INDETERMINATE
        reply, sent = await _retried(one, "b-1", line)
        assert reply == expected
        assert target.exists() is file
        # before anything was bound, the first retry is the backup itself and has its two rows
        replays = sent - 1 if (point, barrier) == (BOUND, BEFORE_COMMIT) else sent
        assert _bound_as(one, "b-1") == [("local", "backup", "final")]
        assert _outcomes(one, "b-1") == ["started", outcome, *["replayed"] * replays]
        one.kill("controller")
        await one.start_controller()


if __name__ == "__main__":
    sys.exit(_trapped_controller(*sys.argv[1:]))
