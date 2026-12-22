"""E.7: a $0 quote on a subscription route is not an anomaly worth a warning.

`runner._accumulate_cost` used to log `COST_ZERO_QUOTE_NOTICE` for any $0 quote
next to billed tokens, because the billing basis is stamped only after the
runner has finished. The loop now tells the runner the call's effective basis
before it runs (`runner.run(billing_basis=...)`), and the runner reads it before
accumulating. These tests drive the notice through that path: the loop's own
keyword from a `JobConfig`, then the runner's accounting of a pi message, then
the stamped, folded usage through `state.cost_breakdown`.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from ralphd.engine import state
from ralphd.engine.config import JobConfig
from ralphd.engine.loop import LoopSupervisor
from ralphd.engine.runner import (IterationResult, _accumulate_cost,
                                  _scan_assistant_message)

SUB_PAYER, GW_PAYER = "Example subscription", "Example gateway"
# A pi message the route priced at exactly $0 next to 1000 billed tokens.
ZERO_QUOTE_MSG = {
    "role": "assistant", "model": "example-model", "provider": "example-gw",
    "stopReason": "stop", "content": [{"type": "text", "text": "ok"}],
    "usage": {"input": 100, "output": 50, "cacheRead": 850,
              "totalTokens": 1000, "cost": {"total": 0}}}
NOTICE = state.COST_ZERO_QUOTE_NOTICE


def _billing(basis: str, harness: str = "pi") -> dict:
    return {"payer": GW_PAYER, "basis": basis, "profile": "example",
            "harness": harness, "subscription_payer": SUB_PAYER}


def _notices(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records
            if r.levelno == logging.WARNING and NOTICE in r.getMessage()]


def _account(basis: str | None, caplog) -> IterationResult:
    """One zero-quoted pi message, accounted for a call whose effective basis
    is `basis` (None: a run without `billing`)."""
    result = IterationResult(billing_basis=basis)
    with caplog.at_level(logging.WARNING, logger="ralphd.runner"):
        _scan_assistant_message(dict(ZERO_QUOTE_MSG), result,
                                model="example-gw/example-model")
    return result


# ------------------------------------------------- the loop tells the runner

@pytest.mark.parametrize("basis", ["subscription", "metered", "chargeback"])
def test_the_loop_hands_the_runner_the_hats_effective_basis(basis):
    sup = LoopSupervisor.__new__(LoopSupervisor)
    sup.cfg = JobConfig(run_id="r", billing=_billing(basis))
    assert sup._billing_basis_kw("pi", "example-gw/example-model") == {
        "billing_basis": basis}


def test_a_run_without_billing_hands_the_runner_nothing():
    sup = LoopSupervisor.__new__(LoopSupervisor)
    sup.cfg = JobConfig(run_id="r")
    assert sup._billing_basis_kw("pi", None) == {}


def test_a_pi_hat_under_a_claude_code_profile_gets_the_metered_basis():
    sup = LoopSupervisor.__new__(LoopSupervisor)
    sup.cfg = JobConfig(run_id="r", billing=_billing("subscription",
                                                     harness="claude-code"))
    assert sup._billing_basis_kw("pi", None) == {"billing_basis": "metered"}
    assert sup._billing_basis_kw("claude-code", None) == {
        "billing_basis": "subscription"}


# ------------------------------------------------- the log under each basis

def test_a_zero_quote_under_a_subscription_basis_logs_no_notice(caplog):
    result = _account("subscription", caplog)
    assert _notices(caplog) == []
    # the usage still records what the provider did: nothing is relabelled
    assert result.usage["costZeroQuoted"] is True
    assert result.usage["costPriced"] is False


@pytest.mark.parametrize("basis", ["metered", "chargeback"])
def test_a_zero_quote_under_a_paid_basis_warns_as_before(basis, caplog):
    result = _account(basis, caplog)
    [line] = _notices(caplog)
    assert "example-gw/example-model" in line and "2000 tokens" in line
    assert result.usage["costZeroQuoted"] is True


def test_a_zero_quote_in_a_run_without_billing_warns_as_before(caplog):
    _account(None, caplog)
    assert len(_notices(caplog)) == 1


def test_a_declared_free_route_still_logs_no_notice_under_any_basis(caplog):
    class _Free:
        def is_free(self, model):
            return True

        def derive(self, usage, model):
            return None

    for basis in ("subscription", "metered", "chargeback", None):
        result = IterationResult(billing_basis=basis)
        _accumulate_cost(dict(ZERO_QUOTE_MSG["usage"]), result,
                         pricing=_Free(), model="example-gw/example-model")
        assert result.usage["costFree"] is True
    assert _notices(caplog) == []


# ------------------------------------------------- the breakdown is unchanged

def _fold(total: dict, usage: dict, model: str) -> None:
    LoopSupervisor._merge_usage(total, usage)
    state.accumulate_payer_usage(total, usage, model=model)


def _breakdown(tmp_path: Path, usage: dict) -> dict:
    run = tmp_path / "run"
    run.mkdir()
    (run / "status.json").write_text(json.dumps({"usage": usage}))
    return state.cost_breakdown(run)


def test_cost_breakdown_for_a_mixed_subscription_and_metered_run(tmp_path, caplog):
    total: dict = {}
    sub = _account("subscription", caplog).usage
    state.stamp_billing(sub, SUB_PAYER, "subscription")
    metered = IterationResult(billing_basis="metered")
    metered_msg = {**ZERO_QUOTE_MSG, "usage": {
        "input": 10, "output": 5, "totalTokens": 15, "cost": {"total": 1.5}}}
    _scan_assistant_message(metered_msg, metered,
                            model="example-gw/example-model")
    state.stamp_billing(metered.usage, GW_PAYER, "metered")
    _fold(total, sub, "example-sub/example-model")
    _fold(total, metered.usage, "example-gw/example-model")

    # The subscription's $0 is its declared price, not an anomaly: no notice
    # in the breakdown, and the metered money is the whole spend.
    assert state.is_zero_quote(total) is False
    bd = _breakdown(tmp_path, total)
    assert bd["notices"] == []
    assert not any(ln.startswith("!!") for ln in state.cost_breakdown_lines(bd))
    assert bd["costDisplay"] == "$1.5000"
    assert set(total["byPayer"]) == {SUB_PAYER, GW_PAYER}
    assert total["byPayer"][SUB_PAYER]["basis"] == "subscription"
    assert total["byPayer"][GW_PAYER]["basis"] == "metered"
    assert _notices(caplog) == []


# What a 0.42 run recorded for a zero quote it priced as $0: unstamped.
LEGACY_ZERO = {"input": 100, "output": 50, "cacheRead": 850,
               "totalTokens": 1000, "costUSD": 0, "costPriced": True}


def test_cost_breakdown_for_a_legacy_unstamped_zero_quote_bucket(tmp_path):
    # A run without `billing` is never stamped: its $0 stays the anomaly in
    # the breakdown, exactly as in 0.42.
    total: dict = {}
    LoopSupervisor._merge_usage(total, dict(LEGACY_ZERO))
    assert "payer" not in total and "byPayer" not in total
    assert state.is_zero_quote(total) is True
    bd = _breakdown(tmp_path, total)
    assert bd["notices"] == [NOTICE]


def test_a_stamped_subscription_bucket_keeps_its_zero_quote_exemption():
    assert state.is_zero_quote(dict(LEGACY_ZERO)) is True
    stamped = state.stamp_billing(dict(LEGACY_ZERO), SUB_PAYER, "subscription")
    assert state.is_zero_quote(stamped) is False
