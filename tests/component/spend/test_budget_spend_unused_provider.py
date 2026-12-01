"""v0.40 (#325 A.3/G): `budget` refuses every specification naming a provider
no lineup model is on -- a set, a top-up and a removal (`=0` / `=none`) alike --
through both `ralphctl budget` flags and `PATCH /config/budget`, naming the
providers in use and changing neither the stored nor the live cap. Removing a
cap of a provider in use is still allowed."""

from __future__ import annotations

import pytest
import yaml
from tests.component.spend.test_budget_spend_provider import (
    AIGW, BEDROCK, LEVELS, MODEL, PRICED, PRICING, _budget_events, _entry,
    _job, _job_path, _patch, _start,
)
from tests.component.cli.test_cli_docker import Ctl

from tests.component.spend import test_spend_provider_enforcement as enf

pytestmark = [pytest.mark.smoke, pytest.mark.fast]

WORDS = ["0", "none", "NONE"]


@pytest.fixture
def ctl(tmp_path, capsys):
    c = Ctl(tmp_path, capsys)
    (c.registry / "config.yaml").write_text(PRICING)
    return c


def _inert_registry_cap(ctl: Ctl, level: str, provider: str = BEDROCK) -> None:
    """A registry cap on a provider no lineup model is on: accepted at start
    and inert."""
    (ctl.registry / "config.yaml").write_text(
        PRICING + f"spend_caps:\n  {level}:\n    {provider}: 3\n")


# -- ralphctl budget -----------------------------------------------------------

@pytest.mark.parametrize("level,flag,cap_flag", LEVELS)
@pytest.mark.parametrize("word", WORDS)
def test_cli_removal_of_an_inert_unused_provider_cap_is_refused(
        ctl, level, flag, cap_flag, word):
    _inert_registry_cap(ctl, level)
    _start(ctl, "uu-rm")
    path = _job_path(ctl, "uu-rm")
    before = path.read_text()
    res = ctl.run("budget", "uu-rm", flag, f"{BEDROCK}={word}")
    assert res.returncode == 2, res.stderr
    assert f"'{BEDROCK}'" in res.stderr
    assert f"providers in use: {AIGW} (planning, worker, " in res.stderr
    assert path.read_text() == before
    assert _job(ctl, "uu-rm")["spend_caps"][level][BEDROCK] == _entry(3.0, "registry")


@pytest.mark.parametrize("level,flag,cap_flag", LEVELS)
@pytest.mark.parametrize("word", ["none", "0"])
def test_cli_removal_of_an_unused_provider_with_no_cap_is_refused(
        ctl, level, flag, cap_flag, word):
    """Not a no-op: naming a provider outside the lineup is the mistake."""
    _start(ctl, "uu-nocap", cap_flag, f"{AIGW}=4")
    path = _job_path(ctl, "uu-nocap")
    before = path.read_text()
    res = ctl.run("budget", "uu-nocap", flag, f"anthropic={word}")
    assert res.returncode == 2, res.stderr
    assert "'anthropic'" in res.stderr and AIGW in res.stderr
    assert path.read_text() == before


def test_cli_an_unused_removal_beside_valid_specs_changes_nothing(ctl):
    _inert_registry_cap(ctl, "overall")
    _start(ctl, "uu-mixed", "--spend-cap", f"{AIGW}=4")
    path = _job_path(ctl, "uu-mixed")
    before = path.read_text()
    res = ctl.run("budget", "uu-mixed", "--spend", f"{AIGW}=+2",
                  "--spend", f"{BEDROCK}=none", "--spend-approach", "review=1")
    assert res.returncode == 2, res.stderr
    assert path.read_text() == before


@pytest.mark.parametrize("level,flag,cap_flag", LEVELS)
@pytest.mark.parametrize("word", ["0", "none"])
def test_cli_removal_of_a_provider_in_use_still_works(
        ctl, level, flag, cap_flag, word):
    _inert_registry_cap(ctl, level)
    _start(ctl, "uu-inuse", cap_flag, f"{AIGW}=4")
    res = ctl.run("budget", "uu-inuse", flag, f"{AIGW}={word}")
    assert res.returncode == 0, res.stderr
    caps = _job(ctl, "uu-inuse")["spend_caps"]
    assert AIGW not in caps[level]
    assert caps[level] == {BEDROCK: _entry(3.0, "registry")}


# -- PATCH /config/budget ------------------------------------------------------

@pytest.mark.parametrize("level", ["overall", "per_approach"])
@pytest.mark.parametrize("word", WORDS)
def test_live_removal_of_an_inert_unused_provider_cap_is_refused(tmp_path, level, word):
    caps = enf._caps(**{level: {BEDROCK: 3.0, AIGW: 1.0}})
    sup = enf._direct(tmp_path, [], spend_caps=caps, pricing=PRICED)
    resp = _patch(sup, {"spendCaps": {level: [f"{BEDROCK}={word}"]}})
    assert resp.status_code == 422, resp.text
    assert f"'{BEDROCK}'" in resp.text
    assert f"{AIGW} (worker" in resp.text and "anthropic (planning" in resp.text
    assert sup.cfg.spend_caps == caps
    assert _budget_events(sup) == []


@pytest.mark.parametrize("level", ["overall", "per_approach"])
def test_live_removal_of_an_unused_provider_with_no_cap_is_refused(tmp_path, level):
    caps = enf._caps(**{level: {AIGW: 1.0}})
    sup = enf._direct(tmp_path, [], spend_caps=caps, pricing=PRICED)
    resp = _patch(sup, {"spendCaps": {level: ["amazon-bedrock=none"]}})
    assert resp.status_code == 422, resp.text
    assert sup.cfg.spend_caps == caps


def test_live_unused_removal_in_a_combined_request_changes_no_budget(tmp_path):
    caps = enf._caps(overall={BEDROCK: 3.0, AIGW: 1.0})
    sup = enf._direct(tmp_path, [], spend_caps=caps, pricing=PRICED)
    resp = _patch(sup, {"iterations": "+10",
                        "spendCaps": {"overall": [f"{AIGW}=none"],
                                      "per_approach": [f"{BEDROCK}=0"]}})
    assert resp.status_code == 422, resp.text
    assert sup.cfg.iterations == enf._CFG["iterations"]
    assert sup.cfg.spend_caps == caps
    assert _budget_events(sup) == []


@pytest.mark.parametrize("level", ["overall", "per_approach"])
@pytest.mark.parametrize("word", ["0", "none"])
def test_live_removal_of_a_provider_in_use_still_works(tmp_path, level, word):
    caps = enf._caps(**{level: {BEDROCK: 3.0, AIGW: 1.0}})
    sup = enf._direct(tmp_path, [], spend_caps=caps, pricing=PRICED)
    resp = _patch(sup, {"spendCaps": {level: [f"{AIGW}={word}"]}})
    assert resp.status_code == 200, resp.text
    assert AIGW not in sup.cfg.spend_caps.get(level, {})
    assert BEDROCK in sup.cfg.spend_caps[level]


@pytest.mark.parametrize("doc,phrase", [
    ("docs/api.md", "whether the spec sets, tops up or removes it"),
    ("docs/cli.md", "whether the spec sets,\ntops up or removes"),
    ("SPEC.md", "whether the spec sets, tops up or removes its cap"),
])
def test_the_docs_say_a_removal_of_an_unused_provider_is_refused(doc, phrase):
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent.parent.parent
    text = " ".join((root / doc).read_text().split())
    assert " ".join(phrase.split()) in text
