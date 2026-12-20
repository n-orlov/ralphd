"""E.3: a provider block in an LLM profile (`pi.providers.<name>`) may declare
`wire: openai-responses`, `base_url_env` and `token_env`.

`ralphctl` validates the declaration when the profile resolves, keeps it out of
the `models.json` pi reads, persists it in the run's `llm-wiring.json`
(`providers`), and every later reader -- `resume`, `resume --llm-header` and the
plain `resume` after it, `llm test` -- routes from that one record. Provider
names are invented (`example`); the endpoint is `example.invalid`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import yaml

from ralphd.cli import llm_profiles
from ralphd.cli import main as cli_main
from ralphd.engine.llm import check_hat_routes
from tests.docker_boundary import InProcessCtl as Ctl
from tests.docker_boundary import fake_docker_installed

DECL = {"wire": "openai-responses", "base_url_env": "EXAMPLE_ENDPOINT",
        "token_env": "EXAMPLE_CRED"}
WIRED = {"wire": "openai-responses", "baseUrlEnv": "EXAMPLE_ENDPOINT",
         "tokenEnv": "EXAMPLE_CRED"}


@pytest.fixture
def ctl(tmp_path, capsys, monkeypatch, tmp_path_factory):
    """`ralphctl` in process over the in-process docker, on a temp registry."""
    with fake_docker_installed(monkeypatch, tmp_path_factory.mktemp("fake-docker")) as fake:
        yield Ctl(tmp_path, capsys, fake)


def mount_specs(argv: list[str]) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv) if a == "-v"]


def env_vars(argv: list[str]) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv) if a == "-e"]


def _start(ctl: Ctl, run_id: str):
    return ctl.run("start", "--prd", str(ctl.prd), "--llm", "example", "--run-id", run_id)


def _profile(provider: dict | None = None, **top) -> dict:
    block = {"baseUrl": "https://example.invalid/v1", "api": "openai-responses",
             **(DECL if provider is None else provider)}
    return {"description": "example", "model": "example/qwen-x", "harness": "codex",
            "env": {"EXAMPLE_ENDPOINT": "https://example.invalid/v1",
                    "EXAMPLE_CRED": "example-bearer-FOR-TESTS-ONLY-0001"},
            "pi": {"providers": {"example": block}}, **top}


def _resolve(tmp_path: Path, doc: dict) -> dict:
    reg = tmp_path / "reg"
    (reg / "llm-profiles").mkdir(parents=True, exist_ok=True)
    (reg / "llm-profiles" / "example.yaml").write_text(yaml.safe_dump(doc))
    return llm_profiles.resolve_profile("example", reg)


# -- the profile: validation and extraction -----------------------------------

def test_a_declaration_is_extracted_and_kept_out_of_the_pi_fragment(tmp_path):
    resolved = _resolve(tmp_path, _profile())
    assert resolved["provider_decls"] == {"example": WIRED}
    block = resolved["pi"]["providers"]["example"]
    assert block == {"baseUrl": "https://example.invalid/v1", "api": "openai-responses"}


def test_a_profile_without_a_declaration_resolves_as_before(tmp_path):
    doc = _profile()
    doc["pi"]["providers"]["example"] = {"baseUrl": "https://example.invalid/v1"}
    resolved = _resolve(tmp_path, doc)
    assert resolved["provider_decls"] == {}
    assert resolved["pi"] == doc["pi"]


@pytest.mark.parametrize("provider, message", [
    ({"wire": "chat-completions"}, "wire: 'chat-completions' is not one of openai-responses"),
    ({"base_url_env": "not a name"}, "base_url_env: 'not a name' is not a valid environment"),
    ({"token_env": "1STARTS_WITH_DIGIT"}, "token_env: '1STARTS_WITH_DIGIT' is not a valid"),
    ({"token_env": ""}, "token_env: '' is not a valid"),
    ({"base_url_env": "SAME_VAR", "token_env": "SAME_VAR"}, "must name different variables"),
    ({"token_env": "RALPHD_API_TOKEN"}, "'RALPHD_API_TOKEN' is a name ralphd reserves"),
    ({"base_url_env": "RALPHD_ANYTHING"}, "is a name ralphd reserves"),
    ({"token_env": "CLAUDE_CODE_OAUTH_TOKEN"}, "is a name ralphd reserves"),
    ({"base_url_env": "PATH"}, "'PATH' is a name ralphd reserves"),
])
def test_an_invalid_declaration_is_refused_naming_the_provider(tmp_path, provider, message):
    with pytest.raises(llm_profiles.ProfileError) as exc:
        _resolve(tmp_path, _profile(provider))
    assert "pi.providers.example" in str(exc.value)
    assert message in str(exc.value)


# -- start and resume: one persisted record -----------------------------------

def _wiring(ctl: Ctl, run_id: str) -> dict:
    return json.loads((ctl.registry / "configs" / run_id / "llm-wiring.json").read_text())


def test_start_persists_the_declaration_in_the_llm_wiring(ctl):
    ctl.write_profile("example", _profile())
    res = _start(ctl, "tst-wire")
    assert res.returncode == 0, res.stderr
    assert _wiring(ctl, "tst-wire")["providers"] == {"example": WIRED}
    models = json.loads((ctl.config_dir("tst-wire") / "pi" / "models.json").read_text())
    assert not {"wire", "base_url_env", "token_env"} & set(models["providers"]["example"])
    # the token's value stays where it was: an env var of the container
    (run_argv,) = [a for a in ctl.recorded() if a[:2] == ["run", "-d"]]
    assert "EXAMPLE_CRED=example-bearer-FOR-TESTS-ONLY-0001" in env_vars(run_argv)
    assert "example-bearer-FOR-TESTS-ONLY-0001" not in json.dumps(_wiring(ctl, "tst-wire")["providers"])


def test_a_profile_without_a_declaration_persists_no_providers_key(ctl):
    doc = _profile()
    doc["pi"]["providers"]["example"] = {"baseUrl": "https://example.invalid/v1"}
    ctl.write_profile("example", doc)
    res = _start(ctl, "tst-nowire")
    assert res.returncode == 0, res.stderr
    assert "providers" not in _wiring(ctl, "tst-nowire")


def _resume(ctl: Ctl, run_id: str, *extra: str):
    ctl.forget()
    ctl.fake.exited.add(f"ralphd-{run_id}")
    return ctl.run("resume", run_id, *extra)


def test_a_resume_keeps_the_declared_wire(ctl):
    ctl.write_profile("example", _profile())
    assert _start(ctl, "tst-resume").returncode == 0
    before = _wiring(ctl, "tst-resume")["providers"]
    res = _resume(ctl, "tst-resume")
    assert res.returncode == 0, res.stderr
    assert _wiring(ctl, "tst-resume")["providers"] == before == {"example": WIRED}


def test_resume_llm_header_then_a_plain_resume_keeps_the_declared_wire(ctl):
    ctl.write_profile("example", _profile())
    assert _start(ctl, "tst-hdr").returncode == 0
    res = _resume(ctl, "tst-hdr", "--llm-header", "X-Jira-ID=EST-2")
    assert res.returncode == 0, res.stderr
    rewritten = _wiring(ctl, "tst-hdr")
    assert rewritten["headers"] == {"X-Jira-ID": "EST-2"}  # the wiring really was rewritten
    assert rewritten["providers"] == {"example": WIRED}
    res = _resume(ctl, "tst-hdr")
    assert res.returncode == 0, res.stderr
    assert _wiring(ctl, "tst-hdr")["providers"] == {"example": WIRED}
    assert _wiring(ctl, "tst-hdr")["headers"] == {"X-Jira-ID": "EST-2"}
    # what the engine of that container would load routes the same way
    from ralphd.engine import config as engine_config
    cfg_dir = ctl.config_dir("tst-hdr")
    cfg = engine_config.JobConfig.load(cfg_dir / "job.yaml")
    assert cfg.provider_decls == {"example": WIRED}
    cfg.harnesses = {h: "codex" for h in engine_config.MODEL_HATS}
    cfg.model = "example/qwen-x"
    check_hat_routes(cfg, home=ctl.tmp)


# -- llm test: the route and preflight a run uses ------------------------------

def test_llm_test_hats_routes_a_declared_ref_on_codex_like_a_run(ctl):
    ctl.write_profile("example", _profile())
    res = ctl.run("llm", "test", "example", "--hats", "--no-ping")
    assert res.returncode == 0, res.stderr
    assert "resolves OK" in res.stdout


def test_llm_test_hats_refuses_an_undeclared_non_openai_ref_on_codex(ctl):
    doc = _profile()
    doc["pi"]["providers"]["example"] = {"baseUrl": "https://example.invalid/v1"}
    ctl.write_profile("example", doc)
    res = ctl.run("llm", "test", "example", "--hats", "--no-ping")
    assert res.returncode == 1
    assert "runs on the codex harness" in res.stderr and "example/qwen-x" in res.stderr


def test_llm_test_hats_checks_a_tier_ref_against_the_declared_providers(ctl):
    ctl.write_profile("example", _profile())
    ok = ctl.run("llm", "test", "example", "--hats", "--no-ping",
                 "--model-for-tier", "worker:hard=example/qwen-y")
    assert ok.returncode == 0, ok.stderr
    refused = ctl.run("llm", "test", "example", "--hats", "--no-ping",
                      "--model-for-tier", "worker:hard=undeclared/qwen-y")
    assert refused.returncode == 1
    assert "tier 'hard' runs on the codex harness" in refused.stderr


def test_llm_test_stages_the_declaration_for_the_ping_container(ctl, monkeypatch):
    ctl.write_profile("example", _profile())
    seen: dict = {}
    real = cli_main._llm_test_stage_pi

    def capture(resolved, headers, stage):
        mounts = real(resolved, headers, stage)
        wiring = stage / "llm-wiring.json"
        seen["doc"] = json.loads(wiring.read_text())
        seen["mode"] = oct(wiring.stat().st_mode)[-3:]
        seen["pi"] = json.loads((stage / "pi" / "models.json").read_text())
        return mounts

    monkeypatch.setattr(cli_main, "_llm_test_stage_pi", capture)
    ctl.run("llm", "test", "example", "--image", "ralphd:pinned")
    (argv,) = [a for a in ctl.recorded() if a[:1] == ["run"] and "-d" not in a]
    assert seen["doc"]["providers"] == {"example": WIRED}
    assert seen["mode"] == "600"
    assert "wire" not in seen["pi"]["providers"]["example"]
    # the declared variables reach the ping container as the profile's own env
    assert "EXAMPLE_CRED=example-bearer-FOR-TESTS-ONLY-0001" in env_vars(argv)
    (mount,) = mount_specs(argv)
    assert mount.endswith(":/config:ro")


def test_llm_test_without_a_declaration_stages_no_wiring(ctl, monkeypatch):
    doc = _profile()
    doc["pi"]["providers"]["example"] = {"baseUrl": "https://example.invalid/v1"}
    ctl.write_profile("example", doc)
    seen: dict = {}
    real = cli_main._llm_test_stage_pi

    def capture(resolved, headers, stage):
        mounts = real(resolved, headers, stage)
        seen["files"] = sorted(p.name for p in stage.iterdir())
        return mounts

    monkeypatch.setattr(cli_main, "_llm_test_stage_pi", capture)
    ctl.run("llm", "test", "example", "--image", "ralphd:pinned")
    assert seen["files"] == ["pi"]
