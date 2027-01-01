"""The ledger's order (P.2.2, P.2.3, P.2.7) under kills and faults, and what each leaves (P.14).

The journal and the mark lie on a `CrashFilesystem`, the catalogue of this wave beside them. The product
does not build its ledger with them yet, so `Disk` does, and its `start` is what the start table of P.3
has a start do. What a test judges by is the journal and the frames sent.
"""

from __future__ import annotations

import functools
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller.ledger import EXIT_COMMIT_FAILED, Decision, Ledger, Records, Write
from ralphd.dist.protocol.clock import ControllerTime
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import initialise, journal, mark, startup
from ralphd.dist.store import reading as reading_of
from ralphd.testing.distfake import crashes
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.crashes import LOST, CrashFilesystem, Killed, Loss
from tests.event_wait import wait_bound

pytestmark = pytest.mark.component

KEPT = Loss("kept", names=True)


class Died(Exception):
    """What a test's ``die`` raises where production ends the process."""


def die(detail: str) -> None:
    raise Died(detail)


class Failing(sqlite3.Connection):
    """A connection on which the statement starting with ``fails`` meets an I/O error."""

    fails: str | None = None

    def execute(self, sql, params=()):
        if self.fails is not None and sql.startswith(self.fails):
            raise sqlite3.OperationalError("disk I/O error")
        return super().execute(sql, params)


