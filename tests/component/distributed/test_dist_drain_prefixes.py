"""The drain contract (PRD F) from every state of the prefixes of the drained schedule; what is
drained and how is `test_dist_drain.py`'s. Every second test of the prefixes is here and the rest in
`test_dist_drain_prefixes_rest.py`: one module of them all can be above half its lane's limit."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.test_dist_drain import PREFIXES, drain_a_prefix, shares

pytestmark = pytest.mark.component

TESTS = shares(PREFIXES)[::2]  # every second test of the prefixes is this module's


@pytest.mark.parametrize("prefix, part, parts", TESTS)
async def test_the_drain_from_every_state_of_a_prefix(tmp_path, monkeypatch, prefix, part, parts) -> None:
    await drain_a_prefix(tmp_path, monkeypatch, prefix, part, parts)
