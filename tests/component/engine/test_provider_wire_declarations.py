"""E.3: a provider block in an LLM profile may declare `wire: openai-responses`
and the names of the variables holding its endpoint and token
(`base_url_env`, `token_env`). The declared wire routes a codex hat (and
shapes a bundle) in place of the `"openai"` substring, which stays the
fallback; the declared names reach the codex harness's config and env; each
harness keeps another provider's declared token out of its child; and a
declared token is scrubbed whatever its variable is called.

Provider names are invented (`example`, `other`); the endpoint is a
non-resolving host and every token an obvious fake.
"""

from __future__ import annotations

import asyncio
import json
import os
import site
import sys
import tomllib
from pathlib import Path

import pytest

from ralphd.engine import config as engine_config
from ralphd.engine import providers, redact
from ralphd.engine import runner as runner_mod
from ralphd.engine.config import MODEL_HATS, JobConfig
from ralphd.engine.llm import UnroutableHatModel, check_hat_routes
from ralphd.engine.runner import ClaudeCodeRunner, CodexRunner, IterationResult
from ralphd.harness import codex as codex_mod

EXAMPLE_REF = "example/qwen-x"
OTHER_REF = "other/model-y"
BASE_URL = "https://example.invalid/v1"
# Neither name matches the redactor's TOKEN|KEY|SECRET|PASSWORD name pattern.
EXAMPLE_BASE_ENV = "EXAMPLE_ENDPOINT"
EXAMPLE_TOKEN_ENV = "EXAMPLE_CRED"
OTHER_TOKEN_ENV = "OTHER_CRED"
EXAMPLE_TOKEN = "example-bearer-FOR-TESTS-ONLY-0001"
OTHER_TOKEN = "other-bearer-FOR-TESTS-ONLY-0002"
OAUTH_TOKEN = "oauth-FOR-TESTS-ONLY-0004"
DECLS = {
    "example": {"wire": "openai-responses", "baseUrlEnv": EXAMPLE_BASE_ENV,
                "tokenEnv": EXAMPLE_TOKEN_ENV},
    "other": {"wire": "openai-responses", "baseUrlEnv": "OTHER_ENDPOINT",
              "tokenEnv": OTHER_TOKEN_ENV},
}


def _job(ref: str, decls: dict | None, harness: str = "codex") -> JobConfig:
    return JobConfig(model=ref, harnesses={h: harness for h in MODEL_HATS},
                     provider_decls=decls or {})


def _wiring(cfg_dir: Path, decls: dict | None = DECLS) -> Path:
    cfg_dir.mkdir(parents=True, exist_ok=True)
    doc = {"mode": "demo", "env": {}, "mounts": []}
    if decls is not None:
        doc["providers"] = decls
    (cfg_dir / "llm-wiring.json").write_text(json.dumps(doc))
    return cfg_dir


# -- routing: the declared wire, the substring as the fallback -----------------

def test_a_declared_wire_routes_a_non_openai_ref_on_codex(tmp_path):
    check_hat_routes(_job(EXAMPLE_REF, DECLS), home=tmp_path)


def test_a_declared_wire_makes_the_bundle_openai_shaped(tmp_path):
    job = _job(EXAMPLE_REF, DECLS)
    job.thinking_overrides = {"worker": "high"}
    bundle = job.bundle_for("worker")
    assert (bundle.effort, bundle.thinking) == ("high", None)


def test_an_undeclared_non_openai_ref_is_refused_as_today(tmp_path):
    with pytest.raises(UnroutableHatModel, match="only serves OpenAI-family"):
        check_hat_routes(_job(EXAMPLE_REF, None), home=tmp_path)
    job = _job(EXAMPLE_REF, None)
    job.thinking_overrides = {"worker": "high"}
    assert (job.bundle_for("worker").thinking, job.bundle_for("worker").effort) == ("high", None)


def test_a_provider_declaring_only_names_keeps_the_substring_rule(tmp_path):
    only_names = {"example": {"baseUrlEnv": EXAMPLE_BASE_ENV, "tokenEnv": EXAMPLE_TOKEN_ENV}}
    with pytest.raises(UnroutableHatModel):
        check_hat_routes(_job(EXAMPLE_REF, only_names), home=tmp_path)
    check_hat_routes(_job("example-openai/gpt-x", only_names), home=tmp_path)


