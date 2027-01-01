"""The witnesses of ``classify_before_write`` and ``unreadable_mark_refuses``: the controller's command over
stores on real files, as `test_startup_table.py` makes them."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.testing.distfake import nominated
from tests.component.distributed.test_startup_table import TORN, OnFiles, append

pytestmark = pytest.mark.component


@pytest.mark.parametrize("variant", ["a_torn_tail_beside_a_missing_catalogue"])
def test_guard_classify_before_write(tmp_path, capsys, agreeing_stores, variant: str) -> None:
    """Refusal: a start that refuses cuts no torn tail and writes nothing else."""
    controller = OnFiles(tmp_path)
    controller.world.init()
    append(controller.world, TORN)
    os.unlink(controller.paths.catalogue)
    agreeing_stores.damaged(controller.paths.catalogue)
    held = controller.files()

    with nominated.transition():
        reason, _ = controller.refused("start", capsys)

    assert (reason, controller.files() == held) == ("catalogue_missing", True), (
        "refusal: a start refused catalogue_missing changed what it found"
    )


@pytest.mark.parametrize("variant", ["init_beside_a_damaged_mark"])
def test_guard_unreadable_mark_refuses(tmp_path, capsys, variant: str) -> None:
    """Refusal: a damaged mark with no store beside it is not the nothing that `--init` makes stores over."""
    controller = OnFiles(tmp_path)
    Path(controller.paths.mark).write_bytes(b"{")
    held = controller.files()

    capsys.readouterr()
    with nominated.transition():
        status = controller.run("init")
    said = capsys.readouterr().err

    assert (status, "controller: mark_unreadable: " in said, controller.files() == held) == (1, True, True), (
        "refusal: a damaged mark was taken for no mark, not refused mark_unreadable"
    )
