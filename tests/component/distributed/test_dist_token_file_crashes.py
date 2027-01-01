"""A token file that holds a void token (PRD P.2.5, F.3) is replaced, also through a second kill and a kill at
any step of replacing it. The controllers are those of `test_dist_token_crashes.py`.
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()


from tests.component.distributed.killed_controllers import killed
from tests.component.distributed.test_dist_admin import short  # noqa: F401 - fixture
from tests.component.distributed.test_dist_token_crashes import (
    FORMS,
    _again,
    _assert_replaced,
    _authenticates,
    _look,
    _set_up,
    _void_of,
    doomed_publisher,
    doomed_replacing,
)

pytestmark = pytest.mark.component


# who applies the entry that the killed run left: the run that replaces the file, or a start before it. (Before
# a first start's own next run there is no such case: any other run that applies it sets the mark or replaces
# the file.)
REPLACED = [("start", "the_next_run"), ("recovery", "the_next_run"), ("recovery", "a_start_before_it")]


@pytest.mark.parametrize("form, applied_by", REPLACED)
def test_a_file_whose_token_was_left_void_is_replaced(short, form: str, applied_by: str) -> None:  # noqa: F811
    stores, file = _set_up(short, form)
    killed(doomed_publisher, short, form, "committed")
    held, void = file.read_bytes(), _void_of(file)
    if applied_by == "a_start_before_it":
        assert stores.start() == 0
        assert file.read_bytes() == held

    assert _again(stores, form) == 0

    assert file.read_bytes() != held
    _look(stores, lambda ledger: _assert_never_authenticates(ledger, held))
    _assert_replaced(stores, form, [void])


def _assert_never_authenticates(ledger, held: bytes) -> None:
    assert not _authenticates(ledger, held.decode().removesuffix("\n"))


@pytest.mark.parametrize("second", ["published", "committed"])
@pytest.mark.parametrize("form", FORMS)
def test_a_second_kill_while_a_file_is_replaced_loses_nothing(short, form: str, second: str) -> None:  # noqa: F811
    stores, file = _set_up(short, form)
    killed(doomed_publisher, short, form, "committed")
    void = [_void_of(file)]

    killed(doomed_publisher, short, form, second)

    published = file.read_bytes()
    assert _void_of(file) != void[0]
    if second == "committed":
        void.append(_void_of(file))
    assert _again(stores, form) == 0
    assert (file.read_bytes() == published) is (second == "published")
    _assert_replaced(stores, form, void)


@pytest.mark.parametrize("moment", ["before", "after"])
@pytest.mark.parametrize("step", ["create_temp", "write", "fsync", "rename", "fsync_dir"])
def test_a_kill_at_any_step_of_replacing_a_file_leaves_one_to_replace_or_adopt(
    short, step: str, moment: str  # noqa: F811
) -> None:
    # the two forms by turns: they publish by the same function
    form = "start" if moment == "before" else "recovery"
    stores, file = _set_up(short, form)
    killed(doomed_publisher, short, form, "committed")
    held, void = file.read_bytes(), _void_of(file)

    killed(doomed_replacing, short, form, step, moment)

    replaced = (step, moment) in (("rename", "after"), ("fsync_dir", "before"), ("fsync_dir", "after"))
    assert (file.read_bytes() != held) is replaced
    assert _again(stores, form) == 0
    _assert_replaced(stores, form, [void])
