"""E.6 (routing and env): a profile may opt claude-code hats into an
Anthropic-compatible endpoint with an `anthropic_compatible` block
(`base_url_env`, `token_env`, `billing`, `models`).

Routing is by model: a claude-code hat whose resolved model ref (after tier
resolution) is a key of `models` runs on the endpoint -- the CLI gets
`ANTHROPIC_BASE_URL` and `ANTHROPIC_AUTH_TOKEN` from the declared variables and
the endpoint's model name, and never `CLAUDE_CODE_OAUTH_TOKEN`. Every other
claude-code hat, an unmapped `anthropic/*` ref included, keeps the subscription
env. A missing endpoint or token variable refuses the hat, closed. The route
check accepts the mapped refs and no other non-`anthropic/*` ref.

Provider and model names are invented; the endpoint is a non-resolving host and
every token an obvious fake.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

from ralphd.cli import llm_profiles
from ralphd.engine import config as engine_config
from ralphd.engine import faults, providers, redact, tiers
from ralphd.engine.config import MODEL_HATS, JobConfig
from ralphd.engine.llm import UnroutableHatModel, check_hat_routes
from ralphd.engine.runner import ClaudeCodeRunner, CodexRunner, IterationResult, PiRunner
from ralphd.harness import claude_code

MAPPED = "example/glm-x"
MAPPED_ANTHROPIC = "anthropic/claude-sonnet-5"
UNMAPPED_ANTHROPIC = "anthropic/claude-opus-5"
UNMAPPED_OTHER = "example/other-model"
ENDPOINT_MODEL = "glm-x-endpoint-name"
ENDPOINT_MODEL_2 = "claude-sonnet-5-proxied"
BASE_ENV = "EXAMPLE_ANTHROPIC_ENDPOINT"
TOKEN_ENV = "EXAMPLE_ANTHROPIC_CRED"
BASE_URL = "https://anthropic.example.invalid"
ENDPOINT_TOKEN = "endpoint-bearer-FOR-TESTS-ONLY-0101"
OAUTH_TOKEN = "oauth-FOR-TESTS-ONLY-0102"
BLOCK = {"baseUrlEnv": BASE_ENV, "tokenEnv": TOKEN_ENV, "billing": "metered",
         "models": {MAPPED: ENDPOINT_MODEL, MAPPED_ANTHROPIC: ENDPOINT_MODEL_2}}


def _wiring(cfg_dir: Path, block: dict | None = BLOCK) -> Path:
    cfg_dir.mkdir(parents=True, exist_ok=True)
    doc: dict = {"mode": "demo", "env": {}, "mounts": []}
    if block is not None:
        doc["anthropicCompatible"] = block
    (cfg_dir / "llm-wiring.json").write_text(json.dumps(doc))
    return cfg_dir


def _env(mp, *, base: str | None = BASE_URL, token: str | None = ENDPOINT_TOKEN) -> None:
    for name in (BASE_ENV, TOKEN_ENV, "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN"):
        mp.delenv(name, raising=False)
    mp.setenv("CLAUDE_CODE_OAUTH_TOKEN", OAUTH_TOKEN)
    if base:
        mp.setenv(BASE_ENV, base)
    if token:
        mp.setenv(TOKEN_ENV, token)


def _dispatch(tmp_path: Path, mp, model: str, cfg_dir: Path | None, name: str = "it"):
    """Run `ClaudeCodeRunner` for `model` with the spawn replaced by a recorder:
    (result, env handed to the wrapper, wrapper.json, runner, spawned?)."""
    seen: dict = {}

    async def fake_run_child(self, cmd, env, *a, **kw):
        seen["env"] = dict(env)
        return IterationResult(harness="claude-code")

    mp.setattr(ClaudeCodeRunner, "_run_child", fake_run_child)
    mp.setattr(ClaudeCodeRunner, "_child_uid", staticmethod(lambda: 1000))
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    it = tmp_path / name
    it.mkdir(exist_ok=True)
    runner = ClaudeCodeRunner(ws, config_dir=cfg_dir)
    result = asyncio.run(runner.run("p", it / "output.jsonl", model=model, timeout_s=60))
    wrapper = json.loads((it / "output.claude-scratch" / "wrapper.json").read_text())
    return result, seen.get("env"), wrapper, runner


def _job(model: str, block: dict | None = BLOCK, *, tiers_table: dict | None = None,
         harness: str = "claude-code") -> JobConfig:
    return JobConfig(model=model, harnesses={h: harness for h in MODEL_HATS},
                     model_tiers=tiers_table or {}, anthropic_compatible=block or {})


# -- the profile block ----------------------------------------------------------

def _profile(tmp_path: Path, body: str) -> dict:
    reg = tmp_path / "reg"
    (reg / "llm-profiles").mkdir(parents=True, exist_ok=True)
    (reg / "llm-profiles" / "demo.yaml").write_text("harness: claude-code\n" + body)
    return llm_profiles.resolve_profile("demo", reg)


_BLOCK_YAML = f"""anthropic_compatible:
  base_url_env: {BASE_ENV}
  token_env: {TOKEN_ENV}
  billing: chargeback
  models:
    {MAPPED}: {ENDPOINT_MODEL}
