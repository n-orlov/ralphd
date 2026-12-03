"""Provider spend cap keys (#325 A.1/A.2/A.4): `check_key` accepts a provider
name beside the hat names and `total`; a provider cap resolves per level and
layer like a hat cap, with its source recorded in `job.yaml`; and `ralphctl
start` refuses a provider no lineup model is on and one it cannot price."""

from __future__ import annotations

import pytest
import yaml
from tests.component.cli.test_cli_docker import Ctl

from tests.component.spend.test_spend_provider_enforcement import _direct, _events, _plan, _refused, _run, _work

from ralphd.engine.spend_caps import CAP_KEYS, SpendCapError, check_key

pytestmark = [pytest.mark.smoke, pytest.mark.fast]

OPENAI = "aigw-openai"
MODEL = f"{OPENAI}/model-a"
PRICING = f"pricing:\n  models:\n    \"{OPENAI}/*\": {{input: 1.0, output: 2.0}}\n"
LEVELS = [("overall", "--spend-cap"), ("per_approach", "--spend-cap-approach")]


@pytest.fixture
def ctl(tmp_path, capsys):
    c = Ctl(tmp_path, capsys)
    (c.registry / "config.yaml").write_text(PRICING)
    return c


def _job(ctl: Ctl, run_id: str) -> dict:
    matches = list(ctl.tmp.glob(f"**/configs/{run_id}/job.yaml"))
    assert len(matches) == 1, matches
    return yaml.safe_load(matches[0].read_text())


def _start(ctl: Ctl, run_id: str, *extra: str):
    return ctl.run("start", "--prd", str(ctl.prd), "--llm", "none",
                   "--run-id", run_id, "--model", MODEL, *extra)


def _registry(ctl: Ctl, caps: str) -> None:
    (ctl.registry / "config.yaml").write_text(PRICING + caps)


def _template(ctl: Ctl, caps: str) -> None:
    tdir = ctl.registry / "templates" / "caps"
    tdir.mkdir(parents=True, exist_ok=True)
    (tdir / "job.yaml").write_text(caps)


# -- (1) check_key ------------------------------------------------------------

@pytest.mark.parametrize("key", [OPENAI, "anthropic", "amazon-bedrock", "a", "0x",
                                 "a.b_c-d"])
def test_check_key_accepts_a_provider_name(key):
    assert check_key("flag", key) == key


@pytest.mark.parametrize("key", ["worker", "verdict_gate", "total"])
def test_a_key_spelled_as_a_hat_name_or_total_stays_that_key(key):
    assert key in CAP_KEYS
    assert check_key("flag", key) == key


@pytest.mark.parametrize("key", ["Bad/Key", "Anthropic", "-lead", ".lead", "a b",
                                 "", "x/y"])
def test_check_key_refuses_a_malformed_key_naming_the_valid_shapes(key):
    with pytest.raises(SpendCapError) as err:
        check_key("--spend-cap", key)
    text = str(err.value)
    assert repr(key) in text
    for name in CAP_KEYS:      # every hat name and `total`
        assert name in text
    assert "provider" in text and "^[a-z0-9][a-z0-9._-]*$" in text


def test_a_malformed_key_at_start_exits_2_naming_the_valid_names(ctl):
    res = _start(ctl, "pk-bad", "--spend-cap", "Bad/Key=5")
    assert res.returncode == 2, res.stderr
    assert "'Bad/Key'" in res.stderr and "verdict_gate" in res.stderr
    assert "provider" in res.stderr
    assert not list(ctl.tmp.glob("**/configs/pk-bad"))


# -- (2) a provider key at each layer, and the precedence pairs ----------------

def test_a_provider_key_is_accepted_at_every_layer_and_recorded_with_its_source(ctl):
    _registry(ctl, f"spend_caps:\n  overall:\n    {OPENAI}: 10\n")
    res = _start(ctl, "pk-registry")
    assert res.returncode == 0, res.stderr
    assert _job(ctl, "pk-registry")["spend_caps"] == {
        "overall": {OPENAI: {"usd": 10.0, "source": "registry"}}}

    _template(ctl, f"spend_caps:\n  per_approach:\n    {OPENAI}: 4\n")
    res = _start(ctl, "pk-template", "--template", "caps")
    assert res.returncode == 0, res.stderr
    assert _job(ctl, "pk-template")["spend_caps"] == {
        "overall": {OPENAI: {"usd": 10.0, "source": "registry"}},
        "per_approach": {OPENAI: {"usd": 4.0, "source": "template"}}}

    res = _start(ctl, "pk-flags", "--spend-cap", f"{OPENAI}=2.5",
                 "--spend-cap-approach", f"{OPENAI}=1")
    assert res.returncode == 0, res.stderr
    assert _job(ctl, "pk-flags")["spend_caps"] == {
        "overall": {OPENAI: {"usd": 2.5, "source": "flag"}},
        "per_approach": {OPENAI: {"usd": 1.0, "source": "flag"}}}


