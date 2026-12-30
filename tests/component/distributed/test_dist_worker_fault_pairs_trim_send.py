"""The pairs of ``test_dist_worker_fault_pairs_trim`` with a send of the buffer's events beside the trim
(``ralphd.testing.distfake.pairs``).
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.test_dist_worker_fault_pairs_trim import cases_of, trimmed_late

pytestmark = pytest.mark.component


@pytest.mark.parametrize(("world", "first", "then", "part"), cases_of(sends=True))
async def test_no_pair_of_failures_makes_a_worker_rest_on_a_buffer_that_a_late_trim_left_unrecovered(
    monkeypatch, world: str, first: str, then: str, part: tuple[int, int]
) -> None:
    await trimmed_late(monkeypatch, world, first, then, part)
