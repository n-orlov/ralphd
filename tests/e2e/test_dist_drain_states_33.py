"""F.1's exhaustive drain set, module 33: part 4 of 5 of schedule 53, part 5 of 5 of schedule 53 and part 1 of 6
of schedule 56
(`tests/component/distributed/test_dist_drain_states.py`)."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.test_dist_drain_states import items_of, run_states


@pytest.mark.timeout(600)
@items_of(33)
async def test_states(tmp_path, monkeypatch, index, part, parts) -> None:
    await run_states(tmp_path, monkeypatch, 33, index, part, parts)
