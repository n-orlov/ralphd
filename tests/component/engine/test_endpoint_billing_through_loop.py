"""E.6, through the loop: an opted-in claude-code hat is billed, counted and capped
as the endpoint's route it ran on, end to end.

Task 012's modules prove each site on its own. These drive a whole job: the
supervisor builds its OWN claude-code runner (the one a real run uses), the
runner's spawn is answered by an in-process fake child that streams the pi events
and raw SDK envelopes the real wrapper emits, and every figure is read back from
what the loop wrote (`meta.json`, `status.json`, `spend.json`, the run's events).
A fake clock, fake children and injected token counts: no OS process, no real
model, no real dollar, no sleep. Provider and model names are invented.

What the loop must get right for a hat on a model the profile's
`anthropic_compatible` block maps:

* the runner is handed the endpoint's own model name, while the rate is looked up
  and the spend counters are keyed by the resolved ralphd ref;
* the SDK's own price (`total_cost_usd`) is counted in none of the cost fields: the
  cost is derived once from the operator's rate for the ref, or recorded unknown;
* a side call (the router) is billed by its own model like an iteration;
* a tier that crosses billing bases keeps each call on its own base, in the
  counters, the payer summary and the caps;
* the endpoint's rate-limit report does not feed the subscription report;
* a resumed run keeps the opt-in.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from ralphd.engine import config as engine_config
from ralphd.engine import loop as loop_mod
from ralphd.engine import runner as runner_mod
from ralphd.engine import spend_caps, state
from ralphd.engine.config import MODEL_HATS, JobConfig
from ralphd.engine.loop import LoopSupervisor
from ralphd.engine.pricing import PricingMap
from ralphd.engine.runner import ClaudeCodeRunner
from ralphd.engine.state import RunDir
from ralphd.harness.normalise import RAW_ENVELOPE_TYPE
from tests.component.spend.test_spend_interrupt import _FakeChild, _FakeSpawn
from tests.conftest import make_supervisor

MAPPED = "example/glm-x"
ENDPOINT_NAME = "glm-x-endpoint-name"
ORDINARY = "anthropic/claude-opus-5"
BASE_ENV = "EXAMPLE_ANTHROPIC_ENDPOINT"
TOKEN_ENV = "EXAMPLE_ANTHROPIC_CRED"
BLOCK = {"baseUrlEnv": BASE_ENV, "tokenEnv": TOKEN_ENV, "billing": "metered",
         "models": {MAPPED: ENDPOINT_NAME}}
BILLING = {"payer": "team-x", "basis": "subscription", "profile": "demo",
           "harness": "claude-code"}
# Per million tokens: 1M input at 2 and 100k output at 10 is exactly $3.
RATE = {"models": {MAPPED: {"input": 2.0, "output": 10.0}}}
TOKENS = {"input": 1_000_000, "output": 100_000, "cacheRead": 0, "cacheWrite": 0,
          "totalTokens": 1_100_000}
DERIVED = 3.0
SDK_LIST_PRICE = 9.99            # what the SDK reports; never the derived cost
SUBSCRIPTION_LIST = 5.0
WARNING = {"status": "allowed_warning", "rateLimitType": "five_hour",
           "utilization": 0.99, "resetsAt": 1_790_001_200.0}
TIERED = {"worker": {"normal": {"model": MAPPED}, "hard": {"model": ORDINARY}}}
NOW = 1_790_000_000.0


# -- what the wrapper streams ---------------------------------------------------------

def _message(provider: str = "example", model: str = ENDPOINT_NAME,
             usage: dict | None = None) -> dict:
    return {"type": "message_end", "message": {
        "role": "assistant", "content": [{"type": "text", "text": "not json"}],
        "usage": dict(usage or TOKENS), "provider": provider, "model": model,
        "stopReason": "stop"}}


def _raw(payload: dict) -> dict:
    return {"type": RAW_ENVELOPE_TYPE, "raw": payload}


def _endpoint_call(sdk_price: float = SDK_LIST_PRICE) -> list[dict]:
    return [_message(), _raw({"kind": "ResultMessage", "total_cost_usd": sdk_price})]


def _subscription_call(price: float = SUBSCRIPTION_LIST) -> list[dict]:
    return [_message("anthropic", "claude-opus-5"),
            _raw({"kind": "ResultMessage", "total_cost_usd": price})]


def _warning() -> dict:
    return _raw({"kind": "RateLimitEvent", "rate_limit_info": dict(WARNING)})


class _Spawn(_FakeSpawn):
    """Answers each spawn with the next scripted child and keeps what the runner
    handed it: the wrapper's own config (it is gone after the call) and the
    environment."""

    def __init__(self, tmp_path: Path, scripts: list[list[dict]]):
        super().__init__(tmp_path)
        self.scripts = list(scripts)
        self.configs: list[dict] = []
        self.envs: list[dict] = []

    async def spawn(self, *cmd, cwd=None, env=None, **_kw) -> _FakeChild:
        cfg_path = Path(cmd[cmd.index("--config") + 1])
        self.configs.append(json.loads(cfg_path.read_text()))
        self.envs.append(dict(env or {}))
        lines = [json.dumps(m) for m in self.scripts.pop(0)]
        child = _FakeChild(4_100_000 + len(self.children), lines,
                           linger=False, cwd=cwd)
        self.children.append(child)
        return child


class _Rig:
    """A supervisor whose own claude-code runner talks to scripted children."""

    def __init__(self, tmp_path: Path, mp, scripts, *, block: dict | None = BLOCK,
                 pricing: dict | None = RATE, **cfg):
        self.tmp_path = tmp_path
        self.cfg_dir = tmp_path / "config"
        write_wiring(self.cfg_dir, block)
        mp.setattr(loop_mod, "CONFIG_DIR", self.cfg_dir)
        mp.setattr(ClaudeCodeRunner, "_child_uid", staticmethod(lambda: 1000))
        mp.setenv(BASE_ENV, "https://anthropic.example.invalid")
        mp.setenv(TOKEN_ENV, "endpoint-bearer-FOR-TESTS-ONLY-0313")
        self.spawn = _Spawn(tmp_path, scripts)
        mp.setattr(runner_mod.asyncio, "create_subprocess_exec", self.spawn.spawn)
        mp.setattr(runner_mod, "_kill_child", self.spawn.kill_child)
        mp.setattr(runner_mod, "_killpg_not_own", self.spawn.killpg_not_own)
        self.sup = make_supervisor(
            tmp_path / "run", run_id="endpoint-through-loop",
            status={"state": "running"}, iterations=20, max_approaches=2,
            vigilant=False, on_complete="exit", infra_retry_backoff_s=[0.0],
            infra_retry_backoff_max_s=0.0, infra_outage_budget_s=1000.0,
            # its backoffs are instant and its clock stands still, so the outage
            # budget is never spent: one attempt is the bound of a failing iteration
            infra_retry_max=1,
            harnesses={h: "claude-code" for h in MODEL_HATS},
            billing=dict(BILLING), anthropic_compatible=dict(block or {}),
            pricing=pricing, **{"model": MAPPED, **cfg})
        self.sup._now_epoch = lambda: NOW                  # type: ignore[method-assign]
        self.runner = self.sup._runners["claude-code"]
        # the model each dispatch handed the runner (the resolved ralphd ref)
        self.handed: list[str | None] = []
        original = self.runner.run

        async def recording_run(*args, **kw):
            self.handed.append(kw.get("model"))
            return await original(*args, **kw)

        mp.setattr(self.runner, "run", recording_run)

    def iterate(self, phase: str = "worker", tier: str | None = None) -> None:
        asyncio.run(self.sup.run_iteration(phase, **({"tier": tier} if tier else {})))

    def meta_usage(self, n: int = 1) -> dict:
        path = self.sup.run.root / "iterations" / f"{n:04d}" / "meta.json"
        return json.loads(path.read_text())["usage"]

    def status(self) -> dict:
        return self.sup.run.read_status()

    def events(self, kind: str) -> list[dict]:
        path = self.sup.run.root / "events.jsonl"
        rows = [json.loads(x) for x in path.read_text().splitlines() if x.strip()]
        return [r for r in rows if r.get("type") == kind]


def write_wiring(cfg_dir: Path, block: dict | None) -> None:
    cfg_dir.mkdir(parents=True, exist_ok=True)
    doc: dict = {"mode": "demo", "env": {}, "mounts": []}
    if block is not None:
        doc["anthropicCompatible"] = block
    (cfg_dir / "llm-wiring.json").write_text(json.dumps(doc))


def _caps(**levels) -> dict:
    return {level: {key: {"usd": usd, "source": "flag"} for key, usd in entries.items()}
            for level, entries in levels.items()}


# -- the usage record: priced, unpriced, side call ------------------------------------

def test_a_priced_endpoint_iteration_counts_the_derived_cost_once_not_the_sdk_price(
        tmp_path, monkeypatch):
    rig = _Rig(tmp_path, monkeypatch, [_endpoint_call(), _endpoint_call(100.0)])
    rig.iterate()
    usage = rig.meta_usage(1)
    assert usage["costUSD"] == pytest.approx(DERIVED)
    assert usage["costPriced"] is True
    assert (usage["payer"], usage["basis"]) == ("team-x", "metered")
    assert usage["costBasis"] == state.COST_BASIS_METERED
    for absent in ("listEquivalentUSD", "costDerivedUSD", "costFree"):
        assert absent not in usage
    assert rig.runner.sdk_total_cost_usd == SDK_LIST_PRICE   # seen, counted nowhere
    totals = rig.status()["usage"]
    assert totals["costUSD"] == pytest.approx(DERIVED)
    assert rig.sup.run.read_spend()["overall"]["worker"] == pytest.approx(DERIVED)
    # the next call is derived on its own tokens: no SDK figure is ever added
    rig.iterate()
    assert rig.meta_usage(2)["costUSD"] == pytest.approx(DERIVED)
    assert rig.status()["usage"]["costUSD"] == pytest.approx(2 * DERIVED)
    assert rig.sup.run.read_spend()["overall"]["worker"] == pytest.approx(2 * DERIVED)
    assert "listEquivalentUSD" not in rig.status()["usage"]


def test_an_unpriced_endpoint_iteration_records_the_cost_as_unknown(
        tmp_path, monkeypatch):
    rig = _Rig(tmp_path, monkeypatch, [_endpoint_call()],
               pricing={"models": {"example/other": {"input": 1.0, "output": 1.0}}})
    rig.iterate()
    usage = rig.meta_usage()
    assert "costUSD" not in usage
    assert usage["costPriced"] is False
    for absent in ("listEquivalentUSD", "costDerivedUSD", "costFree"):
        assert absent not in usage
    assert (usage["payer"], usage["basis"]) == ("team-x", "metered")
    assert state.cost_source(usage) == state.COST_SOURCE_UNAVAILABLE
    # the SDK's list price counts nowhere: an unknown cost is not that figure
    status = rig.status()
    assert not status["usage"].get("costUSD")
    assert rig.sup.run.read_spend()["overall"].get("worker", 0.0) == 0.0
    row = status["usage"]["byPayer"]["team-x"]["byModel"][MAPPED]
    assert row["basis"] == "metered"


def test_a_side_call_on_the_endpoint_is_derived_and_billed_like_an_iteration(
        tmp_path, monkeypatch):
    rig = _Rig(tmp_path, monkeypatch, [_endpoint_call()],
               models={"router": MAPPED})
    asyncio.run(rig.sup._ask_router("pick one"))
    status = rig.status()
    router = status["usage"]["byPhase"]["router"]
    assert router["costUSD"] == pytest.approx(DERIVED)       # derived, once
    assert "listEquivalentUSD" not in router
    row = status["usage"]["byPayer"]["team-x"]["byModel"][MAPPED]
    assert row["basis"] == "metered"
    assert row["costUSD"] == pytest.approx(DERIVED)
    assert rig.handed == [MAPPED]
    assert rig.spawn.configs[0]["model"] == ENDPOINT_NAME


def test_the_contract_reask_is_derived_on_the_hats_endpoint_model(tmp_path, monkeypatch):
    rig = _Rig(tmp_path, monkeypatch, [_endpoint_call()],
               models={"worker": MAPPED, "review": ORDINARY})
    asyncio.run(rig.sup._ask_contract_fix("worker", ["bad payload"]))
    row = rig.status()["usage"]["byPayer"]["team-x"]["byModel"][MAPPED]
    assert row["basis"] == "metered"
    assert row["costUSD"] == pytest.approx(DERIVED)
    assert rig.spawn.configs[0]["model"] == ENDPOINT_NAME


# -- the ref prices and keys; the runner is told the endpoint's name -------------------

def test_the_runner_is_handed_the_endpoint_name_and_the_counters_use_the_ref(
        tmp_path, monkeypatch):
    rig = _Rig(tmp_path, monkeypatch, [_endpoint_call()],
               spend_caps=_caps(overall={"example": 1000.0, "worker": 1000.0}))
    rig.iterate()
    assert rig.handed == [MAPPED]                              # the resolved ralphd ref
    assert rig.spawn.configs[0]["model"] == ENDPOINT_NAME      # the endpoint's own name
    assert rig.spawn.configs[0]["provider"] == "example"
    assert rig.spawn.envs[0]["ANTHROPIC_BASE_URL"] == "https://anthropic.example.invalid"
    spend = rig.sup.run.read_spend()
    assert spend["providers"]["overall"] == {"example": pytest.approx(DERIVED)}
    assert ENDPOINT_NAME not in spend["providers"]["overall"]
    assert ENDPOINT_NAME not in json.dumps(rig.status()["usage"]["byPayer"])
    assert MAPPED in rig.status()["usage"]["byPayer"]["team-x"]["byModel"]


def test_a_rate_quoted_only_for_the_endpoint_name_prices_nothing(tmp_path, monkeypatch):
    rig = _Rig(tmp_path, monkeypatch, [_endpoint_call()],
               pricing={"models": {ENDPOINT_NAME: {"input": 2.0, "output": 10.0}}})
    rig.iterate()
    usage = rig.meta_usage()
    assert "costUSD" not in usage
    assert usage["costPriced"] is False


def test_a_provider_cap_trips_on_the_refs_provider_alone(tmp_path, monkeypatch):
    # $3 derived: a cap on the ref's provider is crossed, a cap on the subscription's
    # provider (`anthropic`) never sees the call
    events: dict[str, list[dict]] = {}
    for name, cap_key, interrupted in (("on-ref", "example", True),
                                       ("on-anthropic", "anthropic", False)):
        rig = _Rig(tmp_path / name, monkeypatch, [_endpoint_call()],
                   spend_caps=_caps(overall={cap_key: 1.0}))
        rig.iterate()
        assert (rig.meta_usage()["costUSD"] == pytest.approx(DERIVED))
        meta = json.loads((rig.sup.run.root / "iterations" / "0001"
                           / "meta.json").read_text())
        assert meta.get("spendInterrupted", False) is interrupted
        events[name] = rig.events("spend.interrupted")
    (event,) = events["on-ref"]
    assert (event["hat"], event["level"], event["cap"]) == ("example", "overall", 1.0)
    assert events["on-anthropic"] == []


def test_a_hat_cap_counts_the_derived_cost_of_an_endpoint_call(tmp_path, monkeypatch):
    rig = _Rig(tmp_path, monkeypatch, [_endpoint_call()],
               spend_caps=_caps(overall={"worker": 1.0}))
    rig.iterate()
    (event,) = rig.events("spend.interrupted")
    assert (event["hat"], event["level"]) == ("worker", "overall")
    assert event["spend"] == pytest.approx(DERIVED)            # never the SDK's figure


def test_an_unpriced_endpoint_call_under_a_cap_is_never_counted_as_free(
        tmp_path, monkeypatch):
    # the operator quotes no rate for the ref, but one for its family: a capped
    # provider counts the call at that rate and says so
    rig = _Rig(tmp_path, monkeypatch, [_endpoint_call()],
               pricing={"models": {"example/glm-y": {"input": 2.0, "output": 10.0}}},
               spend_caps=_caps(overall={"example": 1000.0}))
    rig.iterate()
    assert rig.meta_usage()["costPriced"] is False
    (event,) = rig.events("spend.unpriced")
    assert event["model"] == MAPPED
    assert event["provider"] == "example"


# -- a hat whose tiers cross billing bases ---------------------------------------------

def test_a_hat_whose_tiers_cross_billing_bases_keeps_each_call_on_its_own(
        tmp_path, monkeypatch):
    caps = _caps(overall={"worker": 1000.0, "example": 1000.0, "anthropic": 1000.0})
    rig = _Rig(tmp_path, monkeypatch, [_endpoint_call(), _subscription_call()],
               model_tiers=TIERED, spend_caps=caps)
    rig.iterate(tier="normal")
    rig.iterate(tier="hard")
    assert rig.handed == [MAPPED, ORDINARY]
    # the endpoint call routes by its own name; the subscription one carries none
    assert rig.spawn.configs[0]["model"] == ENDPOINT_NAME
    assert rig.spawn.configs[1]["model"] == "claude-opus-5"
    assert "ANTHROPIC_BASE_URL" in rig.spawn.envs[0]
    assert "ANTHROPIC_BASE_URL" not in rig.spawn.envs[1]
    first, second = rig.meta_usage(1), rig.meta_usage(2)
    assert (first["basis"], first["costUSD"]) == ("metered", pytest.approx(DERIVED))
    assert (second["basis"], second["costUSD"]) == ("subscription", 0.0)
    assert second["listEquivalentUSD"] == pytest.approx(SUBSCRIPTION_LIST)
    spend = rig.sup.run.read_spend()
    # the derived cost lands under the ref's provider, the list-equivalent price under
    # the subscription's own; the hat counts both
    assert spend["providers"]["overall"] == {
        "example": pytest.approx(DERIVED), "anthropic": pytest.approx(SUBSCRIPTION_LIST)}
    assert spend["overall"]["worker"] == pytest.approx(DERIVED + SUBSCRIPTION_LIST)
    summary = rig.status()["usage"]["byPayer"]["team-x"]
    assert summary["basis"] == "mixed"
    assert summary["byModel"][MAPPED]["basis"] == "metered"
    assert summary["byModel"][ORDINARY]["basis"] == "subscription"
    assert "worker" in spend_caps.notional_hats(rig.sup.cfg)


def test_the_cap_on_the_subscription_provider_does_not_count_the_endpoint_call(
        tmp_path, monkeypatch):
    # $3 derived + $5 list-equivalent: a $6 cap on `anthropic` holds the $5 call
    # alone; counting the endpoint's $3 under it would cross it on the second call
    rig = _Rig(tmp_path, monkeypatch, [_endpoint_call(), _subscription_call()],
               model_tiers=TIERED,
               spend_caps=_caps(overall={"anthropic": 6.0}))
    rig.iterate(tier="normal")
    rig.iterate(tier="hard")
    assert rig.events("spend.interrupted") == []
    assert rig.sup.run.read_spend()["providers"]["overall"]["anthropic"] == (
        pytest.approx(SUBSCRIPTION_LIST))


# -- rate limits -----------------------------------------------------------------------

def test_an_endpoint_rate_limit_does_not_feed_the_subscription_report(
        tmp_path, monkeypatch):
    rig = _Rig(tmp_path, monkeypatch, [[_warning(), *_endpoint_call()]])
    rig.iterate()
    assert "claude-code" not in rig.sup._rate_limit_state
    assert rig.runner._last_rate_limit is None
    assert rig.sup._rate_limit_preempt_report("worker") is None
    meta = json.loads((rig.sup.run.root / "iterations" / "0001" / "meta.json").read_text())
    assert "rateLimit" not in meta


def test_a_subscription_rate_limit_still_feeds_it_and_does_not_hold_the_endpoint(
        tmp_path, monkeypatch):
    rig = _Rig(tmp_path, monkeypatch,
               [[_warning(), *_subscription_call()], _endpoint_call()],
               model_tiers=TIERED)
    rig.iterate(tier="hard")
    assert rig.sup._rate_limit_state["claude-code"]["status"] == "allowed_warning"
    assert rig.sup._rate_limit_preempt_report("worker", "hard") is not None
    assert rig.sup._rate_limit_preempt_report("worker", "normal") is None
    # the endpoint dispatch after it carries no window and leaves the report alone
    before = dict(rig.sup._rate_limit_state["claude-code"])
    rig.iterate(tier="normal")
    meta = json.loads((rig.sup.run.root / "iterations" / "0002" / "meta.json").read_text())
    assert "rateLimit" not in meta
    assert rig.sup._rate_limit_state["claude-code"] == before


# -- resume ----------------------------------------------------------------------------

def test_a_resumed_run_keeps_the_opt_in(tmp_path, monkeypatch):
    rig = _Rig(tmp_path, monkeypatch, [_endpoint_call(), _endpoint_call()])
    rig.iterate()
    run_root = rig.sup.run.root
    # the engine's own start-up on the same run dir: `JobConfig.load` reads the
    # profile's block from the persisted wiring beside job.yaml, never from job.yaml
    job_yaml = rig.cfg_dir / "job.yaml"
    job_yaml.write_text(json.dumps({
        "run_id": "endpoint-through-loop", "model": MAPPED, "billing": dict(BILLING),
        "harnesses": {h: "claude-code" for h in MODEL_HATS},
        "pricing": RATE, "iterations": 20, "vigilant": False}))
    cfg = JobConfig.load(job_yaml)
    assert cfg.anthropic_compatible == BLOCK
    assert cfg.billing_for("claude-code", MAPPED) == ("team-x", "metered")
    assert cfg.billing_for("claude-code", ORDINARY) == ("team-x", "subscription")
    resumed = LoopSupervisor(cfg, RunDir(root=run_root), tmp_path / "run")
    resumed._now_epoch = lambda: NOW                        # type: ignore[method-assign]
    rig.runner = resumed._runners["claude-code"]
    asyncio.run(resumed.run_iteration("worker"))
    usage = rig.meta_usage(2)
    assert (usage["payer"], usage["basis"]) == ("team-x", "metered")
    assert usage["costUSD"] == pytest.approx(DERIVED)
    assert rig.spawn.configs[1]["model"] == ENDPOINT_NAME
    # the counters carry on from the first run's
    assert resumed.run.read_spend()["overall"]["worker"] == pytest.approx(2 * DERIVED)
    assert resumed.run.read_spend()["providers"]["overall"] == {
        "example": pytest.approx(2 * DERIVED)}
    row = resumed.run.read_status()["usage"]["byPayer"]["team-x"]["byModel"][MAPPED]
    assert row["basis"] == "metered"


def test_a_run_without_the_block_is_a_subscription_run_even_on_the_mapped_ref(
        tmp_path, monkeypatch):
    rig = _Rig(tmp_path, monkeypatch, [_subscription_call()], block=None)
    rig.iterate()
    usage = rig.meta_usage()
    assert usage["basis"] == "subscription"
    assert usage["costUSD"] == 0.0
    assert usage["listEquivalentUSD"] == pytest.approx(SUBSCRIPTION_LIST)
    assert rig.spawn.configs[0]["model"] == MAPPED     # no endpoint name without the block
    assert "ANTHROPIC_BASE_URL" not in rig.spawn.envs[0]


@pytest.mark.parametrize("block,model", [(None, MAPPED), (BLOCK, ORDINARY)],
                         ids=["no-block", "block-but-unmapped-ref"])
def test_a_capped_subscription_hat_is_watched_as_before_the_opt_in(
        tmp_path, monkeypatch, block, model):
    # E.6 section 5: a call off the endpoint is unchanged. The run's rate prices the
    # hat's ref at $3 for these tokens, its cap is $1, and the SDK's final figure
    # is $0.50: the subscription call is not cut off on the table's estimate
    # mid-stream, it runs to its result, and the cap counts the SDK's $0.50.
    rate = {"models": {model: {"input": 2.0, "output": 10.0}}}
    rig = _Rig(tmp_path, monkeypatch, [_subscription_call(0.5)], block=block,
               pricing=rate, model=model, spend_caps=_caps(overall={"worker": 1.0}))
    rig.iterate()
    assert rig.events("spend.interrupted") == []
    meta = json.loads((rig.sup.run.root / "iterations" / "0001"
                       / "meta.json").read_text())
    assert meta.get("spendInterrupted", False) is False
    usage = rig.meta_usage()
    assert usage["basis"] == "subscription"
    assert usage["listEquivalentUSD"] == pytest.approx(0.5)
    assert rig.runner.sdk_total_cost_usd == pytest.approx(0.5)   # the result was read
    assert rig.sup.run.read_spend()["overall"]["worker"] == pytest.approx(0.5)



# -- the rig's own disk: an iteration the engine fails ends, it is never retried without end --

class RetriedWithoutEnd(BaseException):
    """The guard's stop: the loop retried a failing iteration past any bound a rig sets.
    A BaseException, so the loop's own `except Exception` cannot take it for an infra fault."""


