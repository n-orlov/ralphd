"""Classify a supplied catalogue file without touching it (Decision 8, D.3 rows 2-5 and 7-9).

An ordinary start classifies the file before it opens a listener, the admin socket or any ordinary
connection. Everything here reads a **private copy** of the quiescent catalogue and its ``-wal`` (the
caller holds the controller lock, so no writer exists), opened read-only in a scratch directory this
module creates and removes. The supplied file, its ``-wal`` and its ``-shm`` are only ever opened for
reading: a refusal leaves all three byte for byte as they were, and the ``-shm`` is never read at all
(the copy's own wal-index is rebuilt from the copied ``-wal``).

The reasons, first match wins:

* ``catalogue_path_unsupported``: the path is relative, its final component is a symlink, it has more
  than one hard link, it is not a regular file, or it differs from its ``realpath``. The ``-wal`` must
  not be a symlink or a hard-linked file either.
* ``catalogue_missing``: nothing is at the path.
* ``catalogue_unreadable``: an I/O error reading the file or its ``-wal`` or from the driver, or a
  ``-wal`` that is not a regular file. Once a look has found a file, every error of opening, reading or
  closing it is one, "not found" too: it is no absence.
* ``catalogue_empty``: zero length, or SQLite without the ``catalogue_meta`` table or its row.
* ``catalogue_corrupt``: not SQLite, truncated, a ``-wal`` that is not a WAL, a failing
  ``integrity_check`` or invalid metadata.
* ``catalogue_too_new``: a schema version above this build's newest migration, wherever it is written
  (the main file or only in the ``-wal``). The version is read before the journal mode and before the
  integrity check, so a newer catalogue is never misfiled as unsupported or corrupt.
* ``catalogue_unsupported``: journal mode not WAL, or a schema older than the oldest migration.

A catalogue that passes is a :class:`Classification` with ``reason`` ``None``; the consistency check
(``catalogue_inconsistent``) and the migrations are separate steps on the same private copy.
"""

from __future__ import annotations

import contextlib
import errno
import functools
import os
import sqlite3
import stat
import struct
import tempfile
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from ralphd.dist.protocol.durable import REAL, Filesystem, UnreadableRecord, ranges_of
from ralphd.dist.store.catalogue import MIGRATIONS, Migration, latest_version

MISSING = "catalogue_missing"
EMPTY = "catalogue_empty"
CORRUPT = "catalogue_corrupt"
UNREADABLE = "catalogue_unreadable"
TOO_NEW = "catalogue_too_new"
UNSUPPORTED = "catalogue_unsupported"
PATH_UNSUPPORTED = "catalogue_path_unsupported"

# The start refusals this module raises (the docs check names each one).
REFUSAL_REASONS: tuple[str, ...] = (
    MISSING,
    EMPTY,
    CORRUPT,
    UNREADABLE,
    TOO_NEW,
    UNSUPPORTED,
    PATH_UNSUPPORTED,
)

SQLITE_MAGIC = b"SQLite format 3\x00"
WAL_MAGICS = (0x377F0682, 0x377F0683)
_HEADER = 100
_WAL_HEADER = 32

# sqlite3 primary result codes (the low byte of ``sqlite_errorcode``) that are I/O errors.
_IO_CODES = frozenset({3, 8, 10, 13, 14, 15, 23})  # PERM, READONLY, IOERR, FULL, CANTOPEN, PROTOCOL, AUTH

Connect = Callable[..., sqlite3.Connection]
Copier = Callable[[Path, Path], None]
_CHUNK = 1 << 20


@dataclass(frozen=True)
class Classification:
    """The verdict on one file: ``reason`` is ``None`` when it may be started from."""

    reason: str | None
    detail: str = ""
    catalogue_id: str | None = None
    schema_version: int | None = None
    generation: int | None = None

    @property
    def ok(self) -> bool:
        return self.reason is None


class _Refused(Exception):
    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


