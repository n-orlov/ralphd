"""PRD v0.33 B.1: the codex wrapper (`python -m ralphd.harness.codex`) and
`runner.CodexRunner` -- the scratch `CODEX_HOME`, its `config.toml`, the `codex`
argv and the prompt on stdin.

Every test drives the real wrapper against the stub Codex CLI
(`tests/stub-codex/codex`, through `RALPHD_CODEX_CLI_PATH`). The stub dumps what
it observed (argv, env, stdin, the `CODEX_HOME` entries and `config.toml`) to
`STUB_CODEX_OBSERVE`. No network, no real token: the bearer value and the base
URL below are obvious fakes.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import site
import time
import tomllib
from pathlib import Path

import pytest

from ralphd import collapse_index
from ralphd.cli import log_render
from ralphd.engine import config as engine_config
from ralphd.engine import runner as runner_mod
from ralphd.engine.runner import CodexRunner, IterationResult
from ralphd.harness import codex as codex_mod
from ralphd.harness.codex import CODEX_EFFORT_TABLE
from tests.conftest import sigint_default_for_children
from tests.event_wait import wait_for_event_async

REPO = Path(__file__).resolve().parents[3]
STUB = REPO / "tests" / "stub-codex" / "codex"
FAKE_TOKEN = "fake-bearer-token-FOR-TESTS-ONLY-0123"
FAKE_BASE_URL = "https://aigw.invalid/api/openai/v1"
MODEL_REF = "aigw-openai/openai.gpt-6.1-sol"


def _setup(mp, tmp_path: Path, *, headers: dict | None = None, **stub) -> Path:
    """Point the wrapper at the stub and a fake gateway; returns the
    observation path. A fake home carries pi's `models.json`."""
    observe = tmp_path / "observed.json"
    mp.setenv("RALPHD_CODEX_CLI_PATH", str(STUB))
    mp.setenv("STUB_CODEX_OBSERVE", str(observe))
    mp.setenv("PYTHONUSERBASE", os.environ.get("PYTHONUSERBASE") or site.getuserbase())
    mp.setenv("AIGW_OPENAI_BASE_URL", FAKE_BASE_URL)
    mp.setenv("AWS_BEARER_TOKEN_BEDROCK", FAKE_TOKEN)
    for k in [k for k in os.environ if k.startswith("STUB_CODEX_") and k != "STUB_CODEX_OBSERVE"]:
        mp.delenv(k)
    for k, v in stub.items():
        mp.setenv(k, v)
    provider: dict = {"baseUrl": FAKE_BASE_URL, "api": "openai-responses"}
    if headers is not None:
        provider["headers"] = headers
    agent = tmp_path / "home" / ".pi" / "agent"
    agent.mkdir(parents=True, exist_ok=True)
    (agent / "models.json").write_text(json.dumps({"providers": {"aigw-openai": provider}}))
    return observe


def _run(tmp_path: Path, name: str = "it", **kw) -> tuple[IterationResult, dict, Path]:
    itdir = tmp_path / name
    itdir.mkdir(parents=True, exist_ok=True)
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    runner = CodexRunner(ws, home_fn=lambda: tmp_path / "home")
    kw.setdefault("model", MODEL_REF)
    kw.setdefault("timeout_s", 60)
    prompt = kw.pop("prompt", "the prompt")
    result = asyncio.run(runner.run(prompt, itdir / "output.jsonl", **kw))
    obs_path = tmp_path / "observed.json"
    observed = json.loads(obs_path.read_text()) if obs_path.exists() else {}
    return result, observed, itdir


def _config(obs: dict) -> dict:
    return tomllib.loads(obs["config_toml"])


@pytest.fixture
def one_run(tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path, headers={"X-Jira-ID": "JIRA-123"})
    result, obs, itdir = _run(tmp_path, thinking="high")
    return result, obs, itdir, tmp_path


# -- (1) the scratch CODEX_HOME ----------------------------------------------

def test_wrapper_runs_the_stub_and_the_iteration_completes(one_run):
    result, obs, _, _ = one_run
    assert not result.error_message
    assert result.exit_code == 0
    assert result.harness == "codex"
    assert "<promise>COMPLETE</promise>" in result.final_text


def test_codex_home_is_a_scratch_directory_with_only_config_toml(one_run):
    _, obs, itdir, _ = one_run
    scratch = itdir / "output.codex-scratch"
    assert obs["codex_home_exists"] is True
    assert Path(obs["codex_home"]).parent == scratch
    assert obs["codex_home_entries"] == ["config.toml"]
    assert "AGENTS.md" not in obs["codex_home_entries"]


def test_codex_home_is_removed_after_the_call(one_run):
    _, obs, itdir, _ = one_run
    assert not Path(obs["codex_home"]).exists()
    assert (itdir / "output.codex-scratch" / "wrapper.json").is_file()


def test_codex_home_is_removed_when_the_call_fails(tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path, STUB_CODEX_SCENARIO="failed")
    _, obs, _ = _run(tmp_path)
    assert obs["codex_home_exists"] is True
    assert not Path(obs["codex_home"]).exists()


# -- (2) the top-level and isolation keys -------------------------------------

def test_model_has_its_provider_prefix_stripped(one_run):
    _, obs, _, _ = one_run
    assert _config(obs)["model"] == "openai.gpt-6.1-sol"


def test_model_without_a_prefix_is_verbatim(tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path)
    _, obs, _ = _run(tmp_path, model="openai.gpt-6.1-sol")
    assert _config(obs)["model"] == "openai.gpt-6.1-sol"


def test_wire_and_isolation_keys(one_run):
    _, obs, _, _ = one_run
    cfg = _config(obs)
    assert cfg["model_provider"] == "aigw"
    assert cfg["service_tier"] == "auto"
    assert cfg["web_search"] == "disabled"
    assert cfg["project_doc_max_bytes"] == 0
    assert cfg["skills"]["bundled"]["enabled"] is False
    assert cfg["skills"]["include_instructions"] is False
    for feature in ("multi_agent", "goals", "view_image"):
        assert cfg["features"][feature] is False


@pytest.mark.parametrize("level,expected", sorted(CODEX_EFFORT_TABLE.items()))
def test_reasoning_effort_for_each_table_row(tmp_path, monkeypatch, level, expected):
    _setup(monkeypatch, tmp_path)
    _, obs, _ = _run(tmp_path, thinking=level)
    assert _config(obs)["model_reasoning_effort"] == expected


def test_effort_argument_is_used_when_thinking_is_unset(tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path)
    _, obs, _ = _run(tmp_path, effort="xhigh")
    assert _config(obs)["model_reasoning_effort"] == "high"


def test_unset_level_falls_back_to_medium(tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path)
    _, obs, _ = _run(tmp_path)
    assert _config(obs)["model_reasoning_effort"] == "medium"


# -- E.5: a model's effort_map ---------------------------------------------------

EMAP_A, EMAP_B = "example/model-a", "example/model-b"


def _emap_effort(tmp_path, monkeypatch, maps, *, model, thinking=None, effort=None):
    """The `model_reasoning_effort` the config carries for `model` when the
    run's wiring carries `maps` (`{ref: {level: string}}`)."""
    _setup(monkeypatch, tmp_path)
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "llm-wiring.json").write_text(json.dumps({
        "mode": "demo", "env": {}, "mounts": [],
        "models": {r: {"effortMap": m} for r, m in maps.items()}}))
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    runner = CodexRunner(ws, home_fn=lambda: tmp_path / "home", config_dir=cfg_dir)
    result = asyncio.run(runner.run(
        "the prompt", tmp_path / "output.jsonl", model=model, thinking=thinking,
        effort=effort, timeout_s=60))
    assert not result.error_message, result.error_message
    return _config(json.loads((tmp_path / "observed.json").read_text()))[
        "model_reasoning_effort"]


def _emap_bundle(tier):
    from ralphd.engine import tiers
    from ralphd.engine.config import JobConfig
    cfg = JobConfig(
        model=EMAP_A, thinking_overrides={"worker": "max"},
        model_tiers={"worker": {"trivial": {"model": EMAP_B, "thinking": "max"}}})
    return tiers.resolve_bundle("worker", tier, tiers.default_host_map(cfg))


def test_a_map_sending_max_to_high_reaches_the_codex_reasoning_effort(tmp_path, monkeypatch):
    assert _emap_effort(tmp_path, monkeypatch, {EMAP_A: {"max": "high"}},
                        model=EMAP_A, thinking="max") == "high"


def test_codex_max_without_a_map_is_the_medium_fallback(tmp_path, monkeypatch):
    assert _emap_effort(tmp_path, monkeypatch, {}, model=EMAP_A,
                        thinking="max") == "medium"


def test_an_unmapped_level_keeps_its_codex_table_row(tmp_path, monkeypatch):
    assert _emap_effort(tmp_path, monkeypatch, {EMAP_A: {"max": "high"}},
                        model=EMAP_A, thinking="minimal") == "low"
    assert _emap_effort(tmp_path / "x", monkeypatch, {EMAP_A: {"max": "high"}},
                        model=EMAP_A, thinking="xhigh") == "high"


def test_a_map_wins_over_the_codex_table_row_and_is_sent_as_written(tmp_path, monkeypatch):
    assert _emap_effort(tmp_path, monkeypatch, {EMAP_A: {"xhigh": "turbo"}},
                        model=EMAP_A, effort="xhigh") == "turbo"


def test_a_tier_override_to_another_model_uses_that_models_codex_map(tmp_path, monkeypatch):
    from ralphd.engine import tiers
    maps = {EMAP_A: {"max": "low"}, EMAP_B: {"max": "high"}}
    trivial, normal = _emap_bundle("trivial"), _emap_bundle("normal")
    assert (trivial.model, normal.model) == (EMAP_B, EMAP_A)
    assert _emap_effort(tmp_path / "b", monkeypatch, maps, model=trivial.model,
                        thinking=trivial.thinking, effort=trivial.effort) == "high"
    assert _emap_effort(tmp_path / "a", monkeypatch, maps, model=normal.model,
                        thinking=normal.thinking, effort=normal.effort) == "low"
    lowered = tiers.lower_bundle(trivial)
    assert _emap_effort(tmp_path / "l", monkeypatch,
                        {EMAP_B: {"xhigh": "medium"}}, model=lowered.model,
                        thinking=lowered.thinking, effort=lowered.effort) == "medium"


# -- (3) the aigw provider ----------------------------------------------------

def test_aigw_provider_table(one_run):
    _, obs, _, _ = one_run
    provider = _config(obs)["model_providers"]["aigw"]
    assert provider["name"]
    assert provider["base_url"] == FAKE_BASE_URL
    assert provider["env_key"] == "AWS_BEARER_TOKEN_BEDROCK"
    assert provider["wire_api"] == "responses"
    assert 0 <= provider["request_max_retries"] <= 2
    assert 0 <= provider["stream_max_retries"] <= 2


