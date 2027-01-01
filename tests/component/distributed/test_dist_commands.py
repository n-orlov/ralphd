"""Commands apply once, counted on the fake engine's durable note record (PRD C.1, P.12).

The in-process cases run the real admin `command` verb, ledger and link handling against the real
worker records, session and command handling, over the frame fault proxy on the fake clock: the `Rig`
of ``test_dist_events_faults``. What the launcher says of an engine that died is written by the test.

The kills run the controller, the worker, the launcher and the engine as real processes, on the harness
of ``test_dist_command_barriers``. The worker is killed where it is about to write ``begin``, where
``begin`` is durable and the engine has not been given the command, and where the engine has replied
and ``done`` is not written.

Run as a program, this module is the controller (``controller <dir> <point> <config>``), which is that
of ``test_dist_ledger_barriers``, or the worker (``worker <dir> <point>``).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import sys

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import commands
from ralphd.dist.protocol import codec, engine_records, frames, seam
from ralphd.dist.worker import start as worker_start
from ralphd.dist.worker.worker import Worker
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.engine import read_counter, release_barrier
from ralphd.testing.distfake.launcher_answers import reply as launcher_reads
from tests.component.distributed import test_dist_ledger_barriers as ledger
from tests.component.distributed.test_dist_command_barriers import (
    ANSWERED,
    ARGUMENTS,
    BINDINGS,
    ID,
    REQUEST,
    Noting,
)
from tests.component.distributed.test_dist_events_faults import (
    Rig,
    commandable,
    lose,
    restore,
    turns,
)
from tests.component.distributed.test_dist_ledger_barriers import node
from tests.component.distributed.test_dist_redelivery_processes import (
    FAULTED,
    SCRIPTS,
    Armed,
    HeldPending,
    Quick,
)
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

MODULE = [sys.executable, "-m", "tests.component.distributed.test_dist_commands"]
BOUND = "SELECT command_id, run_id, assignment_id, kind, arguments, answer FROM command_bindings ORDER BY rowid"
AUDITED = "SELECT action, request_id, outcome, reason FROM audit_log ORDER BY number"


def answered(command: str = "c-1", answer: str = "ok", result: object = 1) -> dict:
    return {"ok": True, "id": command, "state": "answered", "answer": answer, "result": result}


def pending(command: str = "c-1") -> dict:
    return {"ok": True, "id": command, "state": "pending"}


def refused(reason: str, status: int) -> dict:
    return {"ok": False, "status": status, "reason": reason}


@pytest.fixture
def rig(tmp_path):
    seam.reset_hits()
    one = Rig(tmp_path, seed=62)  # no fault is drawn: it only orders the two directions
    yield one
    one.close()


def generation(rig: Rig) -> int:
    return rig.ledger.read(lambda view: view.generation)


def binding_of(rig: Rig, run: str = "run-1") -> dict:
    return {
        "run": run, "epoch": 1, "assignment": rig.controlling.assignment(run), "kind": "note", "arguments": "{}", "principal": {"id": "local", "name": "local"},
    }


def settle_at_the_controller(rig: Rig, run: str = "run-1") -> None:
    """A verdict for the run's assignment, written as it stands: its authority has ended."""
    completion = codec.canonical_dumps(manifests.completion(1, outcome="failed")).decode()
    rig.controlling.write(
        "INSERT INTO verdicts (run_id, epoch, assignment_id, outcome, tuple_json, final_position, committed_generation) VALUES (?, 1, ?, 'failed', ?, 0, 5)", (run, rig.controlling.assignment(run), completion)
    )


def reads(monkeypatch, rig: Rig, state: str, **reading: object) -> None:
    """The launcher reads every assignment `state` from here on."""

    async def query(run: str, assignment: str) -> dict:
        return launcher_reads(state, **reading)

    monkeypatch.setattr(rig, "_query", query)


def given(rig: Rig, run: str = "run-1") -> list[str]:
    """The files in the inbox of the run's engine."""
    try:
        return os.listdir(engine_records.inbox_dir(rig.run_root / run, 1))
    except FileNotFoundError:
        return []


