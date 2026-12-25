"""The ledger's completion and verdict boundaries across a controller killed with SIGKILL (PRD D.2,
P.9).

The controller, the worker, the launcher and the engine are real processes; the link runs through the
frame relay. The engine of one run emits three events. The third, and the engine's exit, come while
the link is cut, so the next `hello` gives the controller the completion tuple while its history is
one event short: the completion and the verdict are then two commits, and the controller is killed at
one of these points:

* ``before_completion_commit``: the admission of the `hello` has written `completion_pending` and not
  committed;
* ``after_completion_commit``: it has committed, and no `welcome` has left;
* ``before_verdict_commit``: the last event's transition has written the verdict and not committed;
* ``after_verdict_commit``: it has committed, and no ack of the event has left.

Each point is a named barrier: the controller writes the name and waits, and the test kills it only
once it has read it.

Run as a program, this module is the controller (``controller <dir> <point> <config>``) or the worker
(``worker <dir> <point>``), which is that of ``test_dist_events_processes``, as are the engines.
"""

from __future__ import annotations

import contextlib
import functools
import sqlite3
import sys
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import start
from ralphd.dist.protocol import codec, frames
from ralphd.dist.worker.records import WorkerRecords
from ralphd.testing.distfake.proxy import Data
from tests.component.distributed import test_dist_events_processes as streams
from tests.component.distributed.test_dist_events_processes import Streaming, of_seq
from tests.component.distributed.test_dist_ledger_barriers import node
from tests.component.distributed.test_dist_links import changed
from tests.component.distributed.test_dist_redelivery_processes import FAULTED, Armed
from tests.component.distributed.test_dist_refusal_matrix_holds import other_tuple
from tests.event_wait import wait_for_event_async

pytestmark = pytest.mark.component

MODULE = [sys.executable, "-m", "tests.component.distributed.test_dist_completion_barriers"]

BEFORE_COMPLETION = "before_completion_commit"
AFTER_COMPLETION = "after_completion_commit"
BEFORE_VERDICT = "before_verdict_commit"
AFTER_VERDICT = "after_verdict_commit"
NO_BARRIER = "none"

SCRIPT = {"events": 3}

PENDING = (
    "SELECT assignment_id, run_id, epoch, outcome, evidence, final_position, tuple_json FROM completion_pending"
)
VERDICTS = "SELECT * FROM verdicts"


# --- the processes ----------------------------------------------------------------------------------


def controller_process(directory: str, point: str, config: str) -> int:
    """``python -m ralphd.dist.controller`` over its completion and verdict barriers."""
    barrier = Armed(directory, point)

    class Trapped(sqlite3.Connection):
        writing: str | None = None  # which boundary the running transaction is

        def execute(self, sql, *parameters):
            if sql.startswith("BEGIN"):
                self.writing = None
            elif sql.startswith("INSERT OR IGNORE INTO completion_pending"):
                self.writing = "completion"
            elif sql.startswith("INSERT OR IGNORE INTO verdicts"):
                self.writing = "verdict"
            if sql != "COMMIT":
                return super().execute(sql, *parameters)
            if self.writing is not None:
                barrier.reach(f"before_{self.writing}_commit")
            done = super().execute(sql, *parameters)
            if self.writing is not None:
                barrier.reach(f"after_{self.writing}_commit")
            return done

    connect = functools.partial(sqlite3.connect, factory=Trapped, check_same_thread=False)
    return start.main([config], connect=connect)


# --- the test's side --------------------------------------------------------------------------------


