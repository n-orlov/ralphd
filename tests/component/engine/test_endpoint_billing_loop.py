"""E.6 (billing, engine side): the loop and the wrapper decide per hat and model.

A claude-code hat on a model the profile's `anthropic_compatible` block maps
runs on that endpoint, so:

* `LoopSupervisor._stamp_billing` stamps its usage (iterations and side calls
  alike) with the profile's payer and the block's basis, by the model the call
  ran on after tier resolution; every other hat keeps the subscription stamp;
* the provider the wrapper stamps on its messages (`Normaliser._close_group`)
  is that of the ralphd ref, not a fixed `anthropic`;
* its rate-limit reports do not feed the subscription report
  (`_rate_limit_preempt_report`), and a subscription report does not hold it.

Fake hats only: no clock is slept, no cost is real. Provider and model names
are invented.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from ralphd.engine.config import MODEL_HATS
from ralphd.engine.runner import ClaudeCodeRunner, IterationResult
from ralphd.harness.normalise import Normaliser
from tests.conftest import make_supervisor

MAPPED = "example/glm-x"
ENDPOINT_NAME = "glm-x-endpoint-name"
ORDINARY = "anthropic/claude-opus-5"
BLOCK = {"baseUrlEnv": "EXAMPLE_ANTHROPIC_ENDPOINT",
         "tokenEnv": "EXAMPLE_ANTHROPIC_CRED", "billing": "metered",
         "models": {MAPPED: ENDPOINT_NAME}}
BILLING = {"payer": "team-x", "basis": "subscription", "profile": "demo",
           "harness": "claude-code"}
WARNING = {"status": "allowed_warning", "rateLimitType": "five_hour",
           "utilization": 0.99, "resetsAt": 1_790_001_200.0}
NOW = 1_790_000_000.0
TIERED = {"worker": {"normal": {"model": MAPPED}, "hard": {"model": ORDINARY}}}


class _Hat:
    """A fake claude-code hat returning the scripted usage and report."""

    def __init__(self, rate_limit=None):
        self.rate_limit = rate_limit
        self.running = False

    def interrupt(self) -> bool:
        return self.running

    async def run(self, prompt, transcript, **kw) -> IterationResult:
        r = IterationResult(exit_code=0, harness="claude-code",
                            rate_limit=self.rate_limit,
                            rate_limit_fresh=self.rate_limit is not None)
        r.final_text = "not json"
        r.duration_s = 0.01
        r.usage = {"input": 10, "output": 5, "totalTokens": 15, "costUSD": 0.0}
        return r


def _sup(tmp_path, *, rate_limit=None, block=BLOCK, **cfg):
    sup = make_supervisor(
        tmp_path / "run", _Hat(rate_limit), run_id="endpoint-loop",
        status={"state": "running"}, iterations=20, max_approaches=2,
        vigilant=False, on_complete="exit", infra_retry_backoff_s=[0.0],
        infra_retry_backoff_max_s=0.0, infra_outage_budget_s=1000.0,
        harnesses={h: "claude-code" for h in MODEL_HATS},
        billing=dict(BILLING), anthropic_compatible=dict(block or {}),
        **{"model": MAPPED, **cfg})
    sup._now_epoch = lambda: NOW                          # type: ignore[method-assign]
    return sup


def _meta_usage(sup, n: int = 1) -> dict:
    path = sup.run.root / "iterations" / f"{n:04d}" / "meta.json"
    return json.loads(path.read_text())["usage"]


def _stamp(sup, harness, model):
    usage = {"input": 1, "totalTokens": 1}
    sup._stamp_billing(usage, harness, model)
    return usage


# -- _stamp_billing ----------------------------------------------------------------

def test_stamp_billing_takes_the_hats_model_into_account(tmp_path):
    sup = _sup(tmp_path)
    mapped = _stamp(sup, "claude-code", MAPPED)
    assert (mapped["payer"], mapped["basis"]) == ("team-x", "metered")
    for model in (ORDINARY, None):
        ordinary = _stamp(sup, "claude-code", model)
        assert (ordinary["payer"], ordinary["basis"]) == ("team-x", "subscription")
    # the 0.42 two-argument call is still the subscription stamp
    old = {"input": 1, "totalTokens": 1}
    sup._stamp_billing(old, "claude-code")
    assert old["basis"] == "subscription"


def test_a_tiered_dispatch_is_stamped_by_the_model_its_tier_resolved_to(tmp_path):
    sup = _sup(tmp_path, model_tiers=TIERED)
    asyncio.run(sup.run_iteration("worker", tier="normal"))
    asyncio.run(sup.run_iteration("worker", tier="hard"))
    first, second = _meta_usage(sup, 1), _meta_usage(sup, 2)
    assert (first["payer"], first["basis"]) == ("team-x", "metered")
    assert (second["payer"], second["basis"]) == ("team-x", "subscription")
    by_model = sup.run.read_status()["usage"]["byPayer"]["team-x"]["byModel"]
    assert by_model[MAPPED]["basis"] == "metered"
    assert by_model[ORDINARY]["basis"] == "subscription"


def test_without_the_opt_in_the_same_model_is_stamped_subscription(tmp_path):
    sup = _sup(tmp_path, block=None)
    asyncio.run(sup.run_iteration("worker"))
    assert _meta_usage(sup)["basis"] == "subscription"


def test_the_routers_side_call_is_stamped_by_its_own_model(tmp_path):
    for router_model, basis in ((MAPPED, "metered"), (ORDINARY, "subscription")):
        sup = _sup(tmp_path / basis, models={"router": router_model})
        asyncio.run(sup._ask_router("pick one"))
        row = sup.run.read_status()["usage"]["byPayer"]["team-x"]["byModel"]
        assert row[router_model]["basis"] == basis
        assert sup.run.read_status()["usage"]["byPhase"]["router"]


def test_the_contract_reask_is_stamped_by_the_model_of_the_hat_it_fixes(tmp_path):
    sup = _sup(tmp_path, models={"worker": MAPPED, "review": ORDINARY})
    asyncio.run(sup._ask_contract_fix("worker", ["bad payload"]))
    row = sup.run.read_status()["usage"]["byPayer"]["team-x"]["byModel"]
    assert row[MAPPED]["basis"] == "metered"


# -- rate-limit reports -------------------------------------------------------------

def test_an_opted_in_dispatch_does_not_feed_the_subscription_report(tmp_path):
    sup = _sup(tmp_path, rate_limit=WARNING)
    asyncio.run(sup.run_iteration("worker"))
    assert "claude-code" not in sup._rate_limit_state
    assert sup._rate_limit_preempt_report("worker") is None


def test_an_ordinary_dispatch_still_feeds_it(tmp_path):
    sup = _sup(tmp_path, rate_limit=WARNING, model=ORDINARY)
    asyncio.run(sup.run_iteration("worker"))
    assert sup._rate_limit_state["claude-code"]["status"] == "allowed_warning"
    assert sup._rate_limit_preempt_report("worker") is not None


def test_a_tier_moves_a_hat_on_and_off_the_subscription_report(tmp_path):
    sup = _sup(tmp_path, rate_limit=WARNING, model_tiers=TIERED)
    asyncio.run(sup.run_iteration("worker", tier="normal"))
    assert "claude-code" not in sup._rate_limit_state
    asyncio.run(sup.run_iteration("worker", tier="hard"))
    assert sup._rate_limit_state["claude-code"]["status"] == "allowed_warning"
    # the subscription's warning holds the subscription hat, not the endpoint's
    assert sup._rate_limit_preempt_report("worker", "hard") is not None
    assert sup._rate_limit_preempt_report("worker", "normal") is None


# -- the runner and the wrapper -----------------------------------------------------

def _wiring(cfg_dir: Path, block: dict | None) -> Path:
    cfg_dir.mkdir(parents=True, exist_ok=True)
    doc: dict = {"mode": "demo", "env": {}, "mounts": []}
    if block is not None:
        doc["anthropicCompatible"] = block
    (cfg_dir / "llm-wiring.json").write_text(json.dumps(doc))
    return cfg_dir


def _dispatch(tmp_path, mp, model: str, block: dict | None = BLOCK):
    seen: dict = {}

    async def fake_run_child(self, cmd, env, prompt, transcript, result, *a, **kw):
        seen["result"] = result
        return result

    mp.setattr(ClaudeCodeRunner, "_run_child", fake_run_child)
    mp.setattr(ClaudeCodeRunner, "_child_uid", staticmethod(lambda: 1000))
    mp.setenv("EXAMPLE_ANTHROPIC_ENDPOINT", "https://anthropic.example.invalid")
    mp.setenv("EXAMPLE_ANTHROPIC_CRED", "endpoint-bearer-FOR-TESTS-ONLY-0302")
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    it = tmp_path / "it"
    it.mkdir(exist_ok=True)
    runner = ClaudeCodeRunner(ws, config_dir=_wiring(tmp_path / "cfg", block))
    runner._last_rate_limit = dict(WARNING)
    asyncio.run(runner.run("p", it / "output.jsonl", model=model, timeout_s=60))
    wrapper = json.loads((it / "output.claude-scratch" / "wrapper.json").read_text())
    return runner, seen["result"], wrapper


def test_the_wrapper_is_told_the_ralphd_refs_provider_for_an_opted_in_hat(
        tmp_path, monkeypatch):
    _runner, _result, wrapper = _dispatch(tmp_path, monkeypatch, MAPPED)
    assert wrapper["model"] == ENDPOINT_NAME
    assert wrapper["provider"] == "example"


def test_an_ordinary_hats_wrapper_config_names_no_provider(tmp_path, monkeypatch):
    _runner, _result, wrapper = _dispatch(tmp_path, monkeypatch, ORDINARY)
    assert "provider" not in wrapper
    assert "anthropic_endpoint" not in wrapper


def _assistant_stream(norm: Normaliser) -> list[dict]:
    events = norm.feed("assistant", {
        "message_id": "m1", "model": ENDPOINT_NAME,
        "usage": {"input_tokens": 3, "output_tokens": 2},
        "content": [{"type": "text", "text": "hi"}]})
    events += norm.feed("result", {"is_error": False, "result": "hi"})
    events += norm.finish(None)
    return events


def _providers(events: list[dict]) -> set[str]:
    return {e["message"]["provider"] for e in events
            if e.get("type") == "message_end"}


def test_the_normaliser_stamps_the_configured_provider_on_every_message():
    norm = Normaliser(model_ref=ENDPOINT_NAME, provider="example")
    events = _assistant_stream(norm)
    assert _providers(events) == {"example"}
    error = Normaliser(model_ref=ENDPOINT_NAME, provider="example").finish(
        {"message": "boom"})
    assert _providers(error) == {"example"}


def test_the_normaliser_defaults_to_the_anthropic_provider():
    assert _providers(_assistant_stream(Normaliser(model_ref="claude-opus-5"))) == {
        "anthropic"}


def test_an_opted_in_calls_reported_window_is_neither_carried_nor_kept(
        tmp_path, monkeypatch):
    runner, result, _wrapper = _dispatch(tmp_path, monkeypatch, MAPPED)
    # the subscription window the runner remembered is not this call's
    assert result.rate_limit is None
    runner._absorb_raw({"kind": "RateLimitEvent",
                        "rate_limit_info": dict(WARNING, status="rejected")}, result)
    assert result.rate_limit is None
    assert result.rate_limit_fresh is False
    assert runner._last_rate_limit["status"] == "allowed_warning"


def test_an_ordinary_calls_window_is_carried_and_updated(tmp_path, monkeypatch):
    runner, result, _wrapper = _dispatch(tmp_path, monkeypatch, ORDINARY)
    assert result.rate_limit["status"] == "allowed_warning"
    runner._absorb_raw({"kind": "RateLimitEvent",
                        "rate_limit_info": dict(WARNING, status="rejected")}, result)
    assert result.rate_limit["status"] == "rejected"
    assert result.rate_limit_fresh is True


@pytest.mark.parametrize("model, endpoint", [(MAPPED, True), (ORDINARY, False)])
def test_the_runner_knows_its_route_per_dispatch(tmp_path, monkeypatch, model, endpoint):
    runner, _result, _wrapper = _dispatch(tmp_path, monkeypatch, model)
    assert runner._endpoint_route is endpoint
