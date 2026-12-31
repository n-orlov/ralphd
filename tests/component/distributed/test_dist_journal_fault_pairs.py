"""Every pair of failures over the journal and the mark (``ralphd.testing.distfake.pairs``): an operation
of one use fails, then an operation of the next use of the same two files.

The uses are what a process does with them, and each begins as a start does (P.3), for a process whose
append or replacement failed does not go on (P.2.3): it reads both, cuts a torn tail, syncs the journal
and moves the mark. `start` ends there, `append` adds an entry, `commit` also counts it in the mark.
"""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from ralphd.dist.protocol import codec
from ralphd.dist.store import journal, mark
from ralphd.dist.store.mark import Mark, MarkRefused
from ralphd.testing.distfake.pairs import PairFilesystem, Use, World, run_pairs

pytestmark = pytest.mark.component

ROOT = "/nowhere"  # in memory
ID = "1" * 32


class Stores:
    def __init__(self, name: str) -> None:
        self.directories = (f"{ROOT}/{name}journal", f"{ROOT}/{name}marks")
        self.journal = journal.path_in(self.directories[0])
        self.mark = mark.path_in(self.directories[1])


OURS, OTHER = Stores(""), Stores("other-")


def facts(position: int) -> list[dict]:
    return [{"fact": "reserve", "run": f"run-{position}", "epoch": 1}]


def journalled(stores: Stores, entries: int):
    """The journal holds at least `entries` entries."""
    return lambda read: len(journal.scan(read(stores.journal) or b"").entries) >= entries


def committed(stores: Stores, entries: int):
    """The mark counts at least `entries` entries, and the journal holds what it counts."""

    def claim(read) -> bool:
        data = read(stores.mark)
        return data is not None and codec.decode(data)["entries"] >= entries and journalled(stores, entries)(read)

    return claim


def near(stores: Stores):
    """What P.3 starts on: the mark's entry is in the journal, and at most one past it."""

    def claim(read) -> bool:
        held = codec.decode(read(stores.mark))
        reading = journal.scan(read(stores.journal))
        past = len(reading.entries) - held["entries"]
        return 0 <= past <= 1 and reading.entries[held["entries"] - 1].digest == held["digest"]

    return claim


def make_stores(fs: PairFilesystem, stores: Stores) -> None:
    """The two directories, with the first entry and the mark on it, all durable."""
    for directory in stores.directories:
        fs.make_dir(directory)
    entry, line = journal.encode(1, None, 1, [], [journal.init_fact(ID, "0" * 32)])
    fd = fs.create(stores.journal)
    fs.write(fd, line)
    fs.fsync(fd)
    fs.close(fd)
    fs.fsync_dir(stores.directories[0])
    mark.replace(stores.mark, Mark(mark.READY, ID, 1, entry.digest), fs)
    fs.fsync_dir(ROOT)


def move(world: World, stores: Stores, entry: journal.Entry) -> None:
    mark.replace(stores.mark, Mark(mark.READY, ID, entry.position, entry.digest), world.fs)
    world.say(f"entry {entry.position} committed", committed(stores, entry.position), stores.mark, stores.journal)


def start(world: World, stores: Stores) -> journal.Reading:
    held = mark.read(stores.mark, world.fs)
    reading = journal.settle(stores.journal, journal.read(stores.journal, world.fs), held.entries, world.fs)
    world.fs.between(appends=False)
    move(world, stores, reading.entries[-1])
    return reading


def change(world: World, stores: Stores, commits: bool) -> None:
    """Append the entry that this process is about, once, and with `commits` count it in the mark."""
    reading = start(world, stores)
    target = world.of.setdefault(f"target of {stores.journal}", len(reading.entries) + 1)
    entry = reading.entries[-1]
    if len(reading.entries) < target:
        world.fs.between(appends=True)
        writer = journal.Writer(stores.journal, reading, world.fs)
        entry = writer.append(target, [], facts(target))
        writer.close()
        world.say(f"entry {target} journalled", journalled(stores, target), stores.journal)
    if commits:
        world.fs.between(appends=False)
        move(world, stores, entry)


def use(name: str, act) -> Use:
    async def attempt(world: World) -> None:
        world.of.pop(name, None)
        act(world)
        world.of[name] = True

    return Use(attempt, lambda world: world.of.get(name, False), appends=True)


USES = {
    "start": use("start", lambda world: start(world, OURS)),
    "append": use("append", lambda world: change(world, OURS, commits=False)),
    "commit": use("commit", lambda world: change(world, OURS, commits=True)),
}


def process(fs: PairFilesystem) -> SimpleNamespace:
    return SimpleNamespace(fs=fs)  # a process keeps nothing of either file between its attempts


async def make() -> World:
    fs = PairFilesystem(ROOT)
    for stores in (OURS, OTHER):
        make_stores(fs, stores)
    world = World(process(fs), fs, process, stops=(MarkRefused,))
    world.say("both are there", near(OURS), OURS.journal, OURS.mark)  # judged again after each power loss
    return world


async def another_run(world: World) -> None:
    change(world, OTHER, commits=True)
    assert world.fs.durable(OTHER.mark) == world.fs.data(OTHER.mark)


@pytest.mark.parametrize("then", USES)
@pytest.mark.parametrize("first", USES)
async def test_no_pair_of_failures_loses_what_the_journal_or_the_mark_said(first, then) -> None:
    assert await run_pairs(make, USES[first], USES[then], another_run) > 50


def unsynced(path: str, reading: journal.Reading, committed: int, fs) -> journal.Reading:
    """`journal.settle` without its two syncs."""
    if reading.bad is not None:
        fd = fs.open_append(path)
        fs.truncate(fd, reading.end)
        fs.close(fd)
    assert os.path.basename(path) == journal.NAME
    return journal.Reading(reading.entries, reading.end)


async def test_the_pairs_find_a_start_that_does_not_sync_the_journal(monkeypatch) -> None:
    monkeypatch.setattr(journal, "settle", unsynced)
    with pytest.raises(AssertionError):
        await run_pairs(make, USES["append"], USES["commit"], another_run)
