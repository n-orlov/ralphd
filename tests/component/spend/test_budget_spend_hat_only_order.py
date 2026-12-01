"""PATCH /config/budget: a request naming only hat and `total` spend entries
keeps 0.39's ordering, status and `budget_changed` side effects; a request that
sets, tops up or removes a provider cap is decided before any knob is applied
(K.1 / Non-negotiable 5)."""

from __future__ import annotations

import pytest

from ralphd.engine import spend_caps
from tests.component.spend import test_spend_provider_enforcement as enf
from tests.component.spend.test_budget_spend_provider import AIGW, PRICED, UNPRICED, _budget_events, _patch

pytestmark = [pytest.mark.smoke, pytest.mark.fast]

LEVELS = ["overall", "per_approach"]
BASE = enf._CFG["iterations"]


def _fields(sup) -> list[str]:
    return [e["field"] for e in _budget_events(sup)]


# -- hat/total only: 0.39's order -------------------------------------------


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("spec", [
    "worker=+2",        # a top-up of a cap the run does not have
    "total=+2",         # the same for `total`
    "worker=oops",      # an amount that is not a number
    "worker=-3",        # a non-positive amount
    "worker",           # no `=`
])
def test_a_refused_hat_only_spend_entry_follows_the_knobs_applied_before_it(
        tmp_path, level, spec):
    """0.39 applied `iterations` (and emitted its event) before it reached
    spendCaps and answered 422 there: a hat/total-only request keeps that."""
    sup = enf._direct(tmp_path, [], spend_caps=enf._caps(), pricing=PRICED)
    resp = _patch(sup, {"iterations": "+10", "spendCaps": {level: [spec]}})
    assert resp.status_code == 422, resp.text
    assert sup.cfg.iterations == BASE + 10
    assert _fields(sup) == ["iterations"]
    assert sup.cfg.spend_caps == enf._caps()


def test_a_malformed_spend_caps_body_keeps_the_0_39_order(tmp_path):
    sup = enf._direct(tmp_path, [], spend_caps=enf._caps(), pricing=PRICED)
    resp = _patch(sup, {"iterations": 99, "maxApproaches": "+1",
                        "spendCaps": {"nope": ["worker=1"]}})
    assert resp.status_code == 422, resp.text
    assert sup.cfg.iterations == 99
    assert sup.cfg.max_approaches == enf._CFG["max_approaches"] + 1
    assert _fields(sup) == ["iterations", "maxApproaches"]


@pytest.mark.parametrize("level", LEVELS)
def test_a_valid_hat_and_total_update_applies_in_order_with_each_event(
        tmp_path, level):
    caps = enf._caps(**{level: {"worker": 1.0, "total": 4.0}})
    sup = enf._direct(tmp_path, [], spend_caps=caps, pricing=PRICED)
    resp = _patch(sup, {"spendCaps": {level: ["worker=+2", "total=9"]},
                        "iterations": "+3"})
    assert resp.status_code == 200, resp.text
    assert sup.cfg.spend_caps[level]["worker"]["usd"] == 3.0
    assert sup.cfg.spend_caps[level]["total"]["usd"] == 9.0
    assert _fields(sup) == ["iterations", "spendCaps"]
    assert resp.json()["previousSpendCaps"] == caps


@pytest.mark.parametrize("level", LEVELS)
def test_a_hat_only_removal_of_an_absent_cap_is_not_refused(tmp_path, level):
    sup = enf._direct(tmp_path, [], spend_caps=enf._caps(), pricing=PRICED)
    resp = _patch(sup, {"iterations": "+1", "spendCaps": {level: ["review=none"]}})
    assert resp.status_code == 200, resp.text
    assert _fields(sup) == ["iterations", "spendCaps"]


# -- a provider entry: atomic ------------------------------------------------


def test_the_helper_names_a_provider_entry_only_when_one_is_present():
    f = spend_caps.names_provider_cap
    assert not f({"overall": ["worker=+1", "total=none"]})
    assert f({"overall": ["worker=+1"], "per_approach": [f"{AIGW}=2"]})
    assert f({"overall": [" anthropic = none"]})
    for junk in (None, [], "x", {"overall": "x"}, {"overall": [None, 3]}):
        assert f(junk) is False


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("beside", ["worker=oops", "worker=+2"])
def test_a_provider_entry_makes_the_whole_request_atomic(tmp_path, level, beside):
    """A refused entry of any kind beside a provider cap is decided up front."""
    sup = enf._direct(tmp_path, [], spend_caps=enf._caps(), pricing=PRICED)
    resp = _patch(sup, {"iterations": "+10",
                        "spendCaps": {level: [beside, f"{AIGW}=2"]}})
    assert resp.status_code == 422, resp.text
    assert sup.cfg.iterations == BASE
    assert _budget_events(sup) == []


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("spec", ["nosuchprov=5", "nosuchprov=none"])
def test_a_provider_no_lineup_model_has_is_refused_before_any_knob(
        tmp_path, level, spec):
    sup = enf._direct(tmp_path, [], spend_caps=enf._caps(), pricing=PRICED)
    resp = _patch(sup, {"maxApproaches": "+2", "spendCaps": {level: [spec]}})
    assert resp.status_code == 422, resp.text
    assert sup.cfg.max_approaches == enf._CFG["max_approaches"]
    assert _budget_events(sup) == []


