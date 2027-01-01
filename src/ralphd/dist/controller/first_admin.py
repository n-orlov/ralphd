"""The first admin's token (PRD B.6), minted and published once, and its offline recovery.

With ``auth: token``, a start that finds no first-admin mark in the catalogue writes one admin token,
with a life of 7 days, to the configured file, and only then commits its hash, its audit row (principal
``bootstrap``) and the mark. Once the mark is committed no start mints a token again, whatever became
of the token or its file, and the file is not read [``no_token_per_restart``].

**Publishing** is a temporary file in the same directory (``O_EXCL``, ``0600``), fsynced, given its
final name by a rename that replaces nothing, and the directory fsynced; only then the commit. The file
has one name at every moment, so no crash of ours leaves a second link. A temporary file of ours that a
crash left is removed by the next attempt. A file already at the final name is taken only as what a
crash between publishing and committing leaves: a regular file of this user's, mode ``0600``, with one
link, holding a token of this catalogue whose id the catalogue does not know. That token is adopted.
Anything else is `FileUnsafe`, with nothing changed; a second link is so under any name.

One file is replaced, by a rename over it (P.2.5). A crash between the journal's mark and the catalogue
leaves the published token **void**: it never authenticates and sets no first-admin mark. A start replaces
a file that passes the same checks and holds this catalogue's id and the token id of a void first-admin
row. The recovery does so where the void row is one of its own.

A start that also has to migrate asks `check` of the classified copy first, so that it refuses before
the migration.

**Recovery** (`recover`, run by ``--new-admin-token`` under the controller lock) publishes another admin
token of the same life by the same rules to a path its caller names, commits it with an audit row of
principal ``offline``, and sets the mark where it is missing. It asks `check_new` of the classified copy
first. No hold and no stop bars it: they govern runs, not security (B.7).
"""

from __future__ import annotations

import os
import re
import sqlite3
import stat
from typing import Any

from ralphd.dist.controller import audit, tokens
from ralphd.dist.controller.config import BadConfig
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Decision, Ledger, View, Write
from ralphd.dist.controller.writes import now
from ralphd.dist.protocol import seam
from ralphd.dist.protocol.durable import REAL, Filesystem
from ralphd.dist.store import startup

UNSAFE = "first_admin_file_unsafe"
KEY = "first_admin_file"
ACTION = "first_admin"
NAME = "first-admin"
RECOVERY = "new_admin_token"
RECOVERY_NAME = "offline-admin"  # followed by the token id: a name is unique among unrevoked tokens
DAYS = 7
_DAY = 24 * 60 * 60
_LONGEST = 4096  # bytes: no token of ours is near it


class FileUnsafe(Exception):
    """What is at the token file's path is not what a crash of ours could have left there."""


def _marked(look: Any) -> bool:
    return look.execute("SELECT first_admin_generation FROM catalogue_meta WHERE id = 1").fetchone()[0] is not None


def _known(look: Any) -> frozenset[str]:
    return frozenset(row[0] for row in look.execute("SELECT token_id FROM api_tokens").fetchall())


def _voided(look: Any, by: audit.Principal) -> frozenset[str]:
    """The void tokens that `by` made: what a crash between the mark and the catalogue leaves of each."""
    found = look.execute("SELECT token_id FROM api_tokens WHERE void = 1 AND creator = ?", (by.id,))
    return frozenset(row[0] for row in found.fetchall())


def _leftovers(path: str, fs: Filesystem) -> list[str]:
    """The temporary files of ours that publishing `path` left behind."""
    directory, name = os.path.split(path)
    ours = re.compile(rf"\.{re.escape(name)}\.[a-z0-9_]{{8}}\.tmp\Z")
    found = []
    try:
        entries = sorted(os.listdir(directory))
    except FileNotFoundError:
        return []
    for entry in filter(ours.match, entries):
        there = os.path.join(directory, entry)
        status = fs.lstat(there)
        if stat.S_ISREG(status.st_mode) and status.st_uid == os.geteuid():
            found.append(there)
    return found


def _problem(found: os.stat_result) -> str | None:
    """Why the status of the file at the path rules it out."""
    if stat.S_ISLNK(found.st_mode):
        return "is a symlink"
    if not stat.S_ISREG(found.st_mode):
        return "is not a regular file"
    if found.st_nlink != 1:
        return f"has {found.st_nlink} hard links"
    if found.st_uid != os.geteuid():
        return f"belongs to uid {found.st_uid}, not to the service's uid {os.geteuid()}"
    if stat.S_IMODE(found.st_mode) != 0o600:
        return f"has mode {stat.S_IMODE(found.st_mode):04o}, not 0600"
    return None


def _content(path: str) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        return os.read(fd, _LONGEST)
    finally:
        os.close(fd)


def _examine(
    path: str, catalogue_id: str, known: frozenset[str], void: frozenset[str], fs: Filesystem
) -> tuple[tokens.Minted | None, bool]:
    """The token to adopt from the file at `path`, and whether the file is to be replaced, as one that holds
    a token of `void` is; neither when there is no file; else `FileUnsafe`."""
    try:
        found = fs.lstat(path)
    except FileNotFoundError:
        return None, False
    why = _problem(found)
    if why is None:
        data = _content(path)
        token = data[:-1].decode("ascii", "replace")
        named = tokens.named(token) if data.endswith(b"\n") else None
        if named is None:
            why = "does not hold a token"
        elif named[0] != catalogue_id:
            why = "holds another controller's token"
        elif named[1] in void:
            return None, True
        elif named[1] in known:
            why = "holds a token the catalogue already knows"
        else:
            return tokens.Minted(named[1], token), False
    raise FileUnsafe(f"{path} {why}")


