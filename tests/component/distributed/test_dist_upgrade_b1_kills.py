"""A kill and a power loss everywhere in the upgrade of b1's catalogue (B.5): the next start ends in the same
stores as an upgrade that nothing ended. Here the process alone is killed; with the power lost:
`test_dist_upgrade_b1_kills_power_lost.py` and `test_dist_upgrade_b1_kills_names_kept.py`. A second kill in the
rest of it is in `test_dist_upgrade_b1_rekills.py`.
`b1_stores` has the installation and the process that is killed."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.b1_stores import (
    KILLS,
    LOSSES,
    MAKING,
    STATEMENTS,
    STEPS,
    Installation,
    _steps,
    ends_as_without,
    killed,
    upgrade_in_process,
    without_a_kill,  # noqa: F401 - fixture
)
from tests.component.distributed.test_dist_init import Stepper

pytestmark = pytest.mark.component


@pytest.mark.parametrize("loss", LOSSES)
@pytest.mark.parametrize("where", MAKING)
def test_a_start_killed_as_it_makes_the_journals_directory_is_finished_by_the_next(
    tmp_path, capsys, without_a_kill, where, loss  # noqa: F811
):
    one = Installation(tmp_path / "one")
    held = one.files()
    killed(one, where, loss)
    left = {name: data for name, data in one.files().items() if name not in held}
    assert set(left) <= {"disk/.journal.tmp", "disk/journal"} and len(left) <= 1  # and no store
    assert {name: one.files()[name] for name in held} == held
    ends_as_without(one, capsys, without_a_kill)


def _ids(name: str) -> str:
    return f"{name}-{STEPS[int(name.split('-')[1]) - 1][0]}" if name.startswith(("after-", "before-")) else name


def test_the_steps_of_an_upgrade_are_those_that_are_killed(tmp_path, capsys):
    one = Installation(tmp_path / "one")
    fs = Stepper(one.disk)
    upgrade_in_process(one, fs)
    assert _steps(fs.steps) == STEPS
    one.stores()


def the_next_start_after_a_kill(tmp_path, capsys, without_a_kill, where, loss) -> None:  # noqa: F811
    one = Installation(tmp_path / "one")
    killed(one, where, loss)
    ends_as_without(one, capsys, without_a_kill)


WHERE = [*KILLS, *STATEMENTS]


@pytest.mark.parametrize("loss", ["killed"])
@pytest.mark.parametrize("where", WHERE, ids=_ids)
def test_the_next_start_after_a_kill_ends_as_an_upgrade_without_it(tmp_path, capsys, without_a_kill, where, loss):  # noqa: F811
    the_next_start_after_a_kill(tmp_path, capsys, without_a_kill, where, loss)


def test_every_loss_has_its_module():
    from tests.component.distributed import test_dist_upgrade_b1_kills_names_kept as names_kept
    from tests.component.distributed import test_dist_upgrade_b1_kills_power_lost as power_lost

    assert ["killed", power_lost.LOSS, names_kept.LOSS] == list(LOSSES)
