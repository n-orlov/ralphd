"""The directory that the worker and the launcher of a node both decide by (PRD P.6, P.5.4).

It is ``<run root>/.launcher/authority/``, closed to group and others, and none of it is in a run's
directory, which the run itself can write: a file there decides nothing here [``authority_outside_run``].
Each file is one canonical record, replaced whole and durably (``ralphd.dist.protocol.durable``).
``<r>`` is the SHA-256 of the run id and ``<a>`` that of the assignment id.

====================  ==========  =============================================================
File                  Kind        Holds
====================  ==========  =============================================================
``lock``                          the authority lock: a `flock`, no content
assignments/r/a.json  ASSIGNMENT  what an `assignment` frame gave: `ASSIGNED_FIELDS`
permits/a.json        PERMIT      the request number and how far it got (`PERMIT_STATES`)
refusals/r/a.json     REFUSAL     a refusal of one assignment (`REFUSAL_KINDS`)
fences/r.json         FENCE       the highest epoch of the run that a verdict or an abort ended
floors/r.json         FLOOR       the lowest epoch that may still write into the run's directory
retirement.json       RETIREMENT  the installation's retirement, with the exact list of stops
====================  ==========  =============================================================

A record is found by the names in it, so one that says other names than its place is damaged. A look
that says "not found" is an absence. Everything else that keeps a file from being read, and content that
its fields refuse, is `UnreadableRecord`, never an absence. A file that is read is made durable before
anything rests on it, with its directory: the writer may have died, or its sync failed, after the rename.
So is the directory in which a file is absent, or where that is missing the nearest one above it: one
whose own entry was never confirmed may be there, empty. While such a sync fails, no absence is given.

The authority lock is held from the check that decides until the write in this directory that rests on
it (`AuthorityDir.locked`), and every creation, replacement and removal of a file here but a floor takes
it. Only a listing under it proves that something is absent. The floor is written under the run's lock
instead, and is looked at by its name.

The fence of a run is the highest epoch of it that is known to be over: the higher of its stored fence
and one below the epoch of each assignment stored for it. So the one write of an assignment of epoch n
raises it to n-1, and an assignment at or below it that is not already stored is refused
[``epoch_floor``].
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
from collections.abc import Iterator, Mapping
from typing import Any, NamedTuple

from ralphd.dist.protocol import codec, equality, manifest, private, seam
from ralphd.dist.protocol.durable import (
    REAL,
    Filesystem,
    UnreadableRecord,
    is_there,
    read_record,
    write_record,
)
from ralphd.dist.protocol.frames import array_of, object_of, one_of

AUTHORITY_DIR = os.path.join(".launcher", "authority")  # under the run root
LOCK_FILE = "lock"

PERMIT_STATES: tuple[str, ...] = ("asked", "committed", "consumed", "revoked")
REFUSAL_KINDS: tuple[str, ...] = ("verdict", "abort", "stop")

# what a worker takes from an `assignment` frame, and never changes
ASSIGNED_FIELDS: dict[str, codec.Field] = {
    "run": codec.STR,
    "assignment": codec.STR,
    "job": codec.STR,
    "epoch": codec.POS,
    "node": codec.STR,
    "installation": codec.STR,
    "catalogue": codec.STR,
    "generation": codec.POS,
    "payload": codec.STR,
    "sha256": codec.STR,
}
_ASSIGNMENT_NAMED: dict[str, codec.Field] = {"run": codec.STR, "epoch": codec.POS, "assignment": codec.STR}
PERMIT_FIELDS: dict[str, codec.Field] = {
    **_ASSIGNMENT_NAMED,
    "number": codec.POS,
    "state": one_of(PERMIT_STATES),
    "reason": codec.nullable(codec.STR),  # of `revoked`
}
REFUSAL_FIELDS: dict[str, codec.Field] = {**_ASSIGNMENT_NAMED, "kind": one_of(REFUSAL_KINDS)}
FENCE_FIELDS: dict[str, codec.Field] = {"run": codec.STR, "epoch": codec.POS}
FLOOR_FIELDS: dict[str, codec.Field] = {"run": codec.STR, "floor": codec.POS}
RETIREMENT_FIELDS: dict[str, codec.Field] = {"stops": array_of(object_of(_ASSIGNMENT_NAMED))}


class Kind(NamedTuple):
    """One kind of file here: its directory, its fields and the members that name its file, the run's
    directory first where there are two. The retirement is the one file that no member names."""

    directory: str
    fields: Mapping[str, codec.Field]
    names: tuple[str, ...]


ASSIGNMENT = Kind("assignments", ASSIGNED_FIELDS, ("run", "assignment"))
PERMIT = Kind("permits", PERMIT_FIELDS, ("assignment",))
REFUSAL = Kind("refusals", REFUSAL_FIELDS, ("run", "assignment"))
FENCE = Kind("fences", FENCE_FIELDS, ("run",))
FLOOR = Kind("floors", FLOOR_FIELDS, ("run",))
RETIREMENT = Kind("retirement", RETIREMENT_FIELDS, ())

_RECORD_NAME = re.compile(r"[0-9a-f]{64}\.json\Z")


class Refused(Exception):
    """An assignment that may not be stored: nothing was written."""


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class AuthorityDir:
    """The authority directory of one run root. Nothing is made or read until it is used.

    A write raises `OSError` where it fails, and the new file may then be in place without being
    durable. A read raises `UnreadableRecord`, for a failed sync of what it read as well.
    """

    def __init__(self, run_root: str | os.PathLike[str], *, fs: Filesystem = REAL) -> None:
        self.run_root = os.path.abspath(run_root)
        self.path = os.path.join(self.run_root, AUTHORITY_DIR)
        self.fs = fs

    def path_of(self, kind: Kind, record: Mapping[str, Any]) -> str:
        """The file of `kind` for the names that `record` says."""
        home = self.path
        # disabled, what is kept of a run is kept in its own directory, which the run can write
        if "run" in kind.names and not seam.enabled("authority_outside_run"):
            home = os.path.join(self.run_root, record["run"])
        if not kind.names:
            return os.path.join(home, kind.directory + ".json")
        *above, name = (_digest(record[member]) for member in kind.names)
        return os.path.join(home, kind.directory, *above, name + ".json")

    def read(self, kind: Kind, **names: str) -> dict[str, Any] | None:
        """The record of `kind` that `names` name, durable, or ``None`` where there is none."""
        return self._durable(kind, self.path_of(kind, names))

    def _durable(self, kind: Kind, path: str) -> dict[str, Any] | None:
        record = read_record(path, kind.fields, self.fs)
        if record is None:
            self._confirm(path)
            return None
        if self.path_of(kind, record) != path:
            raise UnreadableRecord(path, "misnamed")
        try:
            fd = self.fs.open_append(path)
            try:
                self.fs.fsync(fd)
            finally:
                self.fs.close(fd)
        except OSError as exc:  # the file was read: whatever this says, it is no absence
            raise UnreadableRecord(path, "io_error", str(exc)) from None
        self._confirm(path)
        return record

    def _confirm(self, path: str) -> None:
        """Make durable the directory that has the name of `path`, or lacks it, after the look at it."""
        try:
            private.confirm_directories(os.path.dirname(path), fs=self.fs)
        except OSError as exc:
            raise UnreadableRecord(path, "io_error", str(exc)) from None

    def _write(self, kind: Kind, record: Mapping[str, Any]) -> None:
        codec.decode_object(dict(record), kind.fields)  # what no reader takes is never written
        path = self.path_of(kind, record)
        private.make_directories(os.path.dirname(path), fs=self.fs)
        write_record(path, record, self.fs)

    @contextlib.contextmanager
    def locked(self) -> Iterator[Held]:
        """Hold the authority lock for the block, waiting while another holds it. It is not taken twice
        by one holder, and no run's lock and no answer is waited for inside."""
        private.make_directories(self.path, fs=self.fs)
        lock = self.fs.lock_file(os.path.join(self.path, LOCK_FILE))
        held = Held(self)
        try:
            yield held
        finally:
            held.authority = None  # nothing is done with it afterwards
            self.fs.unlock(lock)

    def floor(self, run: str) -> int | None:
        """The stored floor of `run`, looked at by its name, with no lock taken."""
        record = self.read(FLOOR, run=run)
        return None if record is None else record["floor"]

    def raise_floor(self, run: str, floor: int) -> None:
        """Make the floor of `run` at least `floor`, durably. The caller holds the run's lock, under
        which alone a floor is written. One that cannot be read is left as it is."""
        stored = self.floor(run)
        if stored is None or stored < floor:
            self._write(FLOOR, {"run": run, "floor": floor})


