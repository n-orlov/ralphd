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
        runner = Ctl(tmp_path, capsys, fake)
        runner.keep_containers = True  # a resume finds what start launched, and checks it
        yield runner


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
    # a `$` anchor alone would let a trailing newline through
    ({"token_env": "EXAMPLE_CRED\n"}, "token_env: 'EXAMPLE_CRED\\n' is not a valid"),
    ({"base_url_env": "EXAMPLE_ENDPOINT\n"}, "base_url_env: 'EXAMPLE_ENDPOINT\\n' is not"),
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


def _ping_runs(ctl: Ctl) -> list[list[str]]:
    return [a for a in ctl.recorded() if a[:1] == ["run"] and "-d" not in a]


def _run_refusal(ref: str, decls: dict | None, env: dict | None = None) -> str:
    """What the engine's start-time route check says for a codex hat on `ref`."""
    from ralphd.engine import config as engine_config
    from ralphd.engine.llm import UnroutableHatModel

    cfg = engine_config.JobConfig(
        model=ref, harnesses={h: "codex" for h in engine_config.MODEL_HATS},
        provider_decls=decls or {})
    with pytest.raises(UnroutableHatModel) as exc:
        check_hat_routes(cfg, home=Path("/nonexistent"), env=env)
    # "hat 'planning' runs on ..." for a run; the ping's one pair is "the model"
    return str(exc.value).split(" runs on ", 1)[1]


def test_plain_llm_test_routes_a_declared_ref_on_codex_like_a_run(ctl):
    ctl.write_profile("example", _profile())
    res = ctl.run("llm", "test", "example", "--no-ping")
    assert res.returncode == 0, res.stderr
    assert "resolves OK" in res.stdout


def test_plain_llm_test_pings_the_codex_route_a_run_uses(ctl):
    ctl.write_profile("example", _profile())
    ctl.run("llm", "test", "example", "--image", "ralphd:pinned")
    (argv,) = _ping_runs(ctl)
    assert argv[-5:] == ["--llm-ping", "--harness", "codex", "--model", "example/qwen-x"]


def test_plain_llm_test_refuses_an_undeclared_non_openai_ref_on_codex_as_a_run(ctl):
    doc = _profile()
    doc["pi"]["providers"]["example"] = {"baseUrl": "https://example.invalid/v1"}
    ctl.write_profile("example", doc)
    res = ctl.run("llm", "test", "example", "--image", "ralphd:pinned")
    assert res.returncode == 1
    assert "resolves OK" not in res.stdout
    assert "the model runs on " + _run_refusal("example/qwen-x", None) in res.stderr
    assert _ping_runs(ctl) == []


@pytest.mark.parametrize("missing", ["EXAMPLE_ENDPOINT", "EXAMPLE_CRED"])
@pytest.mark.parametrize("hats", [False, True], ids=["plain", "hats"])
def test_llm_test_refuses_a_missing_declared_setting_as_a_run(ctl, missing, hats):
    doc = _profile()
    del doc["env"][missing]
    ctl.write_profile("example", doc)
    res = ctl.run("llm", "test", "example", "--image", "ralphd:pinned",
                  *(["--hats"] if hats else []))
    assert res.returncode == 1
    run_env = {k: v for k, v in doc["env"].items()}
    expected = _run_refusal("example/qwen-x", {"example": WIRED}, run_env)
    assert missing in expected
    assert expected in res.stderr
    assert _ping_runs(ctl) == []


def test_a_missing_declared_setting_is_refused_with_no_ping_too(ctl):
    doc = _profile()
    doc["env"]["EXAMPLE_CRED"] = ""
    ctl.write_profile("example", doc)
    res = ctl.run("llm", "test", "example", "--no-ping")
    assert res.returncode == 1
    assert "EXAMPLE_CRED is not set" in res.stderr


def test_a_declared_name_with_a_trailing_newline_is_refused_by_llm_test(ctl):
    # even with a profile env key spelled exactly like the invalid name
    doc = _profile({**DECL, "token_env": "EXAMPLE_CRED\n"})
    doc["env"]["EXAMPLE_CRED\n"] = "example-bearer-FOR-TESTS-ONLY-0001"
    ctl.write_profile("example", doc)
    res = ctl.run("llm", "test", "example", "--no-ping")
    assert res.returncode == 1
    assert "token_env: 'EXAMPLE_CRED\\n' is not a valid environment variable name" in res.stderr
    assert _ping_runs(ctl) == []


