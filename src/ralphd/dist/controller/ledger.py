"""The one ledger (P.3): the only path that mutates a P.1 catalogue table.

A **transition** is a function of a read-only :class:`View` of the live catalogue that returns a
:class:`Decision`: the writes to make and the effects to release. `Ledger.transition` checks and
writes in one SQLite transaction under one controller-wide lock [``ledger_atomic``], raises the
catalogue generation by one when there is anything to write, and hands the effects back only once
the commit has returned. A decision with no writes commits nothing and keeps the generation; a
function that raises to refuse leaves the catalogue as it was. The function is synchronous: nothing
awaits inside a transition but the store.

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
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from typing import Any, NoReturn, TypeVar

from ralphd.dist.protocol import seam
from ralphd.dist.store import catalogue as store

EXIT_COMMIT_FAILED = 3
COMMIT_FAILED = "commit_failed"  # the word the diagnostic of that exit leads with

_READS = frozenset({sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE})

T = TypeVar("T")


@dataclass(frozen=True)
class Write:
    """One statement of a transition, run in its transaction."""

    sql: str
    params: Sequence[Any] = ()


@dataclass(frozen=True)
class Decision:
    """What a transition found it must do: the rows to write and the effects they cause."""

    writes: Sequence[Write] = ()
    effects: Sequence[Any] = ()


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

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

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
        lock: AbstractContextManager[Any] | None = None,
    ) -> None:
        """`conn` is the migrated catalogue's one writing connection, in autocommit mode, and from
        here on the ledger's. `die` is how a failed commit ends the process and `lock` the
        controller-wide lock; a test replaces either."""
        if conn.isolation_level is not None:
            raise ValueError("the ledger runs its own transactions: the connection is in autocommit mode")
        self._conn = conn
        self._die = die
        self._lock = threading.Lock() if lock is None else lock
        self._owner: int | None = None
        self._failed = False
        conn.set_authorizer(_read_only)

    def read(self, look: Callable[[View], T]) -> T:
        """`look` at the catalogue with no transition running: it sees no half-written one."""
        with self._locked():
            return look(View(self._conn))

    def transition(self, decide: Transition) -> Committed:
        """Run one transition and return its effects, after its commit."""
        if seam.enabled("ledger_atomic"):
            with self._locked():
                return self._commit(decide)
        # disabled, the preconditions are checked outside the lock and the transaction that writes
        decision = decide(View(self._conn))
        with self._locked():
            return self._commit(lambda view: decision)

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

    def _commit(self, decide: Transition) -> Committed:
        conn = self._conn
        conn.set_authorizer(_anything)
        try:
            try:
                conn.execute("BEGIN IMMEDIATE")
            except BaseException as exc:
                self._fail(exc)
            conn.set_authorizer(_read_only)  # the function only reads
            try:
                view = View(conn)
                generation = view.generation
                decision = decide(view)
                if not isinstance(decision, Decision):
                    raise TypeError(f"a transition returns a Decision, not {type(decision).__name__}")
                writes, effects = tuple(decision.writes), tuple(decision.effects)
            except sqlite3.Error as exc:
                self._fail(exc)
            except BaseException:
                self._abandon()  # a refusal: nothing was written
                raise
            try:
                conn.set_authorizer(_anything)
                if writes:
                    for write in writes:
                        conn.execute(write.sql, write.params)
                    generation += 1
                    conn.execute("UPDATE catalogue_meta SET generation = ? WHERE id = 1", (generation,))
                conn.execute("COMMIT")
            except BaseException as exc:
                self._fail(exc)
        finally:
            conn.set_authorizer(_read_only)
        return Committed(generation, effects)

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