def _header_values(obs: dict, itdir_unused=None) -> dict:
    """NAME -> value as `codex` sees them: `env_http_headers` names the
    variable, the observed environment holds the value."""
    table = _config(obs)["model_providers"]["aigw"]["env_http_headers"]
    return {name: obs["env"][var] for name, var in table.items()}


def test_profile_header_reaches_codex_through_env_http_headers(one_run):
    _, obs, _, _ = one_run
    provider = _config(obs)["model_providers"]["aigw"]
    assert "http_headers" not in provider
    assert list(provider["env_http_headers"]) == ["X-Jira-ID"]
    assert _header_values(obs) == {"X-Jira-ID": "JIRA-123"}
    assert "JIRA-123" not in obs["config_toml"]


def test_no_headers_means_no_header_tables(tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path)
    _, obs, _ = _run(tmp_path)
    provider = _config(obs)["model_providers"]["aigw"]
    assert "http_headers" not in provider
    assert "env_http_headers" not in provider


def test_header_values_with_quotes_survive_the_environment_round_trip(tmp_path, monkeypatch):
    tricky = 'a "quoted" \\ value, ünïcode'
    _setup(monkeypatch, tmp_path, headers={"X-Tricky": tricky, "X Odd.Name": "v"})
    _, obs, _ = _run(tmp_path)
    assert _header_values(obs) == {"X-Tricky": tricky, "X Odd.Name": "v"}


# -- a header that carries a credential (the gateway token or any other) -------

SECOND_SECRET = "fake-second-credential-FOR-TESTS-ONLY-9876"


def _credential_headers() -> dict:
    return {
        "Authorization": f"Bearer {FAKE_TOKEN}",          # the gateway token itself
        "X-Api-Key": SECOND_SECRET,                         # an unrelated credential
        "X-Signed": f"sig={SECOND_SECRET};tok={FAKE_TOKEN}",  # both in one value
        "X-Org-Id": "acme-corp",
    }


def _all_files(itdir: Path):
    return [f for f in itdir.rglob("*") if f.is_file()]


def test_credential_headers_never_reach_config_argv_or_scratch_files(tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path, headers=_credential_headers(),
           STUB_CODEX_SCENARIO="echo_stderr",
           STUB_CODEX_STDERR_LINES=f"sent {FAKE_TOKEN}|saw {SECOND_SECRET} twice {SECOND_SECRET}",
           STUB_CODEX_TEXT=f"header was {SECOND_SECRET}\n<promise>COMPLETE</promise>")
    result, obs, itdir = _run(tmp_path)
    assert not result.error_message
    for secret in (FAKE_TOKEN, SECOND_SECRET):
        assert secret not in obs["config_toml"]
        assert not any(secret in arg for arg in obs["argv"])
        files = _all_files(itdir)
        assert any(f.name == "wrapper.json" for f in files)
        assert any(f.name == "stderr.log" for f in files)
        for f in files:
            assert secret not in f.read_text(errors="replace"), f
    # codex still receives every value, by name, from its environment
    assert _header_values(obs) == _credential_headers()
    provider = _config(obs)["model_providers"]["aigw"]
    assert provider["env_key"] == "AWS_BEARER_TOKEN_BEDROCK"
    assert "http_headers" not in provider
    wrapper = json.loads((itdir / "output.codex-scratch" / "wrapper.json").read_text())
    assert set(wrapper["headers"]) == set(_credential_headers())
    assert all(v.startswith("RALPHD_CODEX_HEADER_") for v in wrapper["headers"].values())


def test_credential_header_values_are_masked_in_the_streams_the_runner_keeps(tmp_path, monkeypatch):
    from ralphd.engine import redact
    _setup(monkeypatch, tmp_path, headers=_credential_headers(),
           STUB_CODEX_SCENARIO="echo_stderr",
           STUB_CODEX_STDERR_LINES=f"saw {SECOND_SECRET}",
           STUB_CODEX_TEXT=f"header was {SECOND_SECRET}\n<promise>COMPLETE</promise>")
    monkeypatch.setattr(redact, "_map", {})  # the engine map knows neither value
    _, _, itdir = _run(tmp_path)
    log = (itdir / "output.codex-scratch" / "stderr.log").read_text()
    assert "[REDACTED:codex-header:X-Api-Key]" in log
    pi = (itdir / "output.jsonl").read_text()
    assert "[REDACTED:codex-header:X-Api-Key]" in pi
    raw = (itdir / "output.codex.jsonl").read_text()
    assert "[REDACTED:codex-header:X-Api-Key]" in raw
    for f in _all_files(itdir):
        assert SECOND_SECRET not in f.read_text(errors="replace"), f


def test_a_header_value_shorter_than_the_secret_floor_is_not_masked_but_still_not_written(
        tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path, headers={"X-Tag": "t1"})
    _, obs, itdir = _run(tmp_path)
    assert "t1" not in obs["config_toml"]
    assert _header_values(obs) == {"X-Tag": "t1"}
    wrapper = json.loads((itdir / "output.codex-scratch" / "wrapper.json").read_text())
    assert "t1" not in json.dumps(wrapper)


# -- a credential header resolved from a profile reference, end to end --------
#
# The tests above hand the runner already-literal header values. These start
# one step earlier: a codex LLM profile (and `--llm-header` specs) whose header
# values are `${env:}`/`${file:}`/`${cmd:}` references, resolved by the same
# `llm_profiles.resolve_profile`/`resolve_header_specs` calls `ralphctl start`
# makes, merged and written as the container's pi `models.json` exactly as
# `cmd_start` writes it, then run through the real `CodexRunner` against the
# stub. The bearer token itself comes from a `${file:}` reference in the
# profile's `env:` block.

REF_TOKEN = "fake-referenced-bearer-FOR-TESTS-ONLY-4242"
REF_KEY = "fake-referenced-apikey-FOR-TESTS-ONLY-5151"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def _ref_profile(tmp_path: Path, auth_ref: str, *, top_level: dict | None = None) -> Path:
    """A codex profile in a scratch registry; returns the registry root."""
    import yaml
    tok = _write(tmp_path / "creds" / "gateway-token", REF_TOKEN + "\n")
    doc = {
        "harness": "codex",
        "model": MODEL_REF,
        "env": {"AWS_BEARER_TOKEN_BEDROCK": f"${{file:{tok}}}",
                "AIGW_OPENAI_BASE_URL": FAKE_BASE_URL},
        "pi": {"providers": {"aigw-openai": {
            "baseUrl": FAKE_BASE_URL, "api": "openai-responses",
            "headers": {"Authorization": auth_ref, "X-Org-Id": "acme-corp"}}}},
    }
    if top_level:
        doc["headers"] = top_level
    reg = tmp_path / "registry"
    _write(reg / "llm-profiles" / "gw-codex.yaml", yaml.safe_dump(doc))
    return reg


def _resolve_into_home(mp, tmp_path: Path, reg: Path, specs: list[str] = (),
                       host_env: dict | None = None) -> tuple[dict, set]:
    """Resolve the profile and the `--llm-header` specs the way `cmd_start`
    does, write the result as the fake home's pi `models.json` and export the
    profile's `env:` (the container's `-e` flags). Returns the provider's
    resolved header map and the names `resolve_profile` reports ref-derived."""
    from ralphd.cli import llm_profiles
    host = dict(os.environ, **(host_env or {}))
    ref_names: set[str] = set()
    prof = llm_profiles.resolve_profile("gw-codex", reg, host, header_ref_names=ref_names)
    overrides = llm_profiles.resolve_header_specs(list(specs), host, ref_names=ref_names)
    pi_doc = llm_profiles.merge_headers_into_pi_config(prof["pi"], overrides)
    _setup(mp, tmp_path)  # stub wiring; models.json is replaced below
    for k, v in prof["env"].items():
        mp.setenv(k, v)
    agent = tmp_path / "home" / ".pi" / "agent"
    (agent / "models.json").write_text(json.dumps(pi_doc, indent=1))
    return pi_doc["providers"]["aigw-openai"]["headers"], ref_names


def _assert_no_secret_written(obs: dict, itdir: Path, secrets: tuple[str, ...]) -> None:
    files = _all_files(itdir)
    names = {f.name for f in files}
    assert {"wrapper.json", "stderr.log", "output.jsonl", "output.codex.jsonl"} <= names
    for secret in secrets:
        assert secret not in obs["config_toml"]
        assert not any(secret in arg for arg in obs["argv"])
        for f in files:
            assert secret not in f.read_text(errors="replace"), f


def _ref_cases(tmp_path: Path) -> dict[str, str]:
    key = _write(tmp_path / "creds" / "auth-header", f"Bearer {REF_TOKEN}\n")
    return {
        # the header carries the profile's own (file-resolved) token by env
        "env": "${env:AWS_BEARER_TOKEN_BEDROCK}",
        "file": f"${{file:{key}}}",
        "cmd": f"${{cmd:printf 'Bearer %s' \"$(cat {tmp_path / 'creds' / 'gateway-token'})\"}}",
    }


@pytest.mark.parametrize("kind", ["env", "file", "cmd"])
def test_referenced_credential_header_never_reaches_config_argv_or_scratch(
        tmp_path, monkeypatch, kind):
    from ralphd.engine import redact
    auth_ref = _ref_cases(tmp_path)[kind]
    reg = _ref_profile(tmp_path, auth_ref)
    headers, ref_names = _resolve_into_home(monkeypatch, tmp_path, reg)
    expected_auth = REF_TOKEN if kind == "env" else f"Bearer {REF_TOKEN}"
    # the reference really resolved (to the bearer token), and is reported
    # ref-derived, so the run's display surfaces mask it
    assert headers == {"Authorization": expected_auth, "X-Org-Id": "acme-corp"}
    assert ref_names == {"Authorization"}
    monkeypatch.setenv("STUB_CODEX_SCENARIO", "echo_stderr")
    monkeypatch.setenv("STUB_CODEX_STDERR_LINES", f"auth {expected_auth}|tok {REF_TOKEN}")
    monkeypatch.setenv("STUB_CODEX_TEXT", f"sent {expected_auth}\n<promise>COMPLETE</promise>")
    monkeypatch.setattr(redact, "_map", {})  # no help from the engine's map
    result, obs, itdir = _run(tmp_path)
    assert not result.error_message
    # the resolved header reaches codex's environment, by variable name
    assert _header_values(obs) == headers
    assert obs["env"]["AWS_BEARER_TOKEN_BEDROCK"] == REF_TOKEN
    provider = _config(obs)["model_providers"]["aigw"]
    assert provider["env_key"] == "AWS_BEARER_TOKEN_BEDROCK"
    assert "http_headers" not in provider
    _assert_no_secret_written(obs, itdir, (REF_TOKEN, expected_auth))


