"""Every pair of failures over an event buffer: the first in a scan for a `hello`, or in the start of a
new process (``ralphd.testing.distfake.pairs``).
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.test_dist_worker_fault_pairs import every_pair, in_parts

pytestmark = pytest.mark.component

THEN = ("append", "look_up", "send", "send_on", "repeat", "hello", "trim")  # all that rest on a buffer



# the long ones, by the number of their items
PARTS = {("hello", "send"): 4, ("start", "send"): 2, ("start", "send_on"): 2, ("start", "repeat"): 2}


@pytest.mark.parametrize(
    ("first", "then", "part"), in_parts([(first, then) for then in THEN for first in ("hello", "start")], PARTS)
)
async def test_no_pair_of_failures_makes_a_worker_say_what_was_not_recovered(
    first: str, then: str, part: tuple[int, int]
) -> None:
    await every_pair("held", first, then, part)
