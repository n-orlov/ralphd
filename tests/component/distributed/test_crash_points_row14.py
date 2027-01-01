"""A second kill at each step of the restart that finds one whole entry past the mark, which row 14 applies to
the catalogue (PRD A.4, P.3, P.14).

The cases and what judges them are `crash_changes`'s.
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.crash_changes import kill_in_the_restart, restart_id, restarts_of

pytestmark = pytest.mark.component


@pytest.mark.parametrize("case", restarts_of("test_crash_points_row14"), ids=restart_id)
def test_a_second_kill_in_the_restart_ends_in_normal_service(tmp_path, case) -> None:
    kill_in_the_restart(tmp_path, *case)
