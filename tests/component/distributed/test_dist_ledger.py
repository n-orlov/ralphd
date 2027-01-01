"""The one ledger (P.3, D.2): atomic transitions under one lock, and a failed commit that ends it all.

Every catalogue is a real SQLite file, opened as an ordinary controller start opens it. The transition
the tests share records something once: it looks for the row and writes it only when it is absent, so
a check that did not hold until its commit shows as a second row.
"""

from __future__ import annotations

import functools
import sqlite3
import subprocess
import sys
import threading

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import start
from ralphd.dist.controller.ledger import (
    EXIT_COMMIT_FAILED,
    Committed,
    Decision,
    Ledger,
    LedgerFailed,
    Write,
)
from ralphd.dist.protocol import seam
from ralphd.dist.store import catalogue as store
from tests.component.distributed import journalled
from tests.component.distributed.test_dist_refusal_matrix_start import Start
from tests.event_wait import wait_bound

pytestmark = pytest.mark.component

_INSERT = "INSERT INTO node_disconnects (node, link, cause, at) VALUES (?, 1, 'closed', ?)"
# a row naming no run: with the check deferred, only the COMMIT itself fails
_FAILS_AT_COMMIT = (
    Write("PRAGMA defer_foreign_keys=ON"),
    Write(
        "INSERT INTO holds (run_id, cause, installation, evidence, generation)"
        " VALUES ('run-unknown', 'unknown_run', NULL, '{}', 1)"
    ),
)


def record_once(view):
    """Record one disconnect of node-a, unless the catalogue already holds it."""
    if view.one("SELECT 1 FROM node_disconnects WHERE node = 'node-a'"):
        return Decision()
    return Decision([Write(_INSERT, ("node-a", str(view.next_generation)))], ["recorded"])


def record(node):
    return lambda view: Decision([Write(_INSERT, (node, "at"))], [node])


class Watched:
    """The very lock `ledger` made for itself, telling when a second holder has to wait for it.

    It excludes nobody on its own account: with a ledger whose lock does not, nobody waits here."""

    def __init__(self, ledger: Ledger) -> None:
        self._lock = ledger._lock
        self.waiting: list[threading.Event] = []
        ledger._lock = self

    def __enter__(self):
        if not self._lock.acquire(blocking=False):
            for event in self.waiting:
                event.set()
            assert self._lock.acquire()
        return self

    def __exit__(self, *exc):
        self._lock.release()


class Died(Exception):
    """What a test's ``die`` raises where production ends the process."""


def die(detail):
    raise Died(detail)


class Failing(sqlite3.Connection):
    """A connection on which the statement starting with ``fails`` meets an I/O error."""

    fails: str | None = None

    def execute(self, sql, params=()):
        if self.fails is not None and sql.startswith(self.fails):
            raise sqlite3.OperationalError("disk I/O error")
        return super().execute(sql, params)


@pytest.fixture
def path(tmp_path):
    catalogue = tmp_path / "catalogue.db"
    catalogue.touch()
    store.create_catalogue(catalogue, "cat-0001").close()
    journalled.ensure(catalogue)
    return catalogue


@pytest.fixture
def conns():
    opened: list[sqlite3.Connection] = []
    yield opened
    for conn in opened:
        conn.close()


@pytest.fixture
def connection(path, conns):
    def make(**seams):
        conns.append(start.open_catalogue(str(path), **seams))
        return conns[-1]

    return make


def committed(path):
    """What another reader of the file sees: the generation and the recorded disconnects."""
    conn = sqlite3.connect(path)
    try:
        rows = conn.execute("SELECT node, at FROM node_disconnects ORDER BY id").fetchall()
        return store.generation(conn), rows
    finally:
        conn.close()


# --- a transition -------------------------------------------------------------------------------------


def test_each_commit_raises_the_generation_by_one_and_returns_its_effects(path, connection):
    ledger = Ledger(connection(), die=die)
    assert ledger.transition(record_once) == Committed(1, ("recorded",))
    assert committed(path) == (1, [("node-a", "1")])
    assert ledger.transition(record("node-b")) == Committed(2, ("node-b",))
    assert committed(path) == (2, [("node-a", "1"), ("node-b", "at")])


def test_a_precondition_is_checked_against_the_live_catalogue_and_nothing_to_write_commits_nothing(path, connection):
    ledger = Ledger(connection(), die=die)
    ledger.transition(record_once)
    assert ledger.transition(record_once) == Committed(1, ())
    assert ledger.transition(lambda view: Decision(effects=["ack"])) == Committed(1, ("ack",))
    assert committed(path) == (1, [("node-a", "1")])


def test_a_transition_that_refuses_leaves_the_catalogue_as_it_was_and_the_ledger_goes_on(path, connection):
    ledger = Ledger(connection(), die=die)

    def refuse(view):
        raise PermissionError("refused")

    with pytest.raises(PermissionError):
        ledger.transition(refuse)
    assert committed(path) == (0, [])
    assert ledger.transition(record_once).generation == 1


