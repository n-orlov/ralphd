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


# Owned below e2e, so not repeated here:
# - a declared-free route keeping a real $0 through the rollup:
#   tests/unit/test_cost_zero_quote.py::test_a_declared_free_route_records_a_real_zero_with_the_declaration
#   and ::test_the_free_declaration_survives_the_rollup;
# - a zero quote with a rate reading as derived money:
#   tests/unit/test_cost_zero_quote.py::test_a_zero_quote_is_derivable_like_an_absent_one
#   and ::test_a_zero_quote_with_derived_money_reads_as_derived_only.
