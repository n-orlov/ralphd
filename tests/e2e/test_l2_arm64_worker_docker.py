"""A worker on the architecture the docker daemon runs (PRD E.3 and DoD 5). The full matrix runs
this module on the optional arm64 agent (``ci/jenkins-arm64-worker.sh``, with
``RALPHD_EXPECT_ARCH=arm64``): the stack's images are built natively there, the worker registers with
the controller and finishes a stub job. On the other agents it runs the same checks against whatever
architecture they have, so no node of it is ever skipped."""

from __future__ import annotations

import os

import pytest

from ralphd.testing.l2.images import ARCH, endpoint_platform

pytestmark = [pytest.mark.docker, pytest.mark.ambient]


def machine(stack, worker: str) -> str:
    out = stack.exec(worker, "uname", "-m").stdout.strip()
    return ARCH.get(out, out)


def test_the_worker_runs_on_the_architecture_of_the_daemon_that_started_it(l2_stack):
    scenario_worker = "worker-1"
    daemon = endpoint_platform(l2_stack.dr(scenario_worker)).split("/")[1]
    assert machine(l2_stack, scenario_worker) == daemon
    expected = os.environ.get("RALPHD_EXPECT_ARCH", "").strip()
    if expected:
        assert daemon == expected, "the agent this lane was sent to is not the architecture it names"


def test_a_worker_signs_up_and_finishes_a_stub_job_on_the_daemons_architecture(l2_stack):
    daemon = endpoint_platform(l2_stack.dr("worker-1")).split("/")[1]
    with l2_stack.scenario(worker="worker-1") as sc:
        sc.submit("happy").expect(state="succeeded").expect_all_done()
        assert machine(l2_stack, sc.worker) == daemon
        seen = sc.observed()
        assert seen["worker"] == sc.worker