def test_referenced_headers_from_shorthand_and_llm_header_flags_are_never_written(
        tmp_path, monkeypatch):
    """The same rule for the two other places a header comes from: the
    profile's top-level `headers:` shorthand (a `${file:}` API key) and
    `--llm-header` specs (an `${env:}` host variable and a `${cmd:}`), with
    a flag overriding the provider's own `Authorization`."""
    from ralphd.engine import redact
    keyfile = _write(tmp_path / "creds" / "api-key", REF_KEY + "\n")
    reg = _ref_profile(tmp_path, "literal-auth-overridden-below",
                       top_level={"X-Api-Key": f"${{file:{keyfile}}}"})
    specs = ["Authorization: ${env:RALPHD_TEST_PROXY_TOKEN}",
             "X-Signed=${cmd:printf 'sig=%s' \"$RALPHD_TEST_PROXY_TOKEN\"}",
             "X-Ticket: JIRA-77"]
    monkeypatch.setenv("RALPHD_TEST_PROXY_TOKEN", REF_TOKEN)
    headers, ref_names = _resolve_into_home(monkeypatch, tmp_path, reg, specs)
    assert headers == {"Authorization": REF_TOKEN, "X-Org-Id": "acme-corp",
                       "X-Api-Key": REF_KEY, "X-Signed": f"sig={REF_TOKEN}",
                       "X-Ticket": "JIRA-77"}
    assert ref_names == {"Authorization", "X-Api-Key", "X-Signed"}
    monkeypatch.setenv("STUB_CODEX_SCENARIO", "echo_stderr")
    monkeypatch.setenv("STUB_CODEX_STDERR_LINES", f"key {REF_KEY}|sig=sig={REF_TOKEN}")
    monkeypatch.setenv("STUB_CODEX_TEXT", f"used {REF_KEY}\n<promise>COMPLETE</promise>")
    monkeypatch.setattr(redact, "_map", {})
    result, obs, itdir = _run(tmp_path)
    assert not result.error_message
    assert _header_values(obs) == headers
    wrapper = json.loads((itdir / "output.codex-scratch" / "wrapper.json").read_text())
    assert set(wrapper["headers"]) == set(headers)
    _assert_no_secret_written(obs, itdir, (REF_TOKEN, REF_KEY))


_ESCAPED_SECRETS = {
    "plain": "fake-ONLY-escape-credential-alpha-0123456789",
    "quoted": 'fake-ONLY-escape-credential-"alpha"-0123456789',
    "backslash": r"fake-ONLY-escape-credential-alpha\beta-0123456789",
    "both": 'fake-ONLY-escape-"a\\b"-credential-0123456789',
    "unicode": "fake-ONLY-escape-credential-ünï-0123456789",
    "control": "fake-ONLY-escape-credential-tab\there-0123456789",
}


@pytest.mark.parametrize("in_map", [True, False], ids=["in-live-map", "header-only"])
@pytest.mark.parametrize("shape", sorted(_ESCAPED_SECRETS))
def test_a_credential_with_json_special_characters_is_masked_in_every_decoded_stream(
        tmp_path, monkeypatch, shape, in_map):
    """A quote, a backslash, a control or a non-ASCII character is written
    escaped in serialized JSON, so the value must be masked there in its
    escaped spelling too: after DECODING each retained stream, the credential
    is gone, with or without the engine's live redaction map knowing it."""
    from ralphd.engine import redact
    secret = _ESCAPED_SECRETS[shape]
    _setup(monkeypatch, tmp_path, headers={"X-Api-Key": secret, "X-Org-Id": "acme-corp"},
           STUB_CODEX_SCENARIO="echo_stderr",
           STUB_CODEX_STDERR_LINES=f"saw {secret}",
           STUB_CODEX_TEXT=f"The credential is {secret}\n<promise>COMPLETE</promise>")
    monkeypatch.setattr(redact, "_map", {secret: "peer:credential"} if in_map else {})
    result, obs, itdir = _run(tmp_path)
    assert not result.error_message
    assert _header_values(obs)["X-Api-Key"] == secret  # delivery is preserved

    def holds(value) -> bool:
        if isinstance(value, str):
            return secret in value
        if isinstance(value, dict):
            return any(holds(v) for v in value.values())
        if isinstance(value, list):
            return any(holds(v) for v in value)
        return False

    for name in ("output.jsonl", "output.codex.jsonl"):
        lines = (itdir / name).read_text().splitlines()
        assert lines
        assert not any(holds(json.loads(line)) for line in lines), name
    log_text = log_render.render_to_text((itdir / "output.jsonl").read_text(), False,
                                         log_render.new_render_state())
    assert secret not in log_text
    assert secret not in result.final_text
    assert "[REDACTED:" in result.final_text
    for f in _all_files(itdir):
        assert secret not in f.read_text(errors="replace"), f


@pytest.mark.parametrize("value", [
    'a"b-secret-value-123', r"a\b-secret-value-123", "tab\there-secret-123",
    "ünï-secret-value-123", 'mix"\\-secret-value-123'])
def test_scrub_text_masks_a_secret_in_every_json_spelling(value):
    from ralphd.engine import redact
    extra = {value: "lbl"}
    for ascii_only in (False, True):
        once = json.dumps({"k": value}, ensure_ascii=ascii_only)
        twice = json.dumps({"k": once}, ensure_ascii=ascii_only)
        for doc in (once, twice):
            out = redact.scrub_text(doc, extra)
            assert "[REDACTED:lbl]" in out
            assert json.loads(out)  # still valid JSON
            assert value not in json.dumps(json.loads(out), ensure_ascii=False)
    assert redact.scrub_text(f"raw {value} text", extra) == "raw [REDACTED:lbl] text"


def test_the_wrapper_mask_covers_json_spellings_of_the_token_and_headers(monkeypatch):
    token = 'tok-"quoted"-\\-0123456789'
    header = 'hdr-"x"-\\-0123456789'
    monkeypatch.setattr(codex_mod, "_extra_masks", {header: "[REDACTED:codex-header:H]"})
    doc = json.dumps({"a": token, "b": header})
    out = codex_mod.mask_all(doc, token)
    assert token not in out and header not in out
    assert json.loads(out) == {"a": "[REDACTED:env:AWS_BEARER_TOKEN_BEDROCK]",
                               "b": "[REDACTED:codex-header:H]"}


_JSON_LITERAL = re.compile(r'"(?:[^"\\\n]|\\.)*"')


def _recoverable(value, secret: str) -> bool:
    """Can `secret` be read back out of `value` by JSON decoding, however
    deep? A string holds it verbatim, or decodes (whole, or any JSON string
    literal inside it) to something that does."""
    if isinstance(value, dict):
        return any(_recoverable(v, secret) for v in value.values())
    if isinstance(value, list):
        return any(_recoverable(v, secret) for v in value)
    if not isinstance(value, str):
        return False
    if secret in value:
        return True
    try:
        whole = json.loads(value)
    except (ValueError, TypeError):
        whole = None
    if whole is not None and whole != value and _recoverable(whole, secret):
        return True
    for m in _JSON_LITERAL.finditer(value):
        if "\\" in m.group(0):
            try:
                inner = json.loads(m.group(0))
            except ValueError:
                continue
            if inner != value and _recoverable(inner, secret):
                return True
    # A bare string body (no quotes round it, in prose or in a body), read
    # back by a tolerant decoder of its own: every escape decoded, surrogate
    # pairs joined, whatever is around it.
    for segment in re.split(r'["\n]', value):
        if "\\" in segment:
            inner = _decode_escapes(segment)
            if inner != segment and _recoverable(inner, secret):
                return True
    return False


_SIMPLE_ESCAPES = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}


def _decode_escapes(segment: str) -> str:
    def one(m):
        esc = m.group(1)
        if esc[0] == "u" and len(esc) == 5:
            return chr(int(esc[1:], 16))
        return _SIMPLE_ESCAPES.get(esc, esc)
    text = re.sub(r"\\(u[0-9a-fA-F]{4}|.)", one, segment)
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _nest(secret: str, depth: int, *, ascii_only: bool = False) -> str:
    payload = secret
    for _ in range(depth):
        payload = json.dumps({"payload": payload}, ensure_ascii=ascii_only)
    return payload


def _u_escaped(text: str) -> str:
    """`text` as a JSON string body with EVERY character written `\\uXXXX` in
    upper-case hex -- an escape `json.dumps` never writes."""
    return "".join(f"\\u{ord(c):04X}" for c in text)


_NESTED_SECRETS = {
    "plain": "fake-ONLY-nested-apikey-alpha-0123456789",
    "quoted": 'fake-ONLY-nested-apikey-"alpha"-0123456789',
    "backslash": "fake-ONLY-nested-apikey-alpha\\beta-0123456789",
}


def _referenced_apikey_run(tmp_path, monkeypatch, secret: str, in_map: bool, *,
                           text: str, stderr_line: str):
    """A codex profile whose X-Api-Key is a `${file:}` reference, resolved by
    `resolve_profile`, run through `CodexRunner` against the shipped stub,
    which echoes `text` as the agent message and `stderr_line` on stderr."""
    import yaml
    from ralphd.cli import llm_profiles
    from ralphd.engine import redact
    cred = _write(tmp_path / "creds" / "apikey", secret + "\n")
    doc = {"harness": "codex", "model": MODEL_REF,
           "env": {"AWS_BEARER_TOKEN_BEDROCK": FAKE_TOKEN, "AIGW_OPENAI_BASE_URL": FAKE_BASE_URL},
           "pi": {"providers": {"aigw-openai": {
               "baseUrl": FAKE_BASE_URL, "api": "openai-responses",
               "headers": {"X-Api-Key": f"${{file:{cred}}}"}}}}}
    reg = tmp_path / "registry"
    _write(reg / "llm-profiles" / "gw-codex.yaml", yaml.safe_dump(doc))
    ref_names: set[str] = set()
    prof = llm_profiles.resolve_profile("gw-codex", reg, dict(os.environ),
                                        header_ref_names=ref_names)
    assert ref_names == {"X-Api-Key"}
    assert prof["pi"]["providers"]["aigw-openai"]["headers"]["X-Api-Key"] == secret
    assert "|" not in stderr_line  # the stub's line separator
    _setup(monkeypatch, tmp_path, STUB_CODEX_SCENARIO="echo_stderr",
           STUB_CODEX_TEXT=text, STUB_CODEX_STDERR_LINES=stderr_line)
    for k, v in prof["env"].items():
        monkeypatch.setenv(k, v)
    (tmp_path / "home" / ".pi" / "agent" / "models.json").write_text(json.dumps(prof["pi"]))
    monkeypatch.setattr(redact, "_map", {secret: "test:referenced-apikey"} if in_map else {})
    result, obs, itdir = _run(tmp_path)
    assert result.exit_code == 0 and not result.error_message
    assert _header_values(obs)["X-Api-Key"] == secret  # delivery is preserved
    assert secret not in obs["config_toml"]
    assert not any(secret in arg for arg in obs["argv"])
    return result, itdir


