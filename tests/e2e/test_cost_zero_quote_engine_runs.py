"""A real engine over a zero-quoting stub gateway (moved out of the spend component module: it drives a real engine process with STUB_* settings)."""

from __future__ import annotations

import json
import pytest
from ralphd.engine.state import (
    COST_UNAVAILABLE,
    COST_ZERO_QUOTE_NOTICE,
    format_cost,
)
from tests.flowlib import wait_engine_exit
from tests.event_wait import scaled
from tests.component.spend.test_cost_zero_quote import _FREE_MAP

# the gate runs these nodes, as it ran them below e2e
pytestmark = pytest.mark.gate


def test_a_zero_quoting_run_records_unknown_cost_end_to_end(engine_factory):
    e = engine_factory(job={"on_complete": "exit", "iterations": 6},
                       stub_env={"STUB_ZERO_COST_COUNT": "99"})
    assert wait_engine_exit(e, timeout=scaled(60)) == 0

    metas = [json.loads(p.read_text())
             for p in sorted(e.run_dir.glob("iterations/*/meta.json"))]
    assert metas
    for meta in metas:
        usage = meta["usage"]
        assert usage["totalTokens"] > 0, meta
        assert usage["costPriced"] is False, meta
        assert usage["costZeroQuoted"] is True, meta
        assert "costUSD" not in usage, meta

    status = json.loads((e.run_dir / "status.json").read_text())
    usage = status["usage"]
    assert usage["costStatus"] == "unknown"
    assert "costUSD" not in usage
    assert usage["totalTokens"] > 0
    assert format_cost(usage, decimals=4) == COST_UNAVAILABLE
    assert usage["byPhase"]["worker"]["costStatus"] == "unknown"
    # the engine says so out loud, in the shared wording
    assert COST_ZERO_QUOTE_NOTICE in e.proc.stdout.read()


def test_a_zero_quoting_run_with_a_free_declaration_stays_zero(engine_factory, tmp_path):
    # Task 026: an isolated HOME, not the ambient one -- `check_hat_routes`
    # (task 009) reads `~/.pi/agent/models.json` from whatever HOME the
    # engine inherits, and this container's own ambient HOME has a REAL,
    # populated one for the live agent; a bare ref like "ollama/llama-4"
    # names no provider it declares, so without this override the process
    # aborts at start with EXIT_UNROUTABLE_HAT_MODEL(5) here and only here --
    # a clean dev host has no ambient models.json and never hits this.
    fake_home = tmp_path / "fakehome"
    fake_home.mkdir()
    e = engine_factory(job={"on_complete": "exit", "iterations": 6,
                            "model": "ollama/llama-4", "pricing": _FREE_MAP},
                       stub_env={"STUB_ZERO_COST_COUNT": "99",
                                 "HOME": str(fake_home)})
    assert wait_engine_exit(e, timeout=scaled(60)) == 0

    metas = [json.loads(p.read_text())
             for p in sorted(e.run_dir.glob("iterations/*/meta.json"))]
    assert metas
    for meta in metas:
        assert meta["usage"]["costUSD"] == 0.0, meta
        assert meta["usage"]["costFree"] is True, meta

    usage = json.loads((e.run_dir / "status.json").read_text())["usage"]
    assert "costStatus" not in usage
    assert format_cost(usage) == "$0.00"


def test_a_zero_quoting_run_with_a_rate_reports_derived_money(engine_factory):
    e = engine_factory(job={"on_complete": "exit", "iterations": 6,
                            "model": "aigw-openai/gpt-5", "pricing": _FREE_MAP},
                       stub_env={"STUB_ZERO_COST_COUNT": "99"})
    assert wait_engine_exit(e, timeout=scaled(60)) == 0

    usage = json.loads((e.run_dir / "status.json").read_text())["usage"]
    assert usage["costStatus"] == "derived"
    assert usage["costDerivedUSD"] > 0
    assert "costUSD" not in usage
    assert format_cost(usage, decimals=4).endswith("derived")
