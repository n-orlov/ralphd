"""Flow (task 015, requirement C.4): **the infra-retry ladder** -- retry,
wait, recovered, and outage-budget exhaustion.

`LoopSupervisor._run_iteration_with_infra_retry` (task 008/010/015, #5)
transparently retries a phase whenever the agent produces zero LLM traffic
before the startup watchdog fires. From the run's own record this shows up as
three step-marking event types the ordinary flows never touch:

  * `infra_retry`  -- one per hung attempt, naming the attempt number and
    (unless the outage budget is already spent) the backoff about to be
    waited;
  * `infra_wait`   -- the backoff wait beginning, mirrored into the
    degraded half of `status.json` (`health: "degraded"`, `infraWait`);
  * `infra_recovered` -- the episode ends the moment an attempt finally
    reaches the model again, `health` back to `"ok"`.

Two nodes drive a real `ralphd-engine` subprocess with the stub `pi` binary on
PATH (`STUB_INFRA_HANG_COUNT`: the stub sleeps producing no stdout until the
engine's own watchdog SIGINTs it after `infra_startup_timeout_s`):

  * **recovered** -- two hung attempts, then a healthy one: the retries cost
    no iteration budget, the run finishes exactly as if the outage had never
    happened, and `infraWaitTotalS` records the two backoff waits actually
    spent (`test_two_infra_faults_are_retried_then_recovered`). It plans in one
    engine process and does the rest in a second one over the same run dir: one
    process for the whole job can outrun its exit wait on a slow agent;
  * **the startup window itself** -- a hung attempt is ended by
    `infra_startup_timeout_s`, not by the (900s, configured explicitly)
    `iteration_timeout_s` it would otherwise sit in: with the explicit
    attempt cap `RALPHD_INFRA_RETRY_MAX=1` the run, resumed over a plan a
    seed episode made under the default window so no healthy attempt races
    the short one, finishes in a measured wall clock 45x under that timeout
    (`test_the_startup_watchdog_kills_a_hang_within_its_own_window`).

Three nodes need four or five hung attempts and run the job in this process
with scripted hats, on a controlled clock (see the section's own comment):
outage budget exhaustion with its whole step path, five faults ridden out
free, and a dead endpoint whose terminal reason names the outage.

Every backoff value and the outage budget are named explicitly (never left to
`tests/conftest.py`'s zero-backoff default, which would erase the subject):
`_wait_out_backoff` books only the backoff value itself (clamped, never the
real wall-clock overshoot -- see `loop.py`'s `_wait_out_backoff`), so the
episode's cumulative-wait arithmetic that decides how many attempts fire before
budget exhaustion is exact, not a race against process-spawn jitter.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
from types import SimpleNamespace

import pytest

from ralphd.engine.loop import LoopSupervisor
from ralphd.engine.plan_ingestion import ingest_proposal
from ralphd.engine.runner import IterationResult
from ralphd.engine.state import atomic_write_json
from tests.conftest import ScriptedRunner, supervisor_factory
from tests.event_wait import SCALE_ENV
from tests.flowlib import assert_step_sequence, events_of, flow_steps, status, wait_engine_exit

# -- recovered: two hangs, then a healthy attempt ---------------------------

RECOVERED_STEPS = [
    "state:running",
    "phase:planning@1",
    "iteration:planning",
    "iteration:worker",          # attempt 1: hangs
    "infra_retry:worker:1",
    "infra_wait:worker:1",
    "iteration:worker",          # attempt 2: hangs
    "infra_retry:worker:2",
    "infra_wait:worker:2",
    "iteration:worker",          # attempt 3: reaches the model, succeeds
    "infra_recovered",
    "signal:COMPLETE",
    "phase:review@1",
    "iteration:review",
    "verdict:review:verified@1",
    "signal:VERIFIED",
    "state:succeeded",
]

# The recovered node runs its job in two engine processes over one run dir, because one process for
# the whole path was still reviewing on a slow agent when the 60 s exit wait ended, and that wait is
# pinned (`test_every_ladder_node_keeps_the_exit_bound_on_every_agent_class`). The first has an
# iteration budget of 1, so it plans and ends exhausted; the second does everything else. The engine
# keeps no plan from a planning iteration that spent its last iteration, so the node writes the
# proposed one with the engine's own ingestion. These steps are all that the change of process adds
# to the path, after the planning iteration.
RESUME_STEPS = ["state:exhausted", "state:running"]
AFTER_PLANNING = RECOVERED_STEPS.index("iteration:planning") + 1


pytestmark = pytest.mark.usefixtures("require_stub_pi")


def test_two_infra_faults_are_retried_then_recovered(engine_factory):
    job = {"run_id": "flow-infra-recovered", "on_complete": "exit",
           "max_approaches": 1}
    planned = engine_factory(job={**job, "iterations": 1}, stub_env={"STUB_TASKS": "1"})
    assert wait_engine_exit(planned, timeout=60) == 1, (
        "flow infra ladder (recovered): the planning episode must end exhausted")
    proposal = json.loads((planned.run_dir / "plan-proposal.json").read_text())
    atomic_write_json(planned.run_dir / "tasks.json", ingest_proposal(proposal))

    # Same tmp dirs, so the same run dir: the engine resumes the plan at `worker`.
    run = engine_factory(
        job=job,
        stub_env={
            "STUB_TASKS": "1",
            "STUB_INFRA_HANG_COUNT": "2",    # the first two worker attempts hang
            "RALPHD_INFRA_STARTUP_TIMEOUT": "1",
            "RALPHD_INFRA_RETRY_BACKOFF_S": "0.05,0.1",
            "RALPHD_INFRA_OUTAGE_BUDGET_S": "60",
        })
    assert wait_engine_exit(run, timeout=60) == 0, (
        "flow infra ladder (recovered): the engine did not exit 0 once the "
        "third attempt reached the model")

    assert run.run_dir == planned.run_dir, (
        "flow infra ladder (recovered): the resumed episode must run over the "
        "planning episode's run dir")
    assert_step_sequence(
        flow_steps(run),
        RECOVERED_STEPS[:AFTER_PLANNING] + RESUME_STEPS + RECOVERED_STEPS[AFTER_PLANNING:],
        flow="flow infra ladder (recovered)")

    st = status(run)
    assert st.get("state") == "succeeded" and st.get("verdict") == "verified", (
        f"flow infra ladder (recovered): expected succeeded/verified, got "
        f"state={st.get('state')!r} verdict={st.get('verdict')!r}")
    assert st.get("iterationsUsed") == 3, (
        f"flow infra ladder (recovered): planning + worker + review == 3 -- "
        f"the two retried worker attempts must be refunded, not charged, "
        f"got iterationsUsed={st.get('iterationsUsed')!r}")
    assert st.get("health") == "ok", (
        f"flow infra ladder (recovered): the episode ended in recovery, so "
        f"health must read back 'ok', got {st.get('health')!r}")
    assert st.get("infraWait") is None, (
        f"flow infra ladder (recovered): nothing is being waited on any "
        f"more, so infraWait must be null, got {st.get('infraWait')!r}")
    # Booked wait == the two backoffs actually spent (0.05 + 0.1), not the
    # real wall-clock time the hangs + watchdog + process overhead took.
    assert st.get("infraWaitTotalS") == 0.15, (
        f"flow infra ladder (recovered): infraWaitTotalS should book exactly "
        f"the two backoff waits (0.05 + 0.1 = 0.15), got "
        f"{st.get('infraWaitTotalS')!r}")


# -- many hung attempts, on a controlled clock -------------------------------
#
# The nodes below ride out four and five hung attempts. Over real processes
# each of those waits out a startup window and boots an agent, which on a
# loaded agent host outruns the 60 s engine-exit wait. They run the whole job
# (`LoopSupervisor.run_job`) in this process instead: the hats are scripted, a
# hung attempt is the runner's own report of an elapsed startup window
# (`no_traffic_timeout`) and each backoff is booked without being waited. The
# real watchdog over a real process is what the two nodes above and below this
# section drive.

STARTUP_WINDOW_S = 1.0

# How long a whole job of this module may take before the node calls it hung: the plain 60 s of
# the `wait_engine_exit(run, timeout=60)` over a real engine, and like it the same on every agent
# class. Never `scaled()`: `test_every_ladder_node_keeps_the_exit_bound_on_every_agent_class`.
JOB_EXIT_BOUND_S = 60


def _reply(payload: dict) -> IterationResult:
    result = IterationResult(exit_code=0)
    result.final_text = "done\n" + json.dumps(payload)
    result.duration_s = 30.0
    result.usage = {"input": 10, "output": 5, "totalTokens": 15}
    return result


def _planning(sup, prompt) -> IterationResult:
    atomic_write_json(sup.run.root / "plan-proposal.json", {
        "version": 1, "tasks": [{"id": "001", "title": "the only task",
                                 "successCriteria": "it is done"}]})
    return _reply({"proposal_path": "plan-proposal.json", "summary": "planned"})


def _worker(sup, prompt) -> IterationResult:
    return _reply({"verdict": "complete", "task_id": "001"})


def _review(sup, prompt) -> IterationResult:
    return _reply({"verdict": "verified"})


def _hung(sup, prompt) -> IterationResult:
    result = IterationResult(exit_code=-2)
    result.no_traffic_timeout = True
    result.duration_s = STARTUP_WINDOW_S
    return result


class _LadderRunner(ScriptedRunner):
    """`ScriptedRunner` that also keeps the startup window of every dispatch."""

    def __init__(self, handlers: dict):
        super().__init__(handlers)
        self.windows: list[tuple[str, float | None]] = []

    async def run(self, prompt, transcript, **kw):
        result = await super().run(prompt, transcript, **kw)
        self.windows.append((self.phases_seen[-1], kw.get("startup_timeout_s")))
        return result


_ladder_supervisor = supervisor_factory(
    _LadderRunner, prd=True, on_complete="exit",
    infra_startup_timeout_s=STARTUP_WINDOW_S, infra_retry_backoff_max_s=300.0)


def _run_ladder(root, *, worker: list, **cfg):
    sup = _ladder_supervisor(root, {"planning": [_planning], "worker": worker,
                                    "review": [_review]}, **cfg)
    final_state = asyncio.run(asyncio.wait_for(sup.run_job(), JOB_EXIT_BOUND_S))
    # Every dispatch is under the startup watchdog's window: without it a hung
    # attempt would not end.
    assert {window for _, window in sup.runner.windows} == {STARTUP_WINDOW_S}
    return final_state, SimpleNamespace(run_dir=sup.run.root), sup.runner


# -- outage budget exhausted -------------------------------------------------

# Arithmetic (exact, per loop.py's `_run_iteration_with_infra_retry`):
#   attempt 1: waited=0.00 < budget(0.5)  -> wait backoff=min(0.1,300,0.5)=0.1 -> waited=0.10
#   attempt 2: waited=0.10 < budget(0.5)  -> wait backoff=min(0.2,300,0.4)=0.2 -> waited=0.30
#   attempt 3: waited=0.30 < budget(0.5)  -> wait backoff=min(0.2,300,0.2)=0.2 -> waited=0.50
#   attempt 4: waited=0.50 >= budget(0.5) -> budget spent: aborts, no wait.
ABORTED_STEPS = [
    "state:running",
    "phase:planning@1",
    "iteration:planning",
    "iteration:worker",          # attempt 1
    "infra_retry:worker:1",
    "infra_wait:worker:1",
    "iteration:worker",          # attempt 2
    "infra_retry:worker:2",
    "infra_wait:worker:2",
    "iteration:worker",          # attempt 3
    "infra_retry:worker:3",
    "infra_wait:worker:3",
    "iteration:worker",          # attempt 4: budget already spent
    "infra_retry:worker:4",
    "state:aborted",
]


def test_outage_budget_exhaustion_aborts_naming_the_duration(tmp_path):
    final_state, run, _ = _run_ladder(
        tmp_path, worker=[_hung],            # every worker attempt hangs
        run_id="flow-infra-aborted", max_approaches=1,
        infra_retry_backoff_s=[0.1, 0.2], infra_outage_budget_s=0.5)
    assert final_state == "aborted", (
        "flow infra ladder (aborted): the job must end aborted once the "
        "outage budget is spent")

    assert_step_sequence(flow_steps(run), ABORTED_STEPS,
                         flow="flow infra ladder (aborted)")

    st = status(run)
    assert st.get("state") == "aborted", (
        f"flow infra ladder (aborted): expected 'aborted', got "
        f"{st.get('state')!r} (status.json: {st})")
    reason = st.get("reason") or ""
    assert re.search(r"\d+s infra outage", reason), reason
    assert "outage budget spent waiting" in reason, reason
    assert "no LLM traffic" in reason, reason
    assert st.get("iterationsUsed") == 1, (
        f"flow infra ladder (aborted): only the healthy planning iteration "
        f"may be charged, got iterationsUsed={st.get('iterationsUsed')!r}")
    assert st.get("approach") == 1, (
        f"flow infra ladder (aborted): an infra outage never escalates the "
        f"approach, got {st.get('approach')!r}")
    # The episode never recovered: the degraded half of the status contract
    # is still showing it (infraWait itself is null between waits -- the
    # abort happens right after the LAST infra_retry, before a new wait
    # would begin -- but health never went back to "ok").
    assert st.get("health") == "degraded", (
        f"flow infra ladder (aborted): the run never recovered, so health "
        f"must still read 'degraded', got {st.get('health')!r}")


# -- more faults than the old attempt cap, and a dead endpoint --------------


def test_five_consecutive_infra_faults_are_ridden_out_free(tmp_path):
    # No `infra_retry_max` at all: five hung worker attempts (the old default
    # would have given up after three) are retried on a compressed schedule,
    # then the healthy attempt finishes the only task. Charged budget is the
    # happy path (planning + worker + review == 3) plus the one spare iteration
    # v0.36 requirement B needs past a verdict (a verdict on the last charged
    # iteration holds `exhausted`), so the run can only succeed if every
    # retried attempt was refunded.
    final_state, e, runner = _run_ladder(
        tmp_path, worker=[_hung] * 5 + [_worker],
        iterations=4, max_approaches=1,
        infra_retry_backoff_s=[0.1, 0.2, 0.4], infra_outage_budget_s=60.0)
    assert final_state == "succeeded"
    assert runner.calls == {"planning": 1, "worker": 6, "review": 1}

    st = status(e)
    assert st["state"] == "succeeded"
    assert st["verdict"] == "verified"
    assert st["iterationsUsed"] == 3, "waiting out an outage costs no iterations"
    assert st["approach"] == 1, "an infra outage never escalates the approach"

    infra = events_of(e, "infra_retry")
    assert [ev["attempt"] for ev in infra] == [1, 2, 3, 4, 5]
    assert [ev["backoffS"] for ev in infra] == [0.1, 0.2, 0.4, 0.4, 0.4]
    assert all(ev["maxAttempts"] is None for ev in infra), "no cap configured"
    assert [ev["waitedS"] for ev in infra] == [0.0, 0.1, 0.3, 0.7, 1.1]


def test_outage_budget_exhaustion_ends_terminal_naming_the_duration(tmp_path):
    # A permanently broken endpoint: with a 2s outage budget the run gives up
    # and the terminal reason tells the operator how long the outage lasted,
    # how much of the budget went into waiting, and the last error.
    final_state, e, _ = _run_ladder(
        tmp_path, worker=[_hung],            # every worker attempt hangs
        iterations=12, max_approaches=3,
        infra_retry_backoff_s=[0.5, 1.0], infra_outage_budget_s=2.0)
    assert final_state == "aborted"

    st = status(e)
    assert st["state"] == "aborted"
    reason = st["reason"]
    assert re.search(r"\d+s infra outage", reason), reason
    assert "2s outage budget spent waiting" in reason
    assert "no llm traffic" in reason.lower()
    assert st["approach"] == 1
    assert st["iterationsUsed"] == 1, "only the healthy planning iteration"


# -- the startup watchdog's own window --------------------------------------

# `iteration_timeout_s` for the watchdog node: deliberately far larger than
# any bound this module's own assertions use, so "the watchdog fired, not the
# iteration timeout" is a claim the wall clock itself can settle. The stub
# hangs for 9999s producing zero stdout; only the startup watchdog can end it.
WATCHDOG_ITERATION_TIMEOUT_S = 900
# The watchdog window itself, and the wall-clock bound the resumed episode
# must fit inside: one hung worker attempt killed 0.2s in. 20s leaves generous
# room for process-spawn jitter on a loaded host while staying 45x below the
# iteration timeout above.
#
# The window bounds EVERY attempt's time to first LLM traffic, a healthy one's
# included, so this node never lets a healthy attempt run under it: the plan is
# made by a first episode under the engine's default window (an iteration
# budget of 2: planning a two-task plan, then one worker iteration completing
# the first task), and only the resumed second episode -- whose sole `pi`
# invocation is the hung worker -- runs with the 0.2s window. A healthy planning attempt that a loaded host had not yet
# given a CPU slice used to be killed here as an infra fault (flow step [3]
# read `infra_retry:planning:1`).
WATCHDOG_WINDOW_S = 0.2
WATCHDOG_WALL_CLOCK_BOUND_S = 20
WATCHDOG_RUN_ID = "flow-infra-watchdog"
# What the seed episode leaves on disk: a plan with one task still pending,
# two charged iterations, and an exhausted (resumable) run.
WATCHDOG_SEED_STEPS = [
    "state:running",
    "phase:planning@1",
    "iteration:planning",
    "iteration:worker",          # completes task 001; 002 stays pending
    "state:exhausted",           # iterations 2/2
]


def test_the_startup_watchdog_kills_a_hang_within_its_own_window(engine_factory):
    """The watchdog's timing half of the ladder, folded in from
    `tests/test_infra_fault_retry.py::test_startup_watchdog_kills_hang_within_
    startup_window_not_full_timeout` when task 020 (C.9) deleted that module:
    a `pi` invocation that produces ZERO LLM traffic is killed after
    `infra_startup_timeout_s`, NOT after the (900s here) `iteration_timeout_s`
    a fully-hung iteration would otherwise sit in. `RALPHD_INFRA_RETRY_MAX=1`
    caps the episode at that single attempt, so the resumed run -- one
    watchdog kill, abort -- finishes inside a wall clock nearly two orders of
    magnitude below the iteration timeout it never waited out; without the
    watchdog the same run could not finish inside it at all. The plan comes
    from a seed episode over the same run dir, so no healthy attempt ever
    races the short window (see WATCHDOG_WINDOW_S above)."""
    seed = engine_factory(
        job={"run_id": WATCHDOG_RUN_ID, "on_complete": "exit",
             "max_approaches": 1, "iterations": 2,
             "iteration_timeout_s": WATCHDOG_ITERATION_TIMEOUT_S},
        stub_env={"STUB_TASKS": "2"})
    assert wait_engine_exit(seed, timeout=60) == 1, (
        "flow infra ladder (watchdog seed): an exhausted iteration budget "
        "must end the seed episode non-zero")
    assert_step_sequence(flow_steps(seed), WATCHDOG_SEED_STEPS,
                         flow="flow infra ladder (watchdog seed)")

    # Same tmp dirs, so the same run dir: the engine resumes the seed's plan
    # at `worker`, skipping planning.
    run = engine_factory(
        job={"run_id": WATCHDOG_RUN_ID, "on_complete": "exit",
             "max_approaches": 1,
             "iteration_timeout_s": WATCHDOG_ITERATION_TIMEOUT_S},
        stub_env={
            "STUB_TASKS": "2",
            "STUB_INFRA_HANG_COUNT": "10",   # every attempt hangs 9999s
            "RALPHD_INFRA_STARTUP_TIMEOUT": str(WATCHDOG_WINDOW_S),
            "RALPHD_INFRA_RETRY_BACKOFF_S": "0.05",
            "RALPHD_INFRA_RETRY_MAX": "1",   # back-compat explicit attempt cap
            "RALPHD_INFRA_OUTAGE_BUDGET_S": "60",
        })
    assert run.run_dir == seed.run_dir, (
        "flow infra ladder (watchdog): the resumed episode must run over the "
        "seed episode's run dir")
    t0 = time.monotonic()
    assert wait_engine_exit(run, timeout=WATCHDOG_WALL_CLOCK_BOUND_S + 40) == 1, (
        "flow infra ladder (watchdog): a permanently hung stub with the "
        "attempt cap spent must end the engine non-zero")
    elapsed = time.monotonic() - t0
    assert elapsed < WATCHDOG_WALL_CLOCK_BOUND_S, (
        f"flow infra ladder (watchdog): the {WATCHDOG_WINDOW_S}s startup "
        f"window -- not the {WATCHDOG_ITERATION_TIMEOUT_S}s iteration timeout "
        f"-- must be what ends each hung attempt, but the run took "
        f"{elapsed:.1f}s (bound {WATCHDOG_WALL_CLOCK_BOUND_S}s)")

    assert_step_sequence(flow_steps(run), WATCHDOG_SEED_STEPS + [
        "state:running",             # resumed: planning is skipped
        "iteration:worker",          # the ONLY attempt under the short
                                     # window -- hung: killed by the watchdog
        "infra_retry:worker:1",      # the explicit attempt cap (1) is spent
        "state:aborted",             # ...so no backoff wait, straight to abort
    ], flow="flow infra ladder (watchdog)")

    st = status(run)
    assert st.get("state") == "aborted", (
        f"flow infra ladder (watchdog): expected 'aborted', got "
        f"{st.get('state')!r} (status.json: {st})")
    reason = (st.get("reason") or "").lower()
    assert "infra fault" in reason, reason
    assert "no llm traffic" in reason, reason
    # The timing claim above is anchored to configuration, not to this
    # test's prose: the engine loaded exactly this `iteration_timeout_s`
    # (the fixture writes one `key: <json value>` line per job knob), so a
    # future default change cannot quietly make the bound vacuous.
    job_yaml = (run.config_dir / "job.yaml").read_text().splitlines()
    configured = {line.split(":", 1)[0].strip():
                  json.loads(line.split(":", 1)[1].strip())
                  for line in job_yaml if ":" in line}
    assert configured["iteration_timeout_s"] == WATCHDOG_ITERATION_TIMEOUT_S, (
        f"flow infra ladder (watchdog): the run must be configured with the "
        f"large iteration timeout this node's bound is measured against, got "
        f"{configured.get('iteration_timeout_s')!r}")
    assert WATCHDOG_WALL_CLOCK_BOUND_S * 10 < WATCHDOG_ITERATION_TIMEOUT_S, (
        "flow infra ladder (watchdog): the wall-clock bound must stay an "
        "order of magnitude below the iteration timeout, or passing it says "
        "nothing about which timer fired")


# -- the exit bound of every node above --------------------------------------


class _BoundRecorded(Exception):
    """Ends a real-process node at its first engine-exit wait."""


@pytest.mark.parametrize("agent_scale", ["1", "3", "4", "0.5"])
@pytest.mark.parametrize("node", [
    test_two_infra_faults_are_retried_then_recovered,
    test_outage_budget_exhaustion_aborts_naming_the_duration,
    test_five_consecutive_infra_faults_are_ridden_out_free,
    test_outage_budget_exhaustion_ends_terminal_naming_the_duration,
    test_the_startup_watchdog_kills_a_hang_within_its_own_window,
], ids=lambda node: node.__name__)
def test_every_ladder_node_keeps_the_exit_bound_on_every_agent_class(
        monkeypatch, tmp_path, node, agent_scale):
    """Runs the node itself at the wait scale of each agent class (1 and 3 in the gate, 4 in every
    mutation lane, and one below 1) and records how long it would wait for its job to end: 60 s,
    whether the job runs in this process or in an engine process of its own."""
    monkeypatch.setenv(SCALE_ENV, agent_scale)
    bounds = []
    real_wait_for = asyncio.wait_for

    def wait_for(awaitable, timeout):
        # The engine has waits of its own; only the wait for the whole job is this module's.
        if getattr(awaitable, "cr_code", None) is LoopSupervisor.run_job.__code__:
            bounds.append(timeout)
        return real_wait_for(awaitable, timeout)

    class RecordedProcess:
        def wait(self, *, timeout):
            bounds.append(timeout)
            raise _BoundRecorded

    monkeypatch.setattr(asyncio, "wait_for", wait_for)
    if "engine_factory" in inspect.signature(node).parameters:
        with pytest.raises(_BoundRecorded):
            node(lambda **kw: SimpleNamespace(proc=RecordedProcess(), run_dir=tmp_path))
    else:
        node(tmp_path)
    assert bounds == [60]
