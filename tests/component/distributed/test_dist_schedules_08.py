"""F.1's fault schedules, batches 160 to 179: indexes 160 to 179 (`test_dist_schedules.py`)."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.test_dist_schedules import batches_of, run_batch

pytestmark = pytest.mark.component


@batches_of(8)
async def test_batch(tmp_path, monkeypatch, judging, batch) -> None:
    await run_batch(tmp_path, monkeypatch, judging, batch)