def test_the_undeclared_fallback_is_unchanged(tmp_path):
    check_hat_routes(_job("aigw-openai/openai.gpt-6.1-sol", None), home=tmp_path)
    job = _job("aigw-openai/openai.gpt-6.1-sol", None)
    job.thinking_overrides = {"worker": "high"}
    assert job.bundle_for("worker").effort == "high"
    assert engine_config._model_family("example/qwen-x") == "native"
    assert engine_config._model_family("aigw-openai/x") == "openai"


def test_the_declared_wire_applies_to_a_tier_rung_ref(tmp_path):
    job = _job("example-openai/gpt-x", DECLS)
    job.model_tiers = {"worker": {"hard": EXAMPLE_REF}}
    check_hat_routes(job, home=tmp_path)
    job.provider_decls = {}
    with pytest.raises(UnroutableHatModel, match="tier 'hard'"):
        check_hat_routes(job, home=tmp_path)


# -- persistence: the run's LLM wiring carries the declaration ----------------

def test_job_config_load_reads_the_declarations_from_the_persisted_wiring(tmp_path):
    cfg_dir = _wiring(tmp_path / "cfg")
    (cfg_dir / "job.yaml").write_text("run_id: r1\n")
    first = JobConfig.load(cfg_dir / "job.yaml")
    assert first.provider_decls == DECLS
    # a resume loads the same files and routes the same way
    again = JobConfig.load(cfg_dir / "job.yaml")
    assert again.provider_decls == DECLS
    check_hat_routes(_job_from(again), home=tmp_path)


def _job_from(cfg: JobConfig) -> JobConfig:
    cfg.model = EXAMPLE_REF
    cfg.harnesses = {h: "codex" for h in MODEL_HATS}
    return cfg


def test_job_config_without_wiring_has_no_declarations(tmp_path):
    (tmp_path / "job.yaml").write_text("run_id: r1\n")
    assert JobConfig.load(tmp_path / "job.yaml").provider_decls == {}
    _wiring(tmp_path, decls=None)
    assert JobConfig.load(tmp_path / "job.yaml").provider_decls == {}


def test_a_provider_decls_key_in_job_yaml_is_not_a_source_of_truth(tmp_path):
    (tmp_path / "job.yaml").write_text(
        'run_id: r1\nprovider_decls: {"example": {"wire": "openai-responses"}}\n')
    assert JobConfig.load(tmp_path / "job.yaml").provider_decls == {}


def test_malformed_persisted_declarations_are_dropped(tmp_path):
    _wiring(tmp_path, decls={"ok": {"wire": "openai-responses"},
                             "bad-wire": {"wire": "chat"},
                             "bad-name": {"tokenEnv": "not a name"},
                             "newline-name": {"tokenEnv": "EXAMPLE_CRED\n"},
                             "not-a-dict": "x"})
    assert providers.read_declarations(tmp_path) == {"ok": {"wire": "openai-responses"}}


# -- the codex harness: declared names reach the config and the env -----------

# A `codex` of this test's own: it records the environment it was started with and the
# `config.toml` it was handed, then replays one completed turn. No STUB_* knob, no network.
_PROBE_CLI = """#!{python}
import json, os, sys
if sys.argv[1:] == ["--version"]:
    print("codex-cli 0.156.1")
    sys.exit(0)
sys.stdin.read()
home = os.environ["CODEX_HOME"]
doc = {{"env": dict(os.environ), "config_toml": open(os.path.join(home, "config.toml")).read()}}
with open({observe!r}, "w") as fh:
    json.dump(doc, fh)
for ev in ({{"type": "thread.started", "thread_id": "t-1"}}, {{"type": "turn.started"}},
           {{"type": "item.completed", "item": {{"id": "i1", "type": "agent_message",
                                                "text": "done <promise>COMPLETE</promise>"}}}},
           {{"type": "turn.completed", "usage": {{"input_tokens": 10, "output_tokens": 5}}}}):
    print(json.dumps(ev), flush=True)
"""


