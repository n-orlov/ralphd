"""The one ledger (P.3): the only path that mutates a P.1 catalogue table.

A **transition** is a function of a read-only :class:`View` of the live catalogue that returns a
:class:`Decision`: the writes to make and the effects to release. `Ledger.transition` checks and
writes in one SQLite transaction under one controller-wide lock [``ledger_atomic``], raises the
catalogue generation by one when there is anything to write, and hands the effects back only once
the commit has returned. A decision with no writes commits nothing and keeps the generation; a
function that raises to refuse leaves the catalogue as it was. The function is synchronous: nothing
awaits inside a transition but the store.

A ledger built with :class:`Records` keeps the journal and the mark too (P.2.2): a counted change is
tried in the catalogue's transaction [``tried_before_journal``], appended to the journal
[``journal_first``], committed by replacing the mark [``mark_before_effect``], and only then committed
in the catalogue with the entry's place. A change that writes only what P.2.1 excepts makes no entry.

A decision may ask for a second one (P.2.7), which starts once the first is committed; the effects of
both are handed back after the second. A failure in it ends the process [``second_change_fatal``].

A commit that fails ends the process with :data:`EXIT_COMMIT_FAILED`. Whether it reached the disk is
then unknown, so nothing it would have caused is sent; the next start reads what is there.

The ledger owns its connection. Outside a transition's writes SQLite itself refuses every statement
on it but a read, so a `View`, a listing or any other holder of the connection cannot write.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, NoReturn, TypeVar

from ralphd.dist.protocol import seam
from ralphd.dist.protocol.clock import ControllerTime
from ralphd.dist.protocol.counted import EXCEPTIONS
from ralphd.dist.protocol.durable import REAL, Filesystem
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import journal as journal_mod
from ralphd.dist.store import mark as mark_mod
from ralphd.dist.store import startup

EXIT_COMMIT_FAILED = 3
COMMIT_FAILED = "commit_failed"  # the word the diagnostic of that exit leads with

_READS = frozenset({sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE})
_CHANGES = frozenset({sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE})

T = TypeVar("T")


@dataclass(frozen=True)
class Write:
    """One statement of a transition, run in its transaction."""

    sql: str
    params: Sequence[Any] = ()


@dataclass(frozen=True)
class Decision:
    """What a transition found it must do: the rows to write, the effects they cause, what the writes
    mean in the journal's facts (P.1.2), and a second transition to run once this one is committed."""

    writes: Sequence[Write] = ()
    effects: Sequence[Any] = ()
    facts: Sequence[Mapping[str, Any]] = ()
    then: Transition | None = None


@dataclass(frozen=True)
class Committed:
    """A finished transition. ``generation`` is the one its commit carries, or, when it wrote
    nothing, the catalogue's as it stands."""

    generation: int
    effects: tuple[Any, ...]


class LedgerFailed(Exception):
    """A commit failed: this ledger takes no further transition and no read."""


