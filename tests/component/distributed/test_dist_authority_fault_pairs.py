"""Every pair of failures over the two writes of the authority directory that decide a launch, a request
for a start with its permit and a refusal (``ralphd.testing.distfake.pairs``, `AUTHORITY_ITEMS`)."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.testing.distfake.pairs import (
    AUTHORITY_ITEMS,
    AUTHORITY_WORLDS,
    another_assignment,
    authority_world,
    run_pairs,
)

pytestmark = pytest.mark.component

ROOT = "/nowhere"  # in memory: what looks past the filesystem seam finds nothing there


@pytest.mark.parametrize("then", AUTHORITY_ITEMS)
@pytest.mark.parametrize("first", AUTHORITY_ITEMS)
@pytest.mark.parametrize("world", AUTHORITY_WORLDS)
async def test_no_pair_of_failures_loses_or_overwrites_a_permit_or_a_refusal(world: str, first: str, then: str) -> None:
    count = await run_pairs(
        authority_world(world, ROOT), AUTHORITY_ITEMS[first], AUTHORITY_ITEMS[then], another_assignment
    )
    assert count, "no operation of the two uses can fail"
    print(f"{world}: {first}, then {then}: {count} pairs")
