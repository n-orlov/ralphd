"""Abort effects against a launcher killed inside a never-started decision, and against a killed worker
and controller (PRD C.2, P.5, P.12).

The processes, their barriers and the test's hands on them are ``test_dist_abort_processes``'s.
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.testing.distfake import children as fake
from tests.component.distributed.test_dist_abort_processes import (
    AFTER_ANSWER,
    AFTER_BINDING,
    AFTER_FORWARD,
    Aborting,
    installed,
)
from tests.component.distributed.test_dist_redelivery_processes import FAULTED, HEALTHY, SCRIPTS
from tests.event_wait import wait_for_event_async

pytestmark = pytest.mark.component


# --- (3) the launcher killed inside a never-started decision ----------------------------------------


async def cancelling(one: Aborting, point: str) -> None:
    """c-1's `cancel` of an assignment at ``none``, the launcher stopped at `point`; the worker's
    own `start` is not yet sent."""
    one.arm("worker", "ask:start")
    await one.submitted()
    await one.held("worker", "ask:start")
    one.arm("launcher", point)
    await one.abort()
    await one.held("launcher", point)


async def late_start(one: Aborting) -> None:
    """The `start` the worker held reaches the next launcher, and nothing comes of it."""
    await one.go_on("worker")
    await one.taken("start")
    assert one.spawned(FAULTED) == 0 and one.signals() == 0


@pytest.mark.parametrize("lock", ["free", "held"])
async def test_abort_begin_at_none_reconciled(lock: str) -> None:
    """The next launcher finishes the decision of a `begin` alone under the run's lock: taken,
    ``cancelled`` and the run has its verdict; another's, ``ambiguous``."""
    async with installed() as (one, _):
        await cancelling(one, "effect:begin:c-1")
        assert one.state() is None and one.effects() == {"c-1": ("begin", None)}
        if lock == "held":
            one.foreign_lock()
        one.kill_launcher()
        await one.start_launcher()

        state, answer, effect = {
            "free": ("cancelled", "cancelled", "cancelled"),
            "held": ("ambiguous", "indeterminate", "uncertain"),
        }[lock]
        assert one.state()["state"] == state
        assert await one.answers("c-1") == [answer]
        assert one.effects() == {"c-1": (effect, None)}
        await late_start(one)
        if lock == "free":
            await one.verdict("aborted")
        else:
            assert one.state()["state"] == "ambiguous" and one.verdicts() == []


@pytest.mark.parametrize(
    ("point", "answers", "effect"),
    [
        ("unconfirmed", ["cancelled", "already_exited"], "cancelled"),
        # decided, and the effect not yet recorded: nobody can say which id decided it
        ("decided", ["indeterminate", "indeterminate"], "uncertain"),
        # the reply lost: the retry repeats it
        ("effect:cancelled:c-1", ["cancelled", "already_exited"], "cancelled"),
    ],
    ids=["unconfirmed", "decided", "recorded"],
)
async def test_the_launcher_killed_in_a_never_started_decision(
    point: str, answers: list[str], effect: str
) -> None:
    async with installed() as (one, _):
        await cancelling(one, point)
        await one.abort("c-2")
        await one.has_logged("begin", "c-2")
        one.kill_launcher()
        await one.start_launcher()

        assert await one.answers("c-1", "c-2") == answers
        assert one.effects() == {"c-1": (effect, None), "c-2": ("none", "c-1")}
        assert one.state()["state"] == "cancelled"
        await late_start(one)
        await one.verdict("aborted")


# --- (3) the worker killed, and killed again --------------------------------------------------------


@pytest.mark.parametrize("second", ["unsent", "lost"])
@pytest.mark.parametrize("first", ["before_begin:c-1", "after_begin:c-1"], ids=["before-begin", "after-begin"])
async def test_the_worker_killed_around_its_begin_and_again_after_the_restart(first: str, second: str) -> None:
    """The second worker is killed before it sends the abort, or after the launcher that read it
    died with nothing done. The third sends it again, and it acts once."""
    async with installed() as (one, _):
        await one.running()
        one.arm("worker", first)
        await one.abort()
        await one.held("worker", first)
        assert one.logged() == (None if first.startswith("before") else "begin")
        one.kill_worker()
        assert one.ends() == []

        if second == "unsent":
            one.arm("worker", "ask:stop")
            await one.restart_worker()
            await one.held("worker", "ask:stop")
            assert one.ends() == []
            one.kill_worker()
        else:
            one.arm("launcher", "request:stop")
            one.start_worker("none")  # an abort sent at a start holds the hello up behind it
            await one.held("launcher", "request:stop")
            one.kill_launcher()
            one.kill_worker()
            await one.start_launcher()
        assert one.effects() == {} and one.signals() == 0

        one.arm("worker", "ask:stop")  # the third's: welcomed and answering before it acts
        await one.restart_worker()
        await one.held("worker", "ask:stop")
        assert await one.answers("c-1") == ["indeterminate"]
        assert one.effects() == {} and one.signals() == 0
        await one.go_on("worker")
        await one.has_effect("signalled")
        await one.engine_ended()
        assert one.logged() == "unfinished"
        assert one.effects() == {"c-1": ("signalled", None)}
        assert (one.signals(), one.kills(), one.spawned(FAULTED)) == (1, 1, 1)


