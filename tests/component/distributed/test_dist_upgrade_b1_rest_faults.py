"""The fault table of the rest of an upgrade of b1's catalogue (B.5), which a kill left with its journal
named and its position not stored: each step failing, and the next start finishes. The steps of a whole
upgrade: `test_dist_upgrade_b1_faults.py`.
"""

from __future__ import annotations

import errno

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.store import from_b1, reading, startup
from tests.component.distributed.b1_stores import (
    LOSSES,
    REST,
    _steps,
    ahead_of_the_position,  # noqa: F401 - fixture
    copy_of,
    ends_as_without,
    without_a_kill,  # noqa: F401 - fixture
)
from tests.component.distributed.test_dist_init import MIGRATIONS, Stepper
from tests.component.distributed.test_dist_upgrade_b1_faults import (
    FAILED,
)

pytestmark = pytest.mark.component


@pytest.mark.parametrize("loss", ["killed", "power-lost"])
@pytest.mark.parametrize("k", range(1, len(REST) + 1), ids=[f"{k}-{s[0]}" for k, s in enumerate(REST, 1)])
def test_a_step_of_the_rest_that_fails_ends_it_and_the_next_start_finishes(
    tmp_path, capsys, without_a_kill, ahead_of_the_position, k, loss  # noqa: F811
):
    one = copy_of(ahead_of_the_position, tmp_path / "one")
    fs = Stepper(one.disk)
    found = reading.read(one.paths, init=False, migrations=MIGRATIONS, fs=fs)
    fs.begin()
    fs.broken = k
    # a file that is open says "not found" as a failure, never as an absence
    if REST[k - 1][0] in ("read_range", "fsync", "close"):
        fs.broken_with = errno.ENOENT
    with pytest.raises(FAILED):
        from_b1.continue_upgrade(found, migrations=MIGRATIONS, now=lambda: 7, fs=fs)
    assert _steps(fs.steps)[k - 1] == REST[k - 1]
    assert one.served == 0
    if LOSSES[loss] is not None:
        fs.power_loss(LOSSES[loss])
    ends_as_without(one, capsys, without_a_kill)


@pytest.mark.parametrize("code", [errno.EIO, errno.EACCES])
def test_a_catalogue_that_cannot_be_copied_to_compare_refuses_the_rest(
    tmp_path, capsys, ahead_of_the_position, code  # noqa: F811
):
    one = copy_of(ahead_of_the_position, tmp_path / "one")
    fs = Stepper(one.disk)
    found = reading.read(one.paths, init=False, migrations=MIGRATIONS, fs=fs)
    held = one.files()

    class Unreadable(Stepper):
        def open_read(self, path):
            if path == one.paths.catalogue:
                raise OSError(code, "no open", path)
            return super().open_read(path)

    with pytest.raises(startup.Refused) as refused:
        from_b1.continue_upgrade(found, migrations=MIGRATIONS, now=lambda: 7, fs=Unreadable(one.disk))
    assert refused.value.reason == "upgrade_unfinished"
    assert one.files() == held
    one.started(capsys)