def _leaks(result, itdir: Path, secret: str) -> dict[str, bool]:
    leaks = {}
    for name in ("output.jsonl", "output.codex.jsonl"):
        lines = (itdir / name).read_text().splitlines()
        assert lines
        leaks[name] = _recoverable([json.loads(line) for line in lines], secret)
    rendered = log_render.render_to_text((itdir / "output.jsonl").read_text(), False,
                                         log_render.new_render_state())
    leaks["log_render"] = _recoverable(rendered.splitlines(), secret)
    leaks["final_text"] = _recoverable(result.final_text, secret)
    stderr = (itdir / "output.codex-scratch" / "stderr.log").read_text()
    leaks["stderr.log"] = _recoverable(stderr.splitlines(), secret)
    return leaks


@pytest.mark.parametrize("in_map", [True, False], ids=["in-live-map", "header-only"])
@pytest.mark.parametrize("depth", [0, 1, 2, 3, 4, 5])
@pytest.mark.parametrize("shape", sorted(_NESTED_SECRETS))
def test_a_referenced_credential_is_not_recoverable_from_any_json_nesting_depth(
        tmp_path, monkeypatch, shape, depth, in_map):
    """However many JSON documents deep the agent nests a referenced
    credential (a quote and a backslash double their escapes at every level),
    decoding the retained streams never gives it back; the plain value is the
    control."""
    secret = _NESTED_SECRETS[shape]
    payload = _nest(secret, depth)
    result, itdir = _referenced_apikey_run(tmp_path, monkeypatch, secret, in_map,
                                           text=payload, stderr_line=payload)
    leaks = _leaks(result, itdir, secret)
    assert not any(leaks.values()), leaks
    assert "[REDACTED:" in result.final_text


@pytest.mark.parametrize("in_map", [True, False], ids=["in-live-map", "header-only"])
def test_a_credential_written_with_escapes_json_dumps_never_writes_is_not_recoverable(
        tmp_path, monkeypatch, in_map):
    """Beyond the canonical spellings: every character as upper-case
    `\\uXXXX`, an escaped solidus, and a document nested as a string inside
    free text (not a whole-string JSON value) still decode to nothing."""
    secret = 'fake-ONLY-nonstandard-"key"/with\\slash-0123456789'
    inner = '{"k": "' + _u_escaped(secret) + '", "url": "a\\/b"}'
    text = "agent says " + json.dumps({"doc": inner}) + " and " + json.dumps(_nest(secret, 3))
    stderr_line = "codex: " + json.dumps(inner)
    result, itdir = _referenced_apikey_run(tmp_path, monkeypatch, secret, in_map,
                                           text=text, stderr_line=stderr_line)
    leaks = _leaks(result, itdir, secret)
    assert not any(leaks.values()), leaks


def _utf16_escaped(text: str) -> str:
    """`text` as a bare JSON string body, every UTF-16 code unit `\\uxxxx` in
    lower-case hex (a supplementary character becomes a surrogate pair)."""
    units = text.encode("utf-16-be")
    return "".join(f"\\u{int.from_bytes(units[i:i + 2], 'big'):04x}"
                   for i in range(0, len(units), 2))


_BARE_BODY_SECRETS = {
    "quote-backslash": 'fake-ONLY-string-body-7249-"alpha"\\beta',
    "astral-solidus": 'fake-ONLY-bare-body-"x"\\y/\U0001F9EA-\u00e9-0123',
}


@pytest.mark.parametrize("in_map", [True, False], ids=["in-live-map", "header-only"])
@pytest.mark.parametrize("shape", sorted(_BARE_BODY_SECRETS))
def test_a_credential_echoed_as_a_bare_escaped_string_body_is_not_recoverable(
        tmp_path, monkeypatch, shape, in_map):
    """The agent echoes the credential as a JSON string BODY with no quotes
    round it, every character `\\uxxxx`: ordinary JSON decoding of that body
    gives the value back, so every retained stream masks it."""
    secret = _BARE_BODY_SECRETS[shape]
    body = _utf16_escaped(secret)
    assert json.loads('"' + body + '"') == secret
    result, itdir = _referenced_apikey_run(tmp_path, monkeypatch, secret, in_map,
                                           text=body, stderr_line=body)
    leaks = _leaks(result, itdir, secret)
    assert not any(leaks.values()), leaks
    assert "[REDACTED:" in result.final_text


@pytest.mark.parametrize("in_map", [True, False], ids=["in-live-map", "header-only"])
def test_a_partly_escaped_bare_body_in_prose_is_not_recoverable(tmp_path, monkeypatch, in_map):
    """Same rule, other spellings: a credential with no JSON-special character
    at all, one letter written `\\u0066` amid prose; a quoted one written with
    `\\"` and `\\/` and raw letters; and a body escaped twice by hand (the
    body of a body), none in quotes. Text around each survives."""
    secret = "fake-ONLY-plain-apikey/7741-0123456789"
    quoted = 'fake-ONLY-quoted-"k"\\v-5518'
    once = "\\u0066ake-ONLY-plain-apikey\\/7741-0123456789"
    assert json.loads('"' + once + '"') == secret
    twice = json.dumps(_utf16_escaped(secret))[1:-1]
    text = f"key is {once} -- again {twice} -- end"
    stderr_line = "codex: header " + once + " sent"
    result, itdir = _referenced_apikey_run(tmp_path, monkeypatch, secret, in_map,
                                           text=text, stderr_line=stderr_line)
    leaks = _leaks(result, itdir, secret)
    assert not any(leaks.values()), leaks
    assert result.final_text.startswith("key is ") and result.final_text.endswith(" end")
    from ralphd.engine import redact
    hand = 'fake-ONLY-quoted-\\"k\\"\\\\v-5518'
    assert json.loads('"' + hand + '"') == quoted
    out = redact.mask_values("prose " + hand + " tail", {quoted: "[M]"})
    assert out == "prose [M] tail"


def test_a_map_only_secret_is_masked_in_final_text(tmp_path, monkeypatch):
    """A live-map secret that is no header value (the wrapper does not know
    it) is masked in `final_text` too, not only in the files: plain, quoted
    and as a bare escaped body."""
    from ralphd.engine import redact
    secret = 'fake-ONLY-map-only-"m"\\n-0123456789'
    text = f"plain {secret} body {_utf16_escaped(secret)} doc {_nest(secret, 2)}"
    _setup(monkeypatch, tmp_path, STUB_CODEX_SCENARIO="echo_stderr",
           STUB_CODEX_TEXT=text, STUB_CODEX_STDERR_LINES="no secret here")
    monkeypatch.setattr(redact, "_map", {secret: "env:MAP_ONLY_TOKEN"})
    result, _obs, itdir = _run(tmp_path)
    assert result.exit_code == 0 and not result.error_message
    leaks = _leaks(result, itdir, secret)
    assert not any(leaks.values()), leaks
    assert result.final_text.count("[REDACTED:env:MAP_ONLY_TOKEN]") == 3


def test_mask_values_leaves_unrelated_escapes_and_bad_escapes_alone():
    """Only a run that decodes to a value changes: other escapes, an invalid
    escape and a lone surrogate are left byte for byte, and a masked line
    holding them still parses."""
    from ralphd.engine import redact
    secret = 'fake-ONLY-"lone"-0123456789'
    other = json.dumps({"a": "\\ud800 \\q \\u00E9 \\/ x", "b": "\ud800"})
    assert redact.mask_values(other, {secret: "[M]"}) == other
    line = json.dumps({"a": "\ud800 " + _utf16_escaped(secret) + " \\q", "b": secret})
    out = redact.mask_values(line, {secret: "[M]"})
    assert json.loads(out) == {"a": "\ud800 [M] \\q", "b": "[M]"}


@pytest.mark.parametrize("ascii_only", [False, True])
def test_scrub_text_masks_a_redaction_map_secret_at_any_depth_and_keeps_the_line_valid(
        monkeypatch, ascii_only):
    """A live-map secret (not a header) with every JSON-special kind of
    character, nested eight deep with `ensure_ascii` alternating per level, is
    masked, and the scrubbed line still parses; a line with no secret is left
    byte for byte as it was."""
    from ralphd.engine import redact
    secret = 'fake-ONLY-map-"q"\\b\tü-0123456789'
    monkeypatch.setattr(redact, "_map", {secret: "env:SOME_TOKEN"})
    payload = secret
    for level in range(8):
        payload = json.dumps({"payload": payload}, ensure_ascii=(level % 2 == 0) == ascii_only)
    line = json.dumps({"type": "message_end", "text": payload})
    out = redact.scrub_text(line)
    assert not _recoverable(json.loads(out), secret)
    assert "[REDACTED:env:SOME_TOKEN]" in out
    untouched = json.dumps({"k": "no secret \\/ here \u00e9 \"q\" " + _nest("other", 4)})
    assert redact.scrub_text(untouched) == untouched


def test_the_wrapper_mask_reaches_any_depth_for_the_token_and_headers(monkeypatch):
    token = 'tok-"deep"-\\-0123456789'
    header = 'hdr-"deep"-\\-0123456789'
    monkeypatch.setattr(codex_mod, "_extra_masks", {header: "[REDACTED:codex-header:H]"})
    doc = json.dumps({"a": _nest(token, 6), "b": _nest(header, 6)})
    out = codex_mod.mask_all(doc, token)
    parsed = json.loads(out)
    assert not _recoverable(parsed, token) and not _recoverable(parsed, header)
    assert "REDACTED:env:AWS_BEARER_TOKEN_BEDROCK" in out and "REDACTED:codex-header:H" in out


def test_header_env_splits_names_from_values():
    names, values = codex_mod.header_env({"A": "one", "B": "two"})
    assert set(names) == {"A", "B"}
    assert {values[v] for v in names.values()} == {"one", "two"}
    assert all(not any(val in n for val in values.values()) for n in names.values())


def test_the_wrapper_scrub_keeps_the_header_variables():
    names, values = codex_mod.header_env({"A": "one"})
    env = dict(values, PATH="/bin", CODEX_FOO="x")
    codex_mod.scrub_environ(env)
    assert all(v in env for v in values)
    assert "CODEX_FOO" not in env


# -- (4) argv, stdin, no secret on disk or in argv ------------------------------

def test_argv_is_the_codex_exec_driver_with_no_prompt_argument(one_run):
    _, obs, _, tmp_path = one_run
    assert obs["argv"] == [
        "exec", "--json", "--skip-git-repo-check", "--ephemeral",
        "-C", str(tmp_path / "ws"),
        "--dangerously-bypass-approvals-and-sandbox", "-"]
    assert "the prompt" not in obs["argv"]
    assert obs["cwd"] == str(tmp_path / "ws")



