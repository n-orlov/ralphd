"""The first L2 gate scenarios (PRD D.4): the single-host engine, driven by mockagent in a worker
container, through the controller. A happy path ends `succeeded` and is read back through the
controller (the job, and the run's tasks via the run service), an agent that exits nonzero ends
`failed`, and an agent that hangs (ignoring SIGINT and SIGTERM) ends at the scenario's deadline with
the abort the cli-side client sends, which the worker turns into a kill of the engine's tree."""

from __future__ import annotations

import contextlib
import threading

import pytest

pytestmark = [pytest.mark.docker, pytest.mark.ambient, pytest.mark.gate]

HANG_DEADLINE = 20.0     # the hang only needs a deadline, and it costs the whole of it


def test_happy_path_reaches_succeeded_read_back_through_the_controller(scenario):
    run = scenario.submit("happy")
    run.expect(state="succeeded")
    assert run.job()["state"] == "succeeded"
    run.expect_all_done()
    assert len(run.tasks()) == 2


def test_an_agent_failure_ends_failed(scenario):
    run = scenario.submit("agent-fail")
    run.expect(state="failed")
    assert run.job()["state"] == "failed"


def test_an_agent_hang_ends_at_the_deadline_with_an_abort(scenario):
    run = scenario.submit("agent-hang", deadline=HANG_DEADLINE)
    run.expect(state="timeout")
    assert run.result["deadline_at_s"] >= HANG_DEADLINE
    assert not run.result.get("stuck_after_abort"), run.result
    assert run.job()["state"] == "aborted"


# ---- overlapping scenarios on the one stack (PRD D.5, DoD 4) ----------------------------------
# The three scenarios above each own the stack for a test. These run on the same session stack at
# the same moment, bounded by RALPHD_L2_CONCURRENCY, and are in the gate for that reason.

def test_scenarios_at_once_on_one_stack_keep_their_own_states_labels_and_records(l2_stack):
    names = ["happy", "agent-fail", "happy"][:l2_stack.concurrency]
    with l2_stack.overlapping(names) as at_once:
        assert at_once.in_flight_peak == len(names), "the submits were in flight together"
        assert l2_stack.peak == len(names) <= l2_stack.concurrency
        expected = {"happy": "succeeded", "agent-fail": "failed"}
        for run, name in zip(at_once.runs, names, strict=True):
            run.expect(state=expected[name])
            assert run.expected == expected[name], "the scenario file's own expected state"
        assert l2_stack.crosstalk(at_once.scenarios) == []
        for sc, name in zip(at_once.scenarios, names, strict=True):
            seen = sc.observed()
            assert sc.ns in seen["worker_labels"] and seen["worker"] == sc.worker
            assert seen["repo_ids"] == [sc.id], "the repo holds its own commits only"
            if name == "happy":
                assert seen["event_run_ids"] == [sc.id], "the run's events name its own id only"
                assert any(c.startswith(f"{sc.id}: task") for c in seen["commits"])


def test_scenarios_at_once_on_one_worker_hold_one_label_each(l2_stack):
    names = ["happy", "happy"][:l2_stack.concurrency]
    with l2_stack.overlapping(names, workers=["worker-1"] * len(names)) as at_once:
        assert at_once.in_flight_peak == len(names)
        for run in at_once.runs:
            run.expect(state="succeeded")
        assert l2_stack.crosstalk(at_once.scenarios) == []
        assert {sc.worker for sc in at_once.scenarios} == {"worker-1"}
        held = at_once.scenarios[0].observed()["worker_labels"]
        assert held == sorted(sc.ns for sc in at_once.scenarios), "both labels, on the one worker"


def test_a_scenario_over_the_bound_waits_on_the_same_stack_for_a_slot(l2_stack):
    bound = l2_stack.concurrency
    in_extra, release = threading.Event(), threading.Event()
    with contextlib.ExitStack() as held:
        for _ in range(bound):
            held.enter_context(l2_stack.scenario())

        def extra():
            with l2_stack.scenario():
                in_extra.set()
                release.wait(60)

        waiter = threading.Thread(target=extra, daemon=True)
        waiter.start()
        assert not in_extra.wait(2), "every slot of the one stack is taken: it must still wait"
        assert l2_stack.peak == bound
        held.close()
        assert in_extra.wait(60), "a slot freed on the same stack: it starts"
        release.set()
        waiter.join(60)
    assert l2_stack.peak == bound, "never more than the bound open at once"