@pytest.mark.parametrize("wrong", [None, [Write(_INSERT, ("node-a", "at"))]], ids=["nothing", "bare-writes"])
def test_a_transition_returns_a_decision(path, connection, wrong):
    ledger = Ledger(connection(), die=die)
    with pytest.raises(TypeError):
        ledger.transition(lambda view: wrong)
    assert committed(path) == (0, [])
    assert ledger.transition(record_once).generation == 1


@pytest.mark.parametrize("table", store.CATALOGUE_TABLES)
def test_only_a_transitions_writes_can_change_a_catalogue_table(connection, agreeing_stores, path, table):
    if table in ("nodes", "runs"):  # a delete of these reads, by its references, what no counted statement may
        agreeing_stores.damaged(path)  # (P.2.4); no writer of the product deletes them
    conn = connection()
    ledger = Ledger(conn, die=die)
    outside = f"DELETE FROM {table}"
    with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
        conn.execute(outside)
    # the same statement, run by a transition, stays refused outside it afterwards
    ledger.transition(lambda view: Decision([Write(f"{outside} WHERE 0")]))
    with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
        conn.execute(f"{outside} WHERE 0")
    with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
        ledger.read(lambda view: view.execute(outside))


@pytest.mark.parametrize("sql", [_INSERT, "COMMIT", "ROLLBACK"])
def test_the_function_of_a_transition_cannot_write_or_end_it(path, connection, sql):
    ledger = Ledger(connection(), die=die)

    def meddle(view):
        view.execute(sql, ("node-a", "at") if sql == _INSERT else ())
        return Decision()

    with pytest.raises(Died, match="not authorized"):
        ledger.transition(meddle)
    assert committed(path) == (0, [])


@pytest.mark.parametrize("enter", ["transition", "read"])
def test_a_transition_cannot_start_another_or_read_through_the_ledger(path, connection, enter):
    ledger = Ledger(connection(), die=die)

    def nest(view):
        getattr(ledger, enter)(record_once)
        return Decision()

    with pytest.raises(RuntimeError):
        ledger.transition(nest)
    assert ledger.transition(record_once).generation == 1


def test_the_ledger_takes_only_an_autocommit_connection(path, conns):
    conns.append(sqlite3.connect(path))
    with pytest.raises(ValueError, match="autocommit"):
        Ledger(conns[-1])


# --- two transitions ----------------------------------------------------------------------------------


class TwoTransitions:
    """One transition held at a barrier between its check and its commit, and a second started then."""

    def __init__(self, ledger: Ledger) -> None:
        self.inside, self.release = threading.Event(), threading.Event()
        self.moved = threading.Event()  # the second one waits for the lock, is checking already, or ended
        self.second_checked = threading.Event()
        self.results: dict[str, Committed | Exception] = {}
        Watched(ledger).waiting.append(self.moved)

        def first(view):
            decision = record_once(view)
            self.inside.set()
            assert self.release.wait(wait_bound())
            return decision

        def second(view):
            self.second_checked.set()
            self.moved.set()
            return record_once(view)

        def run(name, fn, ended):
            try:
                self.results[name] = ledger.transition(fn)
            except Exception as exc:
                self.results[name] = exc
            finally:
                ended.set()

        self.threads = [
            threading.Thread(target=run, args=args)
            for args in (("first", first, self.inside), ("second", second, self.moved))
        ]

    def run(self) -> bool:
        """Whether the second transition checked while the first was inside its own."""
        first, second = self.threads
        first.start()
        assert self.inside.wait(wait_bound())
        second.start()
        assert self.moved.wait(wait_bound())
        interleaved = self.second_checked.is_set()
        if interleaved:
            second.join(wait_bound())
        self.release.set()
        for thread in self.threads:
            thread.join(wait_bound())
            assert not thread.is_alive()
        return interleaved


def assert_never_interleave(ledger, path):
    race = TwoTransitions(ledger)
    seam.reset_hits()
    interleaved = race.run()
    assert race.results == {"first": Committed(1, ("recorded",)), "second": Committed(1, ())}
    assert interleaved is False
    assert committed(path) == (1, [("node-a", "1")])
    assert seam.hits()["ledger_atomic"] == 2


def test_two_transitions_never_interleave(path, connection):
    assert_never_interleave(Ledger(connection(), die=die), path)


def test_two_transitions_never_interleave_on_the_ledger_a_controller_start_makes(tmp_path, path):
    served: list = []

    async def serve(controller, config, ledger):
        ledger._die = die  # a failure here is this test's, not the end of its process
        assert_never_interleave(ledger, path)
        served.append(ledger)

    assert start.main([str(Start(tmp_path, tmp_path, path).config)], serve=serve) == 0
    assert len(served) == 1


def test_without_ledger_atomic_a_second_transition_runs_between_a_check_and_its_commit(path, connection):
    race = TwoTransitions(Ledger(connection(), die=die))
    with seam.disabled("ledger_atomic"):
        seam.reset_hits()
        assert race.run() is True
        assert seam.bypassed() == {"ledger_atomic": 2}
    assert [name for name, _ in committed(path)[1]] == ["node-a", "node-a"]


