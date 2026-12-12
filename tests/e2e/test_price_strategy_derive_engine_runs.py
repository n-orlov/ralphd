"""A real engine run under the aws price strategy (moved out of the spend component module: it drives a real engine process with STUB_* settings)."""

from __future__ import annotations

import json
import pytest
from tests.conftest import LiveRun
from ralphd.engine import pricing_aws as aws
from ralphd.engine.state import COST_UNAVAILABLE, format_cost
from tests.flowlib import wait_engine_exit
from tests.event_wait import scaled
from tests.component.spend.test_price_strategy_derive import GATEWAY_MODEL

# the gate runs these nodes, as it ran them below e2e
pytestmark = pytest.mark.gate


@pytest.fixture
def price_engine(tmp_path):
    procs: list[LiveRun] = []
    # Isolated HOME, for the reason spelled out in test_model_id_recorded.py's
    # `model_engine`: every engine here runs on `GATEWAY_MODEL`, and
    # `check_hat_routes` would abort it at start (exit 5) on any host whose
    # own `$HOME/.pi/agent/models.json` declares no `amazon-bedrock` provider.
    fixture_home = tmp_path / "fixture-home"
    fixture_home.mkdir()

    def make(job: dict | None = None, stub_env: dict | None = None) -> LiveRun:
        defaults = {"run_id": "price-derive-e2e", "iterations": 6,
                    "max_approaches": 1, "on_complete": "exit",
                    "model": GATEWAY_MODEL}
        env = {"HOME": str(fixture_home), **(stub_env or {})}
        e = LiveRun(tmp_path, {**defaults, **(job or {})}, env)
        procs.append(e)
        return e

    yield make
    for e in procs:
        e.stop()


def test_a_zero_quoting_run_over_a_gateway_id_reports_derived_money(price_engine):
    """The headline case: no operator pricing map at all, `price_strategy:
    aws`, a gateway-shaped Bedrock id and a gateway that quotes $0 for real
    tokens -- exactly the v0.6 self-development run's own route."""
    e = price_engine({"price_strategy": "aws"},
                     stub_env={"STUB_ZERO_COST_COUNT": "99"})
    assert wait_engine_exit(e, timeout=scaled(60)) == 0

    metas = [json.loads(p.read_text())
             for p in sorted(e.run_dir.glob("iterations/*/meta.json"))]
    assert metas
    for meta in metas:
        usage = meta["usage"]
        assert usage["costDerivedUSD"] > 0, meta
        assert usage["costDerived"] is True, meta
        assert usage["costPriced"] is False, meta
        assert "costUSD" not in usage, meta

    usage = json.loads((e.run_dir / "status.json").read_text())["usage"]
    assert usage["costStatus"] == "derived"
    assert usage["costDerivedUSD"] > 0
    assert "costUSD" not in usage
    rendered = format_cost(usage, decimals=4)
    assert rendered.startswith("~$") and rendered.endswith("derived")


def test_the_same_run_without_the_strategy_stays_unavailable(price_engine):
    e = price_engine(stub_env={"STUB_ZERO_COST_COUNT": "99"})
    assert wait_engine_exit(e, timeout=scaled(60)) == 0
    usage = json.loads((e.run_dir / "status.json").read_text())["usage"]
    assert usage["costStatus"] == "unknown"
    assert "costDerivedUSD" not in usage
    assert format_cost(usage, decimals=4) == COST_UNAVAILABLE


def test_get_config_names_the_table_that_may_price_a_live_run(price_engine):
    e = price_engine({"price_strategy": "aws", "on_complete": "idle"})
    e.wait_api()
    status, doc = e.api("GET", "/config")
    assert status == 200
    assert doc["priceTables"]["names"] == [aws.TABLE_NAME]
    assert doc["priceTables"]["answers"] == aws.TABLE_NAME
    assert doc["priceTables"]["tables"][0]["asOf"] == aws.AS_OF