async def test_the_worker_killed_after_the_launcher_took_the_abort_acts_no_more() -> None:
    async with installed() as (one, _):
        await one.running()
        one.arm("worker", "answered:stop")
        await one.abort()
        await one.held("worker", "answered:stop")
        one.kill_worker()
        await one.engine_ended()

        await one.restart_worker()
        assert await one.answers("c-1") == ["indeterminate"]
        one.kill_worker()
        await one.restart_worker()
        await one.recorded({FAULTED: "finished"})
        await one.verdict("aborted")

        assert one.logged() == "unfinished" and one.ends() == ["stop c-1"]  # nothing was left to end
        assert one.effects() == {"c-1": ("signalled", None)}
        assert (one.signals(), one.kills(), one.spawned(FAULTED)) == (1, 1, 1)


# --- (4) the controller killed with a `pending` record ----------------------------------------------


@pytest.mark.parametrize("point", [AFTER_BINDING, AFTER_FORWARD, AFTER_ANSWER])
async def test_the_controller_killed_with_a_pending_record_resends_no_launch(point: str) -> None:
    """Killed after the binding, the forward and the answer: no welcome sends the assignment again,
    and the launcher is asked to start it no more."""
    async with installed(point) as (one, port):
        if point == AFTER_ANSWER:
            one.hold_records()
            await one.submitted()
            await one.seen_live()
        else:
            one.gate_engine()  # the launch stays ``starting``, and the abort unanswered
            await one.submitted()
            await wait_for_event_async(lambda: one.asked(FAULTED) or None, what="the start")
        await one.request("abort", id="c-1", run=FAULTED)
        await one.at_barrier()
        one.kill_controller()
        assert [record["state"] for record in one.records()] == ["pending"]
        assert one.bound() == {"c-1": "stopped" if point == AFTER_ANSWER else None}
        before, welcomed, asked = len(one.sent), len(one.welcomes), one.asked(FAULTED)
        assert asked == 1

        await one.start_controller("none", port)
        await wait_for_event_async(lambda: len(one.welcomes) > welcomed or None, what="the next welcome")
        # a resend would be queued ahead of the work submitted after the welcome
        await one.admin("submit", run=HEALTHY, payload=SCRIPTS[HEALTHY], node="node-a")
        await wait_for_event_async(lambda: len(one.sent) > before or None, what="the other assignment")
        assert [(frame["type"], frame["run"]) for frame in one.sent[before:]] == [("assignment", HEALTHY)]

        if point != AFTER_ANSWER:
            await one.has_effect("not_acted")
            assert [record["state"] for record in one.records() if record["run"] == FAULTED] == ["pending"]
            # the other run's engine waits at the same gate, and one opening lets only those already
            # there go on: open it until the faulted one is through
            gate = one.directory / fake.GATE_FIFO
            await wait_for_event_async(
                lambda: one.oracle(FAULTED, "event") or (fake.open_fifo(gate, b"go") and None),
                what=f"{FAULTED}'s engine past the gate",
            )
            await one.at_hold(FAULTED)
            await one.finish(FAULTED)
            assert await one.answers("c-1") == ["already_exited"]
        else:
            assert one.bound() == {"c-1": "stopped"}
            one.release_records()
            await one.verdict("aborted")

        assert (one.asked(FAULTED), one.spawned(FAULTED), len(one.oracle(FAULTED, "start"))) == (1, 1, 1)
        assert {frame["type"] for frame in one.sent if frame["run"] == FAULTED} == {"assignment"}
        assert one.rows("SELECT * FROM holds") == [] and one.rows("SELECT * FROM stop") == []
