"""The pairs of ``test_dist_worker_fault_pairs_appending`` in which the use beside the trim sends on or
repeats what was sent (``ralphd.testing.distfake.pairs``).
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.test_dist_worker_fault_pairs_appending import appended_to, cases_of

pytestmark = pytest.mark.component


@pytest.mark.parametrize(("world", "first", "then", "part"), cases_of("send_on", "repeat"))
async def test_no_pair_of_failures_makes_a_worker_rest_on_a_buffer_appended_to_while_it_is_trimmed(
    monkeypatch, world: str, first: str, then: str, part: tuple[int, int]
) -> None:
    await appended_to(monkeypatch, world, first, then, part)
