"""`--init` (A.3), a power loss that keeps the names, after each of its steps: the next `--init` ends as one
without a kill. The kills are those of `test_dist_init_kills.py`."""

from __future__ import annotations

import pytest

from tests.component.distributed.test_dist_init import KILLS, LOSSES
from tests.component.distributed.test_dist_init_kills import KILL_IDS, the_next_init_after_a_kill

pytestmark = pytest.mark.component

HERE = {name: LOSSES[name] for name in ("power-lost-names-kept", "power-lost-torn")}


@pytest.mark.parametrize("loss", HERE.values(), ids=HERE)
@pytest.mark.parametrize("k, before", KILLS, ids=KILL_IDS)
def test_the_next_init_after_a_kill_ends_as_one_without_it(tmp_path, k, before, loss):
    the_next_init_after_a_kill(tmp_path, k, before, loss)
