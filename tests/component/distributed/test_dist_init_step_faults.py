"""The fault table of `--init` (A.3): each step of the seam failing (`test_dist_init.py`, which has the
steps), and the next `--init` finishes.
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake.crashes import LOST, Loss
from tests.component.distributed.test_dist_init import (
    FAILED,
    STEPS,
    World,
)

pytestmark = pytest.mark.component


AFTER = {"killed": None, "power-lost": LOST, "power-lost-names-kept": Loss(names=True)}


@pytest.mark.parametrize("loss", AFTER.values(), ids=AFTER)
@pytest.mark.parametrize("k", range(1, len(STEPS) + 1), ids=[f"{k}-{s[0]}" for k, s in enumerate(STEPS, 1)])
def test_a_step_that_fails_ends_the_init_and_the_next_finishes(tmp_path, k, loss):
    world = World(tmp_path)
    world.fs.begin()
    world.fs.broken = k
    with pytest.raises(FAILED):
        world.init()
    assert world.fs.steps[k - 1] == STEPS[k - 1]
    if loss is not None:
        world.fs.power_loss(loss)
    ids = world.ids()
    world.finished(world.again(), ids)
