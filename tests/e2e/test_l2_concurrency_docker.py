"""The fault proxy on a shared stack (PRD D.1, D.5): a fault set on one scenario's route reaches that
scenario alone while the other's job runs to `succeeded`. Real stack, real controller, mockagent.
Two scenarios at once keeping their own labels, events and repo are owned by the gate's overlap
nodes in tests/e2e/test_l2_scenarios_docker.py."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from ralphd.testing.l2 import RouteFault

pytestmark = [pytest.mark.docker, pytest.mark.ambient]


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
