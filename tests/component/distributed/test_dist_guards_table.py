"""The witnesses of the start table's guards: the controller's command over stores on real files, as
`test_startup_table.py` and, for those that the journal's writer has a part in,
`test_dist_journalled_command.py` make them."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.testing.distfake import nominated
from tests.component.distributed.test_dist_journalled_command import Stores, made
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


def does_not_fit(one: Stores) -> None:
    """A catalogue one entry behind, with an audit number that the entry gives its own row."""
    before = one.kept()
    one.ran("recover")
    one.put_back(before, one.catalogue)
    conn = sqlite3.connect(one.catalogue)
    with conn:
        conn.execute(
            "INSERT INTO audit_log (number, at, principal, interface, action, outcome, count)"
            " SELECT MAX(number) + 1, MAX(at), 'offline', 'offline', 'new_admin_token', 'accepted', 1 FROM audit_log"
        )
    conn.close()


@pytest.mark.parametrize("variant", ["a_kill_ahead_of_the_mark"])
def test_guard_crash_never_refuses(tmp_path, capsys, agreeing_stores, variant: str) -> None:
    """Refusal: the entry that a kill left ahead of the mark and of the catalogue needs no help."""
    one = made(tmp_path)
    before = one.kept()
    one.ran("recover")
    one.put_back(before, one.catalogue, one.mark)
    assert (one.entries(), one.counted(), one.position()) == (3, 2, 2)
    agreeing_stores.crashed(str(one.catalogue))

    with nominated.transition():
        status, said = one.run("start", capsys)

    assert (status, "controller: mark_behind: " in said) == (0, False), (
        "refusal: a start refused mark_behind after what a kill leaves"
    )
    assert one.all_three() == (3, 3, 3)


@pytest.mark.parametrize("variant", ["a_catalogue_the_last_entry_does_not_fit"])
def test_guard_predecessor_fits(tmp_path, capsys, agreeing_stores, variant: str) -> None:
    """Refusal: a catalogue that is not the entry's predecessor is refused and unchanged, never patched."""
    one = made(tmp_path)
    does_not_fit(one)
    agreeing_stores.damaged(str(one.catalogue))
    held = one.files()

    with nominated.transition():
        status, said = one.run("start", capsys)

    assert (status, said.split(": ")[1], one.files() == held) == (1, "catalogue_old", True), (
        "refusal: a catalogue that the last entry does not fit was not refused catalogue_old"
    )


@pytest.mark.parametrize("variant", ["a_rolled_back_journal"])
def test_guard_offline_same_table(tmp_path, capsys, agreeing_stores, variant: str) -> None:
    """Refusal: the offline tool writes nothing over stores that a start refuses."""
    one = made(tmp_path)
    before = one.kept()
    one.ran("recover")
    one.put_back(before, one.journal)  # the mark and the catalogue count an entry that it lacks
    agreeing_stores.damaged(str(one.catalogue))
    held = one.files()

    with nominated.transition():
        status, said = one.run("recover", capsys)

    assert (status, "controller: journal_rolled_back: " in said, one.files() == held) == (1, True, True), (
        "refusal: the offline tool did not refuse journal_rolled_back"
    )
    assert not os.path.lexists(one.state / "token-2")