class Completing(Streaming):
    """node-a's processes with one run whose engine exits after its third event."""

    module = MODULE

    def __init__(self, directory: Path, identity: str, point: str) -> None:
        self.disposed: list[tuple[int, int, int]] = []  # link, attempt, number the controller has acked
        super().__init__(directory, identity, point)
        self._hear_controller()

    def _hear_controller(self) -> None:
        def heard(data: Data) -> bool:
            frame = codec.decode(data)
            if frame["type"] == "link_ack":
                self.disposed += [(frame["link"], frame["attempt"], one["number"]) for one in frame["dispositions"]]
            return False  # nothing is dropped

        self.proxy.set_mode("drop", sender=frames.CONTROLLER, match=heard)

    def relink(self) -> None:
        """Cut the link and restore it, with every other fault lifted."""
        self.proxy.set_mode("cut")
        self.proxy.set_mode("pass")
        self.proxy.set_mode("drop", match=self._tap)
        self._hear_controller()

    def pending(self) -> list[tuple]:
        return self.rows(PENDING)

    def verdicts(self) -> list[tuple]:
        return self.rows(VERDICTS)

    def recorded(self) -> dict | None:
        """The completion tuple of the worker's record, None while it has none."""
        return next((r["completion"] for r in WorkerRecords(self.directory / "state").assignments()), None)

    async def next_welcome(self, after: int) -> int:
        """The dial attempt of the first link welcomed past the first `after` welcomes. What a test
        reads of a later link it picks by this number: a frame of an earlier link can still reach the
        relay after its controller has been killed."""
        await wait_for_event_async(lambda: len(self.welcomes) > after or None, what="the next welcome")
        return self.welcomes[after]["attempt"]

    def given(self, attempt: int) -> list[dict]:
        """The tuples the worker's `hello` and `finished` frame of that attempt carried."""
        found = []
        for frame in self.heard:
            if frame.get("attempt") != attempt:
                continue
            if frame["type"] == "hello":
                found += [entry["completion"] for entry in frame["entries"] if entry.get("completion")]
            elif frame["type"] == "finished":
                found.append(frame["tuple"])
        return found

    async def disposition_of(self, frame: dict) -> None:
        """Wait for the controller's link ack of a numbered worker frame."""
        number = (frame["link"], frame["attempt"], frame["number"])
        await wait_for_event_async(lambda: number in self.disposed or None, what=f"the link ack of {number}")

    async def finished_heard(self, attempt: int) -> dict:
        """The `finished` frame of that attempt's link."""
        return await wait_for_event_async(
            lambda: next(
                (one for one in self.heard if one["type"] == "finished" and one["attempt"] == attempt), None
            ),
            what="a finished frame",
        )

    async def finished_applied(self, attempt: int) -> dict:
        """The `finished` frame of that attempt's link, once the controller has dealt with it."""
        frame = await self.finished_heard(attempt)
        await self.disposition_of(frame)
        return frame

    def send_as_worker(self, message: str) -> None:
        self.proxy.latest("node-a").send(frames.WORKER, message)


def pending_row(tup: dict) -> tuple:
    return (tup["assignment"], FAULTED, 1, "succeeded", tup["evidence"], 3, codec.canonical_dumps(tup).decode())


@contextlib.asynccontextmanager
async def killed_at(point: str):
    """Kill the controller at `point`, reached by a tuple whose history is one event short. Gives the
    node, its port, the worker's tuple and the verdict rows read while the controller stood at the
    barrier."""
    async with node(point, kind=Completing, engine=streams.MODULE) as (one, port):
        await one.admin("submit", run=FAULTED, payload=SCRIPT, node="node-a")
        one.allow(2)
        await one.committed(2)
        await one.covered(2)
        one.proxy.set_mode("cut")
        one.allow(3)
        tup = await wait_for_event_async(one.recorded, what="the worker's completion tuple")
        assert (tup["epoch"], tup["outcome"], tup["final"]) == (1, "succeeded", 3)
        assert one.pending() == [] and one.verdicts() == [] and one.positions() == [1, 2]
        linked = len(one.heard)
        one.relink()

        await one.at_barrier()
        [hello] = [frame for frame in one.heard[linked:] if frame["type"] == "hello" and frame["entries"]]
        assert tup in one.given(hello["attempt"])
        standing = one.verdicts()
        one.kill_controller()
        yield one, port, tup, standing


async def test_kill_before_completion_commit() -> None:
    async with killed_at(BEFORE_COMPLETION) as (one, port, tup, _):
        assert one.pending() == [] and one.verdicts() == [] and one.positions() == [1, 2]

        # with the last event lost, only the resent tuple can leave a row
        one.lose(frames.WORKER, of_seq(3))
        welcomed = len(one.welcomes)
        await one.start_controller(NO_BARRIER, port)
        await wait_for_event_async(lambda: one.pending() or None, what="the completion")
        assert tup in one.given(await one.next_welcome(welcomed))
        assert one.pending() == [pending_row(tup)] and one.verdicts() == [] and one.positions() == [1, 2]

        one.restore(frames.WORKER)
        await wait_for_event_async(lambda: one.verdicts() or None, what="the verdict")
        assert one.pending() == [pending_row(tup)] and len(one.verdicts()) == 1
        one.assert_history(3)


