"""Every pair of failures over an event buffer: the first in a use that writes or looks up
(``ralphd.testing.distfake.pairs``).
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.test_dist_worker_fault_pairs import every_pair, in_parts

pytestmark = pytest.mark.component

THEN = ("append", "look_up", "send", "send_on", "repeat", "hello", "trim")  # all that rest on a buffer


FIRST = {  # the worker they start from -> the uses that fail first
    "held": ("append", "look_up", "trim"),
    "started": ("append", "trim"),
    "torn": ("append", "trim"),
}


# the long ones, by the number of their items
PARTS = {("started", "trim", "repeat"): 5}


@pytest.mark.parametrize(
    ("world", "first", "then", "part"),
    in_parts(
        [(world, first, then) for world, uses in FIRST.items() for first in uses for then in THEN]
        + [("base", "append", then) for then in ("append", "look_up", "send", "hello")],  # the first event of all
        PARTS,
    ),
)
async def test_no_pair_of_failures_makes_a_worker_rest_on_a_buffer_it_did_not_recover(
    world: str, first: str, then: str, part: tuple[int, int]
) -> None:
    await every_pair(world, first, then, part)
