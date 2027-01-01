"""A kill everywhere in the upgrade of b1's catalogue (B.5), with the power lost and the names kept: the next start ends in the
same stores as an upgrade that nothing ended. The kills are those of `test_dist_upgrade_b1_kills.py`."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.b1_stores import without_a_kill  # noqa: F401 - fixture
from tests.component.distributed.test_dist_upgrade_b1_kills import (
    WHERE,
    _ids,
    the_next_start_after_a_kill,
)

pytestmark = pytest.mark.component

LOSS = "power-lost-names-kept"


@pytest.mark.parametrize("loss", [LOSS])
@pytest.mark.parametrize("where", WHERE, ids=_ids)
def test_the_next_start_after_a_kill_ends_as_an_upgrade_without_it(tmp_path, capsys, without_a_kill, where, loss):  # noqa: F811
    the_next_start_after_a_kill(tmp_path, capsys, without_a_kill, where, loss)
