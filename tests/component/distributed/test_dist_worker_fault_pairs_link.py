"""Every pair of failures over an event buffer: the first in a use that sends its events
(``ralphd.testing.distfake.pairs``).
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.test_dist_worker_fault_pairs import every_pair

pytestmark = pytest.mark.component

THEN = ("append", "look_up", "send", "send_on", "repeat", "hello", "trim")  # all that rest on a buffer


@pytest.mark.parametrize("then", THEN)
@pytest.mark.parametrize("first", ["send", "send_on"])
async def test_no_pair_of_failures_makes_a_link_say_what_was_not_recovered(first: str, then: str) -> None:
    await every_pair("held", first, then)
