"""F.1's exhaustive drain set, module 29: part 4 of 6 of schedule 47, part 5 of 6 of schedule 47 and part 6 of 6
of schedule 47
(`tests/component/distributed/test_dist_drain_states.py`)."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.test_dist_drain_states import items_of, run_states


@pytest.mark.timeout(600)
@items_of(29)
async def test_states(tmp_path, monkeypatch, index, part, parts) -> None:
    await run_states(tmp_path, monkeypatch, 29, index, part, parts)
