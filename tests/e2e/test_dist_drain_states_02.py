"""F.1's exhaustive drain set, module 02: part 2 of 4 of schedule 2, part 3 of 4 of schedule 2 and part 4 of 4
of schedule 2
(`tests/component/distributed/test_dist_drain_states.py`)."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.test_dist_drain_states import items_of, run_states


@pytest.mark.timeout(600)
@items_of(2)
async def test_states(tmp_path, monkeypatch, index, part, parts) -> None:
    await run_states(tmp_path, monkeypatch, 2, index, part, parts)
