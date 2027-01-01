"""What a start finds (P.3): the mark, the journal and the catalogue, read into a `startup.Found`.

The caller holds the locks, and everything is read before anything is written: the catalogue, and the
entry that row 14 tries, only on private copies. An error of a look or a read is never taken for
"not there"; it is what the table refuses.
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
from collections.abc import Sequence
from typing import Any

from ralphd.dist.protocol import seam
from ralphd.dist.protocol.durable import REAL, Filesystem, UnreadableRecord, is_absent
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import classify as cls
from ralphd.dist.store import consistency, startup, upgrading
from ralphd.dist.store import journal as journal_mod
from ralphd.dist.store import mark as mark_mod

Migrations = Sequence[store.Migration]


def read(
    paths: startup.Paths, *, init: bool, migrations: Migrations, fs: Filesystem = REAL, **seams: Any
) -> startup.Found:
    """What is at `paths`. `migrations` are those of this build, which give a catalogue its position, and
    `seams` the classifier's (`connect`, `copier`), which a start also opens the catalogue with."""
    found_mark: mark_mod.Mark | mark_mod.MarkRefused | None
    found_journal: journal_mod.Reading | UnreadableRecord | None
    try:
        found_mark = mark_mod.read(paths.mark, fs)
    except mark_mod.MarkRefused as exc:
        # an unreadable mark is never a missing one: a `None` here would say that the look found nothing
        found_mark = exc if seam.enabled("unreadable_mark_refuses") else None
    try:
        found_journal = journal_mod.read(paths.journal, fs)
    except UnreadableRecord as exc:
        found_journal = exc
    entries = found_journal.entries if isinstance(found_journal, journal_mod.Reading) else ()
    found = _catalogue(paths.catalogue, entries, migrations, fs, seams)
    return startup.Found(
        paths, found_mark, found_journal, found, init, one_past_counts=seam.enabled("crash_never_refuses")
    )


def _catalogue(
    path: str, entries: tuple[journal_mod.Entry, ...], migrations: Migrations, fs: Filesystem,
    seams: dict[str, Any],
) -> startup.Catalogue:
    position: int | None = None
    digest: str | None = None
    journal_id: str | None = None
    initial = False
    undrained: str | None = None

    def then(conn: sqlite3.Connection, first: cls.Classification) -> cls.Classification:
        nonlocal position, digest, journal_id, initial, undrained
        if first.schema_version == startup.B1_SCHEMA and (causes := upgrading.refused_causes(conn)):
            undrained = upgrading.b1_refusal(causes)
        if "position" in {column[1] for column in conn.execute("PRAGMA table_info(catalogue_meta)")}:
            position, digest, journal_id = conn.execute(
                "SELECT position, digest, journal_id FROM catalogue_meta WHERE id = 1"
            ).fetchone()
            # of the journal's `init`, where there is one to compare with
            initial = (
                position == 1
                and digest is not None
                and (not entries or entries[0].digest == digest)
                and _dump(conn) == _made(first.catalogue_id or "", digest, migrations)
            )
        return first

    verdict = consistency.inspect(path, migrations=migrations, then=then, fs=fs, **seams)[0]
    wal_alone = False
    reason, detail = verdict.reason, verdict.detail
    if reason == cls.MISSING:
        try:
            wal_alone = not is_absent(f"{path}-wal", fs)
        except OSError as exc:
            reason, detail = cls.UNREADABLE, f"cannot stat the -wal: {exc}"
    fits = None
    if reason is None and position is not None and position == len(entries) - 1:
        try:
            # disabled, an older copy is taken for the entry's predecessor untried
            fits = _fits(path, entries[-1], fs) if seam.enabled("predecessor_fits") else True
        except (cls._Refused, OSError) as exc:  # the first copy was made, so there is a catalogue
            reason, detail = cls.UNREADABLE, f"cannot copy it to try the last entry: {exc}"
    return startup.Catalogue(
        reason, detail, verdict.catalogue_id, verdict.schema_version, position, digest,
        journal_id=journal_id, wal_alone=wal_alone, initial=initial, fits=fits, undrained=undrained,
    )


def _dump(conn: sqlite3.Connection) -> list[str]:
    """The schema and every row of the catalogue of `conn`."""
    return list(conn.iterdump())


def _made(catalogue_id: str, digest: str, migrations: Migrations) -> list[str]:
    """The dump of the catalogue that `--init` makes, beside an `init` entry of that digest."""
    with tempfile.TemporaryDirectory(prefix="ralphd-dist-initial-") as scratch:
        path = os.path.join(scratch, "catalogue.db")
        with open(path, "xb"):
            pass
        conn = store.create_catalogue(path, catalogue_id, migrations)
        try:
            startup.set_position(conn, 1, digest)
            return _dump(conn)
        finally:
            conn.close()


def _fits(path: str, entry: journal_mod.Entry, fs: Filesystem) -> bool:
    """Row 14: whether `entry` applies to a private copy of the catalogue that then passes its check.
    `cls._Refused` or `OSError` where the copy cannot be made."""
    try:
        with cls.private_copy(path, fs=fs) as copy:
            conn = store.open_connection(copy)
            try:
                startup.apply_entry(conn, entry)
                return not consistency.check_consistency(conn)
            finally:
                conn.close()
    except (sqlite3.Error, store.CatalogueUnsupported):
        return False
