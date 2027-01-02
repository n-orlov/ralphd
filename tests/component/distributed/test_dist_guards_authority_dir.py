"""The witnesses of ``epoch_floor`` and ``authority_outside_run``: assignments stored in the authority
directory of a real run root."""

from __future__ import annotations

import shutil

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import authority_dir, seam
from ralphd.testing.distfake import nominated
from tests.component.distributed.test_dist_authority_dir import assign, authority_of, frame

pytestmark = pytest.mark.component


def taken(authority, assigned: dict) -> bool:
    try:
        assign(authority, assigned)
    except authority_dir.Refused:
        return False
    return True


@pytest.mark.parametrize("variant", ["a_settled_epoch_after_a_later_one"])
def test_guard_epoch_floor(tmp_path, variant: str) -> None:
    authority = authority_of(tmp_path)
    assign(authority, frame(2))  # the controller reserved it, so epoch 1 is over

    with nominated.transition():
        accepted = taken(authority, frame(1, "late"))

    assert not accepted, "J1: an assignment of a settled epoch was accepted"
    assert seam.hits()["epoch_floor"] > 0


@pytest.mark.parametrize("variant", ["a_run_that_empties_its_directory"])
def test_guard_authority_outside_run(tmp_path, variant: str) -> None:
    authority = authority_of(tmp_path)
    run_dir = tmp_path / "runs" / "run-1"
    run_dir.mkdir()
    assign(authority, frame(2))
    shutil.rmtree(run_dir)  # what an engine may do to its run's directory

    with nominated.transition():
        accepted = taken(authority, frame(1, "late"))

    assert not accepted, "J1: what a run did to its own directory let a settled epoch be accepted"
    assert seam.hits()["authority_outside_run"] > 0
