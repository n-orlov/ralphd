"""F.1's exhaustive drain set, module 00: part 1 of 5 of schedule 0, part 2 of 5 of schedule 0 and part 3 of 5
of schedule 0
(`tests/component/distributed/test_dist_drain_states.py`)."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.test_dist_drain_states import items_of, run_states


@pytest.mark.timeout(600)
@items_of(0)
async def test_states(tmp_path, monkeypatch, index, part, parts) -> None:
    await run_states(tmp_path, monkeypatch, 0, index, part, parts)
