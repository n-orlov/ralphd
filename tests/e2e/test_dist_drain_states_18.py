"""F.1's exhaustive drain set, module 18: part 9 of 10 of schedule 26, part 10 of 10 of schedule 26 and part 1
of 5 of schedule 29
(`tests/component/distributed/test_dist_drain_states.py`)."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.test_dist_drain_states import items_of, run_states


@pytest.mark.timeout(600)
@items_of(18)
async def test_states(tmp_path, monkeypatch, index, part, parts) -> None:
    await run_states(tmp_path, monkeypatch, 18, index, part, parts)
