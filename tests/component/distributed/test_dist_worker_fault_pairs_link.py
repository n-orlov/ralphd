"""Every pair of failures over an event buffer: the first in a use that sends its events
(``ralphd.testing.distfake.pairs``).
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.test_dist_worker_fault_pairs import every_pair, in_parts

pytestmark = pytest.mark.component

THEN = ("append", "look_up", "send", "send_on", "repeat", "hello", "trim")  # all that rest on a buffer


# the long ones, by the number of their items
PARTS = {("send", "send"): 18, ("send_on", "send"): 8, ("send", "send_on"): 8, ("send", "hello"): 6}


@pytest.mark.parametrize(
    ("first", "then", "part"), in_parts([(first, then) for then in THEN for first in ("send", "send_on")], PARTS)
)
async def test_no_pair_of_failures_makes_a_link_say_what_was_not_recovered(
    first: str, then: str, part: tuple[int, int]
) -> None:
    await every_pair("held", first, then, part)