def _setup(mp, tmp_path: Path, *, base=EXAMPLE_BASE_ENV, token=EXAMPLE_TOKEN_ENV) -> Path:
    observe = tmp_path / "observed.json"
    cli = tmp_path / "codex"
    cli.write_text(_PROBE_CLI.format(python=sys.executable, observe=str(observe)))
    cli.chmod(0o755)
    mp.setenv("RALPHD_CODEX_CLI_PATH", str(cli))
    mp.setenv("PYTHONUSERBASE", os.environ.get("PYTHONUSERBASE") or site.getuserbase())
    for name in ("AIGW_OPENAI_BASE_URL", "AWS_BEARER_TOKEN_BEDROCK", EXAMPLE_BASE_ENV,
                 EXAMPLE_TOKEN_ENV, "OTHER_ENDPOINT", OTHER_TOKEN_ENV):
        mp.delenv(name, raising=False)
    if base:
        mp.setenv(base, BASE_URL)
    if token:
        mp.setenv(token, EXAMPLE_TOKEN)
    (tmp_path / "home" / ".pi" / "agent").mkdir(parents=True, exist_ok=True)
    return observe


def _run_codex(tmp_path: Path, cfg_dir: Path | None, model: str = EXAMPLE_REF):
    itdir = tmp_path / "it"
    itdir.mkdir(exist_ok=True)
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    runner = CodexRunner(ws, home_fn=lambda: tmp_path / "home", config_dir=cfg_dir)
    result = asyncio.run(runner.run("p", itdir / "output.jsonl", model=model,
                                    timeout_s=60))
    obs_path = tmp_path / "observed.json"
    observed = json.loads(obs_path.read_text()) if obs_path.exists() else {}
    return runner, result, observed, itdir


def test_the_declared_names_reach_the_built_codex_config_and_env(tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path)
    cfg_dir = _wiring(tmp_path / "cfg")
    _, result, obs, itdir = _run_codex(tmp_path, cfg_dir)
    assert not result.error_message, result.error_message
    provider = tomllib.loads(obs["config_toml"])["model_providers"]["aigw"]
    assert provider["base_url"] == BASE_URL
    assert provider["env_key"] == EXAMPLE_TOKEN_ENV
    assert obs["env"][EXAMPLE_TOKEN_ENV] == EXAMPLE_TOKEN
    wrapper = json.loads((itdir / "output.codex-scratch" / "wrapper.json").read_text())
    assert (wrapper["base_url_env"], wrapper["token_env"]) == (EXAMPLE_BASE_ENV, EXAMPLE_TOKEN_ENV)
    assert EXAMPLE_TOKEN not in json.dumps(wrapper)


def test_the_undeclared_names_are_the_gateway_defaults(tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path, base=None, token=None)
    monkeypatch.setenv("AIGW_OPENAI_BASE_URL", BASE_URL)
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", EXAMPLE_TOKEN)
    _, result, obs, itdir = _run_codex(tmp_path, None, model="aigw-openai/openai.gpt-6.1-sol")
    assert not result.error_message, result.error_message
    provider = tomllib.loads(obs["config_toml"])["model_providers"]["aigw"]
    assert (provider["base_url"], provider["env_key"]) == (BASE_URL, "AWS_BEARER_TOKEN_BEDROCK")
    wrapper = json.loads((itdir / "output.codex-scratch" / "wrapper.json").read_text())
    assert "base_url_env" not in wrapper and "token_env" not in wrapper


@pytest.mark.parametrize("missing", [EXAMPLE_BASE_ENV, EXAMPLE_TOKEN_ENV])
def test_a_missing_declared_setting_prevents_dispatch(tmp_path, monkeypatch, missing):
    _setup(monkeypatch, tmp_path)
    # the gateway defaults being set must not stand in for the declared names
    monkeypatch.setenv("AIGW_OPENAI_BASE_URL", BASE_URL)
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", EXAMPLE_TOKEN)
    monkeypatch.delenv(missing)
    _, result, obs, _ = _run_codex(tmp_path, _wiring(tmp_path / "cfg"))
    assert obs == {}  # codex was never launched
    assert (result.error_message or "").startswith("codex_gateway_not_configured")
    assert missing in result.error_message
    assert EXAMPLE_TOKEN not in result.error_message


def test_a_declared_name_the_default_strip_rules_would_remove_is_kept(tmp_path, monkeypatch):
    # `OPENAI_`-prefixed names are stripped from a codex child unless declared
    _setup(monkeypatch, tmp_path, base=None, token=None)
    monkeypatch.setenv("OPENAI_PROXY_URL", BASE_URL)
    monkeypatch.setenv("OPENAI_PROXY_CRED", EXAMPLE_TOKEN)
    decls = {"example": {"wire": "openai-responses", "baseUrlEnv": "OPENAI_PROXY_URL",
                         "tokenEnv": "OPENAI_PROXY_CRED"}}
    _, result, obs, _ = _run_codex(tmp_path, _wiring(tmp_path / "cfg", decls))
    assert not result.error_message, result.error_message
    assert obs["env"]["OPENAI_PROXY_CRED"] == EXAMPLE_TOKEN
    monkeypatch.setenv("OPENAI_OTHER_CRED", "x" * 20)
    _, _, obs, _ = _run_codex(tmp_path, _wiring(tmp_path / "cfg", decls))
    assert "OPENAI_OTHER_CRED" not in obs["env"]