def test_an_undeclared_codex_ref_needs_no_profile_env_as_before(ctl):
    doc = _profile()
    doc["pi"]["providers"]["example"] = {"baseUrl": "https://example.invalid/v1"}
    doc["model"] = "example-openai/gpt-x"
    doc["env"] = {}
    ctl.write_profile("example", doc)
    res = ctl.run("llm", "test", "example", "--no-ping")
    assert res.returncode == 0, res.stderr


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
    # an undeclared ref the substring rule routes on codex (an undeclared
    # `example/qwen-x` is refused before any staging, as a run refuses it)
    doc["model"] = "example-openai/gpt-x"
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


# -- the profile-level `providers.<name>` spelling -----------------------------
#
# The same three keys may sit in the profile's own top-level `providers:` map
# instead of `pi.providers.<name>`; pi's own settings (baseUrl, api, models)
# stay under `pi`. A `provider_decls` key in the YAML is not an input.

PI_BLOCK = {"baseUrl": "https://example.invalid/v1", "api": "openai-responses"}


def _profile_level(declaration: dict | None = None, **top) -> dict:
    doc = _profile(top.pop("nested", {"baseUrl": "https://example.invalid/v1"}), **top)
    doc["providers"] = {"example": dict(DECL if declaration is None else declaration)}
    return doc


def test_a_profile_level_declaration_resolves_like_the_nested_form(tmp_path):
    resolved = _resolve(tmp_path, _profile_level())
    assert resolved["provider_decls"] == {"example": WIRED}
    assert resolved["pi"]["providers"]["example"] == PI_BLOCK


def test_the_internal_provider_decls_key_is_not_a_yaml_input(tmp_path):
    doc = _profile({"baseUrl": "https://example.invalid/v1"})
    doc["provider_decls"] = {"example": WIRED}
    assert _resolve(tmp_path, doc)["provider_decls"] == {}


def test_both_spellings_of_one_provider_merge_and_a_conflict_is_refused(tmp_path):
    split = _profile_level({"base_url_env": "EXAMPLE_ENDPOINT", "token_env": "EXAMPLE_CRED"},
                           nested={"baseUrl": "https://example.invalid/v1",
                                   "wire": "openai-responses"})
    assert _resolve(tmp_path, split)["provider_decls"] == {"example": WIRED}
    conflict = _profile_level({"token_env": "OTHER_CRED"},
                              nested={"baseUrl": "https://example.invalid/v1", **DECL})
    with pytest.raises(llm_profiles.ProfileError) as exc:
        _resolve(tmp_path, conflict)
    assert "token_env is 'EXAMPLE_CRED' under pi.providers and 'OTHER_CRED' under providers" \
        in str(exc.value)


@pytest.mark.parametrize("declaration, message", [
    ({"wire": "chat-completions"}, "wire: 'chat-completions' is not one of openai-responses"),
    ({"token_env": "1STARTS_WITH_DIGIT"}, "token_env: '1STARTS_WITH_DIGIT' is not a valid"),
    ({"base_url_env": "SAME_VAR", "token_env": "SAME_VAR"}, "must name different variables"),
    ({"token_env": "RALPHD_API_TOKEN"}, "'RALPHD_API_TOKEN' is a name ralphd reserves"),
    ({"token_env": "EXAMPLE_CRED\n"}, "token_env: 'EXAMPLE_CRED\\n' is not a valid"),
    ({**DECL, "baseUrl": "https://example.invalid/v1"}, "baseUrl: not a provider declaration key"),
])
def test_an_invalid_profile_level_declaration_is_refused_naming_the_provider(
        tmp_path, declaration, message):
    doc = _profile_level(declaration)
    del doc["pi"]
    with pytest.raises(llm_profiles.ProfileError) as exc:
        _resolve(tmp_path, doc)
    assert "providers.example" in str(exc.value)
    assert message in str(exc.value)


def test_a_profile_level_providers_map_with_no_declaration_is_left_alone(tmp_path):
    doc = _profile({"baseUrl": "https://example.invalid/v1"})
    doc["providers"] = {"example": {"anything": 1}, "other": "text"}
    assert _resolve(tmp_path, doc)["provider_decls"] == {}


