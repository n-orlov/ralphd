"""A retry of `--init` (A.3) after a kill that left the ready mark renamed and not yet synced, interrupted a
second time at each of its steps, as `test_dist_init_retry_named.py` does over two stores that have their names."""

from __future__ import annotations

import pytest

from tests.component.distributed.test_dist_init_retry import interrupted_at_each_step, retries
from tests.component.distributed.test_dist_init_retry_named import LEFT

pytestmark = pytest.mark.component

# what this module runs
WHICHES, LOSSES_HERE = ("the-ready-mark-renamed",), ("killed", "power-lost")


@retries(WHICHES, LOSSES_HERE)
def test_a_retry_that_is_interrupted_at_each_step_is_finished_by_the_next(tmp_path, which, loss, part):
    interrupted_at_each_step(tmp_path, LEFT[which], loss, part)