"""


def test_the_block_is_optional(tmp_path):
    assert _profile(tmp_path, "model: anthropic/claude-sonnet-5\n")["anthropic_compatible"] == {}


def test_a_valid_block_is_accepted_and_parsed(tmp_path):
    parsed = _profile(tmp_path, _BLOCK_YAML)["anthropic_compatible"]
    assert parsed == {"baseUrlEnv": BASE_ENV, "tokenEnv": TOKEN_ENV,
                      "billing": "chargeback", "models": {MAPPED: ENDPOINT_MODEL}}


@pytest.mark.parametrize("bad, message", [
    (_BLOCK_YAML.replace("chargeback", "subscription"), "billing"),
    (_BLOCK_YAML.replace(f"token_env: {TOKEN_ENV}", f"token_env: {BASE_ENV}"),
     "different variables"),
    (_BLOCK_YAML.replace(f"token_env: {TOKEN_ENV}", "token_env: ANTHROPIC_AUTH_TOKEN"),
     "reserves"),
    (_BLOCK_YAML.replace(f"base_url_env: {BASE_ENV}", "base_url_env: not a name"),
     "valid environment variable name"),
    (_BLOCK_YAML.replace("  billing: chargeback\n", ""), "billing: required"),
    (_BLOCK_YAML.replace(f"    {MAPPED}: {ENDPOINT_MODEL}\n", "    {}\n"), "models"),
    (_BLOCK_YAML + "  wire: x\n", "not a key"),
    ("anthropic_compatible: yes\n", "must be a mapping"),
])
def test_an_invalid_block_is_refused_naming_the_key(tmp_path, bad, message):
    with pytest.raises(llm_profiles.ProfileError, match=message):
        _profile(tmp_path, bad)


def test_the_block_may_not_reuse_a_providers_variables(tmp_path):
    body = _BLOCK_YAML + (f"providers:\n  example:\n    wire: openai-responses\n"
                          f"    base_url_env: {BASE_ENV}\n    token_env: OTHER_CRED\n")
    with pytest.raises(llm_profiles.ProfileError, match="already declared"):
        _profile(tmp_path, body)


def test_the_persisted_block_is_read_back_and_a_half_read_one_routes_nothing(tmp_path):
    assert providers.read_anthropic_compatible(_wiring(tmp_path / "a")) == BLOCK
    assert providers.read_anthropic_compatible(_wiring(tmp_path / "b", None)) == {}
    assert providers.read_anthropic_compatible(tmp_path / "absent") == {}
    for broken in ({**BLOCK, "billing": "subscription"}, {**BLOCK, "models": {}},
                   {**BLOCK, "tokenEnv": BASE_ENV}, {**BLOCK, "baseUrlEnv": "no name"}):
        assert providers.read_anthropic_compatible(_wiring(tmp_path / "c", broken)) == {}


def test_job_config_load_carries_the_block_and_job_yaml_cannot_set_it(tmp_path):
    cfg_dir = _wiring(tmp_path / "cfg")
    (cfg_dir / "job.yaml").write_text(
        'run_id: r1\nanthropic_compatible: {"models": {"x/y": "z"}}\n')
    assert JobConfig.load(cfg_dir / "job.yaml").anthropic_compatible == BLOCK
    _wiring(cfg_dir, None)
    assert JobConfig.load(cfg_dir / "job.yaml").anthropic_compatible == {}


# -- the env an opted-in hat gets ------------------------------------------------

def test_an_opted_in_hat_gets_the_endpoint_env_and_the_mapped_model_name(tmp_path, monkeypatch):
    _env(monkeypatch)
    result, env, wrapper, runner = _dispatch(tmp_path, monkeypatch, MAPPED, _wiring(tmp_path / "c"))
    assert not result.error_message
    assert env["ANTHROPIC_BASE_URL"] == BASE_URL
    assert env["ANTHROPIC_AUTH_TOKEN"] == ENDPOINT_TOKEN
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env
    assert OAUTH_TOKEN not in json.dumps(env)
    # the declared variables are the source, not something the child also sees
    assert BASE_ENV not in env and TOKEN_ENV not in env
    assert (wrapper["model"], wrapper["anthropic_endpoint"]) == (ENDPOINT_MODEL, True)
    assert ENDPOINT_TOKEN not in json.dumps(wrapper)
    assert ENDPOINT_TOKEN in runner._extra_secrets


def test_a_mapped_anthropic_ref_is_sent_under_the_endpoints_name_verbatim(tmp_path, monkeypatch):
    _env(monkeypatch)
    _, env, wrapper, _ = _dispatch(tmp_path, monkeypatch, MAPPED_ANTHROPIC, _wiring(tmp_path / "c"))
    assert wrapper["model"] == ENDPOINT_MODEL_2
    assert env["ANTHROPIC_AUTH_TOKEN"] == ENDPOINT_TOKEN and "CLAUDE_CODE_OAUTH_TOKEN" not in env


@pytest.mark.parametrize("model", [UNMAPPED_ANTHROPIC, UNMAPPED_OTHER])
def test_an_ordinary_hat_in_the_same_job_keeps_the_subscription_env(tmp_path, monkeypatch, model):
    _env(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://stray.example.invalid")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "stray-FOR-TESTS-ONLY-0103")
    _, env, wrapper, runner = _dispatch(tmp_path, monkeypatch, model, _wiring(tmp_path / "c"))
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == OAUTH_TOKEN
    # the wrapper strips the stray routing variables exactly as in 0.42
    assert "anthropic_endpoint" not in wrapper
    assert wrapper["model"] == (UNMAPPED_ANTHROPIC.removeprefix("anthropic/")
                                if model == UNMAPPED_ANTHROPIC else UNMAPPED_OTHER)
    # the endpoint's token and URL variables never reach it, yet its value is scrubbed
    assert BASE_ENV not in env and TOKEN_ENV not in env
    assert ENDPOINT_TOKEN not in json.dumps(env)
    assert ENDPOINT_TOKEN in runner._extra_secrets


def test_without_the_block_every_hat_is_the_0_42_subscription_hat(tmp_path, monkeypatch):
    _env(monkeypatch)
    _, env, wrapper, _ = _dispatch(tmp_path, monkeypatch, MAPPED, _wiring(tmp_path / "c", None))
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == OAUTH_TOKEN
    assert "anthropic_endpoint" not in wrapper and wrapper["model"] == MAPPED
    _, env, wrapper, _ = _dispatch(tmp_path, monkeypatch, MAPPED, None, name="noconfig")
    assert "anthropic_endpoint" not in wrapper


def test_a_tier_override_moves_a_hat_on_and_off_a_mapped_model(tmp_path, monkeypatch):
    _env(monkeypatch)
    cfg = _job(UNMAPPED_ANTHROPIC, tiers_table={"worker": {"hard": MAPPED}})
    host_map = tiers.default_host_map(cfg)
    normal = tiers.resolve_bundle("worker", "normal", host_map)
    hard = tiers.resolve_bundle("worker", "hard", host_map)
    assert (normal.model, hard.model) == (UNMAPPED_ANTHROPIC, MAPPED)
    cfg_dir = _wiring(tmp_path / "c")
    _, on_env, on_wrapper, _ = _dispatch(tmp_path, monkeypatch, hard.model, cfg_dir, "hard")
    _, off_env, off_wrapper, _ = _dispatch(tmp_path, monkeypatch, normal.model, cfg_dir, "normal")
    assert on_env["ANTHROPIC_AUTH_TOKEN"] == ENDPOINT_TOKEN and "CLAUDE_CODE_OAUTH_TOKEN" not in on_env
    assert on_wrapper["model"] == ENDPOINT_MODEL
    assert off_env["CLAUDE_CODE_OAUTH_TOKEN"] == OAUTH_TOKEN and "ANTHROPIC_AUTH_TOKEN" not in off_env
    assert "anthropic_endpoint" not in off_wrapper
    # and the other way: a mapped default stepped off the map by a tier rung
    cfg2 = _job(MAPPED, tiers_table={"worker": {"trivial": UNMAPPED_ANTHROPIC}})
    hm2 = tiers.default_host_map(cfg2)
    assert tiers.resolve_bundle("worker", "trivial", hm2).model == UNMAPPED_ANTHROPIC
    assert tiers.resolve_bundle("worker", "normal", hm2).model == MAPPED


# -- fail closed -------------------------------------------------------------------

@pytest.mark.parametrize("base, token, missing", [
    (None, ENDPOINT_TOKEN, BASE_ENV), (BASE_URL, None, TOKEN_ENV), (None, None, BASE_ENV)])
def test_a_missing_variable_refuses_the_dispatch_and_never_falls_back(
        tmp_path, monkeypatch, base, token, missing):
    _env(monkeypatch, base=base, token=token)
    result, env, wrapper, _ = _dispatch(tmp_path, monkeypatch, MAPPED, _wiring(tmp_path / "c"))
    assert env is None, "nothing was spawned"
    assert result.error_message.startswith(providers.ENDPOINT_NOT_CONFIGURED)
    assert missing in result.error_message
    assert OAUTH_TOKEN not in json.dumps(wrapper)


def test_the_refusal_is_a_configuration_refusal_not_a_retried_fault(tmp_path, monkeypatch):
    _env(monkeypatch, token=None)
    result, _, _, _ = _dispatch(tmp_path, monkeypatch, MAPPED, _wiring(tmp_path / "c"))
    refusal = faults.matched_refusal(result.error_message)
    assert refusal is not None and refusal["family"] == "cc-endpoint"


def test_an_empty_variable_counts_as_missing(tmp_path, monkeypatch):
    _env(monkeypatch, base="", token=ENDPOINT_TOKEN)
    result, env, _, _ = _dispatch(tmp_path, monkeypatch, MAPPED, _wiring(tmp_path / "c"))
    assert env is None and result.error_message.startswith(providers.ENDPOINT_NOT_CONFIGURED)


def test_the_start_preflight_refuses_a_mapped_hat_with_a_missing_variable(tmp_path):
    full = {BASE_ENV: BASE_URL, TOKEN_ENV: ENDPOINT_TOKEN}
    check_hat_routes(_job(MAPPED), home=tmp_path, env=full)
    for gone in (BASE_ENV, TOKEN_ENV):
        env = {k: v for k, v in full.items() if k != gone}
        with pytest.raises(UnroutableHatModel, match=f"{gone} is not set"):
            check_hat_routes(_job(MAPPED), home=tmp_path, env=env)
    # a tier rung mapped to the endpoint is held to the same preflight
    job = _job(UNMAPPED_ANTHROPIC, tiers_table={"worker": {"hard": MAPPED}})
    with pytest.raises(UnroutableHatModel, match="tier 'hard'"):
        check_hat_routes(job, home=tmp_path, env={})
    # hats not routed to the endpoint need neither variable
    check_hat_routes(_job(UNMAPPED_ANTHROPIC), home=tmp_path, env={})


def test_the_wrapper_never_starts_an_endpoint_hat_without_both_variables(tmp_path):
    cfg = tmp_path / "wrapper.json"
    cfg.write_text(json.dumps({"model": ENDPOINT_MODEL, "workspace": str(tmp_path),
                               "config_dir": str(tmp_path / "cc"), "anthropic_endpoint": True,
                               "stderr_log": str(tmp_path / "stderr.log")}))
    env = {"PATH": "/usr/bin:/bin", "ANTHROPIC_BASE_URL": BASE_URL,
           "CLAUDE_CODE_OAUTH_TOKEN": OAUTH_TOKEN}
    done = subprocess.run([sys.executable, "-m", "ralphd.harness.claude_code", "--config", str(cfg)],
                          input="p", capture_output=True, text=True, env=env, timeout=60)
    assert done.returncode == 1
    assert providers.ENDPOINT_NOT_CONFIGURED in done.stdout
    assert "ANTHROPIC_AUTH_TOKEN" in done.stdout and OAUTH_TOKEN not in done.stdout


def test_scrub_environ_keeps_the_endpoint_pair_and_drops_the_oauth_token_only_for_an_endpoint():
    base = {"ANTHROPIC_BASE_URL": BASE_URL, "ANTHROPIC_AUTH_TOKEN": ENDPOINT_TOKEN,
            "CLAUDE_CODE_OAUTH_TOKEN": OAUTH_TOKEN, "ANTHROPIC_API_KEY": "k",
            "CLAUDE_CODE_USE_BEDROCK": "1", "PATH": "/bin"}
    plain = dict(base)
    claude_code.scrub_environ(plain)
    assert plain == {"CLAUDE_CODE_OAUTH_TOKEN": OAUTH_TOKEN, "PATH": "/bin"}
    routed = dict(base)
    removed = claude_code.scrub_environ(routed, endpoint=True)
    assert routed == {"ANTHROPIC_BASE_URL": BASE_URL, "ANTHROPIC_AUTH_TOKEN": ENDPOINT_TOKEN,
                      "PATH": "/bin"}
    assert "CLAUDE_CODE_OAUTH_TOKEN" in removed and "ANTHROPIC_API_KEY" in removed


# -- the route check -----------------------------------------------------------------

def test_the_route_check_accepts_mapped_refs_only(tmp_path):
    check_hat_routes(_job(MAPPED), home=tmp_path)
    check_hat_routes(_job(MAPPED_ANTHROPIC), home=tmp_path)
    check_hat_routes(_job(UNMAPPED_ANTHROPIC), home=tmp_path)
    with pytest.raises(UnroutableHatModel, match="not 'anthropic'"):
        check_hat_routes(_job(UNMAPPED_OTHER), home=tmp_path)
    # the 0.42 refusal, with no block at all
    with pytest.raises(UnroutableHatModel, match="not 'anthropic'"):
        check_hat_routes(_job(MAPPED, None), home=tmp_path)


def test_the_route_check_walks_tier_rungs_for_mapped_refs(tmp_path):
    check_hat_routes(_job(UNMAPPED_ANTHROPIC, tiers_table={"worker": {"hard": MAPPED}}),
                     home=tmp_path)
    with pytest.raises(UnroutableHatModel, match="tier 'hard'"):
        check_hat_routes(_job(UNMAPPED_ANTHROPIC,
                              tiers_table={"worker": {"hard": UNMAPPED_OTHER}}), home=tmp_path)


def test_a_mapped_ref_is_not_routable_on_another_harness_by_the_block(tmp_path):
    with pytest.raises(UnroutableHatModel, match="only serves OpenAI-family"):
        check_hat_routes(_job(MAPPED, harness="codex"), home=tmp_path)


# -- the endpoint's token stays out of every other child --------------------------------

def test_the_endpoint_token_reaches_no_pi_or_codex_child_and_is_still_scrubbed(
        tmp_path, monkeypatch):
    _env(monkeypatch)
    cfg_dir = _wiring(tmp_path / "c")
    monkeypatch.setattr(engine_config, "CONFIG_DIR", cfg_dir)
    seen: dict = {}

    async def fake(self, cmd, env, *a, **kw):
        seen[type(self).__name__] = (dict(env), dict(
            getattr(self, "_extra_secrets", {}) or getattr(self, "_header_secrets", {})))
        return IterationResult()

    for cls in (PiRunner, CodexRunner):
        monkeypatch.setattr(cls, "_run_child", fake)
    (tmp_path / "ws").mkdir()
    asyncio.run(PiRunner(tmp_path / "ws").run("p", tmp_path / "pi.jsonl", model=UNMAPPED_OTHER,
                                              timeout_s=60))
    asyncio.run(CodexRunner(tmp_path / "ws", config_dir=cfg_dir,
                            home_fn=lambda: tmp_path / "home").run(
        "p", tmp_path / "cx.jsonl", model="aigw-openai/gpt-x", timeout_s=60))
    for name in ("PiRunner", "CodexRunner"):
        env, secrets = seen[name]
        assert TOKEN_ENV not in env and ENDPOINT_TOKEN not in json.dumps(env), name
        assert ENDPOINT_TOKEN in secrets, name


def test_the_redaction_map_carries_the_endpoint_token_under_an_unpatterned_name(
        tmp_path, monkeypatch):
    assert not redact._NAME_PATTERN.search(TOKEN_ENV)
    _env(monkeypatch)
    built = redact.build_redaction_map(home=tmp_path / "home", config_dir=_wiring(tmp_path / "c"))
    assert ENDPOINT_TOKEN in built
    assert ENDPOINT_TOKEN not in redact.build_redaction_map(
        home=tmp_path / "home", config_dir=_wiring(tmp_path / "d", None))


# -- a declared name another harness also reads ---------------------------------------

@pytest.mark.parametrize("base_env, token_env", [
    # the codex gateway's default pair: the codex harness strips both from a
    # claude-code child, which must not erase the endpoint's declared values
    (BASE_ENV, "AWS_BEARER_TOKEN_BEDROCK"),
    ("AIGW_OPENAI_BASE_URL", "AWS_BEARER_TOKEN_BEDROCK"),
    # names the claude-code wrapper strips by prefix
    ("ANTHROPIC_BEDROCK_BASE_URL", "CLAUDE_CODE_GATEWAY_CRED"),
])
def test_a_declared_name_another_harness_strips_still_reaches_the_endpoint(
        tmp_path, monkeypatch, base_env, token_env):
    yaml = _BLOCK_YAML.replace(f"base_url_env: {BASE_ENV}", f"base_url_env: {base_env}").replace(
        f"token_env: {TOKEN_ENV}", f"token_env: {token_env}")
    block = _profile(tmp_path, yaml)["anthropic_compatible"]
    assert (block["baseUrlEnv"], block["tokenEnv"]) == (base_env, token_env)
    _env(monkeypatch, base=None, token=None)
    monkeypatch.setenv(base_env, BASE_URL)
    monkeypatch.setenv(token_env, ENDPOINT_TOKEN)
    check_hat_routes(_job(MAPPED, block), home=tmp_path,
                     env={base_env: BASE_URL, token_env: ENDPOINT_TOKEN})
    result, env, wrapper, runner = _dispatch(tmp_path, monkeypatch, MAPPED,
                                             _wiring(tmp_path / "c", block))
    assert not result.error_message, result.error_message
    assert env is not None, "the hat was spawned"
    assert env["ANTHROPIC_BASE_URL"] == BASE_URL
    assert env["ANTHROPIC_AUTH_TOKEN"] == ENDPOINT_TOKEN
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env and OAUTH_TOKEN not in json.dumps(env)
    assert base_env not in env and token_env not in env
    assert wrapper["model"] == ENDPOINT_MODEL and wrapper["anthropic_endpoint"] is True
    assert ENDPOINT_TOKEN in runner._extra_secrets
    # and the wrapper's own scrub keeps the pair the runner set
    child = dict(env)
    claude_code.scrub_environ(child, endpoint=True)
    assert (child["ANTHROPIC_BASE_URL"], child["ANTHROPIC_AUTH_TOKEN"]) == (BASE_URL, ENDPOINT_TOKEN)


def test_a_codex_hat_keeps_its_own_default_token_when_the_endpoint_shares_it(
        tmp_path, monkeypatch):
    shared = "AWS_BEARER_TOKEN_BEDROCK"
    block = {**BLOCK, "tokenEnv": shared}
    _env(monkeypatch, token=None)
    monkeypatch.setenv(shared, ENDPOINT_TOKEN)
    monkeypatch.setenv("AIGW_OPENAI_BASE_URL", "https://gateway.example.invalid")
    cfg_dir = _wiring(tmp_path / "c", block)
    monkeypatch.setattr(engine_config, "CONFIG_DIR", cfg_dir)
    seen: dict = {}

    async def fake(self, cmd, env, *a, **kw):
        seen["env"] = dict(env)
        return IterationResult()

    monkeypatch.setattr(CodexRunner, "_run_child", fake)
    (tmp_path / "ws").mkdir()
    runner = CodexRunner(tmp_path / "ws", config_dir=cfg_dir, home_fn=lambda: tmp_path / "home")
    asyncio.run(runner.run("p", tmp_path / "cx.jsonl", model="aigw-openai/gpt-x", timeout_s=60))
    # the codex route reads this variable itself: it is not an unrelated child
    assert seen["env"][shared] == ENDPOINT_TOKEN
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in seen["env"]
