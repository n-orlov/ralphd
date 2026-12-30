"""Every pair of failures over an event buffer that is trimmed later, in steps: the trim before or
after each use that rests on the buffer (``ralphd.testing.distfake.pairs``).
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.worker import records as layout
from tests.component.distributed.test_dist_worker_fault_pairs import every_pair, in_parts
from tests.component.distributed.test_dist_worker_fault_pairs_buffer import THEN

pytestmark = pytest.mark.component

STEP = 400  # a little more than a line: a line is judged in one or two steps, and two are copied in two

PAIRS = [
    (f"longer_{world}", "trim_later", then)
    for world in ("held", "started", "torn")
    for then in (*THEN, "trim_later")
] + [
    (f"longer_{world}", first, "trim_later")
    for world, uses in (("held", ("append", "look_up", "trim")), ("started", ("append",)), ("torn", ("append",)))
    for first in uses
] + [  # nothing goes but the torn line after the only event
    ("only_torn", "trim_the_tail", then) for then in ("append", "look_up", "repeat", "hello", "trim_the_tail")
] + [("only_torn", first, "trim_the_tail") for first in ("append", "look_up")]
# the long ones, by the number of their items
PARTS = {
    ("longer_torn", "trim_later", "send"): 2,
    ("longer_started", "trim_later", "send"): 2,
    ("longer_held", "trim_later", "send"): 2,
    ("longer_started", "trim_later", "repeat"): 2,
    ("longer_started", "trim_later", "send_on"): 2,
}


@pytest.mark.parametrize(("world", "first", "then", "part"), in_parts(PAIRS, PARTS))
async def test_no_pair_of_failures_makes_a_worker_rest_on_a_buffer_that_a_late_trim_left_unrecovered(
    monkeypatch, world: str, first: str, then: str, part: tuple[int, int]
) -> None:
    monkeypatch.setattr(layout, "TRIM_AT_ONCE", 0)
    monkeypatch.setattr(layout, "TRIM_STEP", STEP)
    await every_pair(world, first, then, part)
