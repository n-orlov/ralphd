"""A second kill in the rest of an upgrade of b1's catalogue (B.5), at further steps of it: what
`test_dist_upgrade_b1_rekills.py` does."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.b1_stores import ahead_of_the_position, without_a_kill  # noqa: F401 - fixtures
from tests.component.distributed.test_dist_upgrade_b1_rekills import a_second_kill, of_slice

pytestmark = pytest.mark.component


@pytest.mark.parametrize("loss", ["killed", "power-lost"])
@of_slice(2)
def test_a_second_kill_in_the_rest_of_the_upgrade_changes_nothing(
    tmp_path, capsys, without_a_kill, ahead_of_the_position, k, loss  # noqa: F811
):
    a_second_kill(tmp_path, capsys, without_a_kill, ahead_of_the_position, k, loss)