# -- redaction: a declared token is scrubbed whatever its variable is called --

def test_the_redactor_name_pattern_does_not_match_the_declared_names():
    assert not redact.is_secret_name(EXAMPLE_TOKEN_ENV)
    assert not redact.is_secret_name(OTHER_TOKEN_ENV)


def test_a_declared_token_in_an_unpatterned_variable_is_in_the_redaction_map(
        tmp_path, monkeypatch):
    monkeypatch.setenv(EXAMPLE_TOKEN_ENV, EXAMPLE_TOKEN)
    monkeypatch.setenv("UNDECLARED_CRED", "undeclared-value-FOR-TESTS-0003")
    cfg_dir = _wiring(tmp_path / "cfg")
    declared = redact.build_redaction_map(tmp_path, cfg_dir)
    assert declared[EXAMPLE_TOKEN] == f"env:{EXAMPLE_TOKEN_ENV}"
    assert "undeclared-value-FOR-TESTS-0003" not in declared
    # without the declaration the same variable is not a candidate
    assert EXAMPLE_TOKEN not in redact.build_redaction_map(
        tmp_path, _wiring(tmp_path / "bare", decls=None))


def test_the_codex_runner_scrubs_the_declared_token_from_what_it_keeps(tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path)
    runner, result, _, _ = _run_codex(tmp_path, _wiring(tmp_path / "cfg"))
    assert not result.error_message
    assert runner_mod.scrub_text(f"a {EXAMPLE_TOKEN} b", runner._header_secrets) == \
        f"a [REDACTED:env:{EXAMPLE_TOKEN_ENV}] b"


def test_the_codex_wrapper_masks_the_declared_token_with_its_own_name(monkeypatch):
    monkeypatch.setitem(codex_mod._names, "token", EXAMPLE_TOKEN_ENV)
    text = codex_mod.mask_token(f"x {EXAMPLE_TOKEN} y", EXAMPLE_TOKEN)
    assert EXAMPLE_TOKEN not in text and EXAMPLE_TOKEN_ENV in text
    codex_mod.configure({})
    assert codex_mod._names == {"base": codex_mod.BASE_URL_ENV, "token": codex_mod.TOKEN_ENV}


# -- a job mixing codex and claude-code hats keeps each token out of the other --

def test_a_codex_hat_does_not_see_another_providers_token(tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path)
    monkeypatch.setenv(OTHER_TOKEN_ENV, OTHER_TOKEN)
    monkeypatch.setenv("OTHER_ENDPOINT", BASE_URL)
    runner, result, obs, _ = _run_codex(tmp_path, _wiring(tmp_path / "cfg"))
    assert not result.error_message, result.error_message
    assert obs["env"][EXAMPLE_TOKEN_ENV] == EXAMPLE_TOKEN
    assert OTHER_TOKEN_ENV not in obs["env"]
    assert OTHER_TOKEN not in json.dumps(obs["env"])
    # ... yet the other token is still scrubbed from what this runner writes
    assert OTHER_TOKEN in runner._header_secrets


