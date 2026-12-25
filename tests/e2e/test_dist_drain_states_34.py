"""F.1's exhaustive drain set, module 34: part 2 of 6 of schedule 56, part 3 of 6 of schedule 56 and part 4 of 6
of schedule 56
(`tests/component/distributed/test_dist_drain_states.py`)."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.test_dist_drain_states import items_of, run_states


@pytest.mark.timeout(600)
@items_of(34)
async def test_states(tmp_path, monkeypatch, index, part, parts) -> None:
    await run_states(tmp_path, monkeypatch, 34, index, part, parts)
