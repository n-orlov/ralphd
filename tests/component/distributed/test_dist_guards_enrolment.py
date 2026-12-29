"""The witnesses of enrolment's guards: ``one_open_token``, ``key_change_closes_tokens``,
``enrol_atomic``, ``dead_key_stays_dead`` and ``key_change_ends_link``, and at the worker's `join`
``token_withheld_on_mismatch`` and ``dead_candidate_replaced``."""

from __future__ import annotations

import asyncio

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import enrolment
from ralphd.dist.protocol import frames
from ralphd.dist.worker import keys
from ralphd.testing.distfake import nominated
from ralphd.testing.distfake import opening as played
from tests.component.distributed.test_dist_admin import short  # noqa: F401 - fixture
from tests.component.distributed.test_dist_enrolment import (
    FIRST,
    SECOND,
    enrol,
    issue,
    register,
    served,  # noqa: F401 - fixture
    stale_frame_after_a_replacement,
)
from tests.component.distributed.test_dist_format_marks import installed  # noqa: F401 - fixture
from tests.component.distributed.test_dist_identity import store
from tests.component.distributed.test_dist_join import (
    holds_the_token,
    identity_of,
    join,
    point,
    withheld,
)
from tests.component.distributed.test_dist_opening import listening
from tests.component.distributed.test_dist_revocation import revoke, stale_frame_after_a_revocation

pytestmark = pytest.mark.component


@pytest.mark.parametrize("state", ["a_second_token"])
def test_guard_one_open_token(state: str, served) -> None:  # noqa: F811
    first = issue(served)["token"]
    with nominated.transition():
        issue(served)
    assert enrol(served, FIRST, first) == "enrolment_token_revoked", (
        "refusal: a token that a newer one replaced was not refused enrolment_token_revoked"
    )


@pytest.mark.parametrize("path", ["a_first_key_by_register", "a_revocation"])
def test_guard_key_change_closes_tokens(path: str, served) -> None:  # noqa: F811
    register(served, key=None if path == "a_first_key_by_register" else FIRST)
    token = issue(served)["token"]
    with nominated.transition():
        if path == "a_first_key_by_register":
            register(served, key=FIRST)
        else:
            revoke(served)
    answer = enrol(served, SECOND, token)
    if path == "a_first_key_by_register":
        assert answer == "enrolment_token_revoked", (
            "refusal: a token issued before the node's key changed was not refused enrolment_token_revoked"
        )
    else:
        assert answer == "enrolment_token_revoked", (
            "refusal: a token open at a revocation was not refused enrolment_token_revoked"
        )


def _offer(served, key, token: str) -> enrolment.Offer:  # noqa: F811
    stage1, random = played.connect("node-a", "inst-a", key=key, frame_type="join"), "ab" * 32
    signature = key.sign_enrol(
        version=frames.PROTOCOL_VERSION, catalogue=served.id, random=random, stage1=stage1
    )
    return enrolment.Offer(
        "node-a", "inst-a", key.key_id, key.public_key, signature, token, catalogue=served.id, random=random,
        stage1=stage1,
    )


@pytest.mark.parametrize("race", ["two_enrols_with_one_token"])
def test_guard_enrol_atomic(race: str, served, monkeypatch) -> None:  # noqa: F811
    register(served)
    token = issue(served)["token"]
    transition = served.ledger.transition
    second: list[str | None] = []

    def then_the_other(decide):
        """The second enrol runs as soon as the first one's first transition has returned."""
        monkeypatch.setattr(served.ledger, "transition", transition)
        done = transition(decide)
        second.append(enrolment.enrol(served.controller, served.ledger, _offer(served, SECOND, token)))
        return done

    monkeypatch.setattr(served.ledger, "transition", then_the_other)
    with nominated.transition():
        first = enrolment.enrol(served.controller, served.ledger, _offer(served, FIRST, token))
    assert [first, *second] == [None, "enrolment_token_used"], (
        "refusal: the second of two enrols with one token was not refused enrolment_token_used"
    )


@pytest.mark.parametrize("key", ["a_replaced_key_offered_again"])
def test_guard_dead_key_stays_dead(key: str, served) -> None:  # noqa: F811
    register(served, key=FIRST)
    assert enrol(served, SECOND, issue(served)["token"]) == "enrolled"
    token = issue(served)["token"]
    with nominated.transition():
        answer = enrol(served, FIRST, token)
    assert answer == "key_not_acceptable", "refusal: a dead key offered again was not refused key_not_acceptable"


@pytest.mark.parametrize("change", ["a_replacement_by_enrol", "a_revocation"])
def test_guard_key_change_ends_link(change: str, served) -> None:  # noqa: F811
    with nominated.transition():
        if change == "a_replacement_by_enrol":
            delivery, _ = stale_frame_after_a_replacement(served)
        else:
            delivery, _ = stale_frame_after_a_revocation(served)
    if change == "a_replacement_by_enrol":
        assert delivery == "sent", "refusal: a frame of the link a key change ended was applied and not refused stale"
    else:
        assert delivery == "sent", "refusal: a frame of the link a revocation ended was applied and not refused stale"


@pytest.mark.parametrize("variant", ["another_than_the_token_s", "another_than_the_bound_one"])
async def test_guard_token_withheld_on_mismatch(variant: str, installed) -> None:  # noqa: F811
    with nominated.transition():
        _, heard, token = await withheld(installed, variant)
    assert not holds_the_token(heard, token), (
        "refusal: a join met by another catalogue sent its token and was not refused catalogue_mismatch"
    )


@pytest.mark.parametrize("variant", ["a_candidate_revoked_since"])
def test_guard_dead_candidate_replaced(variant: str, served, installed) -> None:  # noqa: F811
    dead = keys.generate()
    register(served, identity=identity_of(installed), key=dead)
    store(installed.state, candidate=dead)
    revoke(served)
    token = issue(served)["token"]

    async def over() -> int:
        async with listening(served) as url:
            point(installed, url)
            return await join(installed, token)

    with nominated.transition():
        status = asyncio.run(over())
    assert status == 0, "drain: a new token with join did not bring a node with a dead candidate back"
