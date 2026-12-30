"""Every pair of failures over an event buffer that is appended to between the steps of its delayed
trim: that use before or after each use that rests on the buffer (``ralphd.testing.distfake.pairs``).
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.worker import records as layout
from tests.component.distributed.test_dist_worker_fault_pairs import every_pair
from tests.component.distributed.test_dist_worker_fault_pairs_buffer import THEN
from tests.component.distributed.test_dist_worker_fault_pairs_trim import STEP

pytestmark = pytest.mark.component

PAIRS = [
    (f"longer_{world}", "trim_while_appending", then)
    for world in ("held", "started", "torn")
    for then in (*THEN, "trim_later", "trim_while_appending")
] + [
    (f"longer_{world}", first, "trim_while_appending")
    for world, uses in (("held", ("append", "look_up", "trim")), ("started", ("append",)), ("torn", ("append",)))
    for first in uses
]


@pytest.mark.parametrize(("world", "first", "then"), PAIRS)
async def test_no_pair_of_failures_makes_a_worker_rest_on_a_buffer_appended_to_while_it_is_trimmed(
    monkeypatch, world: str, first: str, then: str
) -> None:
    monkeypatch.setattr(layout, "TRIM_AT_ONCE", 0)
    monkeypatch.setattr(layout, "TRIM_STEP", STEP)
    await every_pair(world, first, then)


@pytest.mark.parametrize("then", ["append", "repeat", "trim_later", "trim_while_appending"])
async def test_no_pair_of_failures_does_where_an_append_is_copied_in_turns_of_its_own(monkeypatch, then: str) -> None:
    monkeypatch.setattr(layout, "TRIM_AT_ONCE", 0)
    monkeypatch.setattr(layout, "TRIM_STEP", STEP)
    monkeypatch.setattr(layout, "_LONGEST_PIECE", STEP // 2)  # less than a line
    monkeypatch.setattr(layout, "_LINE_REST", 0)
    await every_pair("longer_held", "trim_while_appending", then)
