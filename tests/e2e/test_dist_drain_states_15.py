"""F.1's exhaustive drain set, module 15: part 5 of 5 of schedule 23, part 1 of 10 of schedule 26 and part 2 of
10 of schedule 26
(`tests/component/distributed/test_dist_drain_states.py`)."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.test_dist_drain_states import items_of, run_states


@pytest.mark.timeout(600)
@items_of(15)
async def test_states(tmp_path, monkeypatch, index, part, parts) -> None:
    await run_states(tmp_path, monkeypatch, 15, index, part, parts)