RETRY_GUARD = 25


def guard_infra_retries(monkeypatch, sup: LoopSupervisor) -> list[str]:
    """Count the infra-faulted attempts `sup` refunds (one per retry of a failing
    iteration) and stop the test with RetriedWithoutEnd past RETRY_GUARD of them, so a
    rig that retries without end fails at once instead of running to the test's time
    bound. Returns the count's log."""
    refunds: list[str] = []
    original = sup._refund_iteration

    def counted(kind: str) -> None:
        if kind == "infra":
            refunds.append(kind)
            if len(refunds) > RETRY_GUARD:
                raise RetriedWithoutEnd(f"{len(refunds)} infra-faulted attempts")
        original(kind)

    monkeypatch.setattr(sup, "_refund_iteration", counted)
    return refunds


def break_function(monkeypatch, owner, name: str) -> None:
    """Make `owner.name` raise a TypeError, what a mutant of it often does."""
    def broken(*_args, **_kw):
        raise TypeError(f"{name} is broken")

    monkeypatch.setattr(owner, name, broken)


def iterations_on_disk(sup: LoopSupervisor) -> list[str]:
    return sorted(p.name for p in (sup.run.root / "iterations").iterdir())


@pytest.mark.parametrize("owner,name,call", [
    (spend_caps.SpendWatch, "observe", _subscription_call),
    (spend_caps, "running_spend", _subscription_call),
    (PricingMap, "derive", _endpoint_call),
], ids=["spend-watch-observe", "running-spend", "pricing-derive"])
def test_an_iteration_the_engine_fails_ends_at_once_and_writes_one_iteration(
        tmp_path, monkeypatch, owner, name, call):
    # The rig answers every backoff at once and its clock stands still, so its
    # outage budget is never spent: unbounded, an engine failure inside a capped
    # call (the spend watch, the running spend or the derived price raising, as a
    # mutant of them does) is retried until the test's own time bound, writing an
    # iteration directory per attempt. A mutant of SpendWatch.observe held over
    # 0.5 GiB in one mutant run that way, and six such runs at once stopped mutation
    # build 66's spend shards on their disk budget. The rig bounds its retries, so
    # the iteration ends on its first failure with one iteration on disk.
    break_function(monkeypatch, owner, name)
    rig = _Rig(tmp_path, monkeypatch, [call()],
               spend_caps=_caps(overall={"worker": 1.0}))
    refunds = guard_infra_retries(monkeypatch, rig.sup)
    try:
        rig.iterate()
    except RetriedWithoutEnd as stop:
        pytest.fail(f"the rig retried the failing iteration without end ({stop})")
    assert refunds == ["infra"]
    assert iterations_on_disk(rig.sup) == ["0001"]
    assert f"{name} is broken" in (rig.sup._abort_reason or "")
