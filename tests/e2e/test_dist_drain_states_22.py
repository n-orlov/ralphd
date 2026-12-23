"""F.1's exhaustive drain set, module 22: part 2 of 4 of schedule 35, part 3 of 4 of schedule 35 and part 4 of 4
of schedule 35
(`tests/component/distributed/test_dist_drain_states.py`)."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.test_dist_drain_states import items_of, run_states


@pytest.mark.timeout(600)
@items_of(22)
async def test_states(tmp_path, monkeypatch, index, part, parts) -> None:
    await run_states(tmp_path, monkeypatch, 22, index, part, parts)