def sources(rig: Rig) -> list[str]:
    """What each `result` the worker sent was read from, once per link number."""
    return [one["source"] for one in {one["number"]: one for one in rig.frames_sent(frames.WORKER, "result")}.values()]


async def reconnect(rig: Rig) -> None:
    rig.proxy.set_mode("cut")
    restore(rig)
    await rig.connect()


# ---- (1) counted once, with the original result ------------------------------------------------------


@pytest.mark.parametrize("lost", ["result-frame", "client-reply"])
async def test_a_lost_response_retried_after_a_reconnect_is_counted_once(rig, lost: str) -> None:
    await commandable(rig)
    if lost == "result-frame":
        lose(rig, "result", sender=frames.WORKER)
    first = await rig.ask()
    await rig.serve()
    assert rig.counted() == [("c-1", 1)]
    if lost == "result-frame":  # the controller never heard, and the client is told as much
        rig.clock.advance(rig.controller.request_timeout)
        assert await first == pending()
    else:  # the reply was made, and the client never read it
        assert first.done()

    await reconnect(rig)
    await rig.serve()
    retry = await rig.ask()

    assert await retry == answered()
    await rig.settle()
    assert rig.counted() == [("c-1", 1)] and rig.holds() == [] and rig.broken == []


async def test_a_duplicate_in_flight_joins_the_command(rig) -> None:
    await commandable(rig, note_barrier=True)
    first = await rig.ask()
    await rig.serve()
    assert rig.engines["run-1"].at_barrier and rig.records.command("c-1")["state"] == "begin"
    inbox = given(rig)

    second = await rig.ask()  # the client's duplicate
    commands.hand_out(rig.controller, rig.ledger, "c-1")  # and the worker's, on the same link
    await rig.serve()
    assert not first.done() and not second.done() and given(rig) == inbox
    release_barrier(rig.run_root / "run-1", 1, "c-1")
    await rig.serve()

    assert [await first, await second] == [answered(), answered()]
    assert len(rig.frames_sent(frames.CONTROLLER, "command")) == 2
    assert len(rig.frames_sent(frames.WORKER, "result")) == 1
    assert rig.counted() == [("c-1", 1)] and rig.broken == []


async def test_concurrent_retries_from_two_clients_across_a_reconnect_are_counted_once(rig) -> None:
    await commandable(rig)
    lose(rig, "command", sender=frames.CONTROLLER)
    first = await rig.ask()
    await rig.pump()
    rig.proxy.set_mode("cut")
    restore(rig)

    retries = [await rig.ask(), await rig.ask()]  # the node is offline: a bound id still waits
    assert not any(one.done() for one in (first, *retries)) and rig.records.command("c-1") is None
    await rig.connect()
    await rig.serve()

    assert [await one for one in (first, *retries)] == [answered()] * 3
    await rig.settle()
    assert rig.counted() == [("c-1", 1)] and rig.holds() == [] and rig.broken == []


@pytest.mark.parametrize("replied", ["while-cut", "after-the-reconnect"])
async def test_a_disconnect_during_application_then_a_retry_is_counted_once(rig, replied: str) -> None:
    await commandable(rig, note_barrier=True)
    first = await rig.ask()
    await rig.serve()
    assert rig.counted() == [("c-1", 1)] and rig.engines["run-1"].at_barrier
    rig.proxy.set_mode("cut")
    restore(rig)

    if replied == "while-cut":
        release_barrier(rig.run_root / "run-1", 1, "c-1")
        await rig.serve()
        assert rig.records.command("c-1")["state"] == "done" and not first.done()
    await rig.connect()
    await rig.serve()
    retry = await rig.ask()
    if replied == "after-the-reconnect":
        assert not retry.done()  # the redelivery joined the execution in flight
        release_barrier(rig.run_root / "run-1", 1, "c-1")
        await rig.serve()

    assert [await first, await retry] == [answered(), answered()]
    await rig.settle()
    assert rig.counted() == [("c-1", 1)] and rig.holds() == [] and rig.broken == []


# ---- (3) refused offline, then applied once ------------------------------------------------------------