def _look(
    path: str, catalogue_id: str, known: frozenset[str], void: frozenset[str], fs: Filesystem
) -> tuple[list[str], tokens.Minted | None, bool]:
    """The leftovers to remove, the token to adopt and whether the file is to be replaced; changes nothing."""
    try:
        return _leftovers(path, fs), *_examine(path, catalogue_id, known, void, fs)
    except OSError as exc:
        raise FileUnsafe(f"{path} cannot be examined: {exc}") from None


def _needed(path: str | None) -> str:
    if path is None:
        raise BadConfig(f"{KEY} is missing: auth token needs a file to write the first admin's token to")
    return path


def check(conn: sqlite3.Connection, catalogue_id: str, version: int, path: str | None, fs: Filesystem = REAL) -> None:
    """Refuse, before anything is migrated, what `start_step` would refuse of the catalogue `conn` reads."""
    migrated = version > 1  # version 1 has neither the mark nor a token
    if migrated and _marked(conn):
        return
    # a catalogue of b1's version has no void token
    void = _voided(conn, audit.BOOTSTRAP) if version > startup.B1_SCHEMA else frozenset()
    _look(_needed(path), catalogue_id, _known(conn) if migrated else frozenset(), void, fs)


def publish(
    path: str, catalogue_id: str, known: frozenset[str], fs: Filesystem = REAL, *, void: frozenset[str] = frozenset()
) -> tokens.Minted:
    """The token that is durably in the file at `path` when this returns: the one a crash left there,
    or a new one, which also takes the place of a file that holds a token of `void`. Its caller commits it."""
    leftovers, adopted, replaces = _look(path, catalogue_id, known, void, fs)
    for there in leftovers:
        fs.unlink(there)
    directory = os.path.dirname(path)
    if adopted is None:
        adopted = tokens.mint(catalogue_id)
        fd, temporary = fs.create_temp(directory, os.path.basename(path))
        try:
            os.fchmod(fd, 0o600)  # whatever the umask
            fs.write(fd, f"{adopted.token}\n".encode("ascii"))
            fs.fsync(fd)
        finally:
            fs.close(fd)
        try:
            (fs.rename if replaces else fs.rename_new)(temporary, path)
        except FileExistsError:
            fs.unlink(temporary)
            raise FileUnsafe(f"{path} appeared while it was being written") from None
    fs.fsync_dir(directory)
    return adopted


def check_new(conn: sqlite3.Connection, catalogue_id: str, path: str, fs: Filesystem = REAL) -> None:
    """Refuse, changing nothing, what `recover` would refuse of the catalogue `conn` reads."""
    _look(path, catalogue_id, _known(conn), _voided(conn, audit.OFFLINE), fs)


def _commit(
    controller: Controller,
    ledger: Ledger,
    minted: tokens.Minted,
    by: audit.Principal,
    action: str,
    name: str,
) -> None:
    """The one commit of a published token: its row, its audit row and, where it is missing, the mark."""
    at = now(controller)
    created = int(controller.clock.time())
    request = audit.Request(by, "offline", action, minted.token_id)

    def record(view: View) -> Decision:
        row = tokens.row_of(
            view, minted, name=name, role="admin", actions=None, creator=by.id,
            created_at=created, expires_at=created + DAYS * _DAY,
        )
        # the journal, whose token is void, sets no mark (P.2.5)
        none = Write(
            "UPDATE catalogue_meta SET first_admin_generation = NULL WHERE id = 1 AND first_admin_generation IS NULL"
        )
        mark = Write(
            "UPDATE catalogue_meta SET first_admin_generation = ? WHERE id = 1 AND first_admin_generation IS NULL",
            (view.next_generation,),
            void=none,
        )
        return Decision([row, mark, *audit.acceptance_rows(view, request, at=at)])

    ledger.transition(record)


def start_step(controller: Controller, ledger: Ledger, path: str | None, fs: Filesystem = REAL) -> None:
    """The step of a start with ``auth: token``, before anything is served."""
    marked, catalogue_id, known, void = ledger.read(
        lambda view: (_marked(view), view.catalogue_id, _known(view), _voided(view, audit.BOOTSTRAP))
    )
    if marked and seam.enabled("no_token_per_restart"):
        return
    minted = publish(_needed(path), catalogue_id, known, fs, void=void)
    _commit(controller, ledger, minted, audit.BOOTSTRAP, ACTION, NAME)


def recover(controller: Controller, ledger: Ledger, path: str, fs: Filesystem = REAL) -> str:
    """Publish a new admin token to `path` and commit it; its id."""
    catalogue_id, known, void = ledger.read(
        lambda view: (view.catalogue_id, _known(view), _voided(view, audit.OFFLINE))
    )
    minted = publish(path, catalogue_id, known, fs, void=void)
    _commit(controller, ledger, minted, audit.OFFLINE, RECOVERY, f"{RECOVERY_NAME}-{minted.token_id}")
    return minted.token_id