class HalfWriting(CrashFilesystem):
    """A write to a file with ``half`` in its name takes the first half of the bytes and then fails."""

    half: str | None = None

    def write(self, fd: int, data: bytes) -> None:
        if self.half is not None and self.half in os.path.basename(self._open[fd]):
            super().write(fd, data[: len(data) // 2])
            raise OSError(28, "no space left")
        super().write(fd, data)


def registered(name: str) -> str:
    """The frame that says the node is registered."""
    return f"registered {name}"


def register(name: str = "node-a", *, then=None, effects=None):
    """One fact: the registration of a node, or, where it stands, only the frame that says so."""

    def decide(view):
        installation = f"inst-{name}"
        frames = [registered(name)] if effects is None else effects
        if view.one("SELECT 1 FROM nodes WHERE installation = ?", (installation,)):
            return Decision(effects=frames, then=then)
        generation = view.next_generation
        writes = [
            Write(
                "INSERT INTO nodes (name, installation, registered_generation) VALUES (?, ?, ?)",
                (name, installation, generation),
            ),
            Write(
                "INSERT INTO node_keys (key_id, node, public_key, current, created_generation, installation)"
                " VALUES (?, ?, ?, 1, ?, ?)",
                (f"key-{name}", name, f"public-{name}", generation, installation),
            ),
        ]
        fact = {
            "fact": "node", "installation": installation, "name": name, "public_key": f"public-{name}",
            "state": "registered",
        }
        return Decision(writes, frames, [fact], then)

    return decide


class Disk:
    """A controller's stores under `root`, as `--init` makes them, and one process after another on them."""

    def __init__(self, root: Path, filesystem: type[CrashFilesystem] = CrashFilesystem) -> None:
        disk = root / "disk"
        for directory in (disk / "marks", disk / "journal", root / "state"):
            directory.mkdir(parents=True, mode=0o700)
        self.paths = startup.Paths(
            mark.path_in(str(disk / "marks")), journal.path_in(str(disk / "journal")),
            str(root / "state" / "catalogue.db"),
        )
        initialise.init(self.paths, migrations=store.JOURNALLED, now=lambda: 1)
        self.fs = filesystem(disk)
        self.clock = FakeClock()
        self.sent: list[str] = []
        self.connections: list[sqlite3.Connection] = []

    def ledger(self, **catalogue) -> Ledger:
        """The ledger of a process that starts on the stores as they are."""
        conn = store.open_connection(self.paths.catalogue, **catalogue)
        self.connections.append(conn)
        found = journal.read(self.paths.journal, self.fs)
        records = Records(
            journal.Writer(self.paths.journal, found, self.fs), mark.read(self.paths.mark, self.fs).journal,
            self.paths.mark, ControllerTime(self.clock, found.entries[-1].clock), self.fs,
        )
        return Ledger(conn, die=die, records=records)

    def send(self, ledger: Ledger, decide) -> None:
        """One transition and then its frames, which a kill after the catalogue's commit keeps back."""
        committed = ledger.transition(decide)
        self.fs.reach("committed")
        self.sent += committed.effects

    def gone(self) -> None:
        """The process is over: what its catalogue had not committed goes with it."""
        for conn in self.connections:
            conn.close()
        self.connections.clear()
        self.fs.restart()

    def start(self) -> str:
        """The next start: what the start table says of the stores, done. No refusal is one."""
        self.gone()
        found = reading_of.read(self.paths, init=False, migrations=store.JOURNALLED, fs=self.fs)
        verdict = startup.decide(found)
        assert verdict.action in (startup.START, startup.APPLY_LAST_ENTRY), verdict.detail
        if verdict.action == startup.START:
            startup.start(found, self.fs)
        else:
            conn = store.open_connection(self.paths.catalogue)
            try:
                startup.apply_last_entry(found, conn, self.fs)
            finally:
                conn.close()
        return verdict.action

    def entries(self) -> tuple[journal.Entry, ...]:
        return journal.read(self.paths.journal).entries

    def facts(self) -> list[str]:
        """The nodes that the journal has registered, one for each such fact."""
        return [fact["name"] for entry in self.entries() for fact in entry.facts if fact["fact"] == "node"]

    def row(self, sql: str) -> tuple:
        conn = sqlite3.connect(self.paths.catalogue)
        try:
            return conn.execute(sql).fetchone()
        finally:
            conn.close()

    def nodes(self) -> int:
        return self.row("SELECT COUNT(*) FROM nodes")[0]

    def left(self) -> tuple[int, int, int]:
        """The entries of the journal, those the mark counts, and the catalogue's position."""
        position, = self.row("SELECT position FROM catalogue_meta")
        return len(self.entries()), mark.read(self.paths.mark).entries, position

    def bytes(self) -> tuple[bytes, bytes, tuple]:
        return (
            Path(self.paths.journal).read_bytes(), Path(self.paths.mark).read_bytes(),
            self.row("SELECT generation, position, digest FROM catalogue_meta"),
        )


@pytest.fixture
def disk(tmp_path):
    one = Disk(tmp_path)
    yield one
    one.gone()


def in_normal_service(disk: Disk, survived: bool) -> None:
    """After the next start: what the journal holds is what the catalogue holds, no frame was sent that it
    does not hold, it holds nothing twice, and the request that got no answer is asked again and answered."""
    held = ["node-b", "node-a"] if survived else ["node-b"]
    assert disk.facts() == held
    assert disk.left() == (1 + len(held),) * 3
    assert disk.nodes() == len(held)
    assert disk.sent == [registered("node-b")]

    disk.send(disk.ledger(), register())

    assert disk.sent == [registered("node-b"), registered("node-a")]
    assert disk.facts() == ["node-b", "node-a"]
    assert disk.start() == startup.START
    assert disk.left() == (3, 3, 3)


# --- a kill at each point of P.2.2 --------------------------------------------------------------------

# P.14: (the point, what the power loses, whether the change counts)
KILLS = {
    "decided": (crashes.DECIDED, None, False),
    "decided-power-loss": (crashes.DECIDED, LOST, False),
    "appended-whole": (crashes.APPENDED, None, True),
    "appended-lost": (crashes.APPENDED, LOST, False),
    "appended-torn": (crashes.APPENDED, Loss("torn"), False),
    "appended-kept-by-the-power-loss": (crashes.APPENDED, Loss("kept"), True),
    "journalled": (crashes.JOURNALLED, None, True),
    "journalled-power-loss": (crashes.JOURNALLED, LOST, True),
    "marked": (crashes.MARKED, None, True),
    "marked-power-loss": (crashes.MARKED, LOST, True),
    "committed": (crashes.COMMITTED, None, True),
    "committed-power-loss": (crashes.COMMITTED, LOST, True),
}


@pytest.mark.parametrize("point, loss, survives", KILLS.values(), ids=KILLS)
def test_a_kill_at_each_point_of_the_order_leaves_what_p14_says(disk, point, loss, survives) -> None:
    disk.send(disk.ledger(), register("node-b"))
    disk.fs.arm(point, loss)

    with pytest.raises((Died, Killed)):
        disk.send(disk.ledger(), register())

    assert disk.fs.crashed == [point.name]
    behind = survives and point != crashes.COMMITTED
    assert disk.start() == (startup.APPLY_LAST_ENTRY if behind else startup.START)
    in_normal_service(disk, survives)


@pytest.mark.parametrize("survivor", ["old", "new"])
def test_a_failed_directory_sync_after_the_marks_rename_sends_nothing_and_the_start_goes_on_from_either_mark(
    disk, monkeypatch, survivor
) -> None:
    disk.send(disk.ledger(), register("node-b"))
    ledger = disk.ledger()
    marks = os.path.dirname(disk.paths.mark)
    disk.fs.failing = lambda step, path: step == "fsync_dir" and path == marks

    with pytest.raises(Died):
        disk.send(ledger, register())

    assert disk.sent == [registered("node-b")]
    # a start while the sync still fails fails too, and the catalogue takes nothing on the strength of it
    with pytest.raises(OSError):
        disk.start()
    assert disk.left() == (3, 3, 2) and disk.sent == [registered("node-b")]
    disk.fs.failing = lambda step, path: False
    disk.gone()
    disk.fs.power_loss(Loss(names=survivor == "new"))
    assert disk.left() == (3, 3 if survivor == "new" else 2, 2)
    applying = startup.apply_entry

    def apply_entry(conn, entry):
        disk.fs.tried.append(("apply", ""))
        applying(conn, entry)

    monkeypatch.setattr(startup, "apply_entry", apply_entry)
    before = len(disk.fs.tried)

    assert disk.start() == startup.APPLY_LAST_ENTRY

    tried = disk.fs.tried[before:]
    # the first application is the trial on a private copy; the last one is the catalogue's
    ahead = tried[: len(tried) - 1 - tried[::-1].index(("apply", ""))]
    assert ("fsync", disk.paths.journal) in ahead and ("fsync_dir", marks) in ahead
    disk.fs.power_loss()
    assert disk.left() == (3, 3, 3)
    in_normal_service(disk, True)


# --- a failure from step 2 on -------------------------------------------------------------------------

# The operations of the seam that a change makes: (the operation, what the name of its file holds)
OPERATIONS = {
    "append-write": ("write", journal.NAME),
    "append-fsync": ("fsync", journal.NAME),
    "mark-create": ("create_temp", mark.NAME),
    "mark-write": ("write", mark.NAME),
    "mark-fsync": ("fsync", mark.NAME),
    "mark-close": ("close", mark.NAME),
    "mark-rename": ("rename", mark.NAME),
    "mark-directory-sync": ("fsync_dir", "marks"),
}


def _is(operation: tuple[str, str], step: str, path: str) -> bool:
    return step == operation[0] and operation[1] in os.path.basename(path)


def test_the_operations_that_are_failed_are_all_that_a_change_makes(disk) -> None:
    ledger = disk.ledger()
    before = len(disk.fs.tried)

    disk.send(ledger, register())

    tried = disk.fs.tried[before:]
    assert len(tried) == len(OPERATIONS)
    assert all(_is(operation, *one) for operation, one in zip(OPERATIONS.values(), tried, strict=True)), tried


def _survives(fault: str, loss: Loss | None) -> bool:
    """Whether the entry counts: a whole one that is there does (P.2.6)."""
    if fault in ("append-write", "append-write-half"):
        return False
    return loss is None or fault != "append-fsync"


@pytest.mark.parametrize("loss", [None, LOST], ids=["as-left", "power-loss"])
@pytest.mark.parametrize("fault", [*OPERATIONS, "append-write-half", "mark-write-half"])
def test_a_failure_of_the_append_or_of_the_mark_ends_the_process_with_nothing_sent(tmp_path, fault, loss) -> None:
    disk = Disk(tmp_path, HalfWriting)
    disk.send(disk.ledger(), register("node-b"))
    ledger = disk.ledger()
    if fault.endswith("-half"):
        disk.fs.half = journal.NAME if fault.startswith("append") else mark.NAME
    else:
        disk.fs.failing = lambda step, path: _is(OPERATIONS[fault], step, path)

    with pytest.raises(Died):
        disk.send(ledger, register())

    assert disk.sent == [registered("node-b")]
    disk.fs.half, disk.fs.failing = None, lambda step, path: False
    disk.gone()
    if loss is not None:
        disk.fs.power_loss(loss)
    survives = _survives(fault, loss)
    disk.start()
    in_normal_service(disk, survives)
    disk.gone()


# the catalogue's steps that can fail: (the statement, whether the entry counts by then)
CATALOGUE_STEPS = {
    "begin": ("BEGIN", False),
    "a-statement": ("INSERT INTO node_keys", False),
    "generation": ("UPDATE catalogue_meta SET generation", False),
    "position": ("UPDATE catalogue_meta SET position", True),
    "commit": ("COMMIT", True),
}


@pytest.mark.parametrize("fails, survives", CATALOGUE_STEPS.values(), ids=CATALOGUE_STEPS)
def test_a_failure_of_the_catalogue_ends_the_process_with_nothing_sent(disk, fails, survives) -> None:
    disk.send(disk.ledger(), register("node-b"))
    ledger = disk.ledger(connect=functools.partial(sqlite3.connect, factory=Failing))
    disk.connections[-1].fails = fails

    with pytest.raises(Died, match="disk I/O error"):
        disk.send(ledger, register())

    assert disk.sent == [registered("node-b")]
    disk.start()
    in_normal_service(disk, survives)


def refused_by_the_catalogue(view):
    """A registration whose rows are written twice, which the catalogue's constraints do not take."""
    decision = register()(view)
    return Decision([*decision.writes, *decision.writes], decision.effects, decision.facts)


def test_a_change_that_the_catalogue_refuses_never_reaches_the_journal(disk) -> None:
    disk.send(disk.ledger(), register("node-b"))
    ledger = disk.ledger()
    held = disk.bytes()

    with pytest.raises(Died, match="IntegrityError"):
        disk.send(ledger, refused_by_the_catalogue)

    assert disk.bytes() == held
    assert disk.sent == [registered("node-b")]
    disk.start()
    in_normal_service(disk, False)


@pytest.mark.parametrize("error", [PermissionError("refused"), None], ids=["it-raises", "it-returns-nothing"])
def test_a_decision_that_raises_leaves_the_three_stores_as_they_were(disk, error) -> None:
    ledger = disk.ledger()
    held = disk.bytes()

    def refuse(view):
        if error is not None:
            raise error

    with pytest.raises(PermissionError if error else TypeError):
        disk.send(ledger, refuse)

    assert disk.bytes() == held
    disk.send(ledger, register())  # the ledger goes on
    assert disk.sent == [registered("node-a")] and disk.left() == (2, 2, 2)


# --- the entry ----------------------------------------------------------------------------------------


def test_an_entry_holds_the_statements_the_facts_and_the_reading_of_its_decision(disk) -> None:
    ledger = disk.ledger()
    disk.clock.advance(5)
    read: list[int] = []
    decide = register()

    def noting(view):
        read.append(view.now)
        return decide(view)

    disk.send(ledger, noting)

    entry = disk.entries()[-1]
    assert [one.sql.split()[:3] for one in entry.statements] == [
        ["INSERT", "INTO", "nodes"], ["INSERT", "INTO", "node_keys"], ["UPDATE", "catalogue_meta", "SET"],
    ]
    assert [one.counted for one in entry.statements] == [True, True, True]
    assert [fact["name"] for fact in entry.facts] == ["node-a"]
    assert [entry.clock] == read
    assert disk.row("SELECT position, digest, generation FROM catalogue_meta") == (2, entry.digest, 1)


def test_a_change_of_what_p21_excepts_makes_no_entry(disk) -> None:
    ledger = disk.ledger()
    disk.send(ledger, register())
    held = disk.bytes()[:2]
    contact = Write("UPDATE nodes SET contact_at = ? WHERE installation = 'inst-node-a'", ("now",))

    disk.send(ledger, lambda view: Decision([contact]))

    assert disk.bytes()[:2] == held
    assert disk.row("SELECT generation, position FROM catalogue_meta") == (2, 2)
    disk.send(ledger, register("node-b"))  # the next entry brings the generation with it
    assert disk.start() == startup.START
    assert disk.row("SELECT generation, position FROM catalogue_meta") == (3, 3)


def test_a_change_of_both_kinds_is_one_entry_with_each_statement_marked(disk) -> None:
    ledger = disk.ledger()
    disk.send(ledger, register())
    contact = Write("UPDATE nodes SET contact_at = ? WHERE installation = 'inst-node-a'", ("now",))
    decide = register("node-b")

    def both(view):
        decision = decide(view)
        return Decision([*decision.writes, contact, contact], facts=decision.facts)

    disk.send(ledger, both)

    assert [one.counted for one in disk.entries()[-1].statements] == [True, True, False, False, True]
    assert len(disk.entries()) == 3


# --- the second change (P.2.7) ------------------------------------------------------------------------


def test_the_second_change_starts_after_the_first_is_committed_with_a_reading_of_its_own(disk) -> None:
    ledger = disk.ledger()
    readings: list[int] = []
    seen: list[tuple] = []

    def first(view):
        readings.append(view.now)
        disk.clock.advance(5)
        return register("node-a", then=second)(view)

    def second(view):
        readings.append(view.now)
        seen.append((disk.left(), view.rows("SELECT name FROM nodes")))
        return register("node-b")(view)

    disk.send(ledger, first)

    assert seen == [((2, 2, 2), [("node-a",)])]
    assert disk.sent == [registered("node-a"), registered("node-b")]
    assert [entry.clock for entry in disk.entries()[1:]] == readings
    assert readings[1] - readings[0] == 5_000_000
    assert disk.left() == (3, 3, 3)


def raising(view):
    raise PermissionError("the second decision refuses")


def test_a_second_decision_that_raises_ends_the_process_and_the_next_start_holds_the_first(disk) -> None:
    ledger = disk.ledger()

    with pytest.raises(Died, match="the second decision refuses"):
        disk.send(ledger, register(then=raising))

    assert disk.sent == []
    assert disk.start() == startup.START
    assert disk.facts() == ["node-a"] and disk.left() == (2, 2, 2)


def test_a_second_change_cannot_ask_for_a_third(disk) -> None:
    ledger = disk.ledger()

    with pytest.raises(Died, match="no third"):
        disk.send(ledger, register(then=register("node-b", then=register("node-c"))))

    assert disk.sent == []


@pytest.mark.parametrize("point", crashes.P22, ids=[point.name for point in crashes.P22])
def test_a_kill_in_the_second_change_sends_nothing_of_the_first(disk, point) -> None:
    # the second time the point is passed; the catalogue's commit is reached only once, after both
    disk.fs.arm(point, nth=1 if point == crashes.COMMITTED else 2)
    ledger = disk.ledger()

    with pytest.raises((Died, Killed)):
        disk.send(ledger, register(then=register("node-b")))

    assert disk.sent == []
    disk.start()
    assert disk.facts() == (["node-a"] if point == crashes.DECIDED else ["node-a", "node-b"])
    assert disk.left() == (len(disk.facts()) + 1,) * 3


@pytest.mark.parametrize("fails", [False, True], ids=["both-commit", "the-second-raises"])
def test_a_ledger_without_a_journal_ignores_facts_and_runs_the_second_change(disk, agreeing_stores, fails) -> None:
    agreeing_stores.damaged(disk.paths.catalogue)  # rows that the journal is not told of
    conn = store.open_connection(disk.paths.catalogue)
    disk.connections.append(conn)
    ledger = Ledger(conn, die=die)
    decide = register(then=raising if fails else register("node-b"))

    if fails:
        with pytest.raises(Died, match="the second decision refuses"):
            disk.send(ledger, decide)
    else:
        disk.send(ledger, decide)

    assert disk.sent == ([] if fails else [registered("node-a"), registered("node-b")])
    assert disk.nodes() == (1 if fails else 2)
    assert len(disk.entries()) == 1


_CHILD = """
import sys, sqlite3
from ralphd.dist.controller.ledger import Ledger, Records
from ralphd.dist.protocol.clock import ControllerTime, SystemClock
from ralphd.dist.store import catalogue as store, journal, mark
from tests.component.distributed.test_crash_points import raising, register

catalogue, journal_path, mark_path = sys.argv[1:]
found = journal.read(journal_path)
records = Records(
    journal.Writer(journal_path, found), mark.read(mark_path).journal, mark_path,
    ControllerTime(SystemClock(), found.entries[-1].clock),
)
ledger = Ledger(store.open_connection(catalogue), records=records)
try:
    for frame in ledger.transition(register(then=raising)).effects:
        print(frame)
finally:
    print("sent", flush=True)
"""


def test_a_second_decision_that_raises_ends_the_process_with_commit_failed(disk) -> None:
    done = subprocess.run(
        [sys.executable, "-c", _CHILD, disk.paths.catalogue, disk.paths.journal, disk.paths.mark],
        cwd=Path(__file__).parents[3], capture_output=True, text=True, timeout=wait_bound(), check=False,
    )

    assert (done.returncode, done.stdout) == (EXIT_COMMIT_FAILED, ""), done.stderr
    assert done.stderr.startswith("controller: commit_failed: PermissionError: "), done.stderr
    assert disk.start() == startup.START
    assert disk.facts() == ["node-a"]
