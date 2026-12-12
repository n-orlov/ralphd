"""A real engine over the stub pi: an unpriced run records unknown cost, a priced one records cost (moved out of the spend component module: it drives a real engine process with STUB_* settings)."""

from __future__ import annotations

import json
from tests.flowlib import wait_engine_exit
import pytest
from tests.event_wait import scaled

# the gate runs these nodes, as it ran them below e2e
pytestmark = pytest.mark.gate


def test_unpriced_run_records_unknown_cost_in_iteration_meta(engine_factory):
    e = engine_factory(job={"on_complete": "exit", "iterations": 6},
                       stub_env={"STUB_UNPRICED_COUNT": "99"})
    assert wait_engine_exit(e, timeout=scaled(60)) == 0

    metas = [json.loads(p.read_text())
             for p in sorted(e.run_dir.glob("iterations/*/meta.json"))]
    assert metas
    for meta in metas:
        usage = meta["usage"]
        assert usage["totalTokens"] > 0, meta
        assert usage.get("costPriced") is False, meta
        assert "costUSD" not in usage, meta

    # The run-level total is not silently inflated by a fake $0 either.
    status = json.loads((e.run_dir / "status.json").read_text())
    assert status["usage"].get("costUSD", 0) == 0
    assert status["usage"]["totalTokens"] > 0


def test_priced_run_still_records_cost_in_iteration_meta(engine_factory):
    e = engine_factory(job={"on_complete": "exit", "iterations": 6})
    assert wait_engine_exit(e, timeout=scaled(60)) == 0

    metas = [json.loads(p.read_text())
             for p in sorted(e.run_dir.glob("iterations/*/meta.json"))]
    assert metas
    for meta in metas:
        assert meta["usage"]["costUSD"] > 0, meta
        assert meta["usage"]["costPriced"] is True, meta
    status = json.loads((e.run_dir / "status.json").read_text())
    assert status["usage"]["costUSD"] > 0
