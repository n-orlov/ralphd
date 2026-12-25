"""The drain contract (PRD F) from every state of the first prefixes of the drained schedule; what is
drained and how is `test_dist_drain.py`'s. Those of the later prefixes are in
`test_dist_drain_prefixes.py` and `test_dist_drain_prefixes_rest.py`."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.test_dist_drain import HERE, drain_a_prefix, shares

pytestmark = pytest.mark.component

TESTS = shares(HERE)  # the tests of the first prefixes


@pytest.mark.parametrize("prefix, part, parts", TESTS)
async def test_the_drain_from_every_state_of_a_prefix(tmp_path, monkeypatch, prefix, part, parts) -> None:
    await drain_a_prefix(tmp_path, monkeypatch, prefix, part, parts)
