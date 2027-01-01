"""A second kill, and a power loss, everywhere in the rest of an upgrade of b1's catalogue (B.5) that a kill
left with its journal named and its position not stored: the next start ends in the same stores as an upgrade
that nothing ended. That first kill is made once for a module, and each case goes on from its own copy of what
it left. `b1_stores` has the installation and the process that is killed. The steps are dealt to
this module, `test_dist_upgrade_b1_rekills_1.py` and `test_dist_upgrade_b1_rekills_2.py`."""

from __future__ import annotations

import sys

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.b1_stores import (
    REST,
    Installation,
    _steps,
    ahead_of_the_position,  # noqa: F401 - fixture
    copy_of,
    ends_as_without,
    killed,
    upgrade_in_process,
    without_a_kill,  # noqa: F401 - fixture
)
from tests.component.distributed.test_dist_init import Stepper

pytestmark = pytest.mark.component


def test_the_steps_of_the_rest_of_an_upgrade_are_those_that_are_killed(tmp_path, capsys):
    one = Installation(tmp_path / "one")
    killed(one, "ahead-of-the-position")
    fs = Stepper(one.disk)
    upgrade_in_process(one, fs)
    assert _steps(fs.steps) == REST
    one.stores()


SLICES = 3  # the steps are dealt into this many modules


def of_slice(part: int) -> pytest.MarkDecorator:
    """The steps of the rest that the `part`-th module kills at."""
    ks = range(1, len(REST) + 1)[part::SLICES]
    return pytest.mark.parametrize("k", ks, ids=[f"{k}-{REST[k - 1][0]}" for k in ks])


def a_second_kill(tmp_path, capsys, without_a_kill, ahead_of_the_position, k, loss) -> None:  # noqa: F811
    one = copy_of(ahead_of_the_position, tmp_path / "one")
    killed(one, f"after-{k}", loss)
    ends_as_without(one, capsys, without_a_kill)


@pytest.mark.parametrize("loss", ["killed", "power-lost"])
@of_slice(0)
def test_a_second_kill_in_the_rest_of_the_upgrade_changes_nothing(
    tmp_path, capsys, without_a_kill, ahead_of_the_position, k, loss  # noqa: F811
):
    a_second_kill(tmp_path, capsys, without_a_kill, ahead_of_the_position, k, loss)


def test_every_step_of_the_rest_is_killed_at_in_one_module():
    from tests.component.distributed import test_dist_upgrade_b1_rekills_1 as second
    from tests.component.distributed import test_dist_upgrade_b1_rekills_2 as third

    found = []
    for module in (sys.modules[__name__], second, third):
        [mark] = [
            one for one in module.test_a_second_kill_in_the_rest_of_the_upgrade_changes_nothing.pytestmark
            if one.args[0] == "k"]
        found += mark.args[1]
    assert sorted(found) == list(range(1, len(REST) + 1))