def check_path(path: str | os.PathLike[str], fs: Filesystem = REAL) -> Path:
    """The catalogue path as given if it is the one allowed form, else ``catalogue_path_unsupported``.

    Absolute, final component not a symlink, one hard link, a regular file, equal to its
    ``realpath`` (so no symlinked directory above it either). A path nothing exists at is not an
    alias: it passes here and is ``catalogue_missing`` at the next step.
    """
    text = os.fspath(path)
    if not isinstance(text, str) or not text or "\x00" in text or not os.path.isabs(text):
        raise _Refused(PATH_UNSUPPORTED, "the catalogue path must be absolute")
    base = os.path.basename(text)
    if base in ("", ".", ".."):
        raise _Refused(PATH_UNSUPPORTED, "the catalogue path does not name a file")
    # The whole string as supplied, not a normalised piece of it: ``dirname`` and ``Path`` silently drop a
    # doubled separator, a ``.`` component or a trailing slash, so comparing either would let an alias in.
    if os.path.join(os.path.realpath(os.path.dirname(text)), base) != text:
        raise _Refused(PATH_UNSUPPORTED, "the catalogue path is not its own realpath")
    try:
        info = fs.lstat(text)
    except FileNotFoundError:
        return Path(text)
    except OSError as exc:
        raise _Refused(UNREADABLE, f"cannot stat the file: {exc}") from exc
    if stat.S_ISLNK(info.st_mode):
        raise _Refused(PATH_UNSUPPORTED, "the final component is a symlink")
    if not stat.S_ISREG(info.st_mode):
        raise _Refused(PATH_UNSUPPORTED, "the path is not a regular file")
    if info.st_nlink != 1:
        raise _Refused(PATH_UNSUPPORTED, f"the file has {info.st_nlink} hard links")
    if os.path.realpath(text) != text:
        raise _Refused(PATH_UNSUPPORTED, "the catalogue path is not its own realpath")
    return Path(text)


def _copy_file(src: Path, dst: Path, fs: Filesystem = REAL) -> None:
    """Copy by reading ``src``; it is opened for reading only and never written, locked or renamed."""
    with ranges_of(os.fspath(src), fs) as read:
        if read is None:
            raise FileNotFoundError(errno.ENOENT, "gone since the look that found it", os.fspath(src))
        with open(dst, "wb") as writer:
            while piece := read(writer.tell(), writer.tell() + _CHUNK):
                writer.write(piece)


@contextlib.contextmanager
def private_copy(
    path: str | os.PathLike[str],
    *,
    copier: Copier | None = None,
    scratch_dir: str | os.PathLike[str] | None = None,
    fs: Filesystem = REAL,
) -> Iterator[Path]:
    """Yield the path of a private copy of the catalogue (and its ``-wal``), then remove it.

    The scratch directory is new, owner-only and removed on exit, whatever happens. The files are looked
    at and read through ``fs``; ``copier`` is a test's to replace the copying of one. Raises
    ``_Refused``-based errors the classifier maps; the public entry point is :func:`classify`.
    """
    copier = copier or functools.partial(_copy_file, fs=fs)
    source = check_path(path, fs)
    wal = Path(f"{source}-wal")
    try:
        fs.lstat(os.fspath(source))
    except FileNotFoundError:
        raise _Refused(MISSING, "no catalogue file") from None
    except OSError as exc:
        raise _Refused(UNREADABLE, f"cannot stat the file: {exc}") from exc
    try:
        wal_info = fs.lstat(os.fspath(wal))
    except FileNotFoundError:
        wal_info = None
    except OSError as exc:
        raise _Refused(UNREADABLE, f"cannot stat the -wal: {exc}") from exc
    if wal_info is not None:
        if stat.S_ISLNK(wal_info.st_mode):
            raise _Refused(PATH_UNSUPPORTED, "the -wal is a symlink")
        # Type before link count: a directory's link count is the filesystem's business (2 or more on
        # ext4 and tmpfs, 1 on btrfs), and opening a FIFO for reading would block.
        if not stat.S_ISREG(wal_info.st_mode):
            raise _Refused(UNREADABLE, "the -wal is not a regular file")
        if wal_info.st_nlink != 1:
            raise _Refused(PATH_UNSUPPORTED, f"the -wal has {wal_info.st_nlink} hard links")
    with tempfile.TemporaryDirectory(prefix="ralphd-dist-classify-", dir=scratch_dir) as scratch:
        copy = Path(scratch) / "catalogue.db"
        try:
            copier(source, copy)
            if wal_info is not None:
                copier(wal, Path(f"{copy}-wal"))
        except (OSError, UnreadableRecord) as exc:  # "not found" too: the looks found what is copied
            raise _Refused(UNREADABLE, f"cannot read the file or its -wal: {exc}") from exc
        yield copy


def _driver_refusal(exc: sqlite3.Error, step: str) -> _Refused:
    code = getattr(exc, "sqlite_errorcode", None)
    primary = code & 0xFF if isinstance(code, int) else None
    if primary in _IO_CODES:
        return _Refused(UNREADABLE, f"{step}: {exc}")
    return _Refused(CORRUPT, f"{step}: {exc}")  # CORRUPT, NOTADB and every other driver error: fail closed