# Everything under `providers:` that declares none of the three keys is ignored
# UNREAD, as 0.42 ignored the whole map: its references are never resolved, so a
# missing variable or file there cannot fail the profile, and a `${cmd:}` there
# never runs. Each row puts one such entry beside a valid profile-level route.
_UNREAD = [
    ("env-ref-in-a-block", {"legacy": {"baseUrl": "${env:E3_PROBE_UNUSED_ENDPOINT}"}}),
    ("file-ref-in-a-block", {"legacy": {"apiKey": "${file:/nonexistent/e3-unused-key}"}}),
    ("ref-as-a-whole-block", {"legacy": "${env:E3_PROBE_UNUSED_ENDPOINT}"}),
    ("ref-in-a-list", {"legacy": {"models": [{"id": "${env:E3_PROBE_UNUSED_MODEL}"}]}}),
]


def _beside_unread(entries: dict) -> dict:
    doc = _profile_level()
    doc["providers"].update(entries)
    return doc


@pytest.mark.parametrize("entries", [e for _, e in _UNREAD], ids=[i for i, _ in _UNREAD])
def test_an_undeclaring_profile_level_block_is_never_resolved(tmp_path, monkeypatch, entries):
    monkeypatch.delenv("E3_PROBE_UNUSED_ENDPOINT", raising=False)
    monkeypatch.delenv("E3_PROBE_UNUSED_MODEL", raising=False)
    resolved = _resolve(tmp_path, _beside_unread(entries))
    assert resolved["provider_decls"] == {"example": WIRED}
    assert resolved["pi"]["providers"] == {"example": PI_BLOCK}


def test_a_cmd_ref_in_an_undeclaring_profile_level_block_never_runs(tmp_path):
    marker = tmp_path / "ran"
    doc = _beside_unread({"legacy": {"apiKey": f"${{cmd:touch {marker}; echo x}}"}})
    assert _resolve(tmp_path, doc)["provider_decls"] == {"example": WIRED}
    assert not marker.exists()


def test_a_reference_in_a_declaring_profile_level_block_still_resolves(tmp_path, monkeypatch):
    monkeypatch.setenv("E3_PROBE_TOKEN_NAME", "EXAMPLE_CRED")
    doc = _profile_level({**DECL, "token_env": "${env:E3_PROBE_TOKEN_NAME}"})
    assert _resolve(tmp_path, doc)["provider_decls"] == {"example": WIRED}
    monkeypatch.delenv("E3_PROBE_TOKEN_NAME")
    with pytest.raises(llm_profiles.ProfileError, match="E3_PROBE_TOKEN_NAME"):
        _resolve(tmp_path, doc)


@pytest.mark.parametrize("value", [["example"], "${env:E3_PROBE_UNUSED_ENDPOINT}", 7],
                         ids=["list", "ref", "int"])
def test_a_profile_level_providers_that_is_not_a_mapping_declares_nothing(
        tmp_path, monkeypatch, value):
    # replaces test_a_profile_level_providers_that_is_not_a_mapping_is_refused:
    # a 0.42 profile with any `providers:` value loaded, and still does
    monkeypatch.delenv("E3_PROBE_UNUSED_ENDPOINT", raising=False)
    doc = _profile({"baseUrl": "https://example.invalid/v1"})
    doc["providers"] = value
    assert _resolve(tmp_path, doc)["provider_decls"] == {}


@pytest.mark.parametrize("hats", [False, True], ids=["plain", "hats"])
@pytest.mark.parametrize("entries", [e for _, e in _UNREAD], ids=[i for i, _ in _UNREAD])
def test_llm_test_routes_a_profile_level_declaration_beside_an_unread_block(
        ctl, monkeypatch, hats, entries):
    monkeypatch.delenv("E3_PROBE_UNUSED_ENDPOINT", raising=False)
    monkeypatch.delenv("E3_PROBE_UNUSED_MODEL", raising=False)
    ctl.write_profile("example", _beside_unread(entries))
    res = ctl.run("llm", "test", "example", "--no-ping", *(["--hats"] if hats else []))
    assert res.returncode == 0, res.stderr
    assert "resolves OK" in res.stdout


