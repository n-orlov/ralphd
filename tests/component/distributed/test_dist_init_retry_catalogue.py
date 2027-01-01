"""A retry of `--init` (A.3) over the catalogue's temporary and side files, interrupted a second time at each of its steps,
as `test_dist_init_retry.py` does over a mark alone."""

from __future__ import annotations

import pytest

from tests.component.distributed.test_dist_init_retry import (
    LEFT,
    LOSSES,
    SLICES,
    interrupted_at_each_step,
)

pytestmark = pytest.mark.component

WHICH = "the-catalogues-temporary-and-side-files"


@pytest.mark.parametrize("part", range(SLICES))
@pytest.mark.parametrize("loss", LOSSES.values(), ids=LOSSES)
@pytest.mark.parametrize("which", [WHICH])
def test_a_retry_that_is_interrupted_at_each_step_is_finished_by_the_next(tmp_path, which, loss, part):
    interrupted_at_each_step(tmp_path, LEFT[which], loss, part)