class View:
    """The live catalogue as a transition sees it, before any of its writes."""

    def __init__(self, conn: sqlite3.Connection, now: int | None = None) -> None:
        self._conn = conn
        self._now = now

    @property
    def now(self) -> int:
        """The clock reading of this change, which its journal entry keeps. A ledger without a journal has
        no clock, so there this raises."""
        if self._now is None:
            raise RuntimeError("a ledger without a journal takes no clock reading")
        return self._now

    def execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        return self._conn.execute(sql, params)

    def rows(self, sql: str, params: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
        return self.execute(sql, params).fetchall()

    def one(self, sql: str, params: Sequence[Any] = ()) -> tuple[Any, ...] | None:
        return self.execute(sql, params).fetchone()

    @property
    def catalogue_id(self) -> str:
        return store.catalogue_id(self._conn)

    @property
    def generation(self) -> int:
        return store.generation(self._conn)

    @property
    def next_generation(self) -> int:
        """The generation this transition's commit will carry, for the rows and frames it causes."""
        return self.generation + 1


Transition = Callable[[View], Decision]


@dataclass(frozen=True)
class Records:
    """The journal and the mark that a ledger keeps beside its catalogue (P.1), as the start left them:
    the catalogue holds the journal's last entry and the mark counts it."""

    journal: journal_mod.Writer
    journal_id: str
    mark: str  # the mark's path
    time: ControllerTime
    fs: Filesystem = REAL  # of the mark; the journal's writer has its own


class _Writes:
    """What SQLite says a statement writes: whether any of it is not excepted by P.2.1."""

    counted = False

    def note(self, action: int, table: str, column: str, *_: object) -> int:
        if action in _CHANGES and table not in EXCEPTIONS.tables:
            excepted = EXCEPTIONS.columns.get(table, frozenset())
            self.counted = self.counted or action != sqlite3.SQLITE_UPDATE or column not in excepted
        return sqlite3.SQLITE_OK


def exit_process(detail: str) -> NoReturn:
    """End the process at once: no handler, ``finally`` or queued callback gets to send anything."""
    try:
        print(f"controller: {COMMIT_FAILED}: {detail}", file=sys.stderr, flush=True)
    finally:
        os._exit(EXIT_COMMIT_FAILED)


def _read_only(action: int, *_: object) -> int:
    return sqlite3.SQLITE_OK if action in _READS else sqlite3.SQLITE_DENY


def _anything(*_: object) -> int:
    return sqlite3.SQLITE_OK


class Ledger:
    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        die: Callable[[str], None] = exit_process,
        records: Records | None = None,
    ) -> None:
        """`conn` is the migrated catalogue's one writing connection, in autocommit mode, and from
        here on the ledger's. `die` is how a failed commit ends the process; a test replaces it. With
        `records` every counted change is journalled, and the catalogue is of schema 3."""
        if conn.isolation_level is not None:
            raise ValueError("the ledger runs its own transactions: the connection is in autocommit mode")
        self._conn = conn
        self._die = die
        self._records = records
        self._lock = threading.Lock()  # the controller-wide lock
        self._owner: int | None = None
        self._failed = False
        conn.set_authorizer(_read_only)

    def read(self, look: Callable[[View], T]) -> T:
        """`look` at the catalogue with no transition running: it sees no half-written one."""
        with self._locked():
            return look(View(self._conn))

    def transition(self, decide: Transition) -> Committed:
        """Run one transition and return its effects, after its commit: after the commit of the second
        change too, where it asks for one."""
        if seam.enabled("ledger_atomic"):
            with self._locked():
                return self._commit(decide)
        # disabled, the preconditions are checked outside the lock and the transaction that writes
        decision = decide(View(self._conn, self._reading()))
        with self._locked():
            return self._commit(lambda view: decision)

    def _reading(self) -> int | None:
        return None if self._records is None else self._records.time.now()

    @contextmanager
    def _locked(self) -> Iterator[None]:
        me = threading.get_ident()
        if self._owner == me:
            raise RuntimeError("a transition cannot start another or read through the ledger")
        with self._lock:
            if self._failed:
                raise LedgerFailed("a commit failed earlier")
            self._owner = me
            try:
                yield
            finally:
                self._owner = None

    def _commit(self, decide: Transition, *, second: bool = False) -> Committed:
        """The change of `decide` and then the second one it asks for, under the one lock (P.2.7)."""
        conn = self._conn
        conn.set_authorizer(_anything)
        try:
            try:
                conn.execute("BEGIN IMMEDIATE")
            except BaseException as exc:
                self._fail(exc)
            conn.set_authorizer(_read_only)  # the function only reads
            try:
                view = View(conn, self._reading())
                generation = view.generation
                decision = decide(view)
                if not isinstance(decision, Decision):
                    raise TypeError(f"a transition returns a Decision, not {type(decision).__name__}")
                writes, effects = tuple(decision.writes), tuple(decision.effects)
                facts, then = tuple(decision.facts), decision.then
                if second and then is not None:
                    raise TypeError("a second change asks for no third")
            except sqlite3.Error as exc:
                self._fail(exc)
            except BaseException:
                self._abandon()  # a refusal: nothing was written
                raise
            try:
                conn.set_authorizer(_anything)
                records, entry = self._records, None
                if records is not None and not seam.enabled("tried_before_journal"):
                    # disabled, the entry is appended before the catalogue has said whether it takes the change
                    untried = [journal_mod.Statement(write.sql, tuple(write.params)) for write in writes]
                    entry = self._journal(view.now, untried, facts)
                statements = []
                for write in writes:
                    noted = _Writes()
                    if records is not None:
                        conn.set_authorizer(noted.note)  # expires a prepared statement, so it is asked again
                    conn.execute(write.sql, write.params)
                    statements.append(journal_mod.Statement(write.sql, tuple(write.params), noted.counted))
                conn.set_authorizer(_anything)
                counted = bool(facts) or any(one.counted for one in statements)
                if writes:
                    generation += 1
                    raise_generation = "UPDATE catalogue_meta SET generation = ? WHERE id = 1"
                    conn.execute(raise_generation, (generation,))
                    statements.append(journal_mod.Statement(raise_generation, (generation,)))
                if records is not None:
                    if counted and entry is None:
                        entry = self._journal(view.now, statements, facts)
                    if entry is not None:
                        startup.set_position(conn, entry.position, entry.digest)
                conn.execute("COMMIT")
            except BaseException as exc:
                self._fail(exc)
        finally:
            conn.set_authorizer(_read_only)
        if then is None:
            return Committed(generation, effects)
        try:
            following = self._commit(then, second=True)
        except BaseException as exc:
            # the first is committed and its effects wait for this one: this is no refusal of the change
            if not self._failed and seam.enabled("second_change_fatal"):
                self._fail(exc)
            raise
        return Committed(following.generation, effects + following.effects)

    def _journal(
        self, clock: int, statements: Sequence[journal_mod.Statement], facts: Sequence[Mapping[str, Any]]
    ) -> journal_mod.Entry:
        """Steps 3 and 4: the entry appended and synced, then the mark, which commits it."""
        journal = self._records.journal
        first = seam.enabled("journal_first")
        if not first:
            entry, _ = journal_mod.encode(journal.position + 1, journal.digest, clock, statements, facts)
            self._move_mark(entry)
        entry = journal.append(clock, statements, facts)
        if first:
            self._move_mark(entry)
        return entry

    def _move_mark(self, entry: journal_mod.Entry) -> None:
        # the commit point: disabled, the effects of a change go out without one
        if seam.enabled("mark_before_effect"):
            records = self._records
            moved = mark_mod.Mark(mark_mod.READY, records.journal_id, entry.position, entry.digest)
            mark_mod.replace(records.mark, moved, records.fs)

    def _abandon(self) -> None:
        self._conn.set_authorizer(_anything)
        try:
            self._conn.execute("ROLLBACK")
        except BaseException as exc:
            self._fail(exc)

    def _fail(self, cause: BaseException) -> NoReturn:
        self._failed = True
        self._die(f"{type(cause).__name__}: {cause}")
        # `die` does not return in production
        raise LedgerFailed(f"a commit failed: {cause}") from cause