def test_a_read_waits_for_the_running_transition(connection):
    ledger = Ledger(connection(), die=die)
    inside, release, waiting = threading.Event(), threading.Event(), threading.Event()
    Watched(ledger).waiting.append(waiting)
    seen: list = []

    def held(view):
        inside.set()
        assert release.wait(wait_bound())
        return record_once(view)

    writer = threading.Thread(target=ledger.transition, args=(held,))

    def look():
        seen.append(ledger.read(lambda view: view.generation))
        waiting.set()  # it did not have to wait

    reader = threading.Thread(target=look)
    writer.start()
    assert inside.wait(wait_bound())
    reader.start()
    assert waiting.wait(wait_bound())
    early = list(seen)
    release.set()
    for thread in (writer, reader):
        thread.join(wait_bound())
    assert early == []
    assert seen == [1]


# --- a commit that fails ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fails", "writes"),
    [
        ("BEGIN", [Write(_INSERT, ("node-a", "at"))]),
        ("UPDATE catalogue_meta", [Write(_INSERT, ("node-a", "at"))]),
        ("COMMIT", [Write(_INSERT, ("node-a", "at"))]),
        (None, [Write(_INSERT, ("node-a", "at")), Write(_INSERT, ("node-b", None))]),
        (None, [Write(_INSERT, ("node-a", "at")), *_FAILS_AT_COMMIT]),
    ],
    ids=["begin", "generation", "commit", "a-write", "a-real-commit-failure"],
)
def test_a_failed_commit_releases_no_effect_and_ends_the_ledger(
    path, connection, agreeing_stores, fails, writes
):
    if _FAILS_AT_COMMIT[0] in writes:  # no writer defers a check: the journal keeps what no catalogue takes
        agreeing_stores.damaged(path)
    conn = connection(connect=functools.partial(sqlite3.connect, factory=Failing))
    ledger = Ledger(conn, die=die)
    conn.fails = fails
    sent: list = []
    with pytest.raises(Died):
        sent.extend(ledger.transition(lambda view: Decision(writes, ["frame"])).effects)
    assert sent == []
    assert committed(path) == (0, [])
    conn.fails = None
    with pytest.raises(LedgerFailed):
        ledger.transition(record_once)
    with pytest.raises(LedgerFailed):
        ledger.read(lambda view: view.generation)


def test_a_die_that_returns_still_releases_no_effect(path, connection, agreeing_stores):
    agreeing_stores.damaged(path)  # the deferred check fails the commit behind the journal's entry
    said: list = []
    ledger = Ledger(connection(), die=said.append)
    with pytest.raises(LedgerFailed):
        ledger.transition(lambda view: Decision(_FAILS_AT_COMMIT, ["frame"]))
    assert said == ["IntegrityError: FOREIGN KEY constraint failed"]


# the controller's own start, serving one transition and then "sending" its effects whatever happens
_CHILD = """
import sys
from ralphd.dist.controller import start
from ralphd.dist.controller.ledger import Decision, Write

writes = [Write(sql) for sql in sys.argv.pop(1).split(";") if sql]

async def serve(controller, config, ledger):
    try:
        ledger.transition(lambda view: Decision(writes, ["frame"]))
    except BaseException:
        pass
    finally:
        print("sent", flush=True)

sys.exit(start.main(sys.argv[1:], serve=serve))
"""


@pytest.mark.parametrize(
    ("writes", "status", "sent", "generation"),
    [
        (_FAILS_AT_COMMIT, EXIT_COMMIT_FAILED, "", 0),
        ((Write("DELETE FROM queue"),), 0, "sent\n", 1),
    ],
    ids=["failed-commit", "committed"],
)
def test_a_controller_whose_commit_fails_sends_nothing_and_exits_non_zero(
    tmp_path, path, agreeing_stores, writes, status, sent, generation
):
    if status:
        agreeing_stores.damaged(path)
    command = Start(tmp_path, tmp_path, path)
    done = subprocess.run(
        [sys.executable, "-c", _CHILD, ";".join(write.sql for write in writes), str(command.config)],
        capture_output=True, text=True, timeout=wait_bound(), check=False,
    )
    assert (done.returncode, done.stdout) == (status, sent), done.stderr
    assert done.stderr.startswith("controller: commit_failed: IntegrityError: ") == (status != 0), done.stderr
    assert committed(path) == (generation, [])


# --- the one controller -------------------------------------------------------------------------------


def test_a_second_controller_and_an_init_are_controller_locked_beside_a_running_ledger(tmp_path, path):
    command = Start(tmp_path, tmp_path, path)
    beside: list = []

    async def serve(controller, config, ledger):
        for flags in ((), ("--init",)):
            done = command.child(*flags)
            beside.append((done.returncode, done.stderr.split(": ")[:2]))
        beside.append(ledger.transition(record_once).generation)

    assert start.main([str(command.config)], serve=serve) == 0
    refused = (start.EXIT_REFUSED, ["controller", "controller_locked"])
    assert beside == [refused, refused, 1]
