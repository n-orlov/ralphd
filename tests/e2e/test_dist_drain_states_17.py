"""F.1's exhaustive drain set, module 17: part 6 of 10 of schedule 26, part 7 of 10 of schedule 26 and part 8 of
10 of schedule 26
(`tests/component/distributed/test_dist_drain_states.py`)."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.test_dist_drain_states import items_of, run_states


@pytest.mark.timeout(600)
@items_of(17)
async def test_states(tmp_path, monkeypatch, index, part, parts) -> None:
    await run_states(tmp_path, monkeypatch, 17, index, part, parts)