async def test_kill_after_completion_commit() -> None:
    async with killed_at(AFTER_COMPLETION) as (one, port, tup, _):
        assert one.pending() == [pending_row(tup)] and one.verdicts() == [] and one.positions() == [1, 2]

        def unchanged() -> None:
            assert one.pending() == [pending_row(tup)] and one.verdicts() == []
            assert one.positions() == [1, 2] and one.rows("SELECT * FROM stop") == []

        # the last event stays lost, so the completion stays pending
        one.lose(frames.WORKER, of_seq(3))
        welcomed = len(one.welcomes)
        await one.start_controller(NO_BARRIER, port)
        attempt = await one.next_welcome(welcomed)
        assert tup in one.given(attempt)  # resent in the `hello`
        unchanged()
        assert one.holds() == []

        # The worker's `finished` frame waits at the controller behind the lost event: the same frame
        # under the lost one's number lets both apply.
        finished = await one.finished_heard(attempt)
        assert finished["tuple"] == tup
        message = codec.canonical_dumps(finished).decode()
        one.send_as_worker(changed(message, number=finished["number"] - 1))
        await one.disposition_of(finished)
        unchanged()
        assert one.holds() == []

        # another outcome, in the tuple and in the launcher's read
        one.send_as_worker(other_tuple(message, number=finished["number"] + 1, outcome="failed"))
        await wait_for_event_async(lambda: one.holds() or None, what="the hold")
        assert [(run, cause) for run, cause, _ in one.holds()] == [(FAULTED, "completion_conflict")]
        unchanged()


async def test_kill_before_verdict_commit() -> None:
    async with killed_at(BEFORE_VERDICT) as (one, port, tup, _):
        assert one.verdicts() == [] and one.pending() == [pending_row(tup)] and one.positions() == [1, 2]

        await one.start_controller(NO_BARRIER, port)
        await wait_for_event_async(lambda: one.verdicts() or None, what="the verdict")
        [verdict] = one.verdicts()
        assert one.rows(
            "SELECT run_id, epoch, assignment_id, outcome, tuple_json, final_position FROM verdicts"
        ) == [(FAULTED, 1, tup["assignment"], "succeeded", codec.canonical_dumps(tup).decode(), 3)]
        assert one.pending() == [pending_row(tup)]
        one.assert_history(3)

        # the tuple once more, on a later link: the verdict is not committed a second time
        welcomed = len(one.welcomes)
        one.relink()
        finished = await one.finished_applied(await one.next_welcome(welcomed))
        assert finished["tuple"] == tup
        assert one.verdicts() == [verdict]
        one.assert_history(3)


async def test_kill_after_verdict_commit() -> None:
    async with killed_at(AFTER_VERDICT) as (one, port, tup, standing):
        [verdict] = standing
        assert one.verdicts() == [verdict] and one.pending() == [pending_row(tup)]

        # a resent tuple
        welcomed = len(one.welcomes)
        await one.start_controller(NO_BARRIER, port)
        finished = await one.finished_applied(await one.next_welcome(welcomed))
        assert finished["tuple"] == tup
        assert one.verdicts() == [verdict]
        one.assert_history(3)

        # late events: the last one once more, then one past the final, which holds the run
        def late(number: int, seq: int) -> dict:
            content = one.oracle(FAULTED, "event")[2]["content"]
            message = frames.encode_frame(
                "events", link=finished["link"], attempt=finished["attempt"], number=number, run=FAULTED, epoch=1,
                assignment=tup["assignment"], events=[{"seq": seq, "content": content}],
            )
            one.send_as_worker(message.decode())
            return codec.decode(message)

        await one.disposition_of(late(finished["number"] + 1, 3))
        assert one.verdicts() == [verdict]
        one.assert_history(3)
        await one.disposition_of(late(finished["number"] + 2, 4))
        [(run, cause, evidence)] = one.holds()
        assert (run, cause, codec.decode(evidence)["check"]) == (FAULTED, "history_conflict", "above_final")
        assert one.verdicts() == [verdict] and one.positions() == [1, 2, 3]

        # a second restart
        one.kill_controller()
        welcomed = len(one.welcomes)
        await one.start_controller(NO_BARRIER, port)
        finished = await one.finished_applied(await one.next_welcome(welcomed))
        assert finished["tuple"] == tup
        assert one.verdicts() == [verdict] and one.pending() == [pending_row(tup)]
        assert one.positions() == [1, 2, 3] and one.rows("SELECT * FROM stop") == []


def main(argv: list[str]) -> int:
    role, arguments = argv[0], argv[1:]
    return {"controller": controller_process, "worker": streams.worker_process}[role](*arguments)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
