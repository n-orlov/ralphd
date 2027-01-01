"""`--init` (A.3), a kill and a power loss after each of its steps (`test_dist_init.py`, which has the steps):
the next `--init` ends as one without a kill. Where names are kept: `test_dist_init_kills_names_kept.py`.
"""

from __future__ import annotations

import pytest

from tests.component.distributed.test_dist_init import (
    KILLS,
    LOSSES,
    STEPS,
    World,
)

pytestmark = pytest.mark.component


def the_next_init_after_a_kill(tmp_path, k, before, loss) -> None:
    world = World(tmp_path)
    world.killed(k, before, loss)
    ids = world.ids()
    world.finished(world.again(), ids)


KILL_IDS = [f"{'before' if before else 'after'}-{k}-{STEPS[k - 1][0]}" for k, before in KILLS]
HERE = {name: LOSSES[name] for name in ("killed", "power-lost")}


@pytest.mark.parametrize("loss", HERE.values(), ids=HERE)
@pytest.mark.parametrize("k, before", KILLS, ids=KILL_IDS)
def test_the_next_init_after_a_kill_ends_as_one_without_it(tmp_path, k, before, loss):
    the_next_init_after_a_kill(tmp_path, k, before, loss)


def test_every_loss_has_its_module():
    from tests.component.distributed import test_dist_init_kills_names_kept as names_kept

    assert sorted([*HERE, *names_kept.HERE]) == sorted(LOSSES)
