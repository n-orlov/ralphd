"""F.1's exhaustive drain set, module 10: part 4 of 4 of schedule 14, part 1 of 3 of schedule 17 and part 2 of 3
of schedule 17
(`tests/component/distributed/test_dist_drain_states.py`)."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.test_dist_drain_states import items_of, run_states


@pytest.mark.timeout(600)
@items_of(10)
async def test_states(tmp_path, monkeypatch, index, part, parts) -> None:
    await run_states(tmp_path, monkeypatch, 10, index, part, parts)