def test_start_and_resume_keep_a_profile_level_route_beside_an_unread_block(ctl, monkeypatch):
    monkeypatch.delenv("E3_PROBE_UNUSED_ENDPOINT", raising=False)
    ctl.write_profile("example", _beside_unread(_UNREAD[0][1]))
    res = _start(ctl, "tst-unread")
    assert res.returncode == 0, res.stderr
    assert _wiring(ctl, "tst-unread")["providers"] == {"example": WIRED}
    res = _resume(ctl, "tst-unread", "--llm-header", "X-Jira-ID=EST-3")
    assert res.returncode == 0, res.stderr
    res = _resume(ctl, "tst-unread")
    assert res.returncode == 0, res.stderr
    assert _wiring(ctl, "tst-unread")["providers"] == {"example": WIRED}


@pytest.mark.parametrize("hats", [False, True], ids=["plain", "hats"])
def test_llm_test_routes_a_profile_level_declaration_on_codex_like_a_run(ctl, hats):
    ctl.write_profile("example", _profile_level())
    res = ctl.run("llm", "test", "example", "--no-ping", *(["--hats"] if hats else []))
    assert res.returncode == 0, res.stderr
    assert "resolves OK" in res.stdout


@pytest.mark.parametrize("missing", ["EXAMPLE_ENDPOINT", "EXAMPLE_CRED"])
def test_llm_test_refuses_a_missing_profile_level_declared_setting(ctl, missing):
    doc = _profile_level()
    del doc["env"][missing]
    ctl.write_profile("example", doc)
    res = ctl.run("llm", "test", "example", "--no-ping")
    assert res.returncode == 1
    assert f"{missing} is not set" in res.stderr


def test_llm_test_still_refuses_an_undeclared_ref_beside_a_profile_level_block(ctl):
    doc = _profile_level({"base_url_env": "EXAMPLE_ENDPOINT"})  # no wire
    ctl.write_profile("example", doc)
    res = ctl.run("llm", "test", "example", "--no-ping")
    assert res.returncode == 1
    assert "runs on the codex harness" in res.stderr


def test_start_persists_a_profile_level_declaration_and_resume_keeps_it(ctl):
    ctl.write_profile("example", _profile_level())
    res = _start(ctl, "tst-top")
    assert res.returncode == 0, res.stderr
    assert _wiring(ctl, "tst-top")["providers"] == {"example": WIRED}
    models = json.loads((ctl.config_dir("tst-top") / "pi" / "models.json").read_text())
    assert models["providers"]["example"] == PI_BLOCK

    res = _resume(ctl, "tst-top", "--llm-header", "X-Jira-ID=EST-2")
    assert res.returncode == 0, res.stderr
    rewritten = _wiring(ctl, "tst-top")
    assert rewritten["headers"] == {"X-Jira-ID": "EST-2"}
    assert rewritten["providers"] == {"example": WIRED}
    res = _resume(ctl, "tst-top")
    assert res.returncode == 0, res.stderr
    assert _wiring(ctl, "tst-top")["providers"] == {"example": WIRED}

    from ralphd.engine import config as engine_config
    cfg = engine_config.JobConfig.load(ctl.config_dir("tst-top") / "job.yaml")
    assert cfg.provider_decls == {"example": WIRED}
    cfg.harnesses = {h: "codex" for h in engine_config.MODEL_HATS}
    cfg.model = "example/qwen-x"
    check_hat_routes(cfg, home=ctl.tmp)


def test_a_profile_level_only_profile_with_no_pi_fragment_still_persists(ctl):
    doc = _profile_level()
    del doc["pi"]
    ctl.write_profile("example", doc)
    res = _start(ctl, "tst-top-nopi")
    assert res.returncode == 0, res.stderr
    assert _wiring(ctl, "tst-top-nopi")["providers"] == {"example": WIRED}


# -- E.6: the `anthropic_compatible` block of a claude-code profile -------------

AC_BLOCK = {"base_url_env": "EXAMPLE_ANTHROPIC_ENDPOINT", "token_env": "EXAMPLE_ANTHROPIC_CRED",
            "billing": "metered", "models": {"example/glm-x": "glm-x-endpoint-name"}}
