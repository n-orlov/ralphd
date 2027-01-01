"""A retry of `--init` (A.3) with one operation that fails in each step after its reading, over the catalogue's
temporary and side files and over two stores that have their names, as `test_dist_init_faults.py` does over
the rest of what is left.
"""

from __future__ import annotations

import pytest

from tests.component.distributed.test_dist_init_faults import SLICES, a_step_that_fails

pytestmark = pytest.mark.component

HERE = ("the-catalogues-temporary-and-side-files", "both-stores-named")


@pytest.mark.parametrize("part", range(SLICES))
@pytest.mark.parametrize("which", HERE)
def test_a_retry_with_a_step_that_fails_is_finished_by_the_next(tmp_path, agreeing_stores, which, part):
    a_step_that_fails(tmp_path, agreeing_stores, which, part)
