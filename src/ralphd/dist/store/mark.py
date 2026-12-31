"""The mark (P.1.3): how many entries of the journal are committed, in a file of its own.

It is one record (`durable`), replaced whole: replacing it is the commit point of a change. It holds its
format number, a state, the journal id, the number of committed entries and the digest at that number,
and while it says ``initialising`` the catalogue id too, so that every retry of ``--init`` uses the same
two ids. No entry is counted before the mark says ``ready``.

A temporary file of a replacement has another name, so it is never read as the mark.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any

from ralphd.dist.protocol import codec
from ralphd.dist.protocol.durable import (
    REAL,
    Filesystem,
    UnreadableRecord,
    read_record,
    write_record,
)

FORMAT = 1
NAME = "mark.json"
READY = "ready"
INITIALISING = "initialising"
UPGRADING = "upgrading"
STATES = (READY, INITIALISING, UPGRADING)

UNREADABLE = "mark_unreadable"
NEWER = "mark_newer_schema"

_FIELDS = {
    "format": codec.POS,
    "state": codec.STR,
    "journal": codec.STR,
    "entries": codec.UINT,
    "digest": codec.nullable(codec.STR),
}
_DIGEST = re.compile(r"[0-9a-f]{64}")


class MarkRefused(Exception):
    """Something is at the mark's path, or may be, and it cannot be taken: `reason` is `UNREADABLE` or
    `NEWER`."""

    def __init__(self, reason: str, path: str, detail: str) -> None:
        super().__init__(f"{reason}: {path}: {detail}")
        self.reason = reason
        self.path = path
        self.detail = detail


@dataclass(frozen=True)
class Mark:
    state: str
    journal: str  # the journal's id
    entries: int = 0  # the committed entries
    digest: str | None = None  # of the last committed one
    catalogue: str | None = None  # the catalogue's id, while initialising


def path_in(marks_dir: str) -> str:
    return os.path.join(marks_dir, NAME)


def read(path: str, fs: Filesystem = REAL) -> Mark | None:
    """The mark at `path`, ``None`` when nothing is there; `MarkRefused` otherwise."""
    try:
        record = read_record(path, None, fs)
    except UnreadableRecord as exc:
        raise MarkRefused(UNREADABLE, path, f"{exc.reason}: {exc.detail}") from None
    if record is None:
        return None
    try:
        # the format first: a newer one may hold what this one refuses
        if codec.POS.check(record.get("format")) > FORMAT:
            raise MarkRefused(NEWER, path, f"format {record['format']}")
        return _mark_of(record)
    except codec.CodecError as exc:
        raise MarkRefused(UNREADABLE, path, str(exc)) from None


def replace(path: str, mark: Mark, fs: Filesystem = REAL) -> None:
    """Make `mark` the mark at `path`, durably. A mark that no reader would take is a `ValueError`,
    before any file is touched. Where this raises `OSError` the replacement has failed and nothing may
    rest on it, though a failure to sync the directory can leave either mark."""
    record: dict[str, Any] = {
        "format": FORMAT,
        "state": mark.state,
        "journal": mark.journal,
        "entries": mark.entries,
        "digest": mark.digest,
    }
    if mark.catalogue is not None:
        record["catalogue"] = mark.catalogue
    _mark_of(record)
    write_record(path, record, fs)


def _mark_of(record: dict[str, Any]) -> Mark:
    state = record.get("state")
    fields = {**_FIELDS, "catalogue": codec.STR} if state == INITIALISING else _FIELDS
    taken = codec.decode_object(record, fields)
    entries, digest = taken["entries"], taken["digest"]
    if state not in STATES:
        raise codec.CodecError("unknown_state", repr(state))
    if not taken["journal"] or taken.get("catalogue") == "":
        raise codec.CodecError("empty_id", "an id is not empty")
    if state == READY:
        if entries < 1 or digest is None or not _DIGEST.fullmatch(digest):
            raise codec.CodecError("no_entry", "a ready mark counts at least the first entry, with its digest")
    elif entries != 0 or digest is not None:
        raise codec.CodecError("early_entry", f"a mark that says {state} counts no entry")
    return Mark(state, taken["journal"], entries, digest, taken.get("catalogue"))
