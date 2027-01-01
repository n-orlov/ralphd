"""The ledger's order (P.2.2, P.2.3, P.2.7) under kills and faults, and what each leaves (P.14).

The journal and the mark lie on a `CrashFilesystem`, the catalogue of this wave beside them. For the
ledger's order `Disk` builds the ledger over them itself, and its `start` is what the start table of P.3
has a start do. What a test judges by is the journal and the frames sent.

A kill is a process of its own that SIGKILL ends (P.14): it closes nothing, its open catalogue transaction
included, and the test's process starts on what it left. A failed operation is one of the test's own process.

The crash cases of each fact are the product's own controller's (`crash_changes`). They are split by
subject: this module has the changes of both kinds, `test_crash_points_assignments.py` and
`test_crash_points_commands.py` the facts, `test_crash_points_restart.py` and `test_crash_points_row14.py`
the second kill in the restart.
"""

from __future__ import annotations

import functools
import inspect
import os
import re
import signal
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import facts as said_facts
from ralphd.dist.controller.ledger import EXIT_COMMIT_FAILED, Decision, Ledger, Records, Write
from ralphd.dist.protocol import codec
from ralphd.dist.protocol.clock import ControllerTime
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import initialise, journal, mark, startup
from ralphd.dist.store import reading as reading_of
from ralphd.testing.distfake import crashes
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.crashes import KILL, LOST, CrashFilesystem, Loss
from tests.component.distributed.crash_changes import (
    CHANGES as PRODUCT_CHANGES,
)
from tests.component.distributed.crash_changes import (
    KILLED_IN,
    KILLS,
    RESTARTED_IN,
    RESTARTS,
    SENT,
    kill_at_each_point,
    unheld,
)
from tests.event_wait import wait_bound

pytestmark = pytest.mark.component

ROOT = Path(__file__).parents[3]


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


_DOOMED = "from tests.component.distributed.test_crash_points import doomed; doomed()"


class Disk:
    """A controller's stores under `root`, which `--init` makes where there are none, and one process after
    another on them."""

    def __init__(self, root: Path, filesystem: type[CrashFilesystem] = CrashFilesystem) -> None:
        disk = root / "disk"
        self.paths = startup.Paths(
            mark.path_in(str(disk / "marks")), journal.path_in(str(disk / "journal")),
            str(root / "state" / "catalogue.db"),
        )
        if not os.path.exists(self.paths.mark):
            for directory in (disk / "marks", disk / "journal", root / "state"):
                directory.mkdir(parents=True, mode=0o700)
            initialise.init(self.paths, migrations=store.MIGRATIONS, now=lambda: 1)
        self.root = root
        self.fs = filesystem(disk, root / "state" / "unsynced")
        self.clock = FakeClock()
        self.sent: list[str] = []
        self.emit = self.sent.append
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
        for frame in committed.effects:
            self.emit(frame)

    def killed(self, kill: str, change: str) -> None:
        """A process that runs the `change` of CHANGES is killed at the `kill` of KILLS. Its frames are
        sent, and what it did not sync is not synced."""
        done = subprocess.run(
            [sys.executable, "-c", _DOOMED, str(self.root), kill, change],
            cwd=ROOT, capture_output=True, text=True, timeout=wait_bound(), check=False,
        )
        self.sent += done.stdout.splitlines()
        assert done.returncode == -signal.SIGKILL, done.stderr
        self.fs = type(self.fs)(self.fs.root, self.root / "state" / "unsynced")

    def gone(self) -> None:
        """The process is over: what its catalogue had not committed goes with it."""
        for conn in self.connections:
            conn.close()
        self.connections.clear()
        self.fs.restart()

    def start(self) -> str:
        """The next start: what the start table says of the stores, done. No refusal is one."""
        self.gone()
        found = reading_of.read(self.paths, init=False, migrations=store.MIGRATIONS, fs=self.fs)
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

    def files(self) -> tuple[int, int]:
        """The entries of the journal and those the mark counts. The catalogue is not opened for it."""
        return len(self.entries()), mark.read(self.paths.mark).entries

    def left(self) -> tuple[int, int, int]:
        """The entries of the journal, those the mark counts, and the catalogue's position."""
        position, = self.row("SELECT position FROM catalogue_meta")
        return *self.files(), position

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

def a_change(disk: Disk, arm) -> None:
    """Killed in the one change, after another that was sent."""
    ledger = disk.ledger()
    disk.send(ledger, register("node-b"))
    arm(nth=1)
    disk.send(ledger, register())


def a_second_change(disk: Disk, arm) -> None:
    """Killed in the second change that the first asked for (P.2.7)."""
    # the second time the point is passed; `committed` is reached only once, after both
    arm(nth=1 if arm.args[0] == crashes.COMMITTED else 2)
    disk.send(disk.ledger(), register(then=register("node-b")))


