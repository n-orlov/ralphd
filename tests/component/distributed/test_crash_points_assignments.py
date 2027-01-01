"""A kill at each point of P.2.2 of the change that writes a registration, a reservation, an acceptance or a
verdict, and of one that writes no fact (PRD A.4, P.14).

The cases and what judges them are `crash_changes`'s.
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.crash_changes import KILLED_IN, KILLS, kill_at_each_point

pytestmark = pytest.mark.component


@pytest.mark.parametrize("kill", KILLS)
@pytest.mark.parametrize("name", KILLED_IN["test_crash_points_assignments"])
def test_a_kill_at_each_point_of_each_fact(tmp_path, name, kill) -> None:
    kill_at_each_point(tmp_path, name, kill)
