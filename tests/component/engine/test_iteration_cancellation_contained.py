"""Task 011 (#28): a CancelledError escaping an iteration cannot end the job.

Task 010 fixed the one *known* producer of that shape (the runner's
`wait_for(pump_task, ...)` re-await on the timeout path). This module is
about the structural half: the per-iteration guard in
`LoopSupervisor._run_iteration_once` was `except Exception`, and
`asyncio.CancelledError` is a `BaseException` -- so any stray cancellation
from anywhere in the agent plumbing walked straight past it, past the
`except Exception` around `_run_job_core`, and killed the engine. One bad
iteration is allowed to cost one iteration; it is never allowed to end the
run.

What the boundary must and must not swallow (see the comment at the boundary
itself in loop.py):

* a CancelledError raised from *inside* the iteration -> contained, recorded
  as one failed iteration, the loop carries on;
* KeyboardInterrupt / SystemExit -> NOT contained (the engine is being shut
  down and must unwind);
* a cancellation genuinely requested on the iteration's own task from
  outside (`asyncio.Task.cancelling() > 0`) -> NOT contained (somebody asked
  this coroutine to stop).

Mutation case (recorded in the commit message): narrowing the boundary back
to `except Exception as exc` makes
test_a_cancellation_from_inside_the_iteration_is_recorded_not_raised,
test_the_engine_survives_a_cancelled_iteration_and_reaches_its_verdict and
test_a_cancelled_iteration_is_a_recorded_failed_iteration fail.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from ralphd.engine.config import JobConfig
from ralphd.engine.loop import LoopSupervisor
from ralphd.engine.runner import IterationResult
from ralphd.engine.state import RunDir, atomic_write_json
from tests.conftest import supervisor_with_runner
from tests.event_wait import scaled


# -- scaffolding -----------------------------------------------------------


class _ScriptedRunner:
    """Stands in for PiRunner at the exact seam the boundary guards.

    Each entry of `script` is a callable taking the supervisor's RunDir and
    returning an IterationResult -- or raising, which is the whole point:
    the exception then originates *inside* the iteration, below
    `_run_iteration_once`'s try, like the real 010 defect did. The last
    entry repeats forever.
    """

    def __init__(self, run: RunDir, script: list):
        # NB: not `self.run` -- that would shadow the `run()` method below,
        # which is the very seam the supervisor calls.
        self.rundir = run
        self.script = script
        self.calls = 0
        self.running = False

    def interrupt(self) -> bool:
        return self.running

    async def run(self, prompt, transcript, **kw) -> IterationResult:
        self.calls += 1
        self.running = True
        try:
            step = self.script[min(self.calls - 1, len(self.script) - 1)]
            return step(self.rundir)
        finally:
            self.running = False


def _ok(text: str = "working") -> IterationResult:
    r = IterationResult(exit_code=0)
    r.final_text = text
    r.duration_s = 30.0          # not an "instant" failure
    r.usage = {"input": 10, "output": 5, "totalTokens": 15}
    return r


def _cancel(_run: RunDir) -> IterationResult:
    raise asyncio.CancelledError("stray cancellation from the agent plumbing")


_supervisor = supervisor_with_runner(
    lambda sup, script: _ScriptedRunner(sup.run, script),
    run_id="unit", iterations=8, max_approaches=1, vigilant=False, on_complete="exit",
    infra_retry_backoff_s=[0.0], infra_retry_backoff_max_s=0.0,
    infra_outage_budget_s=1000.0)


def _metas(run_dir: Path) -> list[dict]:
    return [json.loads((d / "meta.json").read_text())
            for d in sorted((run_dir / "iterations").iterdir())
            if (d / "meta.json").exists()]


# -- the boundary itself ---------------------------------------------------


@pytest.mark.asyncio
async def test_a_cancellation_from_inside_the_iteration_is_recorded_not_raised(
        tmp_path):
    sup = _supervisor(tmp_path, [_cancel])

    # No CancelledError may cross this call.
    result = await sup._run_iteration_once("worker")

    assert isinstance(result, IterationResult)
    assert "CancelledError" in result.error_message
    assert result.error_message.startswith("engine iteration failure:")


@pytest.mark.asyncio
async def test_a_cancelled_iteration_is_a_recorded_failed_iteration(tmp_path):
    sup = _supervisor(tmp_path, [_cancel])

    await sup._run_iteration_once("worker")

    meta = _metas(tmp_path)[-1]
    assert meta["endedAt"], "reached the normal iteration-recording path"
    assert "CancelledError" in (meta["error"] or "")
    assert meta["faultClass"] is not None, "classified, not scored a success"
    assert meta["sawComplete"] is False
    events = [json.loads(x) for x in
              (tmp_path / "events.jsonl").read_text().splitlines()]
    ends = [ev for ev in events if ev.get("type") == "iteration.end"]
    assert len(ends) == 1 and "CancelledError" in (ends[0]["error"] or "")
    # status.json is still a live, non-terminal run: the iteration failed,
    # the run did not.
    assert sup.run.read_status().get("state") in (None, "running")


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [KeyboardInterrupt, SystemExit],
                         ids=["keyboard-interrupt", "system-exit"])
async def test_a_shutdown_exception_is_deliberately_not_contained(tmp_path, exc):
    def boom(_run):
        raise exc("engine is being shut down")

    sup = _supervisor(tmp_path, [boom])
    with pytest.raises(exc):
        await sup._run_iteration_once("worker")


@pytest.mark.asyncio
async def test_a_cancellation_requested_from_outside_is_honoured(tmp_path):
    """The other half of "deliberate": when somebody cancels the iteration's
    own task, the boundary must not eat the cancellation and pretend the
    iteration merely failed.

    Task 029 (#182 family, steer 023/021): `hang()` used to suspend on
    `asyncio.sleep(3600)`, but this suite's own autouse `asyncio.sleep`
    patch (conftest.py, "backoff and sleep stubbed by default") makes
    *every* delay resolve in a single extra event-loop tick -- including
    this one. On 3.11, `asyncio.wait_for` wraps the awaited coroutine in a
    separate `Task` (`ensure_future` + `add_done_callback`), one scheduler
    hop slower than 3.12+'s direct `await fut`; that one extra hop was
    enough for the instant-patched sleep to resolve and `hang()` to return
    *before* `task.cancel()` ran, so no CancelledError was ever raised --
    a fixture race, not an engine defect (task 028's diagnosis). `hang()`
    now suspends on an `asyncio.Event` that nothing in this test, this
    module or the patched-`asyncio.sleep` machinery ever sets -- it cannot
    resolve on its own on *any* interpreter, so the worker task is
    provably still suspended when `task.cancel()` fires, deterministically,
    version-independently.

    Task 029, second pass: this node states BOTH halves of the contract it
    is here to pin -- the `CancelledError` propagates out of
    `_run_iteration_once`, *and* no `iteration.end` event is recorded for
    the cancelled iteration. The second assertion used to live only in the
    sibling `test_a_cancellation_mid_iteration_is_not_turned_into_a_fault`,
    so honouring an outside cancellation and not recording it as a finished
    iteration were pinned by two different nodes; a boundary that honoured
    the cancel *and* emitted an end event would have passed this one. It is
    an added assertion, not a loosened one.
    """
    started = asyncio.Event()
    never_finishes = asyncio.Event()

    async def hang(_prompt, _transcript, **_kw):
        started.set()
        await never_finishes.wait()

    sup = _supervisor(tmp_path, [_ok])
    sup.runner.run = hang                       # type: ignore[method-assign]

    task = asyncio.ensure_future(sup._run_iteration_once("worker"))
    await asyncio.wait_for(started.wait(), timeout=scaled(5))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()

    events_file = tmp_path / "events.jsonl"
    events = ([json.loads(x) for x in events_file.read_text().splitlines() if x]
              if events_file.exists() else [])
    assert not [ev for ev in events if ev.get("type") == "iteration.end"], \
        "a cancelled iteration must not also be recorded as a finished one"


@pytest.mark.asyncio
async def test_classify_result_of_none_never_raises(tmp_path):
    """Task 091 (steer 018 sect 1, #91): the operator read
    ``AttributeError: 'NoneType' object has no attribute 'error_message'``
    out of two GitHub-hosted nightly cells at 7b0860b, where a fault
    classification (or a propagated CancelledError) belonged instead --
    LoopSupervisor._classify_result had no guard for the shape its own
    signature never ruled out. Neither of this method's two real callers
    (`_run_iteration_with_infra_retry`, `_check_instant_failure`) can
    actually hand it a `None` today -- see the docstring at the call site
    -- so this pins the guard directly rather than reconstructing an
    engine-internal race to reach it: classifying `None` must yield a
    fault classification, never raise.
    """
    sup = _supervisor(tmp_path, [_ok])

    assert sup._classify_result(None) is not None



@pytest.mark.asyncio
async def test_a_runner_that_returns_no_result_is_a_recorded_failure_not_an_attributeerror(
        tmp_path):
    """Task 091, second half: the `None` result must be survivable at the
    BOUNDARY, not merely inside `_classify_result`.

    `_classify_result` was only the FIRST of a dozen `result.` reads on the
    recording path (`self._last_fault_error = result.error_message or ""`,
    meta.update's exit-code/interrupt/timeout fields, the `iteration.end`
    emit, the usage accounting), so guarding that one method alone left the
    same `AttributeError: 'NoneType' object has no attribute 'error_message'`
    one line further down -- and an AttributeError raised there REPLACES
    whatever the iteration was really doing, which is exactly the containment
    failure this module exists to forbid.

    A runner that returns `None` instead of an IterationResult is the
    reachable producer of that shape: it raises nothing, so no `except` above
    the recording path can see it. It must land as one ordinary recorded
    failed iteration, and the run must stay alive.
    """
    async def returns_nothing(_prompt, _transcript, **_kw):
        return None

    sup = _supervisor(tmp_path, [_ok])
    sup.runner.run = returns_nothing            # type: ignore[method-assign]

    result = await sup._run_iteration_once("worker")

    assert isinstance(result, IterationResult), \
        "the boundary normalised the missing result instead of dereferencing it"
    assert "no IterationResult" in (result.error_message or "")
    meta = _metas(tmp_path)[-1]
    assert meta["endedAt"], "reached the normal iteration-recording path"
    assert meta["faultClass"] is not None, "classified, not scored a success"
    assert "AttributeError" not in (meta["error"] or "")
    assert sup.run.read_status().get("state") in (None, "running")


@pytest.mark.asyncio
async def test_a_cancellation_mid_iteration_is_not_turned_into_a_fault(tmp_path):
    """Task 091: the same contract stated as the boundary's obligation --
    a cancel() delivered while the runner is in flight leaves
    `_run_iteration_once` as `CancelledError` and is NOT recorded as a
    faulted iteration.

    The pin above covers the None-result path; this one pins that closing
    that hole did not quietly convert an outside cancellation into a fault
    classification, which is what the AttributeError was doing in the
    operator's nightly cells: a fault (or a crash) where a propagated
    cancellation belonged.

    Task 029: see the sibling test above for why `hang()` suspends on a
    never-set `asyncio.Event` rather than `asyncio.sleep` -- the
    autouse-patched `asyncio.sleep` resolving through an extra 3.11-only
    `wait_for` scheduling hop was letting `hang()` finish before
    `task.cancel()` ran, on 3.11 only (task 028's diagnosis).
    """
    started = asyncio.Event()
    never_finishes = asyncio.Event()

    async def hang(_prompt, _transcript, **_kw):
        started.set()
        await never_finishes.wait()

    sup = _supervisor(tmp_path, [_ok])
    sup.runner.run = hang                       # type: ignore[method-assign]

    task = asyncio.ensure_future(sup._run_iteration_once("worker"))
    await asyncio.wait_for(started.wait(), timeout=scaled(5))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()

    events_file = tmp_path / "events.jsonl"
    events = ([json.loads(x) for x in events_file.read_text().splitlines() if x]
              if events_file.exists() else [])
    assert not [ev for ev in events if ev.get("type") == "iteration.end"], \
        "a cancelled iteration must not also be recorded as a finished one"

# -- the engine around it --------------------------------------------------


def _plan(run: RunDir) -> IterationResult:
    atomic_write_json(run.root / "plan-proposal.json", {"version": 1, "tasks": [
        {"id": "001", "title": "t",
         "successCriteria": "c"}]})
    return _ok("planned\n" +
              json.dumps({"proposal_path": "plan-proposal.json", "summary": "planned"}))


def _finish_task(run: RunDir) -> IterationResult:
    # Task 015 (requirement O, #100): report the harness-owned `complete`
    # verdict for the task the scheduler assigned, instead of writing
    # tasks.json directly and ending with the now-retired
    # `<promise>COMPLETE</promise>` marker.
    task_id = run.read_tasks()["tasks"][0]["id"]
    return _ok("done\n" + json.dumps({"verdict": "complete", "task_id": task_id}))


@pytest.fixture
def cancelled_worker_run(tmp_path):
    """A whole job whose FIRST worker iteration dies of a stray
    CancelledError; everything else is healthy."""
    sup = _supervisor(tmp_path, [
        _plan,          # planning
        _cancel,        # worker attempt 1: the stray cancellation
        _finish_task,   # worker (the engine carried on)
        lambda run: _ok("looks good\n" + json.dumps({"verdict": "verified"})),   # review
    ])
    state = asyncio.run(sup._run_job_core())
    return sup, state


def test_the_engine_survives_a_cancelled_iteration_and_reaches_its_verdict(
        cancelled_worker_run):
    sup, state = cancelled_worker_run
    metas = _metas(sup.run.root)
    cancelled = [m for m in metas if "CancelledError" in (m.get("error") or "")]
    assert len(cancelled) == 1, [(m["number"], m["phase"], m.get("error"))
                                 for m in metas]

    # (a) the engine went on to run further iterations after it
    later = [m for m in metas if m["number"] > cancelled[0]["number"]]
    assert [m["phase"] for m in later], [m["number"] for m in metas]
    assert all(m["endedAt"] for m in later)

    # (b) the run's terminal state was decided by the work, not by the
    #     cancellation
    assert state == "succeeded"
    status = sup.run.read_status()
    assert status["state"] == "succeeded" and status["verdict"] == "verified"
    assert not status.get("reason")
    assert "CancelledError" not in json.dumps(status)


def test_a_cancelled_iteration_is_not_scored_as_engine_death(
        cancelled_worker_run):
    sup, _ = cancelled_worker_run
    events = [json.loads(x) for x in
              (sup.run.root / "events.jsonl").read_text().splitlines()]
    # _run_job_core's own `except Exception` guard never fired...
    assert not [ev for ev in events
                if ev.get("type") == "log"
                and "engine error" in (ev.get("message") or "")], events
    # ...and the cancellation was reported as one iteration's error.
    assert [ev for ev in events if ev.get("type") == "log"
            and "CancelledError" in (ev.get("message") or "")]