CHANGES = {change.__name__: change for change in (a_change, a_second_change)}


def doomed() -> None:
    """The process of `Disk.killed`. It prints the frames it sends."""
    root, kill, change = sys.argv[1:]
    disk = Disk(Path(root))
    disk.emit = functools.partial(print, flush=True)
    point, loss, _ = KILLS[kill]
    CHANGES[change](disk, functools.partial(disk.fs.arm, point, loss, end=KILL))


@pytest.mark.parametrize("kill", KILLS)
def test_a_kill_at_each_point_of_the_order_leaves_what_p14_says(disk, kill) -> None:
    point, loss, files = KILLS[kill]

    disk.killed(kill, "a_change")

    assert disk.files() == files
    torn = journal.read(disk.paths.journal).bad is not None
    assert torn is (loss == Loss("torn"))
    survives = files[0] == 3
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


KILLS_WITHOUT_A_LOSS = {point.name: kill for kill, (point, loss, _) in KILLS.items() if loss is None}


@pytest.mark.parametrize("kill", KILLS_WITHOUT_A_LOSS.values(), ids=KILLS_WITHOUT_A_LOSS)
def test_a_kill_in_the_second_change_sends_nothing_of_the_first(disk, kill) -> None:
    files = KILLS[kill][2]

    disk.killed(kill, "a_second_change")

    assert disk.sent == []
    assert disk.files() == files
    disk.start()
    assert disk.facts() == (["node-a"] if files[0] == 2 else ["node-a", "node-b"])
    assert disk.left() == (files[0],) * 3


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
        cwd=ROOT, capture_output=True, text=True, timeout=wait_bound(), check=False,
    )

    assert (done.returncode, done.stdout) == (EXIT_COMMIT_FAILED, ""), done.stderr
    assert done.stderr.startswith("controller: commit_failed: PermissionError: "), done.stderr
    assert disk.start() == startup.START
    assert disk.facts() == ["node-a"]


# --- each fact that a transition writes today, and a change without one (A.4, P.14) -------------------

# a fact of `journal.FACTS` that no transition writes yet, and the package that brings its writer and, with
# it, its cases
LATER_FACTS = {
    "abort_intent": 13, "abort_disposition": 13, "orphan": 14, "orphan_stop": 14, "orphan_gone": 14,
    "outage": 15, "outage_end": 15, "restriction": 17, "restriction_cleared": 18,
    "hold_end": 19, "hold_resolved": 19, "remove_node": 20, "gone_confirmed": 22, "gone_refuted": 22,
}
# and one that no transition of this version writes: `init` is `--init`'s and the upgrade's, which have their
# own kills, and `schema` is for the first migration of a journalled catalogue
NO_TRANSITION_FACTS = ("init", "schema")


def test_every_fact_of_the_constant_has_its_kills_or_names_what_brings_them() -> None:
    today = {change.fact for change in PRODUCT_CHANGES.values() if change.fact is not None}
    assert sorted([*today, *LATER_FACTS, *NO_TRANSITION_FACTS]) == sorted(journal.FACTS)

    # the controller's writers say their facts by these functions (`controller/facts.py`)
    said = {name for name, _ in inspect.getmembers(said_facts, inspect.isfunction)}
    sources = Path(said_facts.__file__).parent.glob("*.py")
    used = {name for source in sources for name in re.findall(r"\bfacts\.(\w+)\(", source.read_text())}
    # `hold_end` is written only with the guard `holds_never_lift` disabled, until package 19
    assert said == used == today | {"hold_end"}


def test_the_split_of_the_crash_cases_loses_none() -> None:
    assert sorted(name for names in KILLED_IN.values() for name in names) == sorted(PRODUCT_CHANGES)
    assert sorted(RESTARTED_IN.values()) == sorted({left for left, _, _ in RESTARTS})
    for module in {*KILLED_IN, *RESTARTED_IN}:
        assert (Path(__file__).parent / f"{module}.py").is_file()


# a frame that the doomed controller may have sent, of which an empty journal holds nothing
UNHELD = {
    "answer": {"id": "r-1"},
    "assignment": {"assignment": "a-1"},
    "resend": {"assignment": "a-1"},
    "command": {"command": "c-1"},
    "lookup": {"command": "c-1"},
    "event_ack": {"position": 1},
}


@pytest.mark.parametrize("frame_type", UNHELD)
def test_the_oracle_reports_what_the_journal_does_not_hold(frame_type) -> None:
    line = SENT + codec.canonical_dumps({"type": frame_type, **UNHELD[frame_type]}).decode()

    assert unheld([line], ()) == [line]


@pytest.mark.parametrize("kill", KILLS)
@pytest.mark.parametrize("name", KILLED_IN["test_crash_points"])
def test_a_kill_at_each_point_of_a_change_of_both_kinds(tmp_path, name, kill) -> None:
    kill_at_each_point(tmp_path, name, kill)
