"""`--init` (A.3), `store/initialise.py`, on real files: the order of its steps, a kill and a power loss
after each, each step made to fail, and what it refuses.

A retry that is itself interrupted: `test_dist_init_retry.py`. `--init` takes the migrations of a
catalogue with a position (`MIGRATIONS`) as an argument: the product's default does not have them yet.
"""

from __future__ import annotations

import contextlib
import errno
import os
import signal
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from ralphd.dist.protocol.durable import UnreadableRecord
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import initialise, journal, mark, reading, startup
from ralphd.dist.store.catalogue import Migration
from ralphd.dist.store.mark import Mark
from ralphd.testing.distfake.crashes import LOST, CrashFilesystem, Killed, Loss, Point
from tests.event_wait import scaled

MIGRATIONS = store.JOURNALLED
FILES = {"marks": "mark.json", "journal": "journal.jsonl", "state": "catalogue.db"}
# what a step of `--init` may raise where it fails
FAILED = (OSError, UnreadableRecord, startup.Refused, sqlite3.Error, store.MigrationFailed, store.CatalogueUnsupported)


class Stepper(CrashFilesystem):
    """A process that counts the operations of the seam: it ends before or after the `k`-th, or that one
    fails; and every sync of a directory in `unsyncable` fails."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.steps: list[tuple[str, str]] = []
        self.die: tuple[int, bool, Loss | None] | None = None  # which step, before it, with what loss
        self.broken: int | None = None  # the step that fails, and with what
        self.broken_with = errno.EIO
        self.unsyncable: str | None = None

    def begin(self) -> None:
        """A new process over what is there, with no step counted and nothing armed."""
        self.restart()
        self.steps, self.die, self.broken, self.unsyncable = [], None, None, None
        self.broken_with = errno.EIO
        self.tried.clear()

    def _at(self, step: str, path: str, before: bool) -> None:
        if before:
            self.steps.append((step, _named(os.path.relpath(path, self.root))))
        count = len(self.steps)
        if self.die is not None and self.die[:2] == (count, before):
            _, _, loss = self.die
            self.die = None
            self.arm(Point(f"{'before' if before else 'after'} step {count}, {step}"), loss)
            self._passed()
        if before and step == "fsync_dir" and path == self.unsyncable:
            raise OSError(errno.EIO, f"no {step}", path)
        if count == self.broken and before is (step != "close"):  # a close that fails has closed it
            raise OSError(self.broken_with, f"no {step}", path)


def _named(path: str) -> str:
    """The path with the random id of a temporary name left out."""
    head, _, tail = path.partition("-init.")
    return f"{head}-init.<id>.tmp{tail.partition('.tmp')[2]}" if tail else path


class World:
    """The three directories of a controller's stores, on a disk that can lose power."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        for directory in FILES:
            (self.root / directory).mkdir(exist_ok=True)
        self.paths = startup.Paths(*(str(self.root / name / FILES[name]) for name in FILES))
        self.fs = Stepper(self.root)

    def init(self, **given) -> str:
        return initialise.init(self.paths, migrations=MIGRATIONS, now=lambda: 7, fs=self.fs, **given)

    def killed(self, k: int, before: bool = False, loss: Loss | None = None) -> None:
        """`--init` in a process that ends at step `k`."""
        self.fs.begin()
        self.fs.die = (k, before, loss)
        with pytest.raises(Killed):
            self.init()

    def again(self) -> str:
        """The next `--init`, by a new process."""
        self.fs.begin()
        return self.init()

    def mark(self) -> Mark | None:
        return mark.read(self.paths.mark)

    def ids(self) -> tuple[str, str] | None:
        """The two ids that the mark holds now: of a ready one, the journal's and that of its `init`."""
        found = self.mark()
        if found is None:
            return None
        if found.catalogue is not None:
            return found.journal, found.catalogue
        return found.journal, journal.read(self.paths.journal).entries[0].facts[0]["catalogue"]

    def files(self) -> dict[str, bytes]:
        return {str(p.relative_to(self.root)): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def finished(self, answer: str, ids: tuple[str, str] | None = None) -> None:
        """The stores are as after a `--init` without a fault, and hold the ids `ids`."""
        found = reading.read(self.paths, init=True, migrations=MIGRATIONS)
        entry, = found.journal.entries
        assert found.journal.bad is None
        assert found.mark == Mark(mark.READY, found.mark.journal, 1, entry.digest)
        assert entry.facts == (journal.init_fact(found.mark.journal, answer),)
        catalogue = found.catalogue
        assert (catalogue.reason, catalogue.catalogue_id, catalogue.initial) == (None, answer, True)
        assert (catalogue.position, catalogue.digest, catalogue.schema_version) == (1, entry.digest, 3)
        assert sorted(self.files()) == sorted(f"{directory}/{name}" for directory, name in FILES.items())
        assert ids is None or ids == (found.mark.journal, answer)


def replacing_the_mark() -> list[tuple[str, str]]:
    """The steps of a write of the ``initialising`` or ``ready`` mark."""
    steps = ("create_temp", "write", "fsync", "close", "rename")
    return [*((step, "marks/mark.json") for step in steps), ("fsync_dir", "marks")]


JOURNAL_TEMP = "journal/.journal-init.<id>.tmp"
CATALOGUE_TEMP = "state/.catalogue-init.<id>.tmp"
# the steps of a first `--init` over nothing, in A.3's order
STEPS: list[tuple[str, str]] = [
    ("open_read", "marks/mark.json"), ("lstat", "marks/mark.json"),
    ("open_read", "journal/journal.jsonl"), ("lstat", "journal/journal.jsonl"),
    ("lstat", "state/catalogue.db"), ("lstat", "state/catalogue.db"), ("lstat", "state/catalogue.db-wal"),
    ("list_dir", "marks"), *replacing_the_mark(),
    *((step, JOURNAL_TEMP) for step in ("create", "write", "fsync", "close")),
    ("rename_new", "journal/journal.jsonl"), ("fsync_dir", "journal"),
    ("create", CATALOGUE_TEMP), ("close", CATALOGUE_TEMP), ("lstat", f"{CATALOGUE_TEMP}-wal"),
    *((step, CATALOGUE_TEMP) for step in ("open_append", "fsync", "close")),
    ("rename_new", "state/catalogue.db"), ("fsync_dir", "state"),
    *replacing_the_mark(),
]
NAMING = [k for k, (step, _) in enumerate(STEPS, 1) if step in ("rename", "rename_new", "fsync_dir")]


def test_the_steps_of_an_init_are_the_mark_the_journal_the_catalogue_and_the_mark(tmp_path):
    world = World(tmp_path)
    world.fs.begin()
    answer = world.init()
    assert world.fs.steps == STEPS
    world.finished(answer)


LOSSES = {
    "killed": None,
    "power-lost": LOST,
    "power-lost-names-kept": Loss(names=True),
    "power-lost-torn": Loss("torn", names=True),
}
# the looks that find nothing: there is no "after" an operation that raised
LOOKS = [k for k, (step, path) in enumerate(STEPS, 1) if step == "lstat" or step == "open_read"]
# after every other step, before each look, and also before each rename and each directory sync
KILLS = [(k, False) for k in range(1, len(STEPS) + 1) if k not in LOOKS] + [(k, True) for k in LOOKS + NAMING]


@pytest.mark.parametrize("loss", LOSSES.values(), ids=LOSSES)
@pytest.mark.parametrize(
    "k, before", KILLS, ids=[f"{'before' if before else 'after'}-{k}-{STEPS[k - 1][0]}" for k, before in KILLS])
def test_the_next_init_after_a_kill_ends_as_one_without_it(tmp_path, k, before, loss):
    world = World(tmp_path)
    world.killed(k, before, loss)
    ids = world.ids()
    world.finished(world.again(), ids)


# --- between the statements of the catalogue, which the seam does not see ----------------------------

# the statement of the child's connection before which it is killed, and the how-manieth of those
CATALOGUE_POINTS = {
    "after-the-metadata": ("BEGIN IMMEDIATE", 3),  # the first of the three is the write probe's
    "after-migration-1": ("BEGIN IMMEDIATE", 4),
    "after-migration-2": ("BEGIN IMMEDIATE", 5),
    "after-migration-3": ("UPDATE catalogue_meta SET position", 1),
    "after-the-position": ("PRAGMA wal_checkpoint", 1),
}


def killed_at_a_statement(root: str, statement: str, nth: str) -> None:
    """A process that runs `--init` over `root` and is killed before the `nth` statement that begins with
    `statement`."""
    seen = [0]

    class Dying(sqlite3.Connection):
        def execute(self, sql, *given):
            if sql.startswith(statement):
                seen[0] += 1
                if seen[0] == int(nth):
                    os.kill(os.getpid(), signal.SIGKILL)
            return super().execute(sql, *given)

    World(Path(root)).init(connect=lambda *given, **more: sqlite3.connect(*given, factory=Dying, **more))


@pytest.mark.parametrize("point", CATALOGUE_POINTS)
def test_the_next_init_after_a_kill_inside_the_catalogue_ends_as_one_without_it(tmp_path, point):
    statement, nth = CATALOGUE_POINTS[point]
    child = subprocess.run(
        [sys.executable, "-m", "tests.component.distributed.test_dist_init", str(tmp_path), statement, str(nth)],
        cwd=Path(__file__).resolve().parents[3], timeout=scaled(10), capture_output=True, text=True)
    assert child.returncode == -signal.SIGKILL, child.stderr
    world = World(tmp_path)
    left = sorted(name for name in world.files() if name.startswith("state/"))
    assert any(name.endswith(".tmp-wal") for name in left), left
    assert "state/catalogue.db" not in left
    ids = world.ids()
    world.finished(world.again(), ids)


def test_a_migration_that_fails_leaves_nothing_under_the_name(tmp_path):
    world = World(tmp_path)
    last = MIGRATIONS[2]
    broken = (*MIGRATIONS[:2], Migration(3, (*last.statements, "ALTER TABLE nothing ADD COLUMN x"), rebuilds=True))
    with pytest.raises(store.MigrationFailed):
        initialise.init(world.paths, migrations=broken, now=lambda: 7, fs=world.fs)
    assert not Path(world.paths.catalogue).exists()
    ids = world.ids()
    world.finished(world.again(), ids)


def test_a_catalogue_that_keeps_its_wal_is_not_named(tmp_path):
    world = World(tmp_path)
    readers: list[sqlite3.Connection] = []

    class Held(sqlite3.Connection):
        def execute(self, sql, *given):
            if sql.startswith("PRAGMA wal_checkpoint"):  # another reader: no checkpoint can finish
                path = super().execute("PRAGMA database_list").fetchone()[2]
                reader = sqlite3.connect(path, isolation_level=None)
                readers.append(reader)
                reader.execute("BEGIN")
                reader.execute("SELECT * FROM catalogue_meta").fetchall()
                super().execute("UPDATE catalogue_meta SET generation = generation")
            return super().execute(sql, *given)

    def connect(*given, **more):
        return sqlite3.connect(*given, factory=Held, **{**more, "timeout": 0})

    with pytest.raises(OSError, match="-wal"):
        world.init(connect=connect)
    assert not Path(world.paths.catalogue).exists()
    for reader in readers:
        reader.close()
    ids = world.ids()
    world.finished(world.again(), ids)


# --- the fault table: a step that fails ----------------------------------------------------------------

AFTER = {"killed": None, "power-lost": LOST, "power-lost-names-kept": Loss(names=True)}


@pytest.mark.parametrize("loss", AFTER.values(), ids=AFTER)
@pytest.mark.parametrize("k", range(1, len(STEPS) + 1), ids=[f"{k}-{s[0]}" for k, s in enumerate(STEPS, 1)])
def test_a_step_that_fails_ends_the_init_and_the_next_finishes(tmp_path, k, loss):
    world = World(tmp_path)
    world.fs.begin()
    world.fs.broken = k
    with pytest.raises(FAILED):
        world.init()
    assert world.fs.steps[k - 1] == STEPS[k - 1]
    if loss is not None:
        world.fs.power_loss(loss)
    ids = world.ids()
    world.finished(world.again(), ids)


# the directory syncs that follow a rename: the step and the directory
SYNCS = {
    "the-initialising-mark": (NAMING[1], "marks"),
    "the-journal": (NAMING[3], "journal"),
    "the-catalogue": (NAMING[5], "state"),
    "the-ready-mark": (NAMING[7], "marks"),
}


@pytest.mark.parametrize("loss", [LOST, Loss(names=True)], ids=["the-name-is-lost", "the-name-stays"])
@pytest.mark.parametrize("which", SYNCS)
def test_nothing_rests_on_a_name_while_its_directory_cannot_be_synced(tmp_path, which, loss):
    k, directory = SYNCS[which]
    assert STEPS[k - 1] == ("fsync_dir", directory)
    assert STEPS[k - 2][0] in ("rename", "rename_new")
    world = World(tmp_path)
    failing = str(world.root / directory)
    world.fs.begin()
    world.fs.broken = k
    with pytest.raises(OSError):
        world.init()
    ids = world.ids()
    # the second use, while the sync still fails: it answers nothing and removes and names nothing
    held = world.files()
    world.fs.begin()
    world.fs.unsyncable = failing
    with pytest.raises(OSError):
        world.init()
    assert ("fsync_dir", directory) in world.fs.steps
    assert not {"unlink", "rename_new", "create"} & {step for step, _ in world.fs.steps}
    now = world.files()
    assert {name: data for name, data in now.items() if name != "marks/mark.json"} == {
        name: data for name, data in held.items() if name != "marks/mark.json"}
    world.fs.power_loss(loss)
    world.finished(world.again(), ids if loss.names or which != "the-initialising-mark" else None)


# --- over what is there --------------------------------------------------------------------------------


def test_over_finished_stores_that_hold_nothing_it_answers_with_their_id(tmp_path):
    world = World(tmp_path)
    answer = world.init()
    held = world.files()
    assert world.again() == answer
    assert world.files() == held
    changing = {"create", "create_temp", "write", "rename", "rename_new", "unlink", "truncate"}
    assert not changing & {step for step, _ in world.fs.steps}
    # the names may not be durable yet, and the answer rests on them
    assert [path for step, path in world.fs.steps if step == "fsync_dir"] == ["marks", "journal", "state"]


def committed(path: str, *statements: str) -> None:
    conn = sqlite3.connect(path)
    with conn:
        for statement in statements:
            conn.execute(statement)
    conn.close()


def only_in_the_wal(path: str, statement: str) -> None:
    """A change that the database file does not hold: what a killed writer leaves."""
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute(statement)
    left = {name: Path(name).read_bytes() for name in (path, f"{path}-wal")}
    conn.close()
    for name, data in left.items():
        Path(name).write_bytes(data)


def unfinished(path: str, versions: int) -> None:
    """A catalogue of the same id at which only `versions` migrations ran."""
    conn = sqlite3.connect(path)
    catalogue_id, = conn.execute("SELECT catalogue_id FROM catalogue_meta").fetchone()
    conn.close()
    os.unlink(path)
    Path(path).touch()
    store.create_catalogue(path, catalogue_id, MIGRATIONS[:versions]).close()


# a row of an excepted table, which no entry need count and no relation forbids
ROW = "INSERT INTO node_disconnects (id, node, link, cause, at) VALUES (1, 'node-a', 1, 'closed', '2027-01-01T00:00:00Z')"
NOT_ITS_OWN = {
    "another-id": lambda path: committed(path, f"UPDATE catalogue_meta SET catalogue_id = '{'f' * 32}'"),
    "a-later-change": lambda path: committed(path, ROW),
    "a-later-generation": lambda path: committed(path, "UPDATE catalogue_meta SET generation = 1"),
    "a-change-only-in-the-wal": lambda path: only_in_the_wal(path, ROW),
    "another-digest": lambda path: committed(path, f"UPDATE catalogue_meta SET digest = '{'f' * 64}'"),
    "another-position": lambda path: committed(path, "UPDATE catalogue_meta SET position = 2"),
    "an-empty-file": lambda path: Path(path).write_bytes(b""),
    "a-schema-without-migrations": lambda path: unfinished(path, 0),
    "a-schema-after-one-migration": lambda path: unfinished(path, 1),
    "a-schema-before-the-last-migration": lambda path: unfinished(path, 2),
}


def both_named(world: World) -> None:
    """An `--init` killed when both stores have their names and the mark still says ``initialising``."""
    world.killed(NAMING[5])
    assert world.mark().state == mark.INITIALISING


# without the journal there is no digest to compare with
BESIDE = [(what, there) for what in NOT_ITS_OWN for there in (True, False) if there or what != "another-digest"]


@pytest.mark.parametrize(
    "what, journal_there", BESIDE, ids=[f"{what}-{'beside' if there else 'without'}-the-journal" for what, there in BESIDE])
def test_a_catalogue_that_is_not_this_initialisations_is_refused_and_untouched(
        tmp_path, agreeing_stores, what, journal_there):
    world = World(tmp_path)
    both_named(world)
    NOT_ITS_OWN[what](world.paths.catalogue)
    # rows of an excepted table and a1's generation are no difference; nor is a file without a position
    agreeing = ("a-later", "a-change") if journal_there else ("an-empty", "a-schema")
    if not what.startswith(agreeing):
        agreeing_stores.damaged(world.paths.catalogue)
    if not journal_there:
        os.unlink(world.paths.journal)
    held = world.files()
    with pytest.raises(startup.Refused) as refused:
        world.again()
    assert refused.value.reason == startup.INIT_UNFINISHED
    assert world.files() == held
    if what.startswith(("another", "a-later", "a-change")):  # a catalogue that a1's checks take
        assert refused.value.underneath is None


def rewritten(world: World, found: Mark) -> None:
    mark.replace(world.paths.mark, found)


def one_behind(world: World) -> None:
    """A journal of two entries, the mark on both, and the catalogue at the first."""
    writer = journal.Writer(world.paths.journal, journal.read(world.paths.journal))
    entry = writer.append(8, [journal.Statement(ROW)], [])
    writer.close()
    rewritten(world, Mark(mark.READY, world.mark().journal, 2, entry.digest))


# what is at the three paths -> the words of the refusal
EXISTING = {
    "stores-in-use": (
        lambda world: [one_behind(world), committed(world.paths.catalogue, "UPDATE catalogue_meta SET position = 2")],
        "catalogue_foreign"),
    "one-behind": (one_behind, "a start takes them: the journal"),
    "one-behind-and-the-entry-does-not-apply": (
        lambda world: [one_behind(world), committed(world.paths.catalogue, ROW)], "catalogue_old"),
    "rows-that-no-entry-counts": (lambda world: committed(world.paths.catalogue, ROW), "a start takes them"),
    "a-catalogue-alone": (
        lambda world: [os.unlink(world.paths.mark), os.unlink(world.paths.journal)], "mark_missing"),
    "a-journal-alone": (
        lambda world: [os.unlink(world.paths.mark), os.unlink(world.paths.catalogue)], "mark_missing"),
    "a-mark-alone": (
        lambda world: [os.unlink(world.paths.journal), os.unlink(world.paths.catalogue)], "journal_missing"),
    "a-wal-alone": (
        lambda world: [os.unlink(world.paths.mark), os.unlink(world.paths.journal),
                       os.rename(world.paths.catalogue, f"{world.paths.catalogue}-wal")],
        "not_initialised"),
    "an-empty-catalogue": (lambda world: Path(world.paths.catalogue).write_bytes(b""), "catalogue_missing"),
    "a-damaged-journal": (lambda world: Path(world.paths.journal).write_bytes(b"rubbish\nmore\n"),
                          "journal_unreadable"),
}


@pytest.mark.parametrize("what", EXISTING)
def test_over_any_other_existing_store_it_refuses_and_changes_nothing(tmp_path, agreeing_stores, what):
    change, words = EXISTING[what]
    world = World(tmp_path)
    world.init()
    change(world)
    if what not in ("rows-that-no-entry-counts", "a-mark-alone", "a-wal-alone"):
        agreeing_stores.damaged(world.paths.catalogue)
    held = world.files()
    with pytest.raises(startup.Refused) as refused:
        world.again()
    assert refused.value.reason == startup.ALREADY_INITIALISED
    assert words in refused.value.detail
    assert world.files() == held


# an initialisation that is unfinished, over what it may not remove
NOT_TO_BE_REMOVED = {
    "another-journals-mark": lambda world: rewritten(
        world, Mark(mark.INITIALISING, "2" * 32, catalogue=world.mark().catalogue)),
    "a-later-entry": lambda world: [one_behind(world), rewritten(
        world, Mark(mark.INITIALISING, journal.read(world.paths.journal).entries[0].facts[0]["journal"],
                    catalogue="f" * 32))],
    "a-wal-without-its-catalogue": lambda world: os.rename(world.paths.catalogue, f"{world.paths.catalogue}-wal"),
    "a-damaged-journal": lambda world: Path(world.paths.journal).write_bytes(b"rubbish\nmore\n"),
}


@pytest.mark.parametrize("what", NOT_TO_BE_REMOVED)
def test_a_retry_removes_nothing_that_row_1_does_not_accept(tmp_path, agreeing_stores, what):
    world = World(tmp_path)
    both_named(world)
    if what != "another-journals-mark":
        agreeing_stores.damaged(world.paths.catalogue)
    NOT_TO_BE_REMOVED[what](world)
    held = world.files()
    with pytest.raises(startup.Refused) as refused:
        world.again()
    assert refused.value.reason == startup.INIT_UNFINISHED
    assert world.files() == held


@pytest.mark.parametrize("state", [mark.UPGRADING, mark.READY])
def test_a_temporary_file_of_the_mark_does_not_change_what_is_refused(tmp_path, state):
    world = World(tmp_path)
    world.init()
    if state == mark.UPGRADING:
        rewritten(world, Mark(mark.UPGRADING, world.mark().journal))
    (world.root / "marks" / ".mark.json.left.tmp").write_bytes(b"{")
    held = world.files()
    with contextlib.suppress(startup.Refused):
        world.again()
    assert world.files() == held


def test_a_retry_removes_what_cut_writes_of_the_mark_left(tmp_path):
    world = World(tmp_path)
    for name in (".mark.json.half.tmp", ".mark.json.whole.tmp"):
        (world.root / "marks" / name).write_bytes(b"{")
    (world.root / "marks" / ".other.tmp").write_bytes(b"{")
    world.init()
    assert sorted(path.name for path in (world.root / "marks").iterdir()) == [".other.tmp", "mark.json"]


if __name__ == "__main__":
    killed_at_a_statement(*sys.argv[1:])
