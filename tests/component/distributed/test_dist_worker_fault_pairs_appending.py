"""Every pair of failures over an event buffer that is appended to between the steps of its delayed
trim: that use before or after each use that rests on the buffer (``ralphd.testing.distfake.pairs``).

The pairs are in several modules, by the other use, since one module's items run one after the other:
here all but those of ``..._send`` and ``..._repeat``, and ``..._copied``.
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.worker import records as layout
from tests.component.distributed.test_dist_worker_fault_pairs import every_pair, in_parts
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
# the long ones, by the number of their items
PARTS = {
    (f"longer_{world}", "trim_while_appending", then): of
    for world, then, of in (
        ("held", "send", 12), ("held", "send_on", 4), ("held", "trim_later", 6),
        ("started", "hello", 4), ("started", "repeat", 12), ("started", "send", 12), ("started", "send_on", 12),
        ("started", "trim_while_appending", 4), ("started", "trim_later", 2),
        ("torn", "hello", 2), ("torn", "send", 12), ("torn", "send_on", 4), ("torn", "trim_later", 4),
        ("torn", "trim_while_appending", 4),
    )
}


OF_OTHER_MODULES = ("send", "send_on", "repeat")


def other_use(first: str, then: str) -> str:
    """The use of a pair beside the trim."""
    return then if first == "trim_while_appending" else first


def cases_of(*others: str) -> list:
    """The items of the pairs in which the use beside the trim is one of `others`."""
    cases = [(world, first, then) for world, first, then in PAIRS
             if other_use(first, then) in others]
    assert cases
    return in_parts(cases, PARTS)


async def appended_to(monkeypatch, world: str, first: str, then: str, part: tuple[int, int]) -> None:
    monkeypatch.setattr(layout, "TRIM_AT_ONCE", 0)
    monkeypatch.setattr(layout, "TRIM_STEP", STEP)
    await every_pair(world, first, then, part)


@pytest.mark.parametrize(
    ("world", "first", "then", "part"),
    cases_of(*{other_use(first, then) for _, first, then in PAIRS} - {*OF_OTHER_MODULES}),
)
async def test_no_pair_of_failures_makes_a_worker_rest_on_a_buffer_appended_to_while_it_is_trimmed(
    monkeypatch, world: str, first: str, then: str, part: tuple[int, int]
) -> None:
    await appended_to(monkeypatch, world, first, then, part)