def test_a_text_only_call_runs_read_only_in_the_given_cwd(tmp_path, monkeypatch):
    """`no_tools` (the PRD brief's side call) swaps the sandbox bypass for
    codex's read-only sandbox and points `-C` and the cwd at the scratch
    directory it is handed, never the workspace."""
    _setup(monkeypatch, tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    result, obs, _ = _run(tmp_path, cwd=scratch, no_tools=True)
    assert result.exit_code == 0
    assert obs["argv"] == [
        "exec", "--json", "--skip-git-repo-check", "--ephemeral",
        "-C", str(scratch), "--sandbox", "read-only", "-"]
    assert obs["cwd"] == str(scratch)

def test_prompt_arrives_on_stdin(one_run):
    _, obs, _, _ = one_run
    assert obs["stdin"] == "the prompt"


def test_skills_index_is_prepended_to_the_prompt(tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path)
    cfg_dir = tmp_path / "cfg" / "skills" / "demo"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "SKILL.md").write_text("---\nname: demo\ndescription: a demo skill\n---\nbody\n")
    itdir = tmp_path / "it"
    itdir.mkdir()
    (tmp_path / "ws").mkdir(exist_ok=True)
    runner = CodexRunner(tmp_path / "ws", config_dir=tmp_path / "cfg",
                         home_fn=lambda: tmp_path / "home")
    asyncio.run(runner.run("the prompt", itdir / "output.jsonl", model=MODEL_REF, timeout_s=60))
    stdin = json.loads((tmp_path / "observed.json").read_text())["stdin"]
    assert stdin.startswith("Skills are available for this task.")
    assert "- demo: a demo skill (" in stdin
    assert stdin.endswith("\n\nthe prompt")


def test_no_skills_means_the_prompt_alone(one_run):
    _, obs, _, _ = one_run
    assert not obs["stdin"].startswith("Skills are available")


def test_token_reaches_codex_only_through_its_environment_variable(one_run):
    _, obs, itdir, _ = one_run
    assert obs["env"]["AWS_BEARER_TOKEN_BEDROCK"] == FAKE_TOKEN
    assert FAKE_TOKEN not in obs["config_toml"]
    assert not any(FAKE_TOKEN in arg for arg in obs["argv"])
    for f in (itdir / "output.codex-scratch").rglob("*"):
        if f.is_file():
            assert FAKE_TOKEN not in f.read_text(), f
    assert obs["env"]["CODEX_HOME"] == obs["codex_home"]


# -- the wrapper's own seams ---------------------------------------------------

@pytest.mark.parametrize("missing", ["AIGW_OPENAI_BASE_URL", "AWS_BEARER_TOKEN_BEDROCK"])
def test_gateway_variable_missing_ends_in_band_without_launching_codex(
        tmp_path, monkeypatch, missing):
    _setup(monkeypatch, tmp_path)
    monkeypatch.delenv(missing)
    itdir = tmp_path / "it"
    itdir.mkdir()
    (tmp_path / "ws").mkdir(exist_ok=True)
    result = asyncio.run(CodexRunner(tmp_path / "ws", home_fn=lambda: tmp_path / "home").run(
        "p", itdir / "output.jsonl", model=MODEL_REF, timeout_s=60))
    assert not (tmp_path / "observed.json").exists()
    assert (result.error_message or "").startswith("codex_gateway_not_configured")
    assert missing in result.error_message
    assert FAKE_TOKEN not in result.error_message
    ends = [json.loads(l) for l in (itdir / "output.jsonl").read_text().splitlines()
            if '"message_end"' in l]
    assert ends[-1]["message"]["stopReason"] == "error"
    assert ends[-1]["message"]["errorMessage"].startswith("codex_gateway_not_configured")


# -- B.2: the child environment and the secret --------------------------------

def test_child_environment_is_scrubbed_and_keeps_the_gateway(tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path)
    for name in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL", "CODEX_FOO",
                 "OPENAI_ORG_ID", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL",
                 "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.setenv(name, "fake-" + name.lower())
    _, obs, _ = _run(tmp_path)
    env = obs["env"]
    for name in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL", "CODEX_FOO",
                 "OPENAI_ORG_ID", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL",
                 "CLAUDE_CODE_OAUTH_TOKEN"):
        assert name not in env, name
    assert env["AWS_BEARER_TOKEN_BEDROCK"] == FAKE_TOKEN
    assert env["AIGW_OPENAI_BASE_URL"] == FAKE_BASE_URL
    assert env["CODEX_HOME"] == obs["codex_home"]
    assert not any(k.startswith(("CODEX_", "OPENAI_")) and k != "CODEX_HOME" for k in env)


def test_scrub_list_covers_the_claude_code_gateway_routing():
    """The claude-code wrapper's strip list, minus the gateway token codex
    needs, is a subset of codex's (data mirrored, not imported)."""
    from ralphd.harness import claude_code, codex
    cc = set(claude_code.STRIPPED_ENV) - {"AWS_BEARER_TOKEN_BEDROCK"}
    assert cc <= set(codex.STRIPPED_ENV)
    assert set(claude_code.STRIPPED_ENV_PREFIXES) <= set(codex.STRIPPED_ENV_PREFIXES)
    env = {n: "x" for n in codex.STRIPPED_ENV | {"CODEX_X", "OPENAI_X", "CLAUDE_CODE_USE_BEDROCK",
                                                  "PATH", "AIGW_OPENAI_BASE_URL",
                                                  "AWS_BEARER_TOKEN_BEDROCK"}}
    codex.scrub_environ(env)
    assert sorted(env) == ["AIGW_OPENAI_BASE_URL", "AWS_BEARER_TOKEN_BEDROCK", "PATH"]


def test_the_token_is_masked_in_every_artifact_the_runner_leaves(tmp_path, monkeypatch):
    from ralphd.engine import redact
    _setup(monkeypatch, tmp_path, STUB_CODEX_SCENARIO="echo_token")
    saved = redact.live_redaction_map()
    redact.refresh_redaction_map(tmp_path / "home")
    assert FAKE_TOKEN in redact.live_redaction_map()
    try:
        _, obs, itdir = _run(tmp_path)
    finally:
        with redact._lock:
            redact._map.clear()
            redact._map.update(saved)
    assert obs["env"]["AWS_BEARER_TOKEN_BEDROCK"] == FAKE_TOKEN
    files = [itdir / "output.jsonl", itdir / "output.codex.jsonl",
             itdir / "output.codex-scratch" / "stderr.log"]
    for f in files:
        assert f.is_file(), f
        text = f.read_text()
        assert FAKE_TOKEN not in text, f
        assert "[REDACTED:env:AWS_BEARER_TOKEN_BEDROCK]" in text, f
    for f in itdir.rglob("*"):
        if f.is_file():
            assert FAKE_TOKEN not in f.read_text(errors="replace"), f


def test_the_wrapper_masks_the_token_itself_when_the_engine_map_is_empty(tmp_path, monkeypatch):
    """The wrapper's own mask is the second layer: with no engine redaction
    map live, the artifacts still hold no token."""
    from ralphd.engine import redact
    _setup(monkeypatch, tmp_path, STUB_CODEX_SCENARIO="echo_token")
    monkeypatch.setattr(redact, "_map", {})
    _, _, itdir = _run(tmp_path)
    for f in itdir.rglob("*"):
        if f.is_file():
            assert FAKE_TOKEN not in f.read_text(errors="replace"), f


def test_raw_events_go_to_output_codex_jsonl_and_pi_events_to_output_jsonl(one_run):
    _, _, itdir, _ = one_run
    raw = [json.loads(l) for l in (itdir / "output.codex.jsonl").read_text().splitlines()]
    assert [e["type"] for e in raw][-1] == "turn.completed"
    pi = [json.loads(l) for l in (itdir / "output.jsonl").read_text().splitlines()]
    assert all(e["type"] != "ralphd.codex_raw" for e in pi)
    assert any(e["type"] == "message_end" for e in pi)


# -- (3) the version gate (B.3) -----------------------------------------------

def test_the_minimum_codex_version_is_pinned():
    assert engine_config.CODEX_MIN_VERSION == "0.156.1"


def test_a_codex_cli_below_the_minimum_ends_in_band_without_a_turn(tmp_path, monkeypatch):
    observe = _setup(monkeypatch, tmp_path, STUB_CODEX_VERSION="0.156.0")
    result, _, itdir = _run(tmp_path)
    assert result.error_message.startswith("codex_version_too_old")
    assert "0.156.0" in result.error_message
    assert "0.156.1" in result.error_message
    assert result.exit_code == 1
    assert not observe.exists()  # no turn was ever started
    ends = [json.loads(l) for l in (itdir / "output.jsonl").read_text().splitlines()
            if '"message_end"' in l]
    assert ends[-1]["message"]["stopReason"] == "error"


def test_an_old_minor_with_big_patch_is_still_too_old(tmp_path, monkeypatch):
    """Numeric, not textual: 0.99.9 < 0.156.1 although '9' > '1' as text."""
    _setup(monkeypatch, tmp_path, STUB_CODEX_VERSION="0.99.9")
    result, _, _ = _run(tmp_path)
    assert result.error_message.startswith("codex_version_too_old")


def test_a_missing_codex_binary_is_codex_cli_not_found(tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path)
    monkeypatch.setenv("RALPHD_CODEX_CLI_PATH", str(tmp_path / "no-such-dir" / "codex"))
    result, obs, _ = _run(tmp_path)
    assert result.error_message.startswith("codex_cli_not_found")
    assert str(tmp_path / "no-such-dir" / "codex") in result.error_message
    assert result.exit_code == 1
    assert obs == {}


@pytest.mark.parametrize("version", ["0.156.1", "0.156.2", "0.157.0", "1.0.0"])
def test_exactly_the_minimum_and_newer_run(tmp_path, monkeypatch, version):
    _setup(monkeypatch, tmp_path, STUB_CODEX_VERSION=version)
    result, obs, _ = _run(tmp_path)
    assert not result.error_message
    assert result.exit_code == 0
    assert obs["argv"][0] == "exec"


def test_the_cli_path_defaults_to_codex_on_path(tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "codex").symlink_to(STUB)
    monkeypatch.delenv("RALPHD_CODEX_CLI_PATH")
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    assert codex_mod.resolve_cli_path() == "codex"
    result, obs, _ = _run(tmp_path)
    assert not result.error_message
    assert obs["argv"][0] == "exec"


def test_no_codex_anywhere_is_codex_cli_not_found(tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path)
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.delenv("RALPHD_CODEX_CLI_PATH")
    monkeypatch.setenv("PATH", str(empty))
    result, _, _ = _run(tmp_path)
    assert result.error_message.startswith("codex_cli_not_found")


def test_the_version_prefix_and_suffix_are_tolerated():
    gate = codex_mod.version_gate
    assert codex_mod.cli_version("/nonexistent/codex") is None
    assert gate("codex", "0.156.1") is None
    assert gate("codex", "0.200.3") is None
    assert gate("codex", "0.156.0")["type"] == "codex_version_too_old"


def test_an_unreadable_version_is_refused_not_assumed_fine(tmp_path):
    cli = tmp_path / "codex"
    cli.write_text("#!/bin/sh\necho banner without a number\n")
    cli.chmod(0o755)
    assert codex_mod.cli_version(str(cli)) is None
    assert codex_mod.version_gate(str(cli), None)["type"] == "codex_version_too_old"