class Held:
    """What is done under the authority lock (`AuthorityDir.locked`)."""

    def __init__(self, authority: AuthorityDir) -> None:
        self.authority: AuthorityDir | None = authority

    def _holding(self) -> AuthorityDir:
        if self.authority is None:
            raise RuntimeError("the authority lock is not held")
        return self.authority

    def read(self, kind: Kind, **names: str) -> dict[str, Any] | None:
        return self._holding().read(kind, **names)

    def write(self, kind: Kind, record: Mapping[str, Any]) -> None:
        """Replace the record of `kind` that `record` names, in one atomic durable write. Not a floor."""
        if kind == FLOOR:
            raise RuntimeError("a floor is written under its run's lock")
        self._holding()._write(kind, record)

    def listed(self, kind: Kind, run: str) -> list[dict[str, Any]]:
        """Every record of `kind` stored for `run`, each durable; of a kind that has a directory per
        run (`ASSIGNMENT`, `REFUSAL`). A listing that fails, and a record in it that cannot be read,
        is `UnreadableRecord`."""
        authority = self._holding()
        directory = os.path.dirname(authority.path_of(kind, {"run": run, "assignment": ""}))
        try:
            names = authority.fs.list_dir(directory)
        except FileNotFoundError as exc:
            if is_there(directory, authority.fs):  # a link that points nowhere is no absence
                raise UnreadableRecord(directory, "io_error", str(exc)) from None
            names = []
        except OSError as exc:
            raise UnreadableRecord(directory, "io_error", str(exc)) from None
        records = []
        for name in sorted(name for name in names if _RECORD_NAME.match(name)):
            path = os.path.join(directory, name)
            record = authority._durable(kind, path)
            if record is None:  # nothing is removed without the lock
                raise UnreadableRecord(path, "gone")
            records.append(record)
        if not records:
            authority._confirm(os.path.join(directory, ""))
        return records

    def fence(self, run: str) -> int:
        """The highest epoch of `run` that is known to be over, ``0`` for none."""
        stored = self.read(FENCE, run=run)
        below = [assigned["epoch"] - 1 for assigned in self.listed(ASSIGNMENT, run)]
        return max([0 if stored is None else stored["epoch"], *below])

    def raise_fence(self, run: str, epoch: int) -> None:
        """Store that `epoch` of `run` is over, as a verdict or an abort of it says."""
        stored = self.read(FENCE, run=run)
        if stored is None or stored["epoch"] < epoch:
            self.write(FENCE, {"run": run, "epoch": epoch})

    def assign(self, assigned: Mapping[str, Any]) -> None:
        """Store an assignment, which raises its run's fence to the epoch below its own.

        One that is stored already is left as it is. `Refused`, with nothing written, for another one
        under the same assignment id and for an epoch at or below the fence. Whatever of the run cannot
        be read is `UnreadableRecord`: it could bar this one.
        """
        run, epoch, assignment = assigned["run"], assigned["epoch"], assigned["assignment"]
        fence = self.fence(run)
        stored = self.read(ASSIGNMENT, run=run, assignment=assignment)
        if stored is not None:
            if not equality.same_assignment(
                manifest.compared_assignment(stored), manifest.compared_assignment(assigned)
            ):
                raise Refused(f"assignment {assignment} is stored otherwise")
            return
        if epoch <= fence and seam.enabled("epoch_floor"):
            raise Refused(f"epoch {epoch} of run {run} is over: its fence is {fence}")
        self.write(ASSIGNMENT, {name: assigned[name] for name in ASSIGNED_FIELDS})
