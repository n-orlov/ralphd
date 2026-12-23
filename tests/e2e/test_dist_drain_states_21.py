"""F.1's exhaustive drain set, module 21: part 3 of 4 of schedule 32, part 4 of 4 of schedule 32 and part 1 of 4
of schedule 35
(`tests/component/distributed/test_dist_drain_states.py`)."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.test_dist_drain_states import items_of, run_states


@pytest.mark.timeout(600)
@items_of(21)
async def test_states(tmp_path, monkeypatch, index, part, parts) -> None:
    await run_states(tmp_path, monkeypatch, 21, index, part, parts)