def test_a_claude_code_hat_sees_no_declared_token(tmp_path, monkeypatch):
    monkeypatch.setenv(EXAMPLE_TOKEN_ENV, EXAMPLE_TOKEN)
    monkeypatch.setenv(OTHER_TOKEN_ENV, OTHER_TOKEN)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth-FOR-TESTS-ONLY-0004")
    seen: dict = {}

    async def fake_run_child(self, cmd, env, *a, **kw):
        seen["env"] = dict(env)
        seen["secrets"] = dict(self._extra_secrets)
        return IterationResult(harness="claude-code")

    monkeypatch.setattr(ClaudeCodeRunner, "_run_child", fake_run_child)
    monkeypatch.setattr(ClaudeCodeRunner, "_child_uid", staticmethod(lambda: 1000))
    ws = tmp_path / "ws"
    ws.mkdir()
    runner = ClaudeCodeRunner(ws, config_dir=_wiring(tmp_path / "cfg"))
    asyncio.run(runner.run("p", tmp_path / "output.jsonl", model="anthropic/claude-sonnet-5",
                           timeout_s=60))
    assert EXAMPLE_TOKEN_ENV not in seen["env"] and OTHER_TOKEN_ENV not in seen["env"]
    assert seen["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "oauth-FOR-TESTS-ONLY-0004"
    assert set(seen["secrets"]) == {EXAMPLE_TOKEN, OTHER_TOKEN}


def _spy_codex_wrapper_env(monkeypatch) -> dict:
    """Record the environment `CodexRunner` hands the wrapper process (the
    subprocess boundary), then run the wrapper as usual."""
    spawned: dict = {}
    real = CodexRunner._run_child

    async def spy(self, cmd, env, *a, **kw):
        spawned["env"] = dict(env)
        return await real(self, cmd, env, *a, **kw)

    monkeypatch.setattr(CodexRunner, "_run_child", spy)
    return spawned


def test_the_codex_wrapper_process_starts_without_another_routes_credentials(
        tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", OAUTH_TOKEN)
    monkeypatch.setenv(OTHER_TOKEN_ENV, OTHER_TOKEN)
    # the gateway defaults are another route's once the provider declares names
    monkeypatch.setenv("AIGW_OPENAI_BASE_URL", BASE_URL)
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "gateway-bearer-FOR-TESTS-ONLY-0005")
    spawned = _spy_codex_wrapper_env(monkeypatch)
    _, result, obs, _ = _run_codex(tmp_path, _wiring(tmp_path / "cfg"))
    assert not result.error_message, result.error_message
    for env in (spawned["env"], obs["env"]):
        assert env[EXAMPLE_TOKEN_ENV] == EXAMPLE_TOKEN
        assert env[EXAMPLE_BASE_ENV] == BASE_URL
        for name in ("CLAUDE_CODE_OAUTH_TOKEN", OTHER_TOKEN_ENV, "AWS_BEARER_TOKEN_BEDROCK",
                     "AIGW_OPENAI_BASE_URL"):
            assert name not in env
        dumped = json.dumps(env)
        assert OAUTH_TOKEN not in dumped and OTHER_TOKEN not in dumped


def test_an_undeclared_codex_route_keeps_the_gateway_defaults_at_the_boundary(
        tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path, base=None, token=None)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", OAUTH_TOKEN)
    monkeypatch.setenv("AIGW_OPENAI_BASE_URL", BASE_URL)
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", EXAMPLE_TOKEN)
    monkeypatch.setenv(OTHER_TOKEN_ENV, OTHER_TOKEN)
    spawned = _spy_codex_wrapper_env(monkeypatch)
    _, result, _, _ = _run_codex(tmp_path, _wiring(tmp_path / "cfg"),
                                 model="aigw-openai/openai.gpt-6.1-sol")
    assert not result.error_message, result.error_message
    env = spawned["env"]
    assert env["AWS_BEARER_TOKEN_BEDROCK"] == EXAMPLE_TOKEN
    assert env["AIGW_OPENAI_BASE_URL"] == BASE_URL
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env and OTHER_TOKEN_ENV not in env


def test_each_harness_keeps_its_token_out_of_the_other_in_one_job(tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path)
    monkeypatch.setenv(OTHER_TOKEN_ENV, OTHER_TOKEN)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", OAUTH_TOKEN)
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "gateway-bearer-FOR-TESTS-ONLY-0005")
    cfg_dir = _wiring(tmp_path / "cfg")
    spawned = _spy_codex_wrapper_env(monkeypatch)
    _, _, codex_obs, _ = _run_codex(tmp_path, cfg_dir)
    seen: dict = {}

    async def fake_run_child(self, cmd, env, *a, **kw):
        seen["env"] = dict(env)
        return IterationResult(harness="claude-code")

    monkeypatch.setattr(ClaudeCodeRunner, "_run_child", fake_run_child)
    monkeypatch.setattr(ClaudeCodeRunner, "_child_uid", staticmethod(lambda: 1000))
    (tmp_path / "ws2").mkdir()
    asyncio.run(ClaudeCodeRunner(tmp_path / "ws2", config_dir=cfg_dir).run(
        "p", tmp_path / "cc.jsonl", model="anthropic/claude-sonnet-5", timeout_s=60))
    # the codex side: its own declared token, no other provider's, no Claude OAuth
    # token -- neither in the wrapper process nor in the codex CLI it spawns
    for env in (spawned["env"], codex_obs["env"]):
        assert env[EXAMPLE_TOKEN_ENV] == EXAMPLE_TOKEN
        assert OTHER_TOKEN_ENV not in env and "CLAUDE_CODE_OAUTH_TOKEN" not in env
        assert OAUTH_TOKEN not in json.dumps(env)
    # the claude-code side: its OAuth token, no declared token, no codex gateway token
    assert seen["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == OAUTH_TOKEN
    assert EXAMPLE_TOKEN_ENV not in seen["env"] and OTHER_TOKEN_ENV not in seen["env"]
    assert "AWS_BEARER_TOKEN_BEDROCK" not in seen["env"]
    assert EXAMPLE_TOKEN not in json.dumps(seen["env"])


def _pi_env(tmp_path: Path, monkeypatch, model: str) -> dict:
    """The environment `PiRunner` hands the `pi` process for `model`, the run's
    wiring under the engine's config dir (`PiRunner` takes no config dir)."""
    monkeypatch.setattr(engine_config, "CONFIG_DIR", _wiring(tmp_path / "cfg"))
    seen: dict = {}

    async def fake_run_child(self, cmd, env, *a, **kw):
        seen["env"] = dict(env)
        seen["secrets"] = dict(self._extra_secrets)
        return IterationResult()

    monkeypatch.setattr(runner_mod.PiRunner, "_run_child", fake_run_child)
    (tmp_path / "ws").mkdir(exist_ok=True)
    asyncio.run(runner_mod.PiRunner(tmp_path / "ws").run(
        "p", tmp_path / "pi.jsonl", model=model, timeout_s=60))
    return seen


@pytest.mark.parametrize("model", ["anthropic/claude-sonnet-5", "unlisted/model-z"])
def test_a_pi_hat_serving_an_unrelated_provider_sees_no_declared_token(
        tmp_path, monkeypatch, model):
    monkeypatch.setenv(EXAMPLE_TOKEN_ENV, EXAMPLE_TOKEN)
    monkeypatch.setenv(OTHER_TOKEN_ENV, OTHER_TOKEN)
    seen = _pi_env(tmp_path, monkeypatch, model)
    assert EXAMPLE_TOKEN_ENV not in seen["env"] and OTHER_TOKEN_ENV not in seen["env"]
    assert EXAMPLE_TOKEN not in json.dumps(seen["env"])
    assert OTHER_TOKEN not in json.dumps(seen["env"])
    # ... and both values are still scrubbed from what the runner writes
    assert set(seen["secrets"]) == {EXAMPLE_TOKEN, OTHER_TOKEN}


def test_a_pi_hat_sees_only_its_own_providers_declared_token(tmp_path, monkeypatch):
    monkeypatch.setenv(EXAMPLE_TOKEN_ENV, EXAMPLE_TOKEN)
    monkeypatch.setenv(OTHER_TOKEN_ENV, OTHER_TOKEN)
    seen = _pi_env(tmp_path, monkeypatch, EXAMPLE_REF)
    assert seen["env"][EXAMPLE_TOKEN_ENV] == EXAMPLE_TOKEN
    assert OTHER_TOKEN_ENV not in seen["env"]
    assert OTHER_TOKEN not in json.dumps(seen["env"])


# -- the declared-setting preflight a run and `llm test` share ----------------

def test_the_preflight_refuses_a_codex_ref_whose_declared_variable_is_unset():
    from ralphd.engine.llm import UnroutableHatModel, check_declared_settings

    with pytest.raises(UnroutableHatModel, match="EXAMPLE_CRED is not set"):
        check_declared_settings("codex", EXAMPLE_REF, DECLS,
                                {"EXAMPLE_ENDPOINT": "https://example.invalid/v1"})
    check_declared_settings("codex", EXAMPLE_REF, DECLS,
                            {"EXAMPLE_ENDPOINT": "https://example.invalid/v1",
                             "EXAMPLE_CRED": "example-bearer-FOR-TESTS-ONLY-0003"})


def test_the_preflight_leaves_undeclared_names_and_other_harnesses_alone():
    from ralphd.engine.llm import check_declared_settings

    check_declared_settings("codex", "aigw-openai/openai.gpt-6.1-sol", None, {})
    check_declared_settings("claude-code", EXAMPLE_REF, DECLS, {})
    check_declared_settings("pi", EXAMPLE_REF, DECLS, {})
