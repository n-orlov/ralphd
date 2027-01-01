"""A second kill, and a power loss, everywhere in the rest of an upgrade of b1's catalogue (B.5) that a kill
left with its journal named and its position not stored: the next start ends in the same stores as an upgrade
that nothing ended. `b1_stores` has the installation and the process that is killed."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.b1_stores import (
    REST,
    Installation,
    _steps,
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


@pytest.mark.parametrize("loss", ["killed", "power-lost"])
@pytest.mark.parametrize("k", range(1, len(REST) + 1), ids=[f"{k}-{s[0]}" for k, s in enumerate(REST, 1)])
def test_a_second_kill_in_the_rest_of_the_upgrade_changes_nothing(
    tmp_path, capsys, without_a_kill, k, loss  # noqa: F811
):
    one = Installation(tmp_path / "one")
    killed(one, "ahead-of-the-position")
    killed(one, f"after-{k}", loss)
    ends_as_without(one, capsys, without_a_kill)