def test_the_gate_uses_the_shared_comparison_helper():
    from ralphd.cli import versions
    assert codex_mod.compare_versions is versions.compare_versions
    src = inspect.getsource(codex_mod)
    assert "def parse_version" not in src
    assert "def compare_versions" not in src


def _gate_calls(module_file: Path) -> tuple[set[str], set[str], set[str]]:
    """(names `version_gate` calls, names imported from `ralphd.cli.versions`,
    functions the module defines), read from source so the SDK-importing
    claude-code wrapper is never imported here."""
    import ast
    tree = ast.parse(module_file.read_text())
    imported = {a.asname or a.name for n in ast.walk(tree)
                if isinstance(n, ast.ImportFrom) and (n.module or "").endswith("cli.versions")
                for a in n.names}
    defined = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    gate = next(n for n in tree.body
                if isinstance(n, ast.FunctionDef) and n.name == "version_gate")
    called = {n.func.id for n in ast.walk(gate)
              if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    return called, imported, defined


@pytest.mark.parametrize("module", ["codex.py", "claude_code.py"])
def test_both_harness_gates_compare_with_the_one_shared_helper(module):
    called, imported, defined = _gate_calls(REPO / "src" / "ralphd" / "harness" / module)
    assert "compare_versions" in imported
    assert "compare_versions" in called
    assert "parse_version" not in called
    assert not {"parse_version", "compare_versions"} & defined


# -- (4) the child path: agent uid and the startup watchdog (B.3) --------------

def test_the_wrapper_runs_as_the_agent_uid_privsep_selects(tmp_path, monkeypatch):
    sentinel = {"user": os.getuid(), "group": os.getgid()}
    spawned: list[dict] = []
    real_exec = asyncio.create_subprocess_exec

    async def spy(*cmd, **kwargs):
        spawned.append({"cmd": list(cmd), "kwargs": kwargs})
        return await real_exec(*cmd, **kwargs)

    _setup(monkeypatch, tmp_path)
    monkeypatch.setattr(runner_mod, "agent_child_kwargs", lambda: dict(sentinel))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    result, obs, _ = _run(tmp_path)
    assert not result.error_message
    (spawn,) = spawned
    assert spawn["cmd"][1:3] == ["-m", "ralphd.harness.codex"]
    assert spawn["kwargs"]["user"] == sentinel["user"]
    assert spawn["kwargs"]["group"] == sentinel["group"]
    assert spawn["kwargs"]["start_new_session"] is True
    assert obs["uid"] == sentinel["user"]


def test_the_startup_watchdog_fires_on_a_silent_codex(tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path, STUB_CODEX_SCENARIO="hang", STUB_CODEX_SILENT="1")
    monkeypatch.setattr(runner_mod, "SHUTDOWN_GRACE_S", 0.5)
    t0 = time.monotonic()
    result, _, _ = _run(tmp_path, timeout_s=120, startup_timeout_s=1.0)
    assert result.no_traffic_timeout
    assert not result.timed_out
    assert time.monotonic() - t0 < 30


# -- (5) the two output files (B.3) ---------------------------------------------

@pytest.fixture
def tools_run(tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path, STUB_CODEX_SCENARIO="tools")
    return _run(tmp_path)


def test_a_run_leaves_unwrapped_raw_events_and_pi_events(tools_run):
    result, _, itdir = tools_run
    assert not result.error_message
    raw = [json.loads(l) for l in (itdir / "output.codex.jsonl").read_text().splitlines()]
    pi = [json.loads(l) for l in (itdir / "output.jsonl").read_text().splitlines()]
    assert raw and pi
    # Codex's own event vocabulary, never the wrapper envelope.
    assert all("raw" not in e and e["type"] != "ralphd.codex_raw" for e in raw)
    assert raw[0]["type"] == "thread.started"
    assert {"item.started", "item.completed", "turn.completed"} <= {e["type"] for e in raw}
    # pi's vocabulary, never a codex event.
    assert not {e["type"] for e in pi} & {"thread.started", "turn.completed", "item.completed"}
    assert {"message_end", "tool_execution_start"} <= {e["type"] for e in pi}


def test_output_jsonl_parses_through_log_render_and_collapse_index(tools_run):
    _, _, itdir = tools_run
    out = itdir / "output.jsonl"
    text = log_render.render_to_text(out.read_text(), False, log_render.new_render_state())
    assert text.strip()
    index = collapse_index.compute_collapse_index(out)
    assert index["transcriptBytes"] == out.stat().st_size
    assert index["segments"]


# -- (6) abort, exit codes, cost and the cap kill (B.4) ---------------------------

import signal  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402

from ralphd.engine import state as state_mod  # noqa: E402
from ralphd.engine.config import JobConfig  # noqa: E402
from ralphd.engine.pricing import PricingChain, PricingMap  # noqa: E402


def _pi_events(stdout: str) -> list[dict]:
    """The wrapper's stdout lines that are pi events (not raw envelopes)."""
    events = [json.loads(line) for line in stdout.splitlines() if line.strip()]
    return [e for e in events if e.get("type") != codex_mod.CODEX_RAW_ENVELOPE_TYPE]


def _wrapper_config(tmp_path: Path, workspace: Path) -> Path:
    home = tmp_path / "codex-home"
    home.mkdir(exist_ok=True)
    cfg = {"model": MODEL_REF, "thinking": None, "effort": None,
           "workspace": str(workspace), "codex_home": str(home), "headers": {},
           "hat_tools": [], "run_root": None, "skills": []}
    path = tmp_path / "wrapper.json"
    path.write_text(json.dumps(cfg))
    return path


def _spawn_wrapper(tmp_path: Path, grace_s: float | None = None) -> subprocess.Popen:
    """The real wrapper as a child of the test. The disposition of SIGINT is
    reset first (runners ignore it and children inherit that)."""
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    cfg = _wrapper_config(tmp_path, ws)
    if grace_s is None:
        cmd = [sys.executable, "-m", "ralphd.harness.codex", "--config", str(cfg)]
    else:
        code = ("import sys, ralphd.harness.codex as c; "
                f"c.INTERRUPT_GRACE_S = {grace_s!r}; sys.exit(c.main(sys.argv[1:]))")
        cmd = [sys.executable, "-c", code, "--config", str(cfg)]
    proc = subprocess.Popen(
        cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, cwd=ws, env=dict(os.environ),
        preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
    proc.stdin.write("the prompt")
    proc.stdin.close()
    proc.stdin = None  # closed: `communicate` must not flush it again
    return proc


def _gone(pid: int, timeout_s: float = 15.0) -> bool:
    """True once `pid` no longer exists (a zombie nobody has reaped counts as gone)."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except (OSError, IndexError):
            return True
        if state in ("Z", "X"):
            return True
        time.sleep(0.05)
    return False


def _first_event_seen(proc: subprocess.Popen) -> str:
    return proc.stdout.readline()


def test_sigint_during_a_stream_aborts_with_exit_130_and_leaves_no_orphan(tmp_path, monkeypatch):
    pidfile = tmp_path / "child.pid"
    observe = _setup(monkeypatch, tmp_path, STUB_CODEX_SCENARIO="hang",
                     STUB_CODEX_CHILD_PIDFILE=str(pidfile))
    proc = _spawn_wrapper(tmp_path)
    try:
        assert _first_event_seen(proc)
        child, stub = int(pidfile.read_text()), json.loads(observe.read_text())["pid"]
        assert not _gone(child, 0.2)
        proc.send_signal(signal.SIGINT)
        rest, _ = proc.communicate(timeout=30)
        assert proc.returncode == 130
    finally:
        if proc.poll() is None:
            proc.kill()
    last = [e for e in _pi_events(rest) if e.get("type") == "message_end"][-1]
    assert last["message"]["stopReason"] == "aborted"
    assert _gone(stub), "the codex stub outlived the abort"
    assert _gone(child), "the stub's child is an orphan"


def test_a_codex_that_ignores_sigint_is_killed_after_the_grace_and_the_wrapper_exits_130(
        tmp_path, monkeypatch):
    pidfile = tmp_path / "child.pid"
    observe = _setup(monkeypatch, tmp_path, STUB_CODEX_SCENARIO="ignore_sigint",
                     STUB_CODEX_CHILD_PIDFILE=str(pidfile))
    proc = _spawn_wrapper(tmp_path, grace_s=1.0)
    try:
        assert _first_event_seen(proc)
        child, stub = int(pidfile.read_text()), json.loads(observe.read_text())["pid"]
        t0 = time.monotonic()
        proc.send_signal(signal.SIGINT)
        with pytest.raises(subprocess.TimeoutExpired):
            proc.wait(timeout=0.4)  # still inside the grace: the stub survived SIGINT
        rest, _ = proc.communicate(timeout=30)
        assert proc.returncode == 130
        assert time.monotonic() - t0 >= 0.9
    finally:
        if proc.poll() is None:
            proc.kill()
    last = [e for e in _pi_events(rest) if e.get("type") == "message_end"][-1]
    assert last["message"]["stopReason"] == "aborted"
    assert _gone(stub) and _gone(child)


def test_runner_interrupt_ends_the_iteration_aborted(tmp_path, monkeypatch):
    observe = _setup(monkeypatch, tmp_path, STUB_CODEX_SCENARIO="hang")
    runner = CodexRunner(tmp_path / "ws", home_fn=lambda: tmp_path / "home")
    (tmp_path / "ws").mkdir()
    (tmp_path / "it").mkdir()
    transcript = tmp_path / "it" / "output.jsonl"

    async def go():
        task = asyncio.ensure_future(runner.run(
            "the prompt", transcript, model=MODEL_REF, timeout_s=60))
        deadline = time.monotonic() + 30
        while not observe.exists() and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.5)
        assert runner.interrupt()
        return await task

    result = asyncio.run(go())
    assert result.interrupted
    assert result.exit_code == 130
    ends = [json.loads(line) for line in transcript.read_text().splitlines()
            if '"message_end"' in line]
    assert ends[-1]["message"]["stopReason"] == "aborted"
    assert _gone(json.loads(observe.read_text())["pid"])


def test_exit_0_without_turn_completed_is_an_error_naming_the_missing_event(tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path, STUB_CODEX_SCENARIO="no_terminal")
    result, _, itdir = _run(tmp_path)
    assert result.exit_code == 1
    assert "turn.completed" in result.error_message
    assert "without" in result.error_message
    ends = [json.loads(line) for line in (itdir / "output.jsonl").read_text().splitlines()
            if '"message_end"' in line]
    assert ends[-1]["message"]["stopReason"] == "error"


def test_exit_1_without_turn_failed_carries_the_last_stderr_line(tmp_path, monkeypatch):
    # a codex that dies with a crash message and no JSON terminal event
    crash = tmp_path / "crashing-codex"
    crash.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "if '--version' in sys.argv: print('codex-cli 0.156.1'); sys.exit(0)\n"
        "sys.stdin.read()\n"
        "print('first complaint', file=sys.stderr)\n"
        "print('fatal: model gateway refused the handshake', file=sys.stderr)\n"
        "sys.exit(1)\n")
    crash.chmod(0o755)
    _setup(monkeypatch, tmp_path)
    monkeypatch.setenv("RALPHD_CODEX_CLI_PATH", str(crash))
    result, _, _ = _run(tmp_path)
    assert result.exit_code == 1
    assert "exited 1" in result.error_message
    assert "turn.failed" in result.error_message
    assert result.error_message.endswith("fatal: model gateway refused the handshake")
    assert "first complaint" not in result.error_message


def test_a_turn_failed_keeps_its_own_message_and_exit_1(tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path, STUB_CODEX_SCENARIO="failed",
           STUB_CODEX_FAILED_MESSAGE="quota exceeded for stub")
    result, _, _ = _run(tmp_path)
    assert result.exit_code == 1
    assert "quota exceeded for stub" in result.error_message


# -- cost: three models, one metered basis ----------------------------------------

_STUB_USAGE_TOKENS = {"input": 400, "cacheRead": 2000, "output": 100}


def _pricing() -> PricingChain:
    operator = PricingMap.from_config({"models": {
        MODEL_REF: {"input": 2.0, "output": 8.0, "cacheRead": 0.5}}})
    builtin = PricingMap(models={
        "aigw-openai/openai.gpt-6.1-mini":
            PricingMap.from_config({"m": {"input": 1.0, "output": 4.0}}).models["m"]},
        name="builtin-test-table")
    return PricingChain((operator, builtin))


def _priced_run(tmp_path, monkeypatch, model: str, pricing, name: str):
    _setup(monkeypatch, tmp_path)
    (tmp_path / "ws").mkdir(exist_ok=True)
    (tmp_path / name).mkdir(exist_ok=True)
    runner = CodexRunner(tmp_path / "ws", home_fn=lambda: tmp_path / "home", pricing=pricing)
    result = asyncio.run(runner.run("p", tmp_path / name / "output.jsonl",
                                    model=model, timeout_s=60))
    assert not result.error_message
    cfg = JobConfig(billing={"payer": "gw-team", "basis": "metered", "profile": "cx",
                             "harness": "codex",
                             "subscription_payer": "claude-code subscription"})
    state_mod.stamp_billing(result.usage, *cfg.billing_for("codex"))
    return result.usage


def test_a_model_in_the_pricing_map_gets_costusd(tmp_path, monkeypatch):
    usage = _priced_run(tmp_path, monkeypatch, MODEL_REF, _pricing(), "a")
    assert usage["costUSD"] == pytest.approx(0.0026)  # 400*2 + 100*8 + 2000*0.5 per Mtok
    assert usage["costPriced"] is True
    assert "costDerivedUSD" not in usage
    assert usage["costBasis"] == "metered"
    assert (usage["payer"], usage["basis"]) == ("gw-team", "metered")
    assert usage["costUSD"] > 0 and not usage.get("costFree")
    for key, tokens in _STUB_USAGE_TOKENS.items():
        assert usage[key] == tokens


def test_a_model_only_a_built_in_table_knows_is_derived_like_a_pi_call(tmp_path, monkeypatch):
    pricing = _pricing()
    model = "aigw-openai/openai.gpt-6.1-mini"
    expected = pricing.derive({"input": 400, "output": 100, "cacheRead": 2000}, model)
    assert expected is not None and pricing.table_for(model) == "builtin-test-table"
    usage = _priced_run(tmp_path, monkeypatch, model, pricing, "b")
    assert usage["costDerivedUSD"] == pytest.approx(expected)
    assert usage["costDerived"] is True
    assert usage["costPriced"] is False
    assert "costUSD" not in usage
    assert usage["costBasis"] == "metered"
    assert (usage["payer"], usage["basis"]) == ("gw-team", "metered")


def test_a_model_with_no_rate_is_unpriced_not_free(tmp_path, monkeypatch):
    usage = _priced_run(tmp_path, monkeypatch, "aigw-openai/openai.no-such-model",
                        _pricing(), "c")
    assert usage["costPriced"] is False
    assert usage["costDerived"] is False
    assert "costUSD" not in usage and "costDerivedUSD" not in usage
    assert not usage.get("costFree")
    assert state_mod.cost_status(usage) == "unknown"
    assert usage["costBasis"] == "metered"
    assert (usage["payer"], usage["basis"]) == ("gw-team", "metered")


def test_a_plain_pricing_map_prices_through_the_same_path(tmp_path, monkeypatch):
    operator = PricingMap.from_config({"models": {MODEL_REF: {"input": 1.0, "output": 1.0}}})
    usage = _priced_run(tmp_path, monkeypatch, MODEL_REF, operator, "d")
    assert usage["costUSD"] == pytest.approx(operator.derive(_STUB_USAGE_TOKENS, MODEL_REF))
    assert usage["costBasis"] == "metered"


def test_no_pricing_source_leaves_the_cost_unknown_not_zero(tmp_path, monkeypatch):
    usage = _priced_run(tmp_path, monkeypatch, MODEL_REF, None, "e")
    assert usage["costPriced"] is False
    assert "costUSD" not in usage
    assert usage["costBasis"] == "metered"


# -- the iteration_timeout_s cap kill ---------------------------------------------

_CLAIM_TEXT = 'done\n<promise>COMPLETE</promise>\n{"verdict": "complete", "task_id": "001"}'


def test_a_cap_kill_keeps_the_workspace_edit_and_discards_the_completion_claim(
        tmp_path, monkeypatch):
    pidfile = tmp_path / "child.pid"
    # the stub streams a full completion claim (a verdict line AND the
    # whole-plan marker), then hangs until the cap kills it
    observe = _setup(monkeypatch, tmp_path, STUB_CODEX_SCENARIO="hang",
                     STUB_CODEX_HANG_CLAIM="1", STUB_CODEX_TEXT=_CLAIM_TEXT,
                     STUB_CODEX_WRITE_FILE="edit.txt",
                     STUB_CODEX_CHILD_PIDFILE=str(pidfile))
    monkeypatch.setattr(runner_mod, "SHUTDOWN_GRACE_S", 0.5)
    # The cap's 4 s count from the moment the claim is really in the raw
    # log, not from the spawn: on a loaded agent the stub can take longer
    # than the cap to start and stream it (gate build 6 of
    # v043-cures-converge-1 on bravo), so the cap fired first and the claim
    # this test is about never reached the engine. The runner's own cap wait
    # is held until that event, then runs unchanged.
    raw_log = tmp_path / "it" / "output.codex.jsonl"
    real_wait = asyncio.wait

    def claim_streamed():
        try:
            return True if "<promise>COMPLETE</promise>" in raw_log.read_text() else None
        except FileNotFoundError:
            return None

    async def cap_after_the_claim(fs, *args, timeout=None, **kw):
        if timeout == 4:
            await wait_for_event_async(
                claim_streamed, what="the stub's completion claim in the raw log")
        return await real_wait(fs, *args, timeout=timeout, **kw)

    monkeypatch.setattr(runner_mod.asyncio, "wait", cap_after_the_claim)
    t0 = time.monotonic()
    result, _, itdir = _run(tmp_path, timeout_s=4)
    assert result.timed_out
    assert time.monotonic() - t0 < 40
    # the claim really reached the engine before the cap: both streams carry it
    raw = (itdir / "output.codex.jsonl").read_text()
    assert '"agent_message"' in raw and "<promise>COMPLETE</promise>" in raw
    assert "turn.completed" not in raw
    transcript = (itdir / "output.jsonl").read_text()
    assert '\\"verdict\\": \\"complete\\"' in transcript
    # the edit the agent made before the cap stays in the workspace
    assert (tmp_path / "ws" / "edit.txt").read_text().startswith("written by stub-codex")
    # ...and the claim is discarded: the engine reads the worker verdict from
    # the last line of `final_text` and the plan marker from `final_text`
    assert result.final_text == ""
    assert "<promise>COMPLETE</promise>" not in result.final_text
    assert runner_mod.last_nonblank_line(result.final_text) == ""
    assert result.exit_code != 0
    assert _gone(json.loads(observe.read_text())["pid"])
    assert _gone(int(pidfile.read_text()))


def _live_in_group(pgid: int) -> bool:
    """True when a process that is not a zombie still belongs to group `pgid`
    (read from /proc; an unreaped zombie counts as gone, as in `_gone`)."""
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
        except (OSError, IndexError):
            continue
        if fields[0] not in ("Z", "X") and int(fields[2]) == pgid:
            return True
    return False


def _group_gone(pgid: int, timeout_s: float = 15.0) -> bool:
    """True once no live process is left in group `pgid`: probed with
    `os.killpg(pgid, 0)`, then a /proc scan so a zombie nobody has reaped yet
    does not count as alive (never `pgrep`)."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return True
        if not _live_in_group(pgid):
            return True
        time.sleep(0.05)
    return False


def test_an_abort_takes_the_whole_process_group_of_codex_and_discards_the_claim(
        tmp_path, monkeypatch):
    # The fake codex streams a full completion claim, starts a child of its own
    # and, on SIGINT, exits WITHOUT killing that child: only a signal sent to the
    # whole process group (not to the leader pid alone) can reach the child. The
    # iteration is aborted by the engine's own cap (`timeout_s`).
    pidfile = tmp_path / "child.pid"
    observe = _setup(monkeypatch, tmp_path, STUB_CODEX_SCENARIO="hang",
                     STUB_CODEX_HANG_CLAIM="1", STUB_CODEX_TEXT=_CLAIM_TEXT,
                     STUB_CODEX_LEAVE_CHILD="1",
                     STUB_CODEX_CHILD_PIDFILE=str(pidfile))
    monkeypatch.setattr(runner_mod, "SHUTDOWN_GRACE_S", 0.5)
    (tmp_path / "ws").mkdir()
    (tmp_path / "it").mkdir()
    transcript = tmp_path / "it" / "output.jsonl"
    raw_path = tmp_path / "it" / "output.codex.jsonl"
    runner = CodexRunner(tmp_path / "ws", home_fn=lambda: tmp_path / "home")
    seen: dict = {}
    real_wait = asyncio.wait

    def claim_streamed():
        try:
            return True if "<promise>COMPLETE</promise>" in raw_path.read_text() else None
        except FileNotFoundError:
            return None

    async def cap_after_the_claim(fs, *args, timeout=None, **kw):
        if timeout == 6:
            # The cap's 6 s count from the moment the claim is in the raw log,
            # as in the cap-kill test above: on a loaded agent the stub can take
            # longer to start than any fixed bound from the spawn. It writes the
            # observation and its child's pid before it streams the claim, so
            # both processes are read here, alive, before the cap runs.
            await wait_for_event_async(
                claim_streamed, what="the stub's completion claim in the raw log")
            seen["child"] = int(pidfile.read_text())
            seen["leader"] = json.loads(observe.read_text())["pid"]
            seen["pgid"] = os.getpgid(seen["child"])
        return await real_wait(fs, *args, timeout=timeout, **kw)

    monkeypatch.setattr(runner_mod.asyncio, "wait", cap_after_the_claim)
    # The child the stub leaves behind is only reachable by the group SIGINT if
    # it does not inherit an ignored one: the CI lanes run pytest behind a
    # backgrounded shell step, where SIGINT is SIG_IGN down the whole tree.
    with sigint_default_for_children():
        result = asyncio.run(runner.run(
            "the prompt", transcript, model=MODEL_REF, timeout_s=6))
    child, leader, pgid = seen["child"], seen["leader"], seen["pgid"]
    # codex and its child share one group, led by codex itself
    assert pgid == leader
    assert result.timed_out
    # the claim really streamed before the abort...
    assert "<promise>COMPLETE</promise>" in raw_path.read_text()
    # ...and is discarded: the engine reads neither a verdict nor the plan marker
    assert result.final_text == ""
    assert runner_mod.last_nonblank_line(result.final_text) == ""
    # the whole group is gone, the child included
    assert _group_gone(pgid), "a process of codex's group outlived the abort"
    assert _gone(child)


def test_a_claim_on_a_finished_turn_is_kept(tmp_path, monkeypatch):
    # the discard is the cap's alone: the same text on a completed turn stands
    _setup(monkeypatch, tmp_path, STUB_CODEX_TEXT=_CLAIM_TEXT)
    result, _, _ = _run(tmp_path)
    assert not result.timed_out and result.exit_code == 0
    assert json.loads(runner_mod.last_nonblank_line(result.final_text))["verdict"] == "complete"


# -- the live loop builds CodexRunner with the resolved pricing source ------------

def _supervisor(tmp_path, **cfg):
    from ralphd.engine.loop import LoopSupervisor
    from ralphd.engine.state import RunDir
    return LoopSupervisor(JobConfig(run_id="unit", infra_retry_backoff_s=[0.0],
                                    infra_retry_backoff_max_s=0.0, **cfg),
                          RunDir(root=tmp_path / "run"), tmp_path / "ws")


def test_the_supervisor_hands_codex_the_same_pricing_source_as_pi(tmp_path):
    sup = _supervisor(tmp_path, pricing={"models": {MODEL_REF: {"input": 2.0}}})
    codex = sup._runner_for("codex")
    assert isinstance(codex, CodexRunner)
    assert codex.pricing is not None
    assert codex.pricing is sup.runner.pricing
    aws = _supervisor(tmp_path, price_strategy="aws")
    assert isinstance(aws._runner_for("codex").pricing, PricingChain)
    assert aws._runner_for("codex").pricing is aws.runner.pricing
    assert _supervisor(tmp_path)._runner_for("codex").pricing is None


def test_the_supervisor_codex_runner_prices_a_live_call_from_the_operator_map(
        tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path)
    (tmp_path / "ws").mkdir(exist_ok=True)
    (tmp_path / "it").mkdir()
    sup = _supervisor(tmp_path, pricing={"models": {
        MODEL_REF: {"input": 2.0, "output": 8.0, "cacheRead": 0.5}}})
    codex = sup._runner_for("codex")
    result = asyncio.run(codex.run("p", tmp_path / "it" / "output.jsonl",
                                   model=MODEL_REF, timeout_s=60))
    assert not result.error_message and result.exit_code == 0
    assert result.usage["costUSD"] == pytest.approx(0.0026)
    assert result.usage["costPriced"] is True
    assert result.usage["costBasis"] == "metered"


# -- B.2.3: stderr.log passes through the engine's scrub_text ---------------------

OTHER_SECRET = "fake-other-secret-value-0123456789"
THIRD_SECRET = "fake-third-secret-value-9876543210"


def _with_map(extra: dict):
    """Context manager: the live redaction map holds `extra` (and is restored)."""
    import contextlib
    from ralphd.engine import redact

    @contextlib.contextmanager
    def cm():
        with redact._lock:
            saved = dict(redact._map)
            redact._map.update(extra)
        try:
            yield
        finally:
            with redact._lock:
                redact._map.clear()
                redact._map.update(saved)
    return cm()


def test_stderr_log_masks_a_non_token_redaction_map_secret(tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path, STUB_CODEX_SCENARIO="echo_stderr",
           STUB_CODEX_STDERR_LINES=f"warn: key={OTHER_SECRET} rejected|plain line")
    with _with_map({OTHER_SECRET: "env:OTHER_KEY"}):
        _, _, itdir = _run(tmp_path)
    log = (itdir / "output.codex-scratch" / "stderr.log").read_text()
    assert OTHER_SECRET not in log
    assert "warn: key=[REDACTED:env:OTHER_KEY] rejected" in log
    assert "plain line" in log
    for f in itdir.rglob("*"):
        if f.is_file():
            assert OTHER_SECRET not in f.read_text(errors="replace"), f


def test_stderr_log_masks_several_secrets_in_one_line_and_keeps_line_order(tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path, STUB_CODEX_SCENARIO="echo_stderr",
           STUB_CODEX_STDERR_LINES=f"first|{OTHER_SECRET} and {THIRD_SECRET} and {OTHER_SECRET}|last")
    with _with_map({OTHER_SECRET: "env:A", THIRD_SECRET: "env:B"}):
        _, _, itdir = _run(tmp_path)
    lines = (itdir / "output.codex-scratch" / "stderr.log").read_text().splitlines()
    assert lines == ["first", "[REDACTED:env:A] and [REDACTED:env:B] and [REDACTED:env:A]", "last"]


def test_stderr_lines_never_reach_the_transcript_or_the_raw_log(tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path, STUB_CODEX_SCENARIO="echo_stderr",
           STUB_CODEX_STDERR_LINES="ralphd.codex_raw looks like an envelope|ralphd.codex_stderr too")
    _, _, itdir = _run(tmp_path)
    log = (itdir / "output.codex-scratch" / "stderr.log").read_text()
    assert "ralphd.codex_raw looks like an envelope" in log
    assert "ralphd.codex_stderr too" in log
    assert "looks like an envelope" not in (itdir / "output.jsonl").read_text()
    assert "looks like an envelope" not in (itdir / "output.codex.jsonl").read_text()


class _ObservingRunner(CodexRunner):
    """Records `stderr.log` as it stands on disk the moment the child is
    reaped, before anything in `run`'s `finally` could touch it."""

    on_disk_at_exit: str | None = None

    def _after_child(self, pgid, result):
        log = self._stderr_log
        self.on_disk_at_exit = log.read_text() if log and log.is_file() else None
        super()._after_child(pgid, result)


def _observed_run(tmp_path: Path, name: str, **kw) -> tuple[IterationResult, _ObservingRunner, Path]:
    itdir = tmp_path / name
    itdir.mkdir(parents=True, exist_ok=True)
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    runner = _ObservingRunner(ws, home_fn=lambda: tmp_path / "home", **kw)
    result = asyncio.run(runner.run("the prompt", itdir / "output.jsonl",
                                    model=MODEL_REF, timeout_s=60))
    return result, runner, itdir


def test_a_wrapper_traceback_is_masked_before_it_reaches_stderr_log(tmp_path, monkeypatch):
    """The wrapper's own traceback (not codex's stderr): `config.toml` is a
    directory, so writing it raises IsADirectoryError naming a path that
    carries a non-token redaction-map secret. The line is already masked when
    the child exits -- nothing scrubs the file after the fact."""
    _setup(monkeypatch, tmp_path)
    name = f"it-{OTHER_SECRET}"
    (tmp_path / name / "output.codex-scratch" / "codex-home" / "config.toml").mkdir(parents=True)
    with _with_map({OTHER_SECRET: "env:OTHER_KEY"}):
        result, runner, itdir = _observed_run(tmp_path, name)
    at_exit = runner.on_disk_at_exit
    assert at_exit is not None
    assert "Traceback (most recent call last)" in at_exit
    assert "IsADirectoryError" in at_exit
    assert OTHER_SECRET not in at_exit
    assert "it-[REDACTED:env:OTHER_KEY]" in at_exit
    assert (itdir / "output.codex-scratch" / "stderr.log").read_text() == at_exit
    assert result.exit_code != 0
    assert "IsADirectoryError" not in (itdir / "output.jsonl").read_text()


def test_raw_fd2_writes_of_the_wrapper_process_are_masked_before_they_reach_stderr_log(tmp_path, monkeypatch):
    """What the wrapper's process writes straight to fd 2, below Python's
    `sys.stderr` (an interpreter fatal error, a crash before `main`), reaches
    the runner on the merged pipe as a line that is not a JSON object: a
    plain line, a JSON scalar, a JSON array and a trailing partial line
    without a newline all land in `stderr.log` masked, and none of them in
    the transcript."""
    _setup(monkeypatch, tmp_path)
    fake = tmp_path / "fake-python"
    fake.write_text(
        "#!/bin/sh\n"
        f"printf 'Fatal Python error: key {OTHER_SECRET}\\n' >&2\n"
        "printf '42\\n' >&2\n"
        f"printf '[\"{THIRD_SECRET}\"]\\n' >&2\n"
        f"printf 'tail {OTHER_SECRET}' >&2\n"
        "exit 1\n")
    fake.chmod(0o755)
    with _with_map({OTHER_SECRET: "env:A", THIRD_SECRET: "env:B"}):
        result, runner, itdir = _observed_run(tmp_path, "it", python_bin=str(fake))
    at_exit = runner.on_disk_at_exit
    assert at_exit is not None
    assert at_exit.splitlines() == ["Fatal Python error: key [REDACTED:env:A]", "42",
                                    '["[REDACTED:env:B]"]', "tail [REDACTED:env:A]"]
    transcript = (itdir / "output.jsonl").read_text()
    assert "Fatal Python error" not in transcript and "tail" not in transcript
    for f in itdir.rglob("*"):
        if f.is_file():
            text = f.read_text(errors="replace")
            assert OTHER_SECRET not in text and THIRD_SECRET not in text, f


def test_the_wrapper_never_writes_its_own_stderr_outside_the_envelopes(tmp_path, monkeypatch):
    """Run the wrapper directly: its Python-level traceback leaves only as
    `ralphd.codex_stderr` envelopes on stdout (whole lines, each a JSON
    object of its own), and its fd 2 stays empty."""
    import subprocess
    import sys
    _setup(monkeypatch, tmp_path)
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = _wrapper_config(tmp_path, ws)
    (tmp_path / "codex-home" / "config.toml").mkdir()
    proc = subprocess.run([sys.executable, "-m", "ralphd.harness.codex", "--config", str(cfg)],
                          input="the prompt", capture_output=True, text=True, cwd=ws,
                          env=dict(os.environ), timeout=60)
    assert proc.returncode != 0
    assert proc.stderr == ""
    events = [json.loads(line) for line in proc.stdout.splitlines()]
    lines = [e["line"] for e in events if e.get("type") == codex_mod.CODEX_STDERR_ENVELOPE_TYPE]
    text = "".join(lines)
    assert text.startswith("Traceback (most recent call last)")
    assert "IsADirectoryError" in text
    assert all(line.endswith("\n") for line in lines[:-1])
