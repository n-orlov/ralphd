"""F.1's fault schedules of indexes 120 to 129, one item for each drain (`test_dist_schedules.py`)."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.test_dist_schedules import items_of, run_item

pytestmark = pytest.mark.component


@items_of(12)
async def test_drain(request, tmp_path, monkeypatch, judging, index, drain) -> None:
    await run_item(request, tmp_path, monkeypatch, judging, index, drain)
