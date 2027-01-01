"""A kill and a power loss while the upgrade of b1's catalogue (B.5) makes the journal's directory: no store is
there yet, and the next start ends in the same stores as an upgrade that nothing ended. The kills after
that: `test_dist_upgrade_b1_kills.py`."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed.b1_stores import (
    LOSSES,
    MAKING,
    Installation,
    ends_as_without,
    killed,
    without_a_kill,  # noqa: F401 - fixture
)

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
