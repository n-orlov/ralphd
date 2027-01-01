"""A retry of `--init` (A.3) over two stores that have their names, interrupted by a power loss at each of
its steps, as `test_dist_init_retry_named.py` does with a kill."""

from __future__ import annotations

import pytest

from tests.component.distributed.test_dist_init_retry import interrupted_at_each_step, retries
from tests.component.distributed.test_dist_init_retry_named import LEFT

pytestmark = pytest.mark.component

# what this module runs
WHICHES, LOSSES_HERE = ("both-stores-named",), ("power-lost",)


@retries(WHICHES, LOSSES_HERE)
def test_a_retry_that_is_interrupted_at_each_step_is_finished_by_the_next(tmp_path, which, loss, part):
    interrupted_at_each_step(tmp_path, LEFT[which], loss, part)