def _check_headers(copy: Path) -> int:
    """File-level checks that need no SQLite: empty, not SQLite, truncated, a ``-wal`` that is not one.

    Returns the journal mode the main file's header declares (1 rollback, 2 WAL).
    """
    size = copy.stat().st_size
    if size == 0:
        raise _Refused(EMPTY, "zero-length file")
    with open(copy, "rb") as handle:
        head = handle.read(_HEADER)
    if len(head) < _HEADER or head[:16] != SQLITE_MAGIC:
        raise _Refused(CORRUPT, "not a SQLite database (bad or truncated header)")
    page_size = struct.unpack(">H", head[16:18])[0]
    page_size = 65536 if page_size == 1 else page_size
    if page_size < 512 or page_size & (page_size - 1):
        raise _Refused(CORRUPT, f"invalid page size {page_size}")
    change_counter = struct.unpack(">I", head[24:28])[0]
    pages = struct.unpack(">I", head[28:32])[0]
    valid_for = struct.unpack(">I", head[92:96])[0]
    if pages and valid_for == change_counter and size < pages * page_size:
        raise _Refused(CORRUPT, f"truncated: {size} bytes for {pages} pages of {page_size}")
    wal = Path(f"{copy}-wal")
    if wal.exists() and wal.stat().st_size >= _WAL_HEADER:
        with open(wal, "rb") as handle:
            magic = struct.unpack(">I", handle.read(4))[0]
        if magic not in WAL_MAGICS:
            raise _Refused(CORRUPT, "the -wal does not start with a WAL header")
    return head[18]


def _read_meta(conn: sqlite3.Connection) -> tuple[str, int, int]:
    """The catalogue id, schema version and generation, or ``catalogue_empty`` / ``catalogue_corrupt``."""
    has = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='catalogue_meta'").fetchone()
    if has is None:
        raise _Refused(EMPTY, "SQLite without a catalogue_meta table")
    rows = conn.execute("SELECT id, catalogue_id, schema_version, generation FROM catalogue_meta").fetchall()
    if not rows:
        raise _Refused(EMPTY, "SQLite without a catalogue id")
    if len(rows) != 1 or rows[0][0] != 1:
        raise _Refused(CORRUPT, "catalogue_meta does not hold exactly its one row")
    _, cid, version, gen = rows[0]
    if type(cid) is not str or not cid:
        raise _Refused(CORRUPT, "invalid catalogue id")
    if type(version) is not int or version < 0 or type(gen) is not int or gen < 0:
        raise _Refused(CORRUPT, "invalid schema version or generation")
    return cid, version, gen


def classify_copy(
    copy: Path,
    *,
    migrations: Sequence[Migration] = MIGRATIONS,
    connect: Connect = sqlite3.connect,
) -> Classification:
    """Classify an already private copy; it is opened read-only (``mode=ro``, ``query_only``)."""
    try:
        journal = _check_headers(copy)
        newest = latest_version(migrations)
        uri = f"{copy.absolute().as_uri()}?mode=ro"
        try:
            conn = connect(uri, uri=True, isolation_level=None, timeout=0.0)
        except sqlite3.Error as exc:
            raise _driver_refusal(exc, "cannot open the private copy") from exc
        try:
            conn.execute("PRAGMA query_only=ON")
            cid, version, gen = _read_meta(conn)
            if version > newest:
                raise _Refused(TOO_NEW, f"schema version {version} is newer than this build's {newest}")
            if journal != 2:
                raise _Refused(UNSUPPORTED, "journal mode is not WAL")
            if version < 1:
                raise _Refused(UNSUPPORTED, f"schema version {version} is older than the oldest migration")
            result = conn.execute("PRAGMA integrity_check").fetchall()
            if result != [("ok",)]:
                raise _Refused(CORRUPT, f"integrity_check: {result[:3]!r}")
        finally:
            conn.close()
    except _Refused as refused:
        return Classification(refused.reason, refused.detail)
    except sqlite3.Error as exc:
        refused = _driver_refusal(exc, "reading the private copy")
        return Classification(refused.reason, refused.detail)
    except OSError as exc:
        return Classification(UNREADABLE, f"cannot read the private copy: {exc}")
    return Classification(None, "", cid, version, gen)


def classify(
    path: str | os.PathLike[str],
    *,
    migrations: Sequence[Migration] = MIGRATIONS,
    connect: Connect = sqlite3.connect,
    copier: Copier | None = None,
    scratch_dir: str | os.PathLike[str] | None = None,
) -> Classification:
    """Classify the catalogue at ``path`` from a private read-only copy; the original is never changed."""
    try:
        with private_copy(path, copier=copier, scratch_dir=scratch_dir) as copy:
            return classify_copy(copy, migrations=migrations, connect=connect)
    except _Refused as refused:
        return Classification(refused.reason, refused.detail)
