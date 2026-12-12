"""An unpinned real engine run prices from the observed model id (moved out of the spend component module: it drives a real engine process with STUB_* settings)."""

from __future__ import annotations

import json
import pytest
from tests.conftest import LiveRun
from tests.component.spend.test_price_strategy_derive import (
    GATEWAY_MODEL,
)
from ralphd.engine.state import COST_UNAVAILABLE, format_cost
from tests.flowlib import wait_engine_exit
from tests.event_wait import scaled
from tests.component.spend.test_price_strategy_observed_model import UNKNOWN_REF, OBSERVED_PROVIDER, OBSERVED_MODEL

# the gate runs these nodes, as it ran them below e2e
pytestmark = pytest.mark.gate


@pytest.fixture
def observed_engine(tmp_path):
    procs: list[LiveRun] = []

    def make(job: dict | None = None, stub_env: dict | None = None) -> LiveRun:
        # NO `model` key at all: exactly the job.yaml of a run that lets pi
        # choose, which is where the defect lived.
        defaults = {"run_id": "observed-model-e2e", "iterations": 6,
                    "max_approaches": 1, "on_complete": "exit",
                    "price_strategy": "aws"}
        env = {"STUB_ZERO_COST_COUNT": "99",
               "STUB_MODEL_PROVIDER": OBSERVED_PROVIDER,
               "STUB_MODEL": OBSERVED_MODEL, **(stub_env or {})}
        e = LiveRun(tmp_path, {**defaults, **(job or {})}, env)
        procs.append(e)
        return e

    yield make
    for e in procs:
        e.stop()


def test_an_unpinned_engine_run_reports_derived_money(observed_engine):
    e = observed_engine()
    assert wait_engine_exit(e, timeout=scaled(60)) == 0

    metas = [json.loads(p.read_text())
             for p in sorted(e.run_dir.glob("iterations/*/meta.json"))]
    assert metas
    for meta in metas:
        assert meta["model"] is None, meta          # nothing was requested
        assert meta["modelResolved"] == GATEWAY_MODEL, meta
        assert meta["usage"]["costDerivedUSD"] > 0, meta
        assert meta["usage"]["costDerived"] is True, meta
        assert meta["usage"]["costPriced"] is False, meta

    status = json.loads((e.run_dir / "status.json").read_text())
    assert status["model"] == GATEWAY_MODEL
    usage = status["usage"]
    assert usage["costStatus"] == "derived"
    assert usage["costDerivedUSD"] > 0
    assert "costUSD" not in usage
    rendered = format_cost(usage, decimals=4)
    assert rendered.startswith("~$") and rendered.endswith("derived")


def test_an_engine_run_pinning_an_unknown_ref_stays_unavailable(observed_engine, tmp_path):
    # Task 026: isolated HOME -- see test_cost_zero_quote.py's identical
    # comment; "mystery" names no provider this container's real ambient
    # models.json declares, so check_hat_routes (task 009) would abort the
    # process at start without this override.
    fake_home = tmp_path / "fakehome"
    fake_home.mkdir()
    e = observed_engine({"model": UNKNOWN_REF}, stub_env={"HOME": str(fake_home)})
    assert wait_engine_exit(e, timeout=scaled(60)) == 0
    status = json.loads((e.run_dir / "status.json").read_text())
    # the observed id is recorded (task 012) but deliberately NOT priced
    assert status["model"] == GATEWAY_MODEL
    usage = status["usage"]
    assert usage["costStatus"] == "unknown"
    assert "costDerivedUSD" not in usage
    assert format_cost(usage, decimals=4) == COST_UNAVAILABLE
