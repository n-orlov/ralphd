"""Row 0 of the start table (P.3) on real files, through the controller's command: a mark that cannot be
read, is damaged or newer, and what is beside it, also over b1's drained catalogue. The table:
`test_startup_table.py`.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import sqlite3
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec
from ralphd.dist.store import journal, mark, startup
from ralphd.dist.store.mark import Mark
from ralphd.testing.distfake.faults import FaultingFilesystem
from tests.component.distributed.b1_stores import b1_catalogue
from tests.component.distributed.test_dist_init import (
    committed,
)
from tests.component.distributed.test_startup_table import (
    FORMS,
    JOURNAL,
    OTHER,
    TORN,
    OnFiles,
    append,
    catalogue_of_version,
    id_of,
    journal_bytes,
    mark_as,
    with_wal_and_shm,
)

pytestmark = pytest.mark.component


class Broken(FaultingFilesystem):
    """The operations on one file that `errors` names fail, each with its error, for as long as it does."""

    path = ""
    errors: dict[str, int] = {}

    def _try(self, step: str, path: str) -> None:
        super()._try(step, path)
        if path == self.path and step in self.errors:
            raise OSError(self.errors[step], f"no {step}", path)


# what of the mark fails; "not found" after the file was found, or once it is open, is no absence
FAILING = {
    "the-look": {"open_read": errno.ENOENT, "lstat": errno.EIO},
    "the-opening": {"open_read": errno.EIO},
    "the-opening-says-not-found": {"open_read": errno.ENOENT},
    "the-read": {"read_open": errno.EIO},
    "the-read-says-not-found": {"read_open": errno.ENOENT},
    "the-close": {"close": errno.EIO},
    "the-close-says-not-found": {"close": errno.ENOENT},
}


@pytest.mark.parametrize("errors", FAILING.values(), ids=FAILING)
def test_a_mark_that_cannot_be_read_refuses_every_form_until_the_error_has_gone(tmp_path, capsys, errors):
    controller = OnFiles(tmp_path)
    controller.world.init()
    append(controller.world, TORN)
    held = controller.files()
    fs = controller.fs = Broken()
    fs.path, fs.errors = controller.paths.mark, errors

    for form in FORMS:
        fs.tried.clear()
        reason, said = controller.refused(form, capsys)
        assert reason == "mark_unreadable", (form, said)
        assert controller.paths.mark in said
        assert {step for step, path in fs.tried if path == fs.path} >= set(errors), "the fault was not reached"
        assert controller.files() == held, form
    assert controller.init_refuses() == "mark_unreadable"
    assert controller.files() == held

    fs.errors = {}
    assert controller.run("start") == 0, capsys.readouterr().err
    assert controller.served == 1
    # an ordinary start: the torn tail is cut before anything acts, and the mark stays
    assert journal_bytes(controller.world) == held["journal/journal.jsonl"].removesuffix(TORN)
    assert controller.files()["marks/mark.json"] == held["marks/mark.json"]


def flipped(data: bytes, at: int) -> bytes:
    return data[:at] + bytes([data[at] ^ 1]) + data[at + 1:]


def of_record(data: bytes, **changes) -> bytes:
    return codec.canonical_dumps({**json.loads(data), **changes})


# what the mark's content becomes, and why that refuses
DAMAGED = {
    "empty": (lambda data: b"", "mark_unreadable"),
    "cut": (lambda data: data[: len(data) // 2], "mark_unreadable"),
    "cut-by-its-last-byte": (lambda data: data.rstrip(b"\n")[:-1], "mark_unreadable"),
    "a-flipped-brace": (lambda data: flipped(data, 0), "mark_unreadable"),
    "a-flipped-quote": (lambda data: flipped(data, data.index(b'"')), "mark_unreadable"),
    "a-flipped-byte-of-a-key": (lambda data: flipped(data, data.index(b"state")), "mark_unreadable"),
    "an-unknown-state": (lambda data: of_record(data, state="paused"), "mark_unreadable"),
    "a-newer-format": (lambda data: of_record(data, format=2), "mark_newer_schema"),
    "a-newer-format-with-more": (lambda data: of_record(data, format=2, more=1), "mark_newer_schema"),
}


@pytest.mark.parametrize("beside", ["finished-stores", "nothing", "no-journal-directory"])
@pytest.mark.parametrize("what", DAMAGED)
def test_a_damaged_or_newer_mark_refuses_every_form_and_stays(tmp_path, capsys, agreeing_stores, what, beside):
    damage, expected = DAMAGED[what]
    controller = OnFiles(tmp_path)
    controller.world.init()
    path = Path(controller.paths.mark)
    path.write_bytes(damage(path.read_bytes()))
    if beside == "nothing":
        os.unlink(controller.paths.journal)
        os.unlink(controller.paths.catalogue)
    elif beside == "no-journal-directory":
        shutil.rmtree(controller.root / "journal")
        agreeing_stores.damaged(controller.paths.catalogue)
    held = held_of(controller)

    for form in FORMS:
        reason, said = controller.refused(form, capsys)
        assert reason == expected, (form, said)
        assert str(path) in said
        assert held_of(controller) == held, form
    assert controller.init_refuses() == expected
    assert held_of(controller) == held
    assert controller.served == 0


def test_an_upgrade_is_continued_only_over_the_catalogue_that_it_migrated(tmp_path, capsys):
    controller = of_b1(tmp_path)
    assert controller.run("start") == 0, capsys.readouterr().err
    mark_as(controller.world, state=mark.UPGRADING, entries=0, digest=None)  # as ahead of the ready mark
    verdict = controller.decided()
    assert (verdict.row, verdict.action) == (2, startup.CONTINUE_UPGRADE)

    committed(controller.paths.catalogue, f"UPDATE catalogue_meta SET journal_id = '{OTHER}'")
    held = controller.files()
    for form in ("start", "recover"):
        assert controller.refused(form, capsys)[0] == "upgrade_unfinished"
        assert controller.files() == held, form
    assert controller.served == 1  # of the upgrade above


# the state of the mark and of what is beside it; the reading of each is a refusal or an action of its own
TEMPORARY_STATES = {
    "no-mark-and-nothing": lambda w: [os.unlink(p) for p in (w.paths.mark, w.paths.journal, w.paths.catalogue)],
    "no-mark-beside-stores": lambda w: os.unlink(w.paths.mark),
    "initialising": lambda w: mark_as(w, state=mark.INITIALISING, entries=0, digest=None, catalogue=id_of(w)),
    "upgrading-refused": lambda w: mark_as(w, state=mark.UPGRADING, entries=0, digest=None, journal=OTHER),
    "upgrading-continued": lambda w: [
        mark_as(w, state=mark.UPGRADING, entries=0, digest=None), catalogue_of_version(w, 2),
        os.unlink(w.paths.journal)],
    "ready": lambda w: None,
}


TEMPORARIES = {
    "half-written": lambda data: data[: len(data) // 2],
    "whole": lambda data: of_record(data, state=mark.READY, entries=7, digest="e" * 64),
}


LEFT_OVER = "marks/.mark.json.left.tmp"


@pytest.mark.parametrize("temporary", TEMPORARIES)
@pytest.mark.parametrize("state", TEMPORARY_STATES)
def test_a_temporary_file_of_the_mark_changes_nothing(tmp_path, capsys, agreeing_stores, state, temporary):
    made = OnFiles(tmp_path / "made")
    made.world.init()
    left = TEMPORARIES[temporary](Path(made.paths.mark).read_bytes())
    TEMPORARY_STATES[state](made.world)

    def over(name: str, with_it: bool) -> OnFiles:
        shutil.copytree(made.root, tmp_path / name)
        controller = OnFiles(tmp_path / name)
        if with_it:
            (controller.root / LEFT_OVER).write_bytes(left)
        return controller

    outcomes = []
    for with_it in (False, True):
        seen = []
        for form in ("start", "recover"):
            controller = over(f"{form}-{with_it}", with_it)
            verdict = controller.decided()
            capsys.readouterr()
            status = controller.run(form)
            said = capsys.readouterr().err.split(": ")[1:2]
            seen.append((verdict.row, verdict.action, verdict.reason, status, said, controller.served))
            if with_it:
                # a start that writes a mark removes what cut replacements of one left, as `--init` does
                if (state, form) == ("upgrading-continued", "start"):
                    assert not (controller.root / LEFT_OVER).exists()
                else:
                    assert (controller.root / LEFT_OVER).read_bytes() == left
        # `--init` as the module makes it, which the command does not call yet
        controller = over(f"init-{with_it}", with_it)
        try:
            controller.world.init()
            seen.append("made or kept")
        except startup.Refused as refused:
            seen.append(refused.reason)
        outcomes.append(seen)

    assert outcomes[0] == outcomes[1]


def of_b1(root: Path, *, journal_directory: bool = True) -> OnFiles:
    """b1's drained catalogue, and beside it the directories of the journal and of the mark, with nothing in
    them; or no directory of a journal, as b1 leaves the installation."""
    controller = OnFiles(root)
    b1_catalogue(controller.paths.catalogue)
    if not journal_directory:
        os.rmdir(controller.root / "journal")
    return controller


def upgrading_mark(controller: OnFiles) -> None:
    mark.replace(controller.paths.mark, Mark(mark.UPGRADING, JOURNAL))


def upgraded(controller: OnFiles) -> tuple[Mark, list]:
    """The mark and the journal of a finished upgrade, whose catalogue holds its last entry."""
    entries = journal.read(controller.paths.journal).entries
    found_mark = controller.world.mark()
    assert found_mark == Mark(mark.READY, found_mark.journal, 2, entries[1].digest)
    conn = sqlite3.connect(controller.paths.catalogue)
    assert conn.execute("SELECT schema_version, position, digest, journal_id FROM catalogue_meta").fetchone() == (
        3, 2, entries[1].digest, found_mark.journal)
    conn.close()
    return found_mark, [entries[1].statements, entries[1].facts]


def held_of(controller: OnFiles) -> tuple[dict[str, bytes], dict[str, list[str]]]:
    """Every file, and the whole listing of the journal's directory, where it is there, and of the mark's."""
    listed = {
        name: sorted(os.listdir(controller.root / name))
        for name in ("journal", "marks") if (controller.root / name).is_dir()
    }
    return controller.files(), listed


# a mark that is not there can fail only its look: what else fails needs the mark of an interrupted upgrade
OVER_B1 = [("no-mark", "the-look"), *(("an-upgrading-mark", what) for what in FAILING)]


@pytest.mark.parametrize("journal_directory", [True, False], ids=["", "no-journal-directory"])
@pytest.mark.parametrize("state, what", OVER_B1, ids=[f"{state}-{what}" for state, what in OVER_B1])
def test_a_mark_that_cannot_be_read_stops_the_upgrade_until_the_error_has_gone(
    tmp_path, capsys, state, what, journal_directory
):
    controller = of_b1(tmp_path, journal_directory=journal_directory)
    if state == "an-upgrading-mark":
        upgrading_mark(controller)
    with_wal_and_shm(controller.world)
    held = held_of(controller)
    assert any(name.endswith("-wal") for name in held[0]) and any(name.endswith("-shm") for name in held[0])
    fs = controller.fs = Broken()
    fs.path, fs.errors = controller.paths.mark, FAILING[what]

    reason, said = controller.refused("start", capsys)

    assert reason == "mark_unreadable" and "nothing was changed" in said, said
    assert {step for step, path in fs.tried if path == fs.path} >= set(fs.errors), "the fault was not reached"
    assert held_of(controller) == held
    assert controller.served == 0

    fs.errors = {}
    assert controller.run("start") == 0, capsys.readouterr().err  # a missing directory the upgrade makes
    assert controller.served == 1
    found_mark, _ = upgraded(controller)
    assert (found_mark.journal == JOURNAL) is (state == "an-upgrading-mark")


# the operations of the seam that change nothing
LOOKING = ("lstat", "open_read", "read_open", "read_range", "close", "list_dir")


@pytest.mark.parametrize("journal_directory", [True, False], ids=["", "no-journal-directory"])
@pytest.mark.parametrize("state", ["no-mark", "an-upgrading-mark"])
def test_whichever_look_or_read_ahead_of_the_upgrade_fails_everything_stays_as_found(
    tmp_path, capsys, state, journal_directory
):
    """Each look and each read ahead of the first change, and every one of the mark until the upgrade writes it,
    fails in a start of its own."""
    controller = of_b1(tmp_path, journal_directory=journal_directory)
    if state == "an-upgrading-mark":
        upgrading_mark(controller)
    with_wal_and_shm(controller.world)
    shutil.copytree(controller.root, tmp_path / "probe")
    probe = OnFiles(tmp_path / "probe")
    if not journal_directory:
        os.rmdir(probe.root / "journal")
    probe.fs = Broken()
    assert probe.run("start") == 0, capsys.readouterr().err
    tried = [(step, os.path.relpath(path, probe.root)) for step, path in probe.fs.tried]
    first_change = next(k for k, (step, _) in enumerate(tried) if step not in LOOKING)
    tried = tried[: tried.index(("create_temp", "marks/mark.json"))]
    assert {step for step, name in tried if name == "marks/mark.json"} == (
        {"open_read", "lstat"} if state == "no-mark" else {"open_read", "read_open", "close"})
    held = held_of(controller)

    for k, (step, name) in enumerate(tried):
        if k >= first_change and name != "marks/mark.json":
            continue
        fs = controller.fs = Broken()
        path = os.path.normpath(controller.root / name)
        fs.fail_once(step, path, tried[: k + 1].count((step, name)), errno.EIO)
        reason, said = controller.refused("start", capsys)
        assert fs.failed is not None, "the fault was not reached"
        assert held_of(controller) == held, (step, name, said)
        if path == controller.paths.mark:
            assert reason == "mark_unreadable" and "nothing was changed" in said, said
    assert controller.served == 0

    controller.fs = None
    assert controller.run("start") == 0, capsys.readouterr().err
    assert controller.served == 1
    upgraded(controller)


@pytest.mark.parametrize("journal_directory", [True, False], ids=["", "no-journal-directory"])
@pytest.mark.parametrize("what", DAMAGED)
def test_a_damaged_or_newer_mark_stops_the_upgrade_and_stays(tmp_path, capsys, what, journal_directory):
    damage, expected = DAMAGED[what]
    controller = of_b1(tmp_path, journal_directory=journal_directory)
    upgrading_mark(controller)
    path = Path(controller.paths.mark)
    path.write_bytes(damage(path.read_bytes()))
    with_wal_and_shm(controller.world)
    held = held_of(controller)

    reason, said = controller.refused("start", capsys)

    assert reason == expected and str(path) in said and "nothing was changed" in said, said
    assert held_of(controller) == held
    assert controller.served == 0


@pytest.mark.parametrize("temporary", TEMPORARIES)
def test_a_temporary_file_of_the_mark_beside_no_mark_does_not_hinder_the_upgrade(tmp_path, capsys, temporary):
    seen = []
    for name, with_it in (("without", False), ("with", True)):
        controller = of_b1(tmp_path / name)
        if with_it:
            record = codec.canonical_dumps({
                "format": 1, "state": mark.UPGRADING, "journal": JOURNAL, "entries": 0, "digest": None})
            (controller.root / LEFT_OVER).write_bytes(TEMPORARIES[temporary](record))
        assert controller.run("start") == 0, capsys.readouterr().err
        assert controller.served == 1
        _, everything = upgraded(controller)
        seen.append((everything, sorted(os.listdir(controller.root / "marks"))))
    assert seen[0] == seen[1] and seen[0][1] == ["mark.json"]
