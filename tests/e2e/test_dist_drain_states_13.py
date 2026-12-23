"""F.1's exhaustive drain set, module 13: part 6 of 7 of schedule 20, part 7 of 7 of schedule 20 and part 1 of 5
of schedule 23
(`tests/component/distributed/test_dist_drain_states.py`)."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.test_dist_drain_states import items_of, run_states


@pytest.mark.timeout(600)
@items_of(13)
async def test_states(tmp_path, monkeypatch, index, part, parts) -> None:
    await run_states(tmp_path, monkeypatch, 13, index, part, parts)
