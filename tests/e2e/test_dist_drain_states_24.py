"""F.1's exhaustive drain set, module 24: part 4 of 4 of schedule 38, part 1 of 5 of schedule 41 and part 2 of 5
of schedule 41
(`tests/component/distributed/test_dist_drain_states.py`)."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.test_dist_drain_states import items_of, run_states


@pytest.mark.timeout(600)
@items_of(24)
async def test_states(tmp_path, monkeypatch, index, part, parts) -> None:
    await run_states(tmp_path, monkeypatch, 24, index, part, parts)
