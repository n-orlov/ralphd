"""The drain contract (PRD F) from every state of the later prefixes, the tests that
`test_dist_drain_prefixes.py` does not hold; what is drained and how is `test_dist_drain.py`'s."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.test_dist_drain import HERE, PREFIXES, drain_a_prefix, shares
from tests.component.distributed.test_dist_drain_first_prefixes import TESTS as EARLY
from tests.component.distributed.test_dist_drain_prefixes import TESTS as FIRST
from tests.component.distributed.test_dist_drain_prefixes import THERE

pytestmark = pytest.mark.component

TESTS = shares(THERE)[1::2]  # the tests of the later prefixes that are this module's


def test_the_three_drain_modules_hold_every_prefix_once() -> None:
    assert [*HERE, *THERE] == list(PREFIXES)
    assert sorted(case.id for case in [*EARLY, *FIRST, *TESTS]) == sorted(case.id for case in shares(PREFIXES))


@pytest.mark.parametrize("prefix, part, parts", TESTS)
async def test_the_drain_from_every_state_of_a_prefix(tmp_path, monkeypatch, prefix, part, parts) -> None:
    await drain_a_prefix(tmp_path, monkeypatch, prefix, part, parts)
