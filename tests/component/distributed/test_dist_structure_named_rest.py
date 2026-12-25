"""F.2's structural test, the cases of a callee only named that `test_dist_structure_named.py` does
not plant."""

from __future__ import annotations

import pytest

from tests.component.distributed.test_dist_structure import (
    Package,
    calls_to_cut,
    check_a_callee_only_named,
    whole_package,
)
from tests.component.distributed.test_dist_structure_named import HERE

pytestmark = pytest.mark.component

THERE = calls_to_cut()[1::2]  # the cases this module plants


@pytest.fixture(scope="module")
def package() -> Package:
    return whole_package()


def test_the_two_modules_of_named_callees_hold_every_case_once() -> None:
    assert sorted(case.id for case in [*HERE, *THERE]) == sorted(case.id for case in calls_to_cut())


@pytest.mark.parametrize("caller, callee, which", THERE)
def test_a_callee_only_named_is_reported(package: Package, caller: str, callee: str, which: int) -> None:
    check_a_callee_only_named(package, caller, callee, which)
