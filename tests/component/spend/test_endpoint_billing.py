"""E.6 (billing): the declared billing basis is decided per hat and model.

A profile's `anthropic_compatible` block opts a claude-code hat into an
Anthropic-compatible endpoint by its resolved model ref. Every site that forced
`subscription` for the harness (`resolve_billing`, `_job_billing`,
`normalize_billing`, `JobConfig.billing_for`, `notional_hats` and the claude-code
runner's cost accounting) now takes that model into account:

* an opted-in hat bills the block's basis (`metered` or `chargeback`) under the
  profile's payer, never `subscription`;
* the SDK's `total_cost_usd` is a list price and is counted in none of
  `costUSD`, `costDerivedUSD` and `listEquivalentUSD`; the cost is derived once
  from the operator's rate for the ralphd ref, or recorded unknown;
* a hat with a tier rung on a subscription route stays potentially notional.

Without the opt-in every one of these answers is the 0.42 one. Provider and
model names are invented; no test spends money or waits on a clock.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

import pytest

from ralphd.cli import llm_profiles
from ralphd.cli.main import _job_billing
from ralphd.engine import spend_caps, state
from ralphd.engine.config import MODEL_HATS, JobConfig, normalize_billing
from ralphd.engine.pricing import PricingMap
from ralphd.engine.runner import ClaudeCodeRunner, IterationResult
from tests.conftest import make_supervisor

MAPPED = "example/glm-x"
ENDPOINT_NAME = "glm-x-endpoint-name"
ORDINARY = "anthropic/claude-opus-5"
BASE_ENV = "EXAMPLE_ANTHROPIC_ENDPOINT"
TOKEN_ENV = "EXAMPLE_ANTHROPIC_CRED"
BLOCK = {"baseUrlEnv": BASE_ENV, "tokenEnv": TOKEN_ENV, "billing": "metered",
         "models": {MAPPED: ENDPOINT_NAME}}
CHARGEBACK = {**BLOCK, "billing": "chargeback"}
BILLING = {"payer": "team-x", "basis": "subscription", "profile": "demo",
           "harness": "claude-code"}
SDK_LIST_PRICE = 9.99
# Per million tokens: 1M input at 2 and 100k output at 10 is exactly $3.
RATE = {"models": {MAPPED: {"input": 2.0, "output": 10.0}}}
TOKENS = {"input": 1_000_000, "output": 100_000, "cacheRead": 0, "cacheWrite": 0,
          "totalTokens": 1_100_000}


def _job(model: str | None = MAPPED, block: dict | None = BLOCK, *,
         billing: dict | None = BILLING, tiers_table: dict | None = None,
         harness: str = "claude-code") -> JobConfig:
    return JobConfig(model=model, harnesses={h: harness for h in MODEL_HATS},
                     model_tiers=tiers_table or {}, billing=billing,
                     anthropic_compatible=block or {})


# -- JobConfig.billing_for and normalize_billing ----------------------------------

def test_an_opted_in_model_bills_the_blocks_basis_under_the_profiles_payer():
    job = _job()
    assert job.billing_for("claude-code", MAPPED) == ("team-x", "metered")
    assert _job(block=CHARGEBACK).billing_for("claude-code", MAPPED) == (
        "team-x", "chargeback")


def test_an_unmapped_model_or_no_model_keeps_the_subscription_stamp():
    job = _job()
    assert job.billing_for("claude-code", ORDINARY) == ("team-x", "subscription")
    assert job.billing_for("claude-code", "example/other") == ("team-x", "subscription")
    assert job.billing_for("claude-code", None) == ("team-x", "subscription")
    assert job.billing_for("claude-code") == ("team-x", "subscription")


def test_without_the_block_a_mapped_looking_ref_stays_on_the_subscription():
    job = _job(block=None)
    assert job.billing_for("claude-code", MAPPED) == ("team-x", "subscription")


def test_a_non_claude_code_hat_is_never_an_endpoint_route():
    job = _job(billing={**BILLING, "harness": "pi", "basis": "metered",
                        "payer": "gw", "profile": "gw"})
    assert job.billing_for("pi", MAPPED) == ("gw", "metered")
    assert job.endpoint_route("pi", MAPPED) is False
    assert job.endpoint_route("codex", MAPPED) is False
    assert job.endpoint_route("claude-code", MAPPED) is True
    assert job.endpoint_route("claude-code", ORDINARY) is False


def test_an_opted_in_hat_under_a_pi_profile_pays_the_profiles_payer_others_the_subscription_payer():
    pi_billing = {"payer": "gw-payer", "basis": "metered", "profile": "gw",
                  "harness": "pi"}
    job = _job(billing=pi_billing)
    assert job.billing_for("claude-code", MAPPED) == ("gw-payer", "metered")
    assert job.billing_for("claude-code", ORDINARY) == (
        job.billing["subscription_payer"], "subscription")


def test_an_unstamped_run_stamps_nothing_even_for_an_opted_in_hat():
    assert _job(billing=None).billing_for("claude-code", MAPPED) is None


def test_normalize_billing_keeps_the_endpoint_basis_of_a_mapped_default_model():
    stored = {**BILLING, "basis": "metered"}
    assert normalize_billing(stored, model=MAPPED,
                             anthropic_compatible=BLOCK)["basis"] == "metered"
    # a different stored basis is repaired to the block's, as 0.42 repaired to
    # subscription
    assert normalize_billing({**BILLING, "basis": "chargeback"}, model=MAPPED,
                             anthropic_compatible=BLOCK)["basis"] == "metered"
    # an unmapped default model, or no block: the 0.42 repair to subscription
    assert normalize_billing(stored, model=ORDINARY,
                             anthropic_compatible=BLOCK)["basis"] == "subscription"
    assert normalize_billing(stored, model=MAPPED)["basis"] == "subscription"
    assert normalize_billing(stored)["basis"] == "subscription"


def test_a_job_config_normalises_its_billing_against_its_own_block():
    assert _job(billing={**BILLING, "basis": "metered"}).billing["basis"] == "metered"
    assert _job(model=ORDINARY, billing={**BILLING, "basis": "metered"}
                ).billing["basis"] == "subscription"


# -- resolve_billing (profile validation) -----------------------------------------

def _resolve(raw, *, model=MAPPED, block=BLOCK, harness="claude-code"):
    return llm_profiles.resolve_billing(
        raw, label="llm profile 'demo'", harness=harness, default_payer="demo",
        model=model, anthropic_compatible=block)


def test_a_profile_whose_default_model_is_mapped_bills_the_blocks_basis():
    assert _resolve(None) == {"payer": "demo", "basis": "metered"}
    assert _resolve({"payer": "team-x", "basis": "metered"}) == {
        "payer": "team-x", "basis": "metered"}
    assert _resolve(None, block=CHARGEBACK)["basis"] == "chargeback"


def test_a_profile_basis_that_contradicts_the_mapped_default_is_refused():
    with pytest.raises(llm_profiles.ProfileError, match="Anthropic-compatible"):
        _resolve({"basis": "subscription"})
    with pytest.raises(llm_profiles.ProfileError, match="Anthropic-compatible"):
        _resolve({"basis": "chargeback"})


def test_an_unmapped_default_or_no_block_still_forces_subscription():
    assert _resolve(None, model=ORDINARY)["basis"] == "subscription"
    assert _resolve(None, block=None)["basis"] == "subscription"
    for kwargs in ({"model": ORDINARY}, {"block": None}):
        with pytest.raises(llm_profiles.ProfileError, match="always bills"):
            _resolve({"basis": "metered"}, **kwargs)


def test_a_profile_file_with_a_mapped_default_resolves_to_the_blocks_basis(tmp_path):
    reg = tmp_path / "reg"
    (reg / "llm-profiles").mkdir(parents=True)
    (reg / "llm-profiles" / "demo.yaml").write_text(
        "harness: claude-code\n"
        f"model: {MAPPED}\n"
        "billing:\n  payer: team-x\n"
        "anthropic_compatible:\n"
        f"  base_url_env: {BASE_ENV}\n  token_env: {TOKEN_ENV}\n"
        "  billing: chargeback\n"
        f"  models:\n    {MAPPED}: {ENDPOINT_NAME}\n")
    assert llm_profiles.resolve_profile("demo", reg)["billing"] == {
        "payer": "team-x", "basis": "chargeback"}


# -- _job_billing (ralphctl start) -------------------------------------------------

def _args(model=None, basis=None, payer=None) -> argparse.Namespace:
    return argparse.Namespace(llm="demo", model=model, billing_basis=basis,
                              billing_payer=payer)


def _profile(model: str | None, block: dict | None = BLOCK) -> dict:
    mapped_default = bool(block and model in block["models"])
    return {"harness": "claude-code", "model": model,
            "anthropic_compatible": block or {},
            "billing": {"payer": "team-x",
                        "basis": block["billing"] if mapped_default else "subscription"}}


def test_start_bills_a_mapped_default_model_on_the_blocks_basis():
    out = _job_billing(_args(), _profile(MAPPED), {})
    assert (out["payer"], out["basis"], out["harness"]) == ("team-x", "metered",
                                                            "claude-code")


def test_start_moving_the_model_off_or_onto_the_endpoint_moves_the_basis():
    assert _job_billing(_args(model=ORDINARY), _profile(MAPPED), {})["basis"] == "subscription"
    assert _job_billing(_args(model=MAPPED), _profile(ORDINARY), {})["basis"] == "metered"


def test_start_refuses_a_basis_flag_that_contradicts_the_route():
    with pytest.raises(SystemExit):
        _job_billing(_args(basis="subscription"), _profile(MAPPED), {})
    with pytest.raises(SystemExit):
        _job_billing(_args(model=ORDINARY, basis="metered"), _profile(MAPPED), {})
    ok = _job_billing(_args(basis="metered"), _profile(MAPPED), {})
    assert ok["basis"] == "metered"


def test_start_without_the_block_forces_subscription_as_before():
    assert _job_billing(_args(), _profile(MAPPED, None), {})["basis"] == "subscription"
    with pytest.raises(SystemExit):
        _job_billing(_args(basis="metered"), _profile(MAPPED, None), {})


# -- notional_hats -----------------------------------------------------------------

def test_hats_all_on_opted_in_models_are_not_notional():
    assert spend_caps.notional_hats(_job()) == set()


def test_a_hat_with_one_tier_rung_on_the_subscription_is_potentially_notional():
    tiers_table = {"worker": {"normal": {"model": MAPPED}, "hard": {"model": ORDINARY}}}
    out = spend_caps.notional_hats(_job(tiers_table=tiers_table))
    assert out == {"worker", spend_caps.TOTAL}


def test_a_hat_whose_every_rung_is_opted_in_is_not_notional():
    tiers_table = {"worker": {"normal": {"model": MAPPED}, "hard": {"model": MAPPED}}}
    assert spend_caps.notional_hats(_job(tiers_table=tiers_table)) == set()


def test_without_the_block_every_claude_code_hat_is_notional_as_before():
    assert spend_caps.notional_hats(_job(block=None)) == {
        *MODEL_HATS, spend_caps.TOTAL}


def test_pi_hats_keep_their_declared_basis():
    metered = {"payer": "gw", "basis": "metered", "profile": "gw", "harness": "pi"}
    free = {**metered, "basis": "free"}
    assert spend_caps.notional_hats(_job(harness="pi", billing=metered)) == set()
    assert spend_caps.notional_hats(_job(harness="pi", billing=free)) == {
        *MODEL_HATS, spend_caps.TOTAL}


# -- the claude-code runner's cost accounting ---------------------------------------

def _wiring(cfg_dir: Path, block: dict | None) -> Path:
    cfg_dir.mkdir(parents=True, exist_ok=True)
    doc: dict = {"mode": "demo", "env": {}, "mounts": []}
    if block is not None:
        doc["anthropicCompatible"] = block
    (cfg_dir / "llm-wiring.json").write_text(json.dumps(doc))
    return cfg_dir


def _runner(tmp_path: Path, mp, model: str, block: dict | None = BLOCK,
            pricing: dict | None = RATE):
    """A `ClaudeCodeRunner` after `run()` for `model` (the spawn replaced by a
    recorder): `(runner, the result the child would have filled)`."""
    seen: dict = {}

    async def fake_run_child(self, cmd, env, prompt, transcript, result, *a, **kw):
        seen["result"] = result
        return result

    mp.setattr(ClaudeCodeRunner, "_run_child", fake_run_child)
    mp.setattr(ClaudeCodeRunner, "_child_uid", staticmethod(lambda: 1000))
    mp.setenv(BASE_ENV, "https://anthropic.example.invalid")
    mp.setenv(TOKEN_ENV, "endpoint-bearer-FOR-TESTS-ONLY-0301")
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    it = tmp_path / "it"
    it.mkdir(exist_ok=True)
    runner = ClaudeCodeRunner(ws, config_dir=_wiring(tmp_path / "cfg", block),
                              pricing=PricingMap.from_config(pricing))
    runner._last_rate_limit = {"status": "allowed_warning", "utilization": 0.9}
    asyncio.run(runner.run("p", it / "output.jsonl", model=model, timeout_s=60))
    return runner, seen["result"]


def _message_end(provider: str, model: str, usage: dict | None = None) -> dict:
    return {"role": "assistant", "content": [{"type": "text", "text": "ok"}],
            "usage": dict(usage or TOKENS), "provider": provider, "model": model,
            "stopReason": "stop"}


def _message(runner, result, ref: str) -> None:
    # the wrapper reports the ENDPOINT's model name, never the ralphd ref
    runner._scan_message_end(_message_end("example", ENDPOINT_NAME), result,
                             runner.pricing, ref)


def _result_message(runner, result, cost: float = SDK_LIST_PRICE) -> None:
    runner._absorb_raw({"kind": "ResultMessage", "total_cost_usd": cost}, result)


def test_an_opted_in_priced_model_counts_the_derived_cost_once_and_not_the_sdk_price(
        tmp_path, monkeypatch):
    runner, result = _runner(tmp_path, monkeypatch, MAPPED)
    _message(runner, result, MAPPED)
    _result_message(runner, result)
    usage = result.usage
    assert usage["costUSD"] == pytest.approx(3.0)
    assert usage["costPriced"] is True
    assert usage["costBasis"] == state.COST_BASIS_METERED
    for absent in ("listEquivalentUSD", "costDerivedUSD", "costFree"):
        assert absent not in usage
    assert runner.sdk_total_cost_usd == SDK_LIST_PRICE
    # a second message is derived on its own tokens, the SDK figure never added
    _message(runner, result, MAPPED)
    _result_message(runner, result, 100.0)
    assert result.usage["costUSD"] == pytest.approx(6.0)
    assert "listEquivalentUSD" not in result.usage


def test_an_opted_in_unpriced_model_records_the_cost_as_unknown(tmp_path, monkeypatch):
    runner, result = _runner(tmp_path, monkeypatch, MAPPED,
                             pricing={"models": {"example/other": {"input": 1.0,
                                                                   "output": 1.0}}})
    _message(runner, result, MAPPED)
    _result_message(runner, result)
    usage = result.usage
    assert "costUSD" not in usage
    assert usage["costPriced"] is False
    assert usage["costDerived"] is False
    for absent in ("costDerivedUSD", "listEquivalentUSD", "costFree"):
        assert absent not in usage
    assert usage["costBasis"] == state.COST_BASIS_METERED
    assert state.cost_source(usage) == state.COST_SOURCE_UNAVAILABLE


def test_a_rate_quoted_only_for_the_endpoints_model_name_is_not_used(
        tmp_path, monkeypatch):
    runner, result = _runner(tmp_path, monkeypatch, MAPPED,
                             pricing={"models": {ENDPOINT_NAME: {"input": 2.0,
                                                                 "output": 10.0}}})
    _message(runner, result, MAPPED)
    assert "costUSD" not in result.usage
    assert result.usage["costPriced"] is False


def test_the_rate_is_found_by_the_ralphd_ref_though_the_endpoint_name_has_none(
        tmp_path, monkeypatch):
    runner, result = _runner(tmp_path, monkeypatch, MAPPED)
    assert runner.pricing.table_for(ENDPOINT_NAME) != runner.pricing.table_for(MAPPED)
    _message(runner, result, MAPPED)
    assert result.usage["costUSD"] == pytest.approx(3.0)


def test_a_route_declared_free_is_a_priced_zero(tmp_path, monkeypatch):
    runner, result = _runner(tmp_path, monkeypatch, MAPPED,
                             pricing={"free": [MAPPED]})
    _message(runner, result, MAPPED)
    assert result.usage["costUSD"] == 0.0
    assert result.usage["costFree"] is True
    assert result.usage["costPriced"] is True


def test_an_ordinary_claude_code_hat_in_the_same_job_stays_on_the_subscription(
        tmp_path, monkeypatch):
    runner, result = _runner(tmp_path, monkeypatch, ORDINARY)
    _message(runner, result, ORDINARY)
    _result_message(runner, result)
    usage = result.usage
    assert usage["costUSD"] == 0.0
    assert usage["costFree"] is True
    assert usage["costBasis"] == state.COST_BASIS_SUBSCRIPTION
    assert usage["listEquivalentUSD"] == pytest.approx(SDK_LIST_PRICE)


def test_without_the_block_even_a_mapped_looking_ref_is_a_subscription_call(
        tmp_path, monkeypatch):
    runner, result = _runner(tmp_path, monkeypatch, MAPPED, block=None)
    _message(runner, result, MAPPED)
    _result_message(runner, result)
    assert result.usage["costBasis"] == state.COST_BASIS_SUBSCRIPTION
    assert result.usage["listEquivalentUSD"] == pytest.approx(SDK_LIST_PRICE)


# -- the actual cap counters and the payer summary ----------------------------------

class _Scripted:
    """A fake hat: each call returns the next scripted usage, with the model
    name the endpoint reported (never the ralphd ref)."""

    def __init__(self, usages):
        self.usages = list(usages)
        self.running = False

    def interrupt(self) -> bool:
        return self.running

    async def run(self, prompt, transcript, **kw) -> IterationResult:
        r = IterationResult(exit_code=0)
        r.final_text = "not json"
        r.duration_s = 0.01
        r.usage = dict(self.usages.pop(0))
        r.model = f"example/{ENDPOINT_NAME}"
        return r


ENDPOINT_USAGE = {**TOKENS, "costUSD": 3.0, "costPriced": True,
                  "costBasis": "metered"}
SUBSCRIPTION_USAGE = {"input": 10, "output": 5, "totalTokens": 15, "costUSD": 0.0,
                      "costFree": True, "costBasis": "subscription",
                      "listEquivalentUSD": 5.0}
CFG = dict(run_id="endpoint-billing", status={"state": "running"}, iterations=20,
           max_approaches=2, vigilant=False, on_complete="exit",
           infra_retry_backoff_s=[0.0], infra_retry_backoff_max_s=0.0,
           infra_outage_budget_s=1000.0)
TIERED = {"worker": {"normal": {"model": MAPPED}, "hard": {"model": ORDINARY}}}


def _sup(tmp_path, usages, **cfg):
    return make_supervisor(
        tmp_path / "run", _Scripted(usages),
        **{**CFG, "model": MAPPED, "harnesses": {h: "claude-code" for h in MODEL_HATS},
           "billing": dict(BILLING), "anthropic_compatible": dict(BLOCK),
           "pricing": RATE, **cfg})


def test_counters_and_payer_summary_for_a_hat_whose_tiers_cross_billing_bases(tmp_path):
    caps = {"overall": {"worker": {"usd": 1000.0, "source": "flag"},
                        "example": {"usd": 1000.0, "source": "flag"},
                        "anthropic": {"usd": 1000.0, "source": "flag"}}}
    sup = _sup(tmp_path, [ENDPOINT_USAGE, SUBSCRIPTION_USAGE],
               model_tiers=TIERED, spend_caps=caps)
    asyncio.run(sup.run_iteration("worker", tier="normal"))
    asyncio.run(sup.run_iteration("worker", tier="hard"))
    status = sup.run.read_status()
    spend = status["spend"]
    # the endpoint call counts its derived cost under the ralphd ref's provider,
    # the subscription call its list-equivalent price under its own
    assert spend["providers"]["overall"] == {"example": 3.0, "anthropic": 5.0}
    assert ENDPOINT_NAME not in spend["providers"]["overall"]
    assert spend["overall"]["worker"] == pytest.approx(8.0)
    by_payer = status["usage"]["byPayer"]["team-x"]
    assert by_payer["basis"] == "mixed"
    assert by_payer["byModel"][MAPPED]["basis"] == "metered"
    assert by_payer["byModel"][ORDINARY]["basis"] == "subscription"
    # the worker hat is potentially notional because of its subscription rung
    assert "worker" in spend_caps.notional_hats(sup.cfg)


def test_an_unpriced_endpoint_call_is_counted_conservatively_under_a_cap(tmp_path):
    unpriced = {**TOKENS, "costPriced": False, "costDerived": False,
                "costBasis": "metered"}
    caps = {"overall": {"example": {"usd": 1000.0, "source": "flag"}}}
    sup = _sup(tmp_path, [unpriced], spend_caps=caps,
               pricing={"models": {MAPPED: {"input": 2.0, "output": 10.0}}})
    # an unpriced usage is not free: a capped hat counts it at the rate of its
    # ralphd ref (1M input at 2 and 100k output at 10), never at $0
    asyncio.run(sup.run_iteration("worker"))
    counted = sup.run.read_status()["spend"]["providers"]["overall"]["example"]
    assert counted == pytest.approx(3.0)
