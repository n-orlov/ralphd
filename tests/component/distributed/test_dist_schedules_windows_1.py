"""F.1's coverage quotas, windows 7 to 14: indexes 140 to 299 (`test_dist_schedule_quotas.py`)."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.testing.distfake.schedule import SETTINGS
from tests.component.distributed.test_dist_schedule_quotas import run_window, windows_of

pytestmark = pytest.mark.component


@windows_of(1)
async def test_schedule_quotas(tmp_path, monkeypatch, judging, window) -> None:
    await run_window(tmp_path, monkeypatch, judging, window, SETTINGS.replay)
