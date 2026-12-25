"""F.2's structural test, every second case of a callee only named; the others are
`test_dist_structure_named_rest.py`'s, and the tables and the reading of the source
`test_dist_structure.py`'s."""

from __future__ import annotations

import pytest

from tests.component.distributed.test_dist_structure import (
    Package,
    calls_to_cut,
    check_a_callee_only_named,
    whole_package,
)

pytestmark = pytest.mark.component

HERE = calls_to_cut()[::2]  # the cases this module plants


@pytest.fixture(scope="module")
def package() -> Package:
    return whole_package()


@pytest.mark.parametrize("caller, callee, which", HERE)
def test_a_callee_only_named_is_reported(package: Package, caller: str, callee: str, which: int) -> None:
    check_a_callee_only_named(package, caller, callee, which)