async def test_offline_refusal_then_retry_applies_once(rig) -> None:
    await commandable(rig)
    earlier = await rig.ask("c-0")
    await rig.serve()
    assert await earlier == answered("c-0")
    await rig.settle()
    rig.proxy.set_mode("cut")
    assert rig.link is None
    bound, sent, before = rig.rows(BOUND), len(rig.sent), generation(rig)

    refusal = await rig.ask("c-1")

    assert await refusal == refused("node_unreachable", 503)
    # the refusal's own audit row is all it commits
    assert (rig.rows(BOUND), generation(rig), len(rig.sent)) == (bound, before + 1, sent)
    assert rig.rows(AUDITED)[-1] == ("note", "c-1", "refused", "node_unreachable")
    assert rig.records.command("c-1") is None and rig.counted() == [("c-0", 1)]
    assert seam.hits()["command_refused_offline"] > 0

    restore(rig)
    await rig.connect()
    await rig.settle()
    assert rig.records.command("c-1") is None  # the refusal left nothing to deliver
    retry = await rig.ask("c-1")
    await rig.serve()

    assert await retry == answered("c-1", result=2)
    assert [row[0] for row in rig.rows(BOUND)] == ["c-0", "c-1"]
    assert rig.counted() == [("c-0", 1), ("c-1", 2)] and rig.holds() == [] and rig.broken == []


# ---- (4) each lookup outcome ---------------------------------------------------------------------------

# what the worker holds when the `lookup` comes, and what the client is told (None: nothing yet)
LOOKUPS = {
    "done": ("ok", 7),
    "begin-with-no-execution": ("indeterminate", None),
    "unfinished": ("indeterminate", None),
    "torn-log": None,
    "pending-record": ("superseded", None),
    "live-record": ("superseded", None),
    "finished-record": ("superseded", None),
    "never-started-record": ("superseded", None),
    "no-record": ("superseded", None),
}


async def ended_with(rig: Rig, monkeypatch, held: str) -> None:
    """run-1 welcomed, its assignment's authority ended at the controller and the worker holding what
    `held` names."""
    if held == "no-record":
        await rig.connect()
        lose(rig, "assignment", sender=frames.CONTROLLER)
        await rig.controlling.submit("run-1")
        settle_at_the_controller(rig)
        await reconnect(rig)
        await rig.pump()
        assert rig.records.assignments() == []
        return
    if held == "never-started-record":  # the whole way: the start refused, the tuple and the verdict
        reads(monkeypatch, rig, "refused")
        await rig.controlling.submit("run-1")
        await rig.connect()
        await rig.settle()
        await rig.ingest()
        await rig.settle()
        assert rig.assignment("run-1")["state"] == "never_started"
        assert rig.rows("SELECT run_id FROM verdicts") == [("run-1",)]
        return
    if held == "pending-record":
        await rig.controlling.submit("run-1")
        await rig.connect()
        await rig.settle()
    else:
        await commandable(rig)
    if held == "finished-record":
        await rig.end("run-1")  # the whole way: the tuple, and the controller's verdict
        await rig.settle()
        assert rig.rows("SELECT run_id FROM verdicts") == [("run-1",)]
        return
    settle_at_the_controller(rig)
    binding = binding_of(rig)
    if held == "done":
        await rig.records.begin_command("c-1", binding)
        await rig.records.answer_command("c-1", binding, {"answer": "ok", "result": 7, "source": "engine"})
    elif held in ("begin-with-no-execution", "unfinished", "torn-log"):
        await rig.records.begin_command("c-1", binding)
        if held == "unfinished":
            await rig.records.mark_unfinished("c-1")
        elif held == "torn-log":
            log = rig.run_root.parent / "state" / "commands" / f"{hashlib.sha256(b'c-1').hexdigest()}.json"
            assert log.is_file()
            log.write_bytes(b'{"command":')