@pytest.mark.parametrize("level", LEVELS)
def test_an_unpriceable_provider_top_up_is_refused_before_any_knob(tmp_path, level):
    caps = enf._caps(**{level: {"anthropic": 3.0}})
    sup = enf._direct(tmp_path, [], spend_caps=caps, models=UNPRICED)
    resp = _patch(sup, {"iterations": "+10",
                        "spendCaps": {level: ["worker=1", "anthropic=+1"]}})
    assert resp.status_code == 422, resp.text
    assert sup.cfg.iterations == BASE
    assert sup.cfg.spend_caps == caps
    assert _budget_events(sup) == []


# -- a provider set or top-up a later entry removes: still judged ------------


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("specs", [
    ["anthropic=+6", "anthropic=none"],               # top-up, then removal
    ["anthropic=5", "anthropic=none"],                # set, then removal
    ["anthropic=4", "anthropic=+1", "anthropic=0"],   # set, top-up, `=0`
    ["worker=1", "anthropic=2", "worker=+1", "anthropic=none"],  # interleaved
    ["anthropic=none", "anthropic=7", "anthropic=none"],  # removed both sides
])
def test_an_unpriceable_provider_set_a_later_entry_removes_is_still_refused(
        tmp_path, level, specs):
    """The provider rules judge each set or top-up as written: a removal later
    in the same request does not mask it, so the request is refused before
    any knob and changes nothing (the cap, the knobs, the events)."""
    caps = enf._caps(**{level: {"anthropic": 3.0}})
    sup = enf._direct(tmp_path, [], spend_caps=caps, models=UNPRICED)
    wait = sup.cfg.rate_limit_max_wait_s
    resp = _patch(sup, {"rateLimitMaxWaitS": "+15", "iterations": "+4",
                        "spendCaps": {level: specs}})
    assert resp.status_code == 422, resp.text
    assert "'anthropic' provider needs every model on it priceable" in resp.text
    assert sup.cfg.spend_caps == caps
    assert sup.cfg.rate_limit_max_wait_s == wait
    assert sup.cfg.iterations == BASE
    assert _budget_events(sup) == []


def test_a_masked_unpriceable_provider_set_at_the_other_level_is_refused(tmp_path):
    """The cap being removed lives at one level, the masked set at the other."""
    caps = enf._caps(overall={"anthropic": 3.0})
    sup = enf._direct(tmp_path, [], spend_caps=caps, models=UNPRICED)
    resp = _patch(sup, {"iterations": "+2", "spendCaps": {
        "overall": ["anthropic=none"],
        "per_approach": ["anthropic=1", "anthropic=none"]}})
    assert resp.status_code == 422, resp.text
    assert sup.cfg.spend_caps == caps
    assert sup.cfg.iterations == BASE
    assert _budget_events(sup) == []


@pytest.mark.parametrize("level", LEVELS)
def test_a_priceable_provider_set_then_removed_is_applied(tmp_path, level):
    """The control: a provider whose models are priced is not refused."""
    caps = enf._caps(**{level: {AIGW: 3.0}})
    sup = enf._direct(tmp_path, [], spend_caps=caps, pricing=PRICED)
    resp = _patch(sup, {"iterations": "+2",
                        "spendCaps": {level: [f"{AIGW}=+6", f"{AIGW}=none"]}})
    assert resp.status_code == 200, resp.text
    assert AIGW not in sup.cfg.spend_caps.get(level, {})
    assert _fields(sup) == ["iterations", "spendCaps"]


@pytest.mark.parametrize("level", LEVELS)
def test_a_removal_alone_of_an_unpriceable_provider_cap_is_still_applied(
        tmp_path, level):
    caps = enf._caps(**{level: {"anthropic": 3.0}})
    sup = enf._direct(tmp_path, [], spend_caps=caps, models=UNPRICED)
    resp = _patch(sup, {"spendCaps": {level: ["anthropic=none", "anthropic=0"]}})
    assert resp.status_code == 200, resp.text
    assert "anthropic" not in sup.cfg.spend_caps.get(level, {})


def test_the_helper_lists_every_provider_set_or_top_up_even_if_removed_later():
    specs = {"overall": [("anthropic", spend_caps.BUDGET_ADD, 6.0),
                         ("anthropic", spend_caps.BUDGET_REMOVE, None),
                         ("worker", spend_caps.BUDGET_SET, 1.0),
                         ("total", spend_caps.BUDGET_SET, 9.0)],
             "per_approach": [(AIGW, spend_caps.BUDGET_REMOVE, None)]}
    assert spend_caps.provider_specs_set(specs) == {
        "overall": {"anthropic": {"usd": 6.0, "source": "budget"}}}


def test_the_api_docs_describe_both_paths():
    from pathlib import Path
    text = " ".join((Path(__file__).resolve().parent.parent.parent.parent
                     / "docs/api.md").read_text().split())
    assert "only hat and `total` entries" in text
    assert "names a provider" in text