@pytest.mark.parametrize("level,flag", LEVELS)
def test_registry_is_weaker_than_the_template_for_a_provider(ctl, level, flag):
    _registry(ctl, f"spend_caps:\n  {level}:\n    {OPENAI}: 10\n")
    _template(ctl, f"spend_caps:\n  {level}:\n    {OPENAI}: 4\n")
    res = _start(ctl, "pk-reg-tpl", "--template", "caps")
    assert res.returncode == 0, res.stderr
    assert _job(ctl, "pk-reg-tpl")["spend_caps"] == {
        level: {OPENAI: {"usd": 4.0, "source": "template"}}}


@pytest.mark.parametrize("level,flag", LEVELS)
def test_template_is_weaker_than_the_flag_for_a_provider(ctl, level, flag):
    _template(ctl, f"spend_caps:\n  {level}:\n    {OPENAI}: 4\n")
    res = _start(ctl, "pk-tpl-flag", "--template", "caps", flag, f"{OPENAI}=2.5")
    assert res.returncode == 0, res.stderr
    assert _job(ctl, "pk-tpl-flag")["spend_caps"] == {
        level: {OPENAI: {"usd": 2.5, "source": "flag"}}}


@pytest.mark.parametrize("level,flag", LEVELS)
def test_registry_is_weaker_than_the_flag_for_a_provider(ctl, level, flag):
    _registry(ctl, f"spend_caps:\n  {level}:\n    {OPENAI}: 10\n")
    res = _start(ctl, "pk-reg-flag", flag, f"{OPENAI}=1")
    assert res.returncode == 0, res.stderr
    assert _job(ctl, "pk-reg-flag")["spend_caps"] == {
        level: {OPENAI: {"usd": 1.0, "source": "flag"}}}


def test_a_provider_cap_sits_beside_a_hat_cap_and_total(ctl):
    res = _start(ctl, "pk-mixed", "--spend-cap", f"{OPENAI}=3",
                 "--spend-cap", "review=2", "--spend-cap", "total=9")
    assert res.returncode == 0, res.stderr
    assert _job(ctl, "pk-mixed")["spend_caps"] == {"overall": {
        OPENAI: {"usd": 3.0, "source": "flag"},
        "review": {"usd": 2.0, "source": "flag"},
        "total": {"usd": 9.0, "source": "flag"}}}


# -- (3) a provider no lineup model has is refused at start --------------------

@pytest.mark.parametrize("level,flag", LEVELS)
def test_a_flag_naming_an_unused_provider_is_refused_listing_the_providers(
        ctl, level, flag):
    res = _start(ctl, "pk-unused", "--model-for", "worker=amazon-bedrock/m",
                 flag, "anthropic=5")
    assert res.returncode == 2, res.stderr
    assert "'anthropic'" in res.stderr
    assert OPENAI in res.stderr and "amazon-bedrock" in res.stderr   # in use
    assert "total" in res.stderr and "verdict_gate" in res.stderr    # valid names
    assert not list(ctl.tmp.glob("**/configs/pk-unused"))


def test_a_provider_only_on_a_tier_leaf_counts_as_in_use(ctl):
    (ctl.registry / "config.yaml").write_text(
        PRICING + "  free: [\"amazon-bedrock/*\"]\n")
    res = _start(ctl, "pk-tier", "--model-for-tier", "worker:hard=amazon-bedrock/m",
                 "--spend-cap", "amazon-bedrock=5")
    assert res.returncode == 0, res.stderr
    assert _job(ctl, "pk-tier")["spend_caps"] == {
        "overall": {"amazon-bedrock": {"usd": 5.0, "source": "flag"}}}


def test_a_provider_only_on_a_per_hat_model_counts_as_in_use(ctl):
    (ctl.registry / "config.yaml").write_text(
        PRICING + "  free: [\"anthropic/*\"]\n")
    res = _start(ctl, "pk-hat", "--model-for", "review=anthropic/m",
                 "--spend-cap-approach", "anthropic=5")
    assert res.returncode == 0, res.stderr


@pytest.mark.parametrize("where", ["registry", "template"])
def test_an_unused_provider_from_the_registry_or_a_template_is_accepted_and_recorded_with_its_source(
        ctl, where):
    body = ("spend_caps:\n  overall:\n    amazon-bedrock: 3\n"
            "  per_approach:\n    amazon-bedrock: 1\n")
    if where == "registry":
        _registry(ctl, body)
        res = _start(ctl, "pk-unused-layer")
    else:
        _template(ctl, body)
        res = _start(ctl, "pk-unused-layer", "--template", "caps")
    assert res.returncode == 0, res.stderr
    assert _job(ctl, "pk-unused-layer")["spend_caps"] == {
        "overall": {"amazon-bedrock": {"usd": 3.0, "source": where}},
        "per_approach": {"amazon-bedrock": {"usd": 1.0, "source": where}}}


