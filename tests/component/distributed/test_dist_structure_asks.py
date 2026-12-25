"""F.2's structural test, the removed guard asks: the tables and the reading of the source are
`test_dist_structure.py`'s."""

from __future__ import annotations

import pytest

from tests.component.distributed.test_dist_structure import (
    Package,
    call_problems,
    declared_asks,
    whole_package,
    without_ask,
    without_asking,
)

pytestmark = pytest.mark.component


@pytest.fixture(scope="module")
def package() -> Package:
    return whole_package()


@pytest.mark.parametrize(
    "caller, guard, which",
    [pytest.param(caller, guard, which, id=f"{caller}!{guard}-{which}")
     for (caller, guard), times in sorted(declared_asks().items()) for which in range(times)],
)
def test_a_removed_ask_is_reported(package: Package, caller: str, guard: str, which: int) -> None:
    times = declared_asks()[caller, guard]
    for copy in (without_ask(package, caller, guard, which), without_asking(package, caller, guard, which)):
        assert f"{caller} asks about {guard} {times - 1} times, not {times}" in call_problems(copy)
