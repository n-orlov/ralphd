"""Black-box tests for per-phase/per-approach usage accounting (PRD req 19).

Reuses tests/conftest.py's `engine_factory`/`LiveRun` harness: launches a
real `ralphd-engine` with the stub `pi`, then observes strictly from the
outside (HTTP API + run-dir files).
"""

from __future__ import annotations



from ralphd.engine.loop import LoopSupervisor







# --- task 050 (#10): priced/unpriced mixes in a bucket -------------------
#
# Unit level over the one shared merge helper (every bucket -- total, byPhase,
# byApproach -- goes through it), then black-box over the real engine.

PRICED = {"input": 100, "output": 10, "totalTokens": 110,
          "costUSD": 0.01, "costPriced": True}
UNPRICED = {"input": 100, "output": 10, "totalTokens": 110, "costPriced": False}
NO_TRAFFIC = {"input": 0, "output": 0, "totalTokens": 0, "costUSD": 0}


def _merge(*usages: dict) -> dict:
    bucket: dict = {}
    for u in usages:
        LoopSupervisor._merge_usage(bucket, dict(u))
    return bucket


def test_fully_priced_bucket_carries_no_cost_status_marker():
    bucket = _merge(PRICED, PRICED)
    assert bucket["costUSD"] == 0.02
    assert "costStatus" not in bucket, "a fully priced bucket is unchanged"
    assert "costPriced" not in bucket, "the per-iteration marker is not a counter"


def test_no_traffic_bucket_carries_no_cost_status_marker():
    bucket = _merge(NO_TRAFFIC, NO_TRAFFIC)
    assert bucket == {"input": 0, "output": 0, "totalTokens": 0, "costUSD": 0}


def test_fully_unpriced_bucket_is_unknown_and_has_no_cost():
    bucket = _merge(UNPRICED, UNPRICED)
    assert bucket["costStatus"] == "unknown"
    assert "costUSD" not in bucket, "unknown cost must not read as $0"
    assert bucket["totalTokens"] == 220


def test_unpriced_iterations_plus_no_traffic_zeros_stay_unknown():
    """A truthful $0 from a no-traffic iteration does not make the bucket's
    unknown cost knowable."""
    bucket = _merge(NO_TRAFFIC, UNPRICED)
    assert bucket["costStatus"] == "unknown"
    assert bucket["costUSD"] == 0


def test_mixed_bucket_is_partial_and_keeps_the_priced_subtotal():
    for order in ((PRICED, UNPRICED), (UNPRICED, PRICED)):
        bucket = _merge(*order)
        assert bucket["costStatus"] == "partial", order
        assert bucket["costUSD"] == 0.01, "partial == priced subtotal only"
        assert bucket["totalTokens"] == 220


def test_a_partially_unpriced_iteration_makes_the_bucket_partial():
    """An iteration that itself mixed priced and unpriced messages carries
    costUSD together with costPriced false (task 049)."""
    bucket = _merge({"totalTokens": 110, "costUSD": 0.02, "costPriced": False})
    assert bucket["costStatus"] == "partial"
    assert bucket["costUSD"] == 0.02


def test_cost_status_is_monotone_once_something_is_unknown():
    bucket = _merge(UNPRICED, PRICED, PRICED)
    assert bucket["costStatus"] == "partial", "a later price cannot erase unknown"
    bucket = _merge(PRICED, UNPRICED, PRICED)
    assert bucket["costStatus"] == "partial"
    bucket = _merge(UNPRICED, NO_TRAFFIC)
    assert bucket["costStatus"] == "unknown"






