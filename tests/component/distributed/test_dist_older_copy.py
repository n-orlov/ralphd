"""An older copy of the catalogue that is one entry behind, beside the ordinary crash at the same entry
(PRD A.4, P.3 row 14).

Each copy is made by the product's `backup` verb, which is held once the file is copied and before its
finishing transition. A controller in a process of its own then makes the history of one case and is killed.
Either the copy is put in the catalogue's place, or the kill came between the mark and the catalogue commit
of the journal's last entry, and what it left is started as it is.
"""

from __future__ import annotations

import asyncio
import shutil
import sqlite3
import threading
from collections.abc import Awaitable, Callable
from contextlib import closing
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol.clock import SystemClock
from ralphd.dist.store import backup, journal, mark
from ralphd.testing.distfake import crashes
from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake.crashes import KILL
from tests.component.distributed.crash_changes import (
    RUN,
    World,
    finished_short,
    register,
    world,
)
from tests.component.distributed.killed_controllers import Stores, die_here, killed, patched
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

COPY, BACKUP = "copy.db", "r-backup"
OLDER, ORDINARY = "an-older-copy", "the-ordinary-crash"


def _rows(catalogue: Path, sql: str) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(f"file:{catalogue}?mode=ro", uri=True)) as conn:
        return conn.execute(sql).fetchall()


def _number(catalogue: Path, what: str) -> int:
    [(number,)] = _rows(catalogue, f"SELECT {what}")
    return number


def _generation(catalogue: Path) -> int:
    return _number(catalogue, "generation FROM catalogue_meta")


