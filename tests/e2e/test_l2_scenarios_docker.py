"""The first L2 gate scenarios (PRD D.4): the single-host engine, driven by mockagent in a worker
container, through the controller. A happy path ends `succeeded` and is read back through the
controller (the job, and the run's tasks via the run service), an agent that exits nonzero ends
`failed`, and an agent that hangs (ignoring SIGINT and SIGTERM) ends at the scenario's deadline with
the abort the cli-side client sends, which the worker turns into a kill of the engine's tree."""

from __future__ import annotations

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