def test_a_flag_still_refuses_an_unused_provider_that_the_registry_would_accept(ctl):
    _registry(ctl, "spend_caps:\n  overall:\n    amazon-bedrock: 3\n")
    res = _start(ctl, "pk-unused-flag", "--spend-cap", "amazon-bedrock=2")
    assert res.returncode == 2, res.stderr
    assert "'amazon-bedrock'" in res.stderr and OPENAI in res.stderr
    assert not list(ctl.tmp.glob("**/configs/pk-unused-flag"))


@pytest.mark.parametrize("level", ["overall", "per_approach"])
@pytest.mark.parametrize("where", ["registry", "template"])
def test_a_malformed_key_from_the_registry_or_a_template_is_still_refused(
        ctl, where, level):
    body = f"spend_caps:\n  {level}:\n    Bad/Key: 3\n"
    if where == "registry":
        _registry(ctl, body)
        res = _start(ctl, "pk-bad-layer")
    else:
        _template(ctl, body)
        res = _start(ctl, "pk-bad-layer", "--template", "caps")
    assert res.returncode == 2, res.stderr
    assert "'Bad/Key'" in res.stderr and "provider" in res.stderr
    assert "total" in res.stderr
    for name in CAP_KEYS:
        assert name in res.stderr


# -- an accepted unused provider cap is inert ----------------------------------

def test_an_unused_provider_cap_from_the_registry_never_stops_a_run(tmp_path):
    caps = {level: {"amazon-bedrock": {"usd": 0.01, "source": "registry"}}
            for level in ("overall", "per_approach")}
    sup = _direct(tmp_path, [0.6] * 6, spend_caps=caps)
    for phase in ("worker", "review", "worker", "review", "worker", "review"):
        assert _refused(sup, phase) is None, phase
    # every hat kept being dispatched, on its own provider, long past $0.01
    assert len(sup.runner.models) == 6
    assert sup.run.read_spend()["overall"]["total"] > 0.01
    assert "amazon-bedrock" not in sup.run.read_spend().get(
        "providers", {}).get("overall", {})
    assert _events(sup, "spend.exhausted") == []
    assert sup.run.read_status().get("exhaustedBudget") is None


def test_an_unused_provider_cap_from_a_template_does_not_end_an_engine_run(tmp_path):
    caps = {level: {"amazon-bedrock": {"usd": 0.01, "source": "template"}}
            for level in ("overall", "per_approach")}
    sup, final, status = _run(
        tmp_path, {"planning": [_plan(0.1)], "worker": [_work(0.6)]},
        spend_caps=caps, max_approaches=1)
    assert sup.runner.calls["worker"] > 2          # dispatched on after $0.01
    assert not any(e["hat"] == "amazon-bedrock"
                   for e in _events(sup, "spend.exhausted"))
    assert not str(status.get("exhaustedBudget") or "").startswith("spend:")


# -- an unused provider is still refused from `budget` ---------------------------

def test_budget_spend_with_an_unused_provider_exits_2(ctl):
    assert _start(ctl, "pk-budget").returncode == 0
    res = ctl.run("budget", "pk-budget", "--spend", "amazon-bedrock=5")
    assert res.returncode == 2, res.stderr
    assert "'amazon-bedrock'" in res.stderr and OPENAI in res.stderr


# -- (4) an unpriceable provider is refused at start ---------------------------

def test_a_provider_cap_with_an_unpriceable_model_is_refused_naming_hat_and_model(ctl):
    res = _start(ctl, "pk-unpriced", "--model-for", "worker=anthropic/unpriced-w",
                 "--model-for", "verify=anthropic/unpriced-v",
                 "--spend-cap", "anthropic=5")
    assert res.returncode == 2, res.stderr
    assert "hat 'worker'" in res.stderr and "anthropic/unpriced-w" in res.stderr
    assert "hat 'verify'" in res.stderr and "anthropic/unpriced-v" in res.stderr
    assert "no price in the pricing chain" in res.stderr
    assert not list(ctl.tmp.glob("**/configs/pk-unpriced"))


def test_an_unpriceable_tier_leaf_on_the_capped_provider_is_refused(ctl):
    res = _start(ctl, "pk-unpriced-tier", "--model-for-tier",
                 "review:hard=anthropic/unpriced-t", "--spend-cap-approach",
                 "anthropic=5")
    assert res.returncode == 2, res.stderr
    assert "hat 'review'" in res.stderr and "anthropic/unpriced-t" in res.stderr


def test_a_provider_cap_ignores_an_unpriceable_model_on_another_provider(ctl):
    res = _start(ctl, "pk-other", "--model-for", "worker=anthropic/unpriced",
                 "--spend-cap", f"{OPENAI}=5")
    assert res.returncode == 0, res.stderr
    assert _job(ctl, "pk-other")["spend_caps"] == {
        "overall": {OPENAI: {"usd": 5.0, "source": "flag"}}}