@pytest.mark.parametrize("held", LOOKUPS)
async def test_each_lookup_outcome_through_the_forward_path(rig, monkeypatch, held: str) -> None:
    await ended_with(rig, monkeypatch, held)

    request = await rig.ask()
    await rig.serve(None)

    assert [one["command"] for one in rig.frames_sent(frames.CONTROLLER, "lookup")] == ["c-1"]
    assert rig.frames_sent(frames.CONTROLLER, "command") == []
    if LOOKUPS[held] is None:
        rig.clock.advance(rig.controller.request_timeout)
        assert await request == pending()
        assert rig.frames_sent(frames.WORKER, "result") == []
        await reconnect(rig)  # the hello reports the unreadable log
        assert ("run-1", "command_unproven") in rig.holds()  # beside what the written verdict holds
    else:
        answer, result = LOOKUPS[held]
        assert await request == answered(answer=answer, result=result)
        assert rig.holds() == [] and rig.broken == []
    assert given(rig) == [] and read_counter(rig.run_root / "run-1") == 0


async def test_a_lookup_of_a_command_in_flight_joins_it(rig) -> None:
    await commandable(rig, note_barrier=True)
    request = await rig.ask()
    await rig.serve()
    assert rig.engines["run-1"].at_barrier
    settle_at_the_controller(rig)

    commands.hand_out(rig.controller, rig.ledger, "c-1")
    await rig.serve()
    assert len(rig.frames_sent(frames.CONTROLLER, "lookup")) == 1
    assert not request.done() and rig.frames_sent(frames.WORKER, "result") == []
    release_barrier(rig.run_root / "run-1", 1, "c-1")
    await rig.serve()

    assert await request == answered()
    assert len(rig.frames_sent(frames.WORKER, "result")) == 1 and rig.counted() == [("c-1", 1)]


# ---- (4) the command's outcomes ------------------------------------------------------------------------


async def test_a_finished_record_at_the_forward_answers_engine_gone(rig) -> None:
    await commandable(rig)
    lose(rig, "finished", sender=frames.WORKER)  # the controller does not know yet
    await rig.end("run-1")
    assert rig.assignment("run-1")["state"] == "finished"

    request = await rig.ask()
    await rig.pump()
    restore(rig)
    await rig.interval()

    assert await request == answered(answer="engine_gone", result=None)
    assert len(rig.frames_sent(frames.CONTROLLER, "command")) == 1 and sources(rig) == ["record"]
    assert given(rig) == [] and rig.counted() == [] and rig.holds() == []


@pytest.mark.parametrize("ended", ["exited", "killed"])
async def test_no_live_engine_at_the_forward_answers_engine_gone(rig, monkeypatch, ended: str) -> None:
    await commandable(rig)
    engine = rig.engines["run-1"]
    if ended == "exited":
        engine.release()
        assert engine.step() and engine.done
    else:
        engine.kill()
        reads(monkeypatch, rig, "exited", outcome="failed", evidence="child")
    assert rig.assignment("run-1")["state"] == "live"  # the worker has not looked

    request = await rig.ask()
    await rig.serve(None)

    assert await request == answered(answer="engine_gone", result=None)
    assert sources(rig) == ["launcher"] and given(rig) == [] and rig.counted() == []


async def test_a_retry_before_the_answer_waits_and_is_then_pending(rig) -> None:
    await commandable(rig)
    first = await rig.ask()
    await rig.serve(None)  # forwarded, and the engine takes nothing yet

    retry = await rig.ask()
    rig.clock.advance(rig.controller.request_timeout - 1)
    await turns()
    assert not first.done() and not retry.done()
    rig.clock.advance(1)

    assert [await first, await retry] == [pending(), pending()]
    await rig.serve()
    later = await rig.ask()
    assert await later == answered()
    assert len(rig.frames_sent(frames.CONTROLLER, "command")) == 1 and rig.counted() == [("c-1", 1)]


async def test_two_tasks_in_one_worker_for_one_absent_id_apply_it_once(rig) -> None:
    await commandable(rig)
    lose(rig, "command", sender=frames.CONTROLLER)
    request = await rig.ask()
    await rig.pump()
    assert rig.records.command("c-1") is None

    async with rig.records.scan():  # no write runs until it closes: both find the id absent
        both = [
            asyncio.ensure_future(rig.commands.receive("command", "c-1", binding_of(rig), generation(rig)))
            for _ in range(2)
        ]
        await turns()
    assert await asyncio.gather(*both) == [None, None]
    await rig.serve()

    assert await request == answered()
    assert len(rig.frames_sent(frames.WORKER, "result")) == 1
    restore(rig)
    await rig.settle()  # the frame itself, sent again, is answered from the log
    assert rig.counted() == [("c-1", 1)] and rig.holds() == [] and rig.broken == []


