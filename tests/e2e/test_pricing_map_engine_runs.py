"""A real engine run with unpriced stub traffic and a pricing map in job.yaml (moved out of the spend component module: it drives a real engine process with STUB_* settings)."""

from __future__ import annotations

import json
import pytest
from ralphd.engine.state import format_cost
from tests.flowlib import wait_engine_exit
from tests.event_wait import scaled
from tests.unit.test_pricing_map import MAP

# Task cure-01-01 (requirement I): the one engine-exit wait in this module,
# named once. The black-box node below drives a six-iteration `STUB_SLEEP`-less
# stub run and needs 0.67 s of `call` time when it runs alone (measured at this
# tree, `--durations`, both parametrizations 0.67 s) -- but its wait used to be
# a bare `timeout=60`, and under `-n 8 --dist loadfile` that expired:
# one red in the fast lane at code sha `f6781b15`, `--durations` recording
# `60.00s call` plus the fixture's `10.00s teardown` to kill the child. Same
# shape as the two engine-exit waits cured in `f6781b15` itself. 180 s is ~270x
# what the node needs alone and still far inside the 20-minute ceiling this
# run's rules put on any process wait, so a genuinely stuck engine still fails
# here rather than hanging the lane -- and the assertion it guards (`== 0`, the
# engine exiting cleanly) is untouched.
ENGINE_EXIT_WAIT_S = 180

# the gate runs these nodes, as it ran them below e2e
pytestmark = pytest.mark.gate


# A model with no rate anywhere staying `unknown` under a map is owned by
# tests/unit/test_pricing_map.py::test_unpriced_messages_without_a_rate_stay_unknown_even_with_a_map;
# this node keeps only the end-to-end path a job.yaml map takes to derived money.
def test_unpriced_run_with_a_pricing_map(engine_factory, tmp_path):
    # Task 026: isolated HOME -- see test_cost_zero_quote.py's identical
    # comment: an empty (no models.json) HOME makes check_hat_routes skip,
    # whatever the host's ambient models.json declares.
    fake_home = tmp_path / "fakehome"
    fake_home.mkdir()
    e = engine_factory(job={"on_complete": "exit", "iterations": 6,
                            "model": "aigw-openai/gpt-5", "pricing": MAP},
                       stub_env={"STUB_UNPRICED_COUNT": "99",
                                 "HOME": str(fake_home)})
    assert wait_engine_exit(e, timeout=scaled(ENGINE_EXIT_WAIT_S)) == 0

    metas = [json.loads(p.read_text())
             for p in sorted(e.run_dir.glob("iterations/*/meta.json"))]
    assert metas
    for meta in metas:
        usage = meta["usage"]
        assert usage["totalTokens"] > 0, meta
        assert usage["costPriced"] is False, meta
        assert "costUSD" not in usage, "derived money must never enter costUSD"
        # stub pi bills 100 input + 10 output per iteration, aliased to
        # openai/gpt-5: 100*1.25/1e6 + 10*10/1e6 = 0.000225
        assert usage["costDerivedUSD"] == 0.000225, meta
        assert usage["costDerived"] is True, meta

    status = json.loads((e.run_dir / "status.json").read_text())
    usage = status["usage"]
    assert usage["costStatus"] == "derived"
    assert usage["costDerivedUSD"] == round(0.000225 * len(metas), 6)
    assert format_cost(usage, decimals=4).endswith("derived")
