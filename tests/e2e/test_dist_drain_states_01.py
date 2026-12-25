"""F.1's exhaustive drain set, module 01: part 4 of 5 of schedule 0, part 5 of 5 of schedule 0 and part 1 of 4
of schedule 2
(`tests/component/distributed/test_dist_drain_states.py`)."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.test_dist_drain_states import items_of, run_states


@pytest.mark.timeout(600)
@items_of(1)
async def test_states(tmp_path, monkeypatch, index, part, parts) -> None:
    await run_states(tmp_path, monkeypatch, 1, index, part, parts)