AC_WIRED = {"baseUrlEnv": "EXAMPLE_ANTHROPIC_ENDPOINT", "tokenEnv": "EXAMPLE_ANTHROPIC_CRED",
            "billing": "metered", "models": {"example/glm-x": "glm-x-endpoint-name"}}


def _anthropic_profile(**top) -> dict:
    return {"description": "example", "model": "example/glm-x", "harness": "claude-code",
            "env": {"EXAMPLE_ANTHROPIC_ENDPOINT": "https://anthropic.example.invalid",
                    "EXAMPLE_ANTHROPIC_CRED": "endpoint-bearer-FOR-TESTS-ONLY-0101"},
            "anthropic_compatible": AC_BLOCK, **top}


def test_start_and_resume_keep_the_anthropic_compatible_block(ctl):
    ctl.write_profile("example", _anthropic_profile())
    assert _start(ctl, "tst-ac").returncode == 0
    assert _wiring(ctl, "tst-ac")["anthropicCompatible"] == AC_WIRED
    assert "endpoint-bearer-FOR-TESTS-ONLY-0101" not in json.dumps(_wiring(ctl, "tst-ac")
                                                                   ["anthropicCompatible"])
    for extra in ((), ("--llm-header", "X-Jira-ID=EST-2"), ()):
        res = _resume(ctl, "tst-ac", *extra)
        assert res.returncode == 0, res.stderr
        assert _wiring(ctl, "tst-ac")["anthropicCompatible"] == AC_WIRED
    from ralphd.engine import config as engine_config
    cfg = engine_config.JobConfig.load(ctl.config_dir("tst-ac") / "job.yaml")
    assert cfg.anthropic_compatible == AC_WIRED


def test_a_profile_without_the_block_persists_no_anthropic_compatible_key(ctl):
    doc = _anthropic_profile()
    del doc["anthropic_compatible"]
    ctl.write_profile("example", doc)
    assert _start(ctl, "tst-noac").returncode == 0
    wiring = ctl.config_dir("tst-noac") / "llm-wiring.json"
    assert not wiring.exists() or "anthropicCompatible" not in json.loads(wiring.read_text())


def test_llm_test_routes_a_mapped_claude_code_ref_and_refuses_an_unmapped_one(ctl):
    ctl.write_profile("example", _anthropic_profile())
    ok = ctl.run("llm", "test", "example", "--hats", "--no-ping",
                 "--model-for-tier", "worker:hard=example/glm-x")
    assert ok.returncode == 0, ok.stderr
    refused = ctl.run("llm", "test", "example", "--hats", "--no-ping",
                      "--model-for-tier", "worker:hard=example/unmapped")
    assert refused.returncode == 1
    assert "tier 'hard' runs on the claude-code harness" in refused.stderr


@pytest.mark.parametrize("missing", ["EXAMPLE_ANTHROPIC_ENDPOINT", "EXAMPLE_ANTHROPIC_CRED"])
@pytest.mark.parametrize("hats", [False, True], ids=["plain", "hats"])
def test_llm_test_refuses_a_mapped_ref_whose_variable_is_unset_as_a_run_does(ctl, missing, hats):
    doc = _anthropic_profile()
    del doc["env"][missing]
    ctl.write_profile("example", doc)
    res = ctl.run("llm", "test", "example", "--image", "ralphd:pinned",
                  *(["--hats"] if hats else []))
    assert res.returncode == 1
    assert f"{missing} is not set" in res.stderr
    assert "claude_code_endpoint_not_configured" in res.stderr
    assert _ping_runs(ctl) == []


def test_llm_test_stages_the_block_for_the_ping_container(ctl, monkeypatch):
    ctl.write_profile("example", _anthropic_profile())
    staged: dict = {}
    real = cli_main._llm_test_stage_pi

    def spy(resolved, header_overrides, stage):
        out = real(resolved, header_overrides, stage)
        wiring = stage / "llm-wiring.json"
        staged["doc"] = json.loads(wiring.read_text()) if wiring.exists() else None
        return out

    monkeypatch.setattr(cli_main, "_llm_test_stage_pi", spy)
    ctl.run("llm", "test", "example", "--image", "ralphd:pinned")
    assert staged["doc"]["anthropicCompatible"] == AC_WIRED