async def test_a_bound_id_is_refused_for_any_other_run_node_or_request(rig) -> None:
    await commandable(rig)
    await rig.controlling.submit("run-2", "node-a")
    rig.controlling.welcome("node-b")
    await rig.controlling.submit("run-3", "node-b")
    await rig.pump()
    assert [run for _, _, run in rig.controlling.sent("node-b")] == ["run-3"]
    first = await rig.ask()

    for state in ("unanswered", "answered"):
        rig.collect()
        bound, sent, before = rig.rows(BOUND), len(rig.sent), generation(rig)
        others = ({"run": "run-2"}, {"run": "run-3"}, {"run": "run-9"}, {"kind": "release"}, {"arguments": {"n": 1}})
        for other in others:
            refusal = await rig.ask(**other)
            assert await refusal == refused("command_id_reused", 409), (state, other)
        rig.collect()
        # an audit row for each, and nothing else
        assert (rig.rows(BOUND), len(rig.sent), generation(rig)) == (bound, sent, before + len(others))
        assert [row[2:] for row in rig.rows(AUDITED)[-len(others):]] == [("refused", "command_id_reused")] * len(others)
        assert rig.controlling.sent("node-b") == []
        await rig.serve()

    assert await first == answered()
    assert rig.counted() == [("c-1", 1)] and seam.hits()["id_bound_once"] > 0


async def test_an_unknown_command_type_is_refused_by_the_engine(rig) -> None:
    """A kind outside the closed list no longer comes as far as the engine (PRD B.1, C.6): the engine's
    own refusal of one keeps its direct tests."""
    await commandable(rig)
    bound, before = rig.rows(BOUND), generation(rig)

    request = await rig.ask(kind="shout")
    await rig.serve()

    assert await request == refused("unknown_command_kind", 400)
    retry = await rig.ask(kind="shout")
    assert await retry == refused("unknown_command_kind", 400)
    assert given(rig) == [] and rig.counted() == []
    assert (rig.rows(BOUND), generation(rig)) == (bound, before + 2)


@pytest.mark.parametrize("lost", ["killed-before-taking-it", "killed-after-counting-it", "launcher-ambiguous"])
async def test_engine_death_mid_command_is_indeterminate(rig, monkeypatch, lost: str) -> None:
    counted = lost == "killed-after-counting-it"
    await commandable(rig, note_barrier=counted)
    request = await rig.ask()
    await rig.serve("run-1" if counted else None)
    assert given(rig) and not request.done()

    if lost == "launcher-ambiguous":
        reads(monkeypatch, rig, "ambiguous")
    else:
        rig.engines["run-1"].kill()
        reads(monkeypatch, rig, "exited", outcome="failed", evidence="child")
    await rig.serve(None)

    assert await request == answered(answer="indeterminate", result=None)
    retry = await rig.ask()
    assert await retry == answered(answer="indeterminate", result=None)
    assert rig.counted() == ([("c-1", 1)] if counted else [])


async def test_an_engine_exiting_with_a_command_unanswered_leaves_it_indeterminate(rig, monkeypatch) -> None:
    await commandable(rig)
    request = await rig.ask()
    await rig.serve(None)
    assert given(rig) and not request.done()

    engine = rig.engines["run-1"]
    monkeypatch.setattr(engine, "_take_command", lambda: False)  # it reads its inbox no more
    engine.release()
    assert engine.step() and engine.done  # and exits as its script says
    await rig.serve(None)

    assert await request == answered(answer="indeterminate", result=None)
    assert sources(rig) == ["launcher"] and rig.counted() == []


# ---- (2) the worker killed, and a second worker ----------------------------------------------------------

BEFORE_BEGIN = "before_begin"
AFTER_BEGIN = "after_begin"
BEFORE_DONE = "before_done"


