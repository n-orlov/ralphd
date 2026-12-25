"""E.5: `models.<ref>.effort_map` in an LLM profile.

`ralphctl` validates the map when the profile resolves, persists it in the run's
`llm-wiring.json` (`models`), and `resume` -- with or without `--llm-header` --
keeps it, so the engine routes the level of a resumed run as the start did.
Provider and model names are invented; the endpoint is `example.invalid`.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from ralphd.cli import llm_profiles
from ralphd.engine.providers import effort_map_for, read_model_settings
from tests.docker_boundary import InProcessCtl as Ctl
from tests.docker_boundary import fake_docker_installed

REF = "example/model-a"


@pytest.fixture
def ctl(tmp_path, capsys, monkeypatch, tmp_path_factory):
    with fake_docker_installed(monkeypatch, tmp_path_factory.mktemp("fake-docker")) as fake:
        runner = Ctl(tmp_path, capsys, fake)
        runner.keep_containers = True  # a resume finds what start launched, and checks it
        yield runner


def _profile(models: object = None, **top) -> dict:
    doc = {"description": "example", "model": REF,
           "pi": {"providers": {"example": {
               "baseUrl": "https://example.invalid/v1", "api": "openai-completions",
               "apiKey": "example-key-FOR-TESTS-ONLY"}}}, **top}
    doc["models"] = {REF: {"effort_map": {"max": "high"}}} if models is None else models
    return doc


def _resolve(tmp_path: Path, doc: dict) -> dict:
    reg = tmp_path / "reg"
    (reg / "llm-profiles").mkdir(parents=True, exist_ok=True)
    (reg / "llm-profiles" / "example.yaml").write_text(yaml.safe_dump(doc))
    return llm_profiles.resolve_profile("example", reg)


def _wiring(ctl: Ctl, run_id: str) -> dict:
    return json.loads((ctl.registry / "configs" / run_id / "llm-wiring.json").read_text())


def _start(ctl: Ctl, run_id: str):
    return ctl.run("start", "--prd", str(ctl.prd), "--llm", "example", "--run-id", run_id)


def _resume(ctl: Ctl, run_id: str, *extra: str):
    ctl.forget()
    ctl.fake.exited.add(f"ralphd-{run_id}")
    return ctl.run("resume", run_id, *extra)


# -- the profile -------------------------------------------------------------------

def test_a_model_entry_may_declare_an_effort_map(tmp_path):
    resolved = _resolve(tmp_path, _profile(
        {REF: {"effort_map": {"max": "high", "xhigh": " high "}}}))
    assert resolved["model_settings"] == {
        REF: {"effortMap": {"max": "high", "xhigh": "high"}}}
    # pi's own fragment is untouched
    assert "models" not in resolved["pi"]


def test_a_profile_without_models_resolves_as_before(tmp_path):
    doc = _profile()
    del doc["models"]
    assert _resolve(tmp_path, doc)["model_settings"] == {}


def test_an_entry_without_an_effort_map_declares_nothing(tmp_path):
    assert _resolve(tmp_path, _profile({REF: {"note": "x"}}))["model_settings"] == {}


@pytest.mark.parametrize("models, message", [
    ({REF: {"effort_map": {"huge": "high"}}}, "'huge' is not one of off|minimal|low"),
    ({REF: {"effort_map": {"max": ""}}}, "models.example/model-a.effort_map.max: '' is not"),
    ({REF: {"effort_map": {"max": 3}}}, "3 is not a non-empty string"),
    ({REF: {"effort_map": ["max", "high"]}}, "must be a non-empty mapping"),
    ({REF: {"effort_map": {}}}, "must be a non-empty mapping"),
    (["a"], "models: must be a mapping"),
])
def test_an_invalid_effort_map_is_refused_naming_the_entry(tmp_path, models, message):
    with pytest.raises(llm_profiles.ProfileError) as exc:
        _resolve(tmp_path, _profile(models))
    assert message in str(exc.value)
    assert "llm profile 'example'" in str(exc.value)


# -- start and resume: one persisted record ------------------------------------------

def test_start_persists_the_map_in_the_llm_wiring(ctl):
    ctl.write_profile("example", _profile())
    res = _start(ctl, "tst-emap")
    assert res.returncode == 0, res.stderr
    assert _wiring(ctl, "tst-emap")["models"] == {REF: {"effortMap": {"max": "high"}}}
    # what the engine of that container reads back
    settings = read_model_settings(ctl.config_dir("tst-emap"))
    assert effort_map_for(settings, REF) == {"max": "high"}


def test_a_profile_without_a_map_persists_no_models_key(ctl):
    doc = _profile()
    del doc["models"]
    ctl.write_profile("example", doc)
    assert _start(ctl, "tst-nomap").returncode == 0
    wiring = ctl.registry / "configs" / "tst-nomap" / "llm-wiring.json"
    assert not wiring.exists() or "models" not in json.loads(wiring.read_text())


def test_resume_and_resume_llm_header_keep_the_map(ctl):
    ctl.write_profile("example", _profile())
    assert _start(ctl, "tst-emap-r").returncode == 0
    res = _resume(ctl, "tst-emap-r")
    assert res.returncode == 0, res.stderr
    assert _wiring(ctl, "tst-emap-r")["models"] == {REF: {"effortMap": {"max": "high"}}}
    res = _resume(ctl, "tst-emap-r", "--llm-header", "X-Jira-ID=EST-2")
    assert res.returncode == 0, res.stderr
    rewritten = _wiring(ctl, "tst-emap-r")
    assert rewritten["headers"] == {"X-Jira-ID": "EST-2"}  # the wiring really was rewritten
    assert rewritten["models"] == {REF: {"effortMap": {"max": "high"}}}
    assert _resume(ctl, "tst-emap-r").returncode == 0
    assert _wiring(ctl, "tst-emap-r")["models"] == {REF: {"effortMap": {"max": "high"}}}
