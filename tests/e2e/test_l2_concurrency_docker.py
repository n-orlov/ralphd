"""L2 concurrency (PRD D.5) and the fault proxy (PRD D.1): scenarios share one stack, and a fault
set on one scenario's route reaches that scenario alone. Real stack, real controller, mockagent."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from ralphd.testing.l2 import RouteFault

pytestmark = [pytest.mark.docker, pytest.mark.ambient]


@pytest.mark.parametrize("workers", [("worker-1", "worker-2"), ("worker-1", "worker-1")],
                         ids=["two-workers", "one-worker"])
def test_scenarios_a_and_b_at_once_see_only_their_own_labels_repo_and_records(l2_stack, workers):
    with l2_stack.scenario(worker=workers[0]) as a, l2_stack.scenario(worker=workers[1]) as b:
        with ThreadPoolExecutor(2) as ex:
            runs = list(ex.map(lambda s: s.submit("happy"), (a, b)))
        for run in runs:
            run.expect(state="succeeded")
        assert l2_stack.crosstalk([a, b]) == []
        for s in (a, b):
            seen = s.observed()
            assert s.ns in seen["worker_labels"]
            assert seen["worker"] == s.worker
            assert seen["event_run_ids"] == [s.id], "the run's own events name its own id"
            assert seen["repo_ids"] == [s.id], "the repo holds its own commits"
            assert any(c.startswith(f"{s.id}: task") for c in seen["commits"])
    assert l2_stack.peak >= 2


def test_a_fault_on_scenario_a_route_reaches_a_and_b_completes_undisturbed(l2_stack):
    proxy = l2_stack.fault_proxy()
    with l2_stack.scenario(worker="worker-1") as a, l2_stack.scenario(worker="worker-2") as b:
        a.route(), b.route()
        assert a.get("/health")["status"] == 200 and b.get("/health")["status"] == 200
        a.fault("drop")
        assert proxy.routes()[a.id]["mode"] == "drop"
        assert proxy.routes()[b.id]["mode"] == "pass"
        with ThreadPoolExecutor(1) as ex:
            b_run = ex.submit(b.submit, "happy")
            with pytest.raises(RouteFault):
                a.get("/workers")
            with pytest.raises(RouteFault):
                a.submit("happy")
            assert b.get("/health")["status"] == 200, "B's route is not A's"
            b_run = b_run.result()
        b_run.expect(state="succeeded").expect_all_done()
        a.clear_fault()
        a.submit("happy").expect(state="succeeded")
        assert {proxy.routes()[x.id]["mode"] for x in (a, b)} == {"pass"}
