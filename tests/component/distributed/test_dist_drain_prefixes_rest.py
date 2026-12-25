"""The drain contract (PRD F) from every state of the prefixes, the tests that
`test_dist_drain_prefixes.py` does not hold; what is drained and how is `test_dist_drain.py`'s."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.test_dist_drain import PREFIXES, drain_a_prefix, shares
from tests.component.distributed.test_dist_drain_prefixes import TESTS as FIRST

pytestmark = pytest.mark.component

TESTS = shares(PREFIXES)[1::2]  # the tests of the prefixes that are this module's


def test_the_two_prefix_modules_hold_every_prefix_once() -> None:
    assert sorted(case.id for case in [*FIRST, *TESTS]) == sorted(case.id for case in shares(PREFIXES))
    assert sorted({case.values[0] for case in [*FIRST, *TESTS]}) == list(PREFIXES)


@pytest.mark.parametrize("prefix, part, parts", TESTS)
async def test_the_drain_from_every_state_of_a_prefix(tmp_path, monkeypatch, prefix, part, parts) -> None:
    await drain_a_prefix(tmp_path, monkeypatch, prefix, part, parts)
