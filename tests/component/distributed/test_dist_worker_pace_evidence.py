"""One step of the worker does the same work beside 10 acknowledged evidence entries as beside 1000
(PRD A.1). The steps are those of ``test_dist_worker_pace_runs``.
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.test_dist_worker_pace_runs import CASES, Step, compared

pytestmark = pytest.mark.component


@pytest.mark.parametrize("step", CASES, ids=lambda step: step.__name__)
async def test_a_step_does_the_same_work_beside_ten_and_a_thousand_evidence_entries(
    tmp_path, monkeypatch, step: Step
) -> None:
    await compared(tmp_path, monkeypatch, step, "entries")