def worker_process(directory: str, point: str) -> int:
    """The worker's start, as ``python -m ralphd.dist.worker`` makes it, over its command barriers."""
    barrier = Armed(directory, point)

    class Stopping(HeldPending):
        async def begin_command(self, *args, **kwargs):
            # in a thread, so that the stopped worker still sees its link
            await asyncio.to_thread(barrier.reach, BEFORE_BEGIN)
            done = await super().begin_command(*args, **kwargs)
            await asyncio.to_thread(barrier.reach, AFTER_BEGIN)
            return done

        async def answer_command(self, *args, **kwargs):
            await asyncio.to_thread(barrier.reach, BEFORE_DONE)
            return await super().answer_command(*args, **kwargs)

    config = worker_start.load_config(os.path.join(directory, "worker.json"))
    with worker_start.sole_worker(config["state_dir"]):
        installation = worker_start.check_installation(config["state_dir"], config["run_root"])
        worker = Worker(clock=Quick(), store=Stopping(directory))
        asyncio.run(worker_start.serve_forever(worker, config, installation))
    return 0


class Killing(Noting):
    module = MODULE

    def answer(self) -> str | None:
        """The answer the catalogue holds for the id."""
        [row] = self.rows(BINDINGS)
        return row[7]


@contextlib.asynccontextmanager
async def stopped_worker(point: str):
    """A run holding in its engine and a `command` request whose worker stands at `point`."""
    async with node(point, kind=Killing) as (one, _):
        await one.admin("submit", run=FAULTED, payload=SCRIPTS[FAULTED], node="node-a")
        await one.at_hold(FAULTED)
        await one.let_live()
        await one.request("command", **REQUEST)
        await one.at_barrier()
        assert one.binding()[5] == codec.canonical_dumps(ARGUMENTS).decode()
        yield one


@pytest.mark.parametrize(
    ("point", "logged", "count"),
    [(BEFORE_BEGIN, None, 0), (AFTER_BEGIN, "begin", 0), (BEFORE_DONE, "begin", 1)],
    ids=[BEFORE_BEGIN, AFTER_BEGIN, BEFORE_DONE],
)
async def test_a_worker_killed_around_a_command(point: str, logged: str | None, count: int) -> None:
    """Killed before ``begin`` it is delivered again and applied once; killed between ``begin`` and
    ``done`` it is `indeterminate` for good, applied at most once."""
    async with stopped_worker(point) as one:
        committed = one.binding()
        one.kill(one.worker)
        entry = one.logged()
        assert (None if entry is None else entry["state"]) == logged
        assert read_counter(one.run_dir(FAULTED)) == count and one.answer() is None

        one.start_worker("none")
        await wait_for_event_async(one.answer, what="the command's answer")
        reply = await one.retry()

        if logged is None:
            assert reply == ANSWERED
            assert one.sends() == [committed[:7]] * 2  # delivered again, the same binding
            assert one.logged()["state"] == "done"
            count = 1
        else:
            assert reply == {**ANSWERED, "answer": "indeterminate", "result": None}
            assert one.logged()["state"] == "unfinished"
        await one.finish(FAULTED)  # the engine takes every waiting command before it exits
        assert read_counter(one.run_dir(FAULTED)) == count
        assert one.notes() == ([(ID, 1)] if count else [])
        assert one.rows("SELECT * FROM holds") == [] and one.rows("SELECT * FROM stop") == []


async def test_a_second_worker_on_the_state_directory_is_worker_locked_and_the_command_applies_once() -> None:
    async with stopped_worker(AFTER_BEGIN) as one:
        first = one.worker
        one.start_worker("none")
        assert await asyncio.to_thread(one.worker.wait, wait_bound()) != 0
        assert "worker_locked: another worker runs" in one.log("worker") and first.poll() is None

        one.release_barrier()

        await wait_for_event_async(one.answer, what="the command's answer")
        assert await one.retry() == ANSWERED
        await one.assert_applied_once()


def main(argv: list[str]) -> int:
    role, arguments = argv[0], argv[1:]
    return {"controller": ledger.controller_process, "worker": worker_process}[role](*arguments)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