def _content(catalogue: Path) -> tuple[int, dict[str, list[tuple[Any, ...]]]]:
    """The generation, and every row of every table without it."""
    with closing(sqlite3.connect(f"file:{catalogue}?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")  # one state of the catalogue
        rows = {}
        for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
            columns = [one[1] for one in conn.execute(f'PRAGMA table_info("{table}")')]
            if table == "catalogue_meta":
                columns.remove("generation")
            listed = ", ".join(f'"{column}"' for column in columns)
            rows[table] = sorted(conn.execute(f'SELECT {listed} FROM "{table}"').fetchall(), key=repr)
        [(generation,)] = conn.execute("SELECT generation FROM catalogue_meta").fetchall()
        return generation, rows


def _entries(stores: Stores) -> int:
    return len(journal.read(str(stores.journal)).entries)


# --- what happens between the copy and the end of the backup -----------------------------------------------


async def _registered(made: World) -> None:
    await register(made)


async def _nothing(made: World, _: None) -> None:
    pass


async def _refusal(made: World, _: None) -> None:
    """A refused read: its audit row is the counted-refusal writer's, which makes no entry."""
    before = _entries(made.stores), _number(made.stores.catalogue, "COUNT(*) FROM audit_log")
    answer = await made.admin.handle(socket_line.line({"verb": "nodes", "no-such-argument": 1}))
    assert not answer["ok"], answer
    after = _entries(made.stores), _number(made.stores.catalogue, "COUNT(*) FROM audit_log")
    assert after == (before[0], before[1] + 1)


class _Behind(SystemClock):
    """The system's clock with its time of day `behind` by some seconds."""

    def __init__(self, behind: float) -> None:
        self.behind = behind

    def time(self) -> float:
        return super().time() - self.behind


async def _linked_and_set_back(made: World) -> None:
    """The node had its last contact, the controller's time of day went back by an hour, and the node has
    a link since then."""
    await register(made)
    await made.machine.link()
    made.controller.clock = _Behind(3600)
    await made.machine.link()


async def _earlier_contact(made: World, _: None) -> None:
    """A heartbeat half an hour later. This contact is committed, but the one that the catalogue holds is
    still later and stays: all that moves is the generation."""
    entries, before = _entries(made.stores), _content(made.stores.root / COPY)
    assert _content(made.stores.catalogue) == before
    made.controller.clock.behind = 1800
    await made.machine.beat()
    generation, rest = before
    await wait_for_event_async(
        lambda: _generation(made.stores.catalogue) != generation or None, what="the commit of the contact"
    )
    assert _content(made.stores.catalogue) == (generation + 1, rest)
    assert _entries(made.stores) == entries


async def _two_to_come(made: World) -> dict[str, Any]:
    return await finished_short(made, final=2)


async def _event(made: World, assigned: dict[str, Any], seq: int) -> None:
    ids = {name: assigned[name] for name in ("run", "epoch", "assignment")}
    await made.machine.say("events", **ids, events=[{"seq": seq, "content": {"n": seq}}])
    while (await made.machine.hear("event_ack"))["position"] != seq:
        pass


async def _events_to_the_verdict(made: World, assigned: dict[str, Any]) -> None:
    entries = _entries(made.stores)
    await _event(made, assigned, 1)
    assert _entries(made.stores) == entries  # the first event is not counted
    await _event(made, assigned, 2)  # it brings the verdict


class Case(NamedTuple):
    setup: Callable[[World], Awaitable[Any]]
    between: Callable[[World, Any], Awaitable[None]]
    finishes: bool = True  # whether the backup finishes: its finishing transition is then the last entry
    refused: bool = False  # whether the copy, put back, is refused
    contacts: bool = False  # whether the contacts with a linked node are committed, as they are in service
    moved: int = 1  # the generations from the copy to what the last entry leaves


CASES = {
    "nothing-in-between": Case(_registered, _nothing),
    "an-uncounted-refusal": Case(_registered, _refusal, refused=True, moved=2),
    "an-uncounted-event-and-the-verdict": Case(
        _two_to_come, _events_to_the_verdict, finishes=False, refused=True, moved=2
    ),
    "an-uncounted-change-of-the-generation": Case(
        _linked_and_set_back, _earlier_contact, contacts=True, moved=2
    ),
}


# --- the processes --------------------------------------------------------------------------------------


def backing_up(root: str, name: str, ending: str) -> None:
    """The doomed controller of one case: it takes a backup of the stores under `root`, holds it once the
    file is there, makes the case's history and is killed: before the catalogue commit of the last entry
    (`ORDINARY`), or after it (`OLDER`)."""
    stores = Stores(Path(root), made=True)
    fs = stores.filesystem()
    case = CASES[name]
    copied, release = threading.Event(), threading.Event()

    def held(real, *args, **given):
        path = real(*args, **given)
        copied.set()
        assert release.wait(wait_bound())
        return path

    def arm() -> None:
        if ending == ORDINARY:
            fs.arm(crashes.MARKED, None, end=KILL)

    patched(backup, "backup", held)

    async def serve(controller, ledger) -> None:
        async with world(controller, ledger, stores, record_contacts=case.contacts, record=lambda line: None) as made:
            kept = await case.setup(made)
            copy = str(stores.root / COPY)
            asked = asyncio.ensure_future(made.ask("backup", BACKUP, path=copy))
            try:
                await wait_for_event_async(lambda: copied.is_set() or None, what="the backup held after its copy")
                if not case.finishes:  # the case's own last change is the last entry
                    arm()
                await case.between(made, kept)
                if case.finishes:
                    arm()
                    release.set()
                    await asked
                if ending == OLDER:
                    die_here()
                await wait_for_event_async(lambda: None, what="the armed kill, which ends this process")
            finally:
                release.set()  # a history that fails is then said at once

    stores.start(serve, fs=fs)


def _put_back(stores: Stores) -> None:
    for suffix in ("", "-wal", "-shm"):
        Path(f"{stores.catalogue}{suffix}").unlink(missing_ok=True)
    shutil.copy(stores.root / COPY, stores.catalogue)


def _files(stores: Stores) -> dict[str, bytes]:
    """Every file of the catalogue's, the journal's and the mark's directories, but for a1's lock files."""
    return {
        str(path.relative_to(stores.root)): path.read_bytes()
        for directory in (stores.catalogue.parent, stores.disk)
        for path in directory.rglob("*")
        if path.is_file() and path.suffix != ".lock"
    }


@pytest.mark.parametrize("ending", [OLDER, ORDINARY])
@pytest.mark.parametrize("name", list(CASES))
def test_a_catalogue_one_entry_behind(tmp_path, capsys, agreeing_stores, name: str, ending: str) -> None:
    case = CASES[name]
    stores = Stores(tmp_path, node_auth="none")

    killed(backing_up, tmp_path, name, ending)
    agreeing_stores.older(str(stores.root / COPY))  # it was made before the journal's later entries

    entries = journal.read(str(stores.journal)).entries
    last = entries[-1]
    if case.finishes:
        assert [BACKUP] == [
            one.params[-1] for one in last.statements if one.sql.startswith("UPDATE request_bindings")
        ]
    else:
        assert [fact["run"] for fact in last.facts if fact["fact"] == "verdict"] == [RUN]
    [generation] = [
        one.params[0] for one in last.statements if one.sql.startswith("UPDATE catalogue_meta SET generation")
    ]
    # what the history made of the generation, from the copy to the last entry
    assert generation - _generation(stores.root / COPY) == case.moved
    assert mark.read(str(stores.mark)).entries == len(entries)
    if ending == OLDER:
        assert _number(stores.catalogue, "position FROM catalogue_meta") == len(entries)
        _put_back(stores)
    assert _number(stores.catalogue, "position FROM catalogue_meta") == len(entries) - 1

    capsys.readouterr()
    if ending == OLDER and case.refused:
        agreeing_stores.damaged(str(stores.catalogue))
        found = _files(stores)

        assert stores.start() == 1

        said = capsys.readouterr().err
        assert "controller: catalogue_old: " in said, said
        assert f"is at position {len(entries) - 1} and the journal ends at {len(entries)}" in said, said
        assert "the last entry does not apply to it" in said, said
        assert _files(stores) == found
        return

    started: list[tuple[int, int]] = []

    async def serve(controller, ledger) -> None:
        started.append(ledger.read(
            lambda view: view.one("SELECT position, generation FROM catalogue_meta")
        ))

    assert stores.start(serve) == 0, capsys.readouterr().err
    [(position, found_generation)] = started
    # where the backup never finished, the start itself then records that, which is one entry more
    more = 0 if case.finishes else 1
    assert (position, found_generation) == (len(entries) + more, generation + more)
