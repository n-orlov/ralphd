"""The drain contract (PRD F) from every state of the later prefixes of the drained schedule; what is
drained and how is `test_dist_drain.py`'s."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.test_dist_drain import HERE, PREFIXES, drain_a_prefix, shares

pytestmark = pytest.mark.component

THERE = PREFIXES[HERE.stop:]  # the prefixes this module drains


def test_the_two_drain_modules_hold_every_prefix_once() -> None:
    assert [*HERE, *THERE] == list(PREFIXES)


@pytest.mark.parametrize("prefix, part, parts", shares(THERE))
async def test_the_drain_from_every_state_of_a_prefix(tmp_path, monkeypatch, prefix, part, parts) -> None:
    await drain_a_prefix(tmp_path, monkeypatch, prefix, part, parts)
