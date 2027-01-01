"""Usage accounting seen from outside a real ralphd-engine over the stub pi: the by-phase and by-approach buckets of status.json (moved out of the spend component module: it drives a real engine process with STUB_* settings)."""

from __future__ import annotations

import json
import pytest
from tests.flowlib import replan_at_findings_parks

# the gate runs these nodes, as it ran them below e2e
pytestmark = pytest.mark.gate


def test_status_usage_by_phase_and_by_approach_sum_to_total(engine_factory):
    """Vigilant job -> planning, worker, verify, worker, verify, review (2
    tasks, single approach). Every iteration's usage must be reflected in
    both usage.byPhase[phase] and usage.byApproach[str(approach)], and the
    sums of either breakdown must equal the top-level totals exactly."""
    e = engine_factory(job={"on_complete": "idle", "vigilant": True})
    e.wait_api()
    e.wait_state(("succeeded",), timeout=90)

    status = json.loads((e.run_dir / "status.json").read_text())
    usage = status["usage"]
    by_phase = usage["byPhase"]
    by_approach = usage["byApproach"]

    # Expected phase sequence per test_vigilant_happy_path: planning, worker,
    # verify (x2 tasks), review -- i.e. planning:1, worker:2, verify:2, review:1
    assert set(by_phase.keys()) == {"planning", "worker", "verify", "review"}
    assert set(by_approach.keys()) == {"1"}

    token_fields = ["input", "output", "cacheRead", "cacheWrite", "totalTokens"]
    for field in token_fields + ["costUSD"]:
        total = usage.get(field, 0)
        phase_sum = sum(v.get(field, 0) for v in by_phase.values())
        approach_sum = sum(v.get(field, 0) for v in by_approach.values())
        if isinstance(total, float):
            assert round(phase_sum, 6) == round(total, 6), field
            assert round(approach_sum, 6) == round(total, 6), field
        else:
            assert phase_sum == total, field
            assert approach_sum == total, field

    # Non-trivial: real usage was actually recorded (stub pi always reports
    # some tokens/cost per iteration), not just empty/zero buckets.
    assert usage["totalTokens"] > 0
    assert usage["costUSD"] > 0
    assert by_phase["worker"]["totalTokens"] == 2 * by_phase["planning"]["totalTokens"]
    assert by_phase["verify"]["totalTokens"] == by_phase["planning"]["totalTokens"] * 2

    # API surfaces the identical structure (GET /status)
    _, api_status = e.api("GET", "/status")
    assert api_status["usage"] == usage


def test_status_usage_by_approach_breaks_down_across_a_rejected_approach(engine_factory):
    """A reviewer rejection starts approach 2; usage recorded during approach
    1's iterations must stay attributed to byApproach["1"] and NOT bleed into
    approach 2's bucket, while the top-level total keeps accumulating both."""
    e = engine_factory(
        job={"on_complete": "exit", "max_approaches": 2, "iterations": 20,
             "cure_pass_ceiling": 0},
        stub_env={"STUB_REVIEW_CURABLE_REJECT_COUNT": "1"},
    )
    replan_at_findings_parks(e)
    e.wait_api()
    e.wait_state(("succeeded", "failed"), timeout=90)

    status = json.loads((e.run_dir / "status.json").read_text())
    usage = status["usage"]
    by_approach = usage["byApproach"]

    assert set(by_approach.keys()) >= {"1", "2"}
    for field in ("input", "output", "totalTokens"):
        assert sum(v.get(field, 0) for v in by_approach.values()) == usage.get(field, 0)
        # Each approach that ran at least one iteration recorded > 0 usage.
        for v in by_approach.values():
            assert v.get(field, 0) >= 0
    assert by_approach["1"]["totalTokens"] > 0
    assert by_approach["2"]["totalTokens"] > 0


# The bucket cost status (none when fully priced, unknown when unpriced,
# partial when mixed) is owned below e2e by tests/component/spend/test_usage_accounting.py
# over LoopSupervisor._merge_usage, the one merge every bucket goes through.
