"""Every pair of failures over an event buffer whose delayed trim is appended to where an append is
copied in turns of its own (``ralphd.testing.distfake.pairs``).
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.worker import records as layout
from tests.component.distributed.test_dist_worker_fault_pairs import every_pair, in_parts
from tests.component.distributed.test_dist_worker_fault_pairs_trim import STEP

pytestmark = pytest.mark.component


@pytest.mark.parametrize(
    ("then", "part"),
    in_parts([("append",), ("repeat",), ("trim_later",), ("trim_while_appending",)],
             {("trim_later",): 15, ("trim_while_appending",): 15}),
)
async def test_no_pair_of_failures_does_where_an_append_is_copied_in_turns_of_its_own(
    monkeypatch, then: str, part: tuple[int, int]
) -> None:
    monkeypatch.setattr(layout, "TRIM_AT_ONCE", 0)
    monkeypatch.setattr(layout, "TRIM_STEP", STEP)
    monkeypatch.setattr(layout, "_LONGEST_PIECE", STEP // 2)  # less than a line
    monkeypatch.setattr(layout, "_LINE_REST", 0)
    await every_pair("longer_held", "trim_while_appending", then, part)
