"""The directory that the worker and the launcher of a node both decide by (PRD P.6, P.5.4).

It is ``<run root>/.launcher/authority/``, closed to group and others, and none of it is in a run's
directory, which the run itself can write: a file there decides nothing here [``authority_outside_run``].
Each file is one canonical record, replaced whole and durably (``ralphd.dist.protocol.durable``).
``<r>`` is the SHA-256 of the run id and ``<a>`` that of the assignment id.

====================  ==========  =============================================================
File                  Kind        Holds
====================  ==========  =============================================================
``lock``                          the authority lock: a `flock`, no content
assignments/r/a.json  ASSIGNMENT  what an `assignment` frame gave: `STORED_ASSIGNMENT_FIELDS`
permits/a.json        PERMIT      the request number and how far it got (`PERMIT_STATES`)
refusals/r/a.json     REFUSAL     a refusal of one assignment (`REFUSAL_KINDS`, `REFUSAL_HOLDS`)
refusals/r/a.n.json   REFUSAL     another one beside it, n = 1, 2, ...
fences/r.json         FENCE       the highest epoch of the run that a verdict or an abort ended
floors/r.json         FLOOR       the lowest epoch that may still write into the run's directory
retirement.json       RETIREMENT  the installation's retirement, with the exact list of stops
retirement.n.json     RETIREMENT  another one beside it, n = 1, 2, ...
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

The fence of a run is the highest epoch of it that is known to be over: the highest of its stored fence,
one below the epoch of each assignment stored for it, and the epoch of each refusal of it by a verdict
or an abort. So the one write of an assignment of epoch n raises it to n-1, and an assignment at or below
it that is not already stored is refused [``epoch_floor``].

A new request for a start is `Held.request`: under the lock it looks at the permit and at whatever else
can bar the start, and writes the new request number with the permit in one write, so that a permit that
became ``consumed`` meanwhile is never overwritten [``authority_lock``] and no number is used twice
[``request_number``]. Of the permit an absent one, a read error and a damaged one are three things
(`Held.permit`): only "not found" is absent, a read error decides nothing, and a damaged one counts as
``consumed`` [``unread_permit_never_unconsumed``]. Any other file that is there and cannot be read, or
is damaged, bars what it could bar and is not overwritten [``unread_authority_bars``].

A refusal, the retirement among them, is never replaced (`Held.refuse`, `Held.retire`). It is published
only at a name that nothing has (`durable.write_new_record`), so one given again beside a file that cannot
be read, or beside a name that cannot be looked at, takes no file's place: where the publication says that
a name is taken, the next one is tried. Every other failure of the write is a failed write.

That one write takes the refusal: it names the assignment, or for a retirement the installation and each
assignment to stop, and holds what the later records are made from, of an abort its command id and binding
and of a verdict what is owed after it. From it on the assignments it names are barred (`Held.bar`),
whatever their permits still say; `Held.revoke` then says so in each permit.
"""

from __future__ import annotations

import contextlib
import hashlib
import itertools
import os
import re
from collections.abc import Callable, Iterator, Mapping
from typing import Any, NamedTuple

from ralphd.dist.lock import RunLock
from ralphd.dist.protocol import codec, command_records, equality, manifest, private, seam
from ralphd.dist.protocol.durable import (
    REAL,
    Filesystem,
    UnreadableRecord,
    is_there,
    read_record,
    write_new_record,
    write_record,
)
from ralphd.dist.protocol.frames import ABORT_KIND, array_of, object_of, one_of

AUTHORITY_DIR = os.path.join(".launcher", "authority")  # under the run root
LOCK_FILE = "lock"

PERMIT_STATES: tuple[str, ...] = ("asked", "committed", "consumed", "revoked")
# a permit in one of these never becomes anything else
FINAL_PERMIT_STATES: tuple[str, ...] = ("consumed", "revoked")
REFUSAL_KINDS: tuple[str, ...] = ("verdict", "abort", "stop")
# what a verdict owes after it: the stop of an engine that may run, or the report of a record that is finished
OWED: tuple[str, ...] = ("stop", "finished")
# what a refusal holds beside its names and its reason, by its kind
REFUSAL_HOLDS: dict[str, dict[str, codec.Field]] = {
    "verdict": {"owes": one_of(OWED)},
    "abort": {"command": codec.STR, "binding": object_of(command_records.BINDING_FIELDS)},
    "stop": {},
}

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
# what the directory keeps of the frame: those, and the stop timeout the frame came with (P.5.9)
STORED_ASSIGNMENT_FIELDS: dict[str, codec.Field] = {**ASSIGNED_FIELDS, "stop_timeout_seconds": codec.POS}
_ASSIGNMENT_NAMED: dict[str, codec.Field] = {"run": codec.STR, "epoch": codec.POS, "assignment": codec.STR}
PERMIT_FIELDS: dict[str, codec.Field] = {
    **_ASSIGNMENT_NAMED,
    "number": codec.POS,
    "state": one_of(PERMIT_STATES),
    "reason": codec.nullable(codec.STR),  # of `revoked`
}
REFUSAL_FIELDS: dict[str, codec.Field] = {**_ASSIGNMENT_NAMED, "kind": one_of(REFUSAL_KINDS), "reason": codec.STR}
FENCE_FIELDS: dict[str, codec.Field] = {"run": codec.STR, "epoch": codec.POS}
FLOOR_FIELDS: dict[str, codec.Field] = {"run": codec.STR, "floor": codec.POS}
RETIREMENT_FIELDS: dict[str, codec.Field] = {"reason": codec.STR, "stops": array_of(object_of(_ASSIGNMENT_NAMED))}


class Kind(NamedTuple):
    """One kind of file here: its directory, its fields and the members that name its file, the run's
    directory first where there are two. The retirement is the one file that no member names."""

    directory: str
    fields: Mapping[str, codec.Field]
    names: tuple[str, ...]
    # what a record holds beside `fields`, by its ``kind``
    holds: Mapping[str, Mapping[str, codec.Field]] | None = None

    def judged(self, record: Mapping[str, Any]) -> dict[str, Any]:
        """`record` as this kind of file takes it; `CodecError` for any other."""
        fields = self.fields
        if self.holds is not None:
            found = record.get("kind")
            fields = {**fields, **next((more for kind, more in self.holds.items() if kind == found), {})}
        judged = codec.decode_object(dict(record), fields)
        binding = judged.get("binding")
        if binding is not None and (
            binding["kind"] != ABORT_KIND or any(binding[name] != judged[name] for name in _ASSIGNMENT_NAMED)
        ):
            raise codec.CodecError("not_allowed_value", "binding: of another command or assignment")
        return judged


ASSIGNMENT = Kind("assignments", STORED_ASSIGNMENT_FIELDS, ("run", "assignment"))
PERMIT = Kind("permits", PERMIT_FIELDS, ("assignment",))
REFUSAL = Kind("refusals", REFUSAL_FIELDS, ("run", "assignment"), REFUSAL_HOLDS)
FENCE = Kind("fences", FENCE_FIELDS, ("run",))
FLOOR = Kind("floors", FLOOR_FIELDS, ("run",))
RETIREMENT = Kind("retirement", RETIREMENT_FIELDS, ())

_RECORD_NAME = re.compile(r"[0-9a-f]{64}\.json\Z")
_REFUSAL_NAME = re.compile(r"[0-9a-f]{64}(\.[1-9][0-9]*)?\.json\Z")  # also one written beside another
_RETIREMENT_BESIDE = re.compile(r"retirement\.[1-9][0-9]*\.json\Z")
_DIGEST_NAME = re.compile(r"[0-9a-f]{64}\Z")  # of a run's directory
_BESIDE = re.compile(r"\.[1-9][0-9]*(?=\.json\Z)")

# the reasons of an `UnreadableRecord` that say the file was not read; any other says that it was read,
# and refused by the rules of its kind: it is damaged
READ_ERRORS: tuple[str, ...] = ("io_error", "not_a_file", "gone")

# at so many names a look may fail before a refusal is published at the ones after them without a
# look, which the publication needs none of to replace nothing
FAILED_LOOKS = 16


class Refused(Exception):
    """An assignment that may not be stored, or a permit that may not be changed: nothing was written."""


class Survey(NamedTuple):
    """What is stored of assignments and refusals (`Held.survey`)."""

    assignments: list[dict[str, Any]]
    refusals: list[dict[str, Any]]
    retirements: list[dict[str, Any]]
    unread: list[str]  # the files and directories that could not be read
    unread_retirements: list[str]  # those of the retirement among them
    passed_refusals: list[dict[str, Any]]  # as they read, of the assignments whose files were left out


class Permit(NamedTuple):
    """What a permit says (`Held.permit`). A damaged one is ``consumed`` and has no number."""

    state: str  # of `PERMIT_STATES`
    number: int | None


DAMAGED_PERMIT = Permit("consumed", None)


def _slot(path: str, slot: int) -> str:
    """The `slot`-th file of the refusals, or retirements, whose first is at `path`."""
    return f"{path[:-len('.json')]}.{slot}.json" if slot else path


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
        return self._read_at(kind, self.path_of(kind, names))

    def _read_at(self, kind: Kind, path: str) -> dict[str, Any] | None:
        record = self._file_at(kind, path)
        self._confirm(path)  # the directory that has its name, or lacks it
        return record

    def _file_at(self, kind: Kind, path: str) -> dict[str, Any] | None:
        """`_sound`, and what is there and cannot be read is never taken for nothing."""
        try:
            return self._sound(kind, path)
        except UnreadableRecord:
            if kind == PERMIT:
                if seam.enabled("unread_permit_never_unconsumed"):
                    raise
            elif seam.enabled("unread_authority_bars"):
                raise
            return None

    def _durable(self, kind: Kind, path: str) -> dict[str, Any] | None:
        record = self._sound(kind, path)
        self._confirm(path)  # the directory that has its name, or lacks it
        return record

    def _sound(self, kind: Kind, path: str) -> dict[str, Any] | None:
        """The record in the file at `path`, the file synced, its directory not yet."""
        record = read_record(path, None if kind.holds else kind.fields, self.fs)
        if record is None:
            return None
        if kind.holds:
            try:
                record = kind.judged(record)
            except codec.CodecError as exc:
                raise UnreadableRecord(path, exc.reason, exc.detail) from None
        home = _BESIDE.sub("", path) if kind in (REFUSAL, RETIREMENT) else path
        if self.path_of(kind, record) != home:
            raise UnreadableRecord(path, "misnamed")
        try:
            fd = self.fs.open_append(path)
            try:
                self.fs.fsync(fd)
            finally:
                self.fs.close(fd)
        except OSError as exc:  # the file was read: whatever this says, it is no absence
            raise UnreadableRecord(path, "io_error", str(exc)) from None
        return record

    def _confirm(self, path: str) -> None:
        """Make durable the directory that has the name of `path`, or lacks it, after the look at it."""
        try:
            private.confirm_directories(os.path.dirname(path), fs=self.fs)
        except OSError as exc:
            raise UnreadableRecord(path, "io_error", str(exc)) from None

    def _write(self, kind: Kind, record: Mapping[str, Any]) -> None:
        path = self._ready(kind, record, self.path_of(kind, record))
        write_record(path, record, self.fs)

    def _publish(self, kind: Kind, record: Mapping[str, Any], path: str) -> bool:
        """Write `record` at `path` only where nothing is (`write_new_record`)."""
        return write_new_record(self._ready(kind, record, path), record, self.fs)

    def _ready(self, kind: Kind, record: Mapping[str, Any], path: str) -> str:
        kind.judged(record)  # what no reader takes is never written
        private.make_directories(os.path.dirname(path), fs=self.fs)
        return path

    @contextlib.contextmanager
    def locked(self) -> Iterator[Held]:
        """Hold the authority lock for the block, waiting while another holds it. It is not taken twice
        by one holder, and no run's lock and no answer is waited for inside."""
        private.make_directories(self.path, fs=self.fs)
        held = Held(self)
        # held from the check that decides until the write that rests on it
        if seam.enabled("authority_lock"):
            held.lock = self.fs.lock_file(os.path.join(self.path, LOCK_FILE))
        try:
            yield held
        finally:
            held.authority = None  # nothing is done with it afterwards
            if held.lock is not None:
                self.fs.unlock(held.lock)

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
        self.lock: RunLock | None = None

    def _holding(self) -> AuthorityDir:
        if self.authority is None:
            raise RuntimeError("the authority lock is not held")
        return self.authority

    def read(self, kind: Kind, **names: str) -> dict[str, Any] | None:
        return self._holding().read(kind, **names)

    def write(self, kind: Kind, record: Mapping[str, Any]) -> None:
        """Replace the record of `kind` that `record` names, in one atomic durable write. Not a floor, and
        not a refusal or the retirement, which nothing replaces (`refuse`, `retire`).

        What is there and cannot be read is `UnreadableRecord` and stays. `Refused` for a permit that is
        ``consumed`` or ``revoked`` and would become something else.
        """
        if kind == FLOOR:
            raise RuntimeError("a floor is written under its run's lock")
        if kind in (REFUSAL, RETIREMENT):
            raise RuntimeError("a refusal is stored by `refuse` or `retire`, which replaces nothing")
        authority = self._holding()
        names = {name: record[name] for name in kind.names}
        if kind == PERMIT:
            there = self.permit(record["run"], record["epoch"], record["assignment"])
            if there is not None and there.number is None:
                raise UnreadableRecord(authority.path_of(kind, record), "damaged")
            if there is not None and there.state in FINAL_PERMIT_STATES and authority.read(kind, **names) != record:
                raise Refused(f"the permit of {record['assignment']} is {there.state} and stays so")
        else:
            authority.read(kind, **names)
        authority._write(kind, record)

    def permit(self, run: str, epoch: int, assignment: str) -> Permit | None:
        """What the permit of the assignment says: ``None`` where there is none. A read error is
        `UnreadableRecord`: nothing is decided by it. One that was read and is refused, one of another
        run or epoch among them, is `DAMAGED_PERMIT`."""
        authority = self._holding()
        try:
            record = authority.read(PERMIT, assignment=assignment)
            if record is not None and (record["run"], record["epoch"]) != (run, epoch):
                if seam.enabled("unread_permit_never_unconsumed"):
                    raise UnreadableRecord(authority.path_of(PERMIT, record), "misnamed")
                record = None
        except UnreadableRecord as exc:
            if exc.reason in READ_ERRORS:
                raise
            return DAMAGED_PERMIT
        return None if record is None else Permit(record["state"], record["number"])

    def refusals(self, run: str, assignment: str) -> list[dict[str, Any]]:
        """The refusals stored of the assignment, those written beside another included. Whatever of the
        run's refusals cannot be read is `UnreadableRecord`: it could be one of this assignment. The first
        one's name is known, so it is looked at by it, whatever the listing says; the names of those
        beside it are not."""
        first = self.read(REFUSAL, run=run, assignment=assignment)
        listed = [refusal for refusal in self.listed(REFUSAL, run) if refusal["assignment"] == assignment]
        return listed if first is None or first in listed else [first, *listed]

    def refuse(self, refusal: Mapping[str, Any]) -> str:
        """Take a verdict, an abort or a stop of one assignment by one atomic durable write, and say where
        it stands (`_beside`) [``refusal_one_write``]."""
        return self._beside(REFUSAL, refusal)

    def retire(self, retirement: Mapping[str, Any]) -> str:
        """Take the installation's retirement, with its exact list of stops, by one atomic durable write,
        and say where it stands (`_beside`). One with another list is written beside the first: each stop
        that any of them lists is owed."""
        return self._beside(RETIREMENT, retirement)

    def _beside(self, kind: Kind, record: Mapping[str, Any]) -> str:
        """Store a refusal, and say where it stands. It is published only at a name that nothing has, so
        no file is replaced: where there is one already that cannot be read, or that says something else,
        this one is written beside it, and where the publication says that a name is taken the next is
        tried. A name whose look fails is passed over, since something may be there, and after
        `FAILED_LOOKS` such names the later ones are published at without a look. Only a write that fails
        keeps it from being stored: `OSError`, or `UnreadableRecord` where it is there already and its
        directory cannot be synced."""
        authority = self._holding()
        record = dict(record)
        kind.judged(record)
        first = authority.path_of(kind, record)
        failed = 0
        for slot in itertools.count():
            path = _slot(first, slot)
            if failed < FAILED_LOOKS:
                try:
                    there = is_there(path, authority.fs)  # looked at by its name
                except UnreadableRecord:
                    failed += 1
                    continue
                if there:
                    try:
                        stored = authority._file_at(kind, path)
                    except UnreadableRecord:
                        continue  # it stays as it is
                    if stored is not None:
                        if stored != record:
                            continue
                        authority._confirm(path)  # it is taken once its name is durable too
                        return path
            if authority._publish(kind, record, path):
                return path

    def retirements(self) -> list[dict[str, Any]]:
        """The retirements stored, those written beside another included: the first is looked at by its
        name, the others are listed. Whatever of them cannot be read is `UnreadableRecord`."""
        first = self.read(RETIREMENT)
        beside = self._each(RETIREMENT, self._holding().path, _RETIREMENT_BESIDE)
        return ([] if first is None else [first]) + [one for one in beside if one != first]

    def revoke(self, run: str, epoch: int, assignment: str, reason: str) -> None:
        """Mark the permit of a refused assignment ``revoked`` where it was read and is not ``consumed``
        (P.7.2). An absent one, a damaged one, which counts as consumed, and one that is final already
        stay as they are. `UnreadableRecord` for a read error and `OSError` for a failed write: nothing is
        decided, and the caller tries again."""
        permit = self.permit(run, epoch, assignment)
        if permit is None or permit.state in FINAL_PERMIT_STATES:
            return
        self.write(PERMIT, {
            "run": run, "epoch": epoch, "assignment": assignment, "number": permit.number,
            "state": "revoked", "reason": reason,
        })

    def refused(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
        """Every refusal and every retirement stored, of all runs, and whether those are all: ``False``
        where a listing failed or a file could not be read, which the caller looks at again. For what is
        owed after a start, when the names of what was refused are not known; it reads no record of an
        assignment."""
        authority = self._holding()
        root = os.path.join(authority.path, REFUSAL.directory)
        refusals: list[dict[str, Any]] = []
        retirements, complete = self._readable(RETIREMENT, authority.path, _RETIREMENT_BESIDE)
        try:
            runs = self._matching(root, _DIGEST_NAME)
        except UnreadableRecord:
            runs, complete = [], False
        for name in runs:
            found, whole = self._readable(REFUSAL, os.path.join(root, name), _REFUSAL_NAME)
            refusals += found
            complete = complete and whole
        try:
            first = self.read(RETIREMENT)
        except UnreadableRecord:
            first, complete = None, False
        if first is not None:
            retirements.insert(0, first)
        return refusals, retirements, complete

    def assignments(self, run: str) -> tuple[list[dict[str, Any]], bool]:
        """The assignments stored of `run` that can be read, and whether those are all. For what is owed:
        one that cannot be read leaves the others owed what they are."""
        authority = self._holding()
        directory = os.path.dirname(authority.path_of(ASSIGNMENT, {"run": run, "assignment": ""}))
        return self._readable(ASSIGNMENT, directory, _RECORD_NAME)

    def survey(self, passed: Callable[[str], bool]) -> Survey:
        """Every assignment, refusal and retirement stored, each durable, and what of them cannot be
        read. An assignment's files are left out where `passed` says so of their name, the digest of the
        assignment id with ``.json``; of its refusals, those that read well are told apart from the others,
        and nothing may rest on one before it is read durably. The names are not all known, so they are
        listed, under the lock; the first retirement is looked at by its name."""
        authority = self._holding()
        unread: list[str] = []
        assignments: list[dict[str, Any]] = []
        refusals: list[dict[str, Any]] = []
        passed_refusals: list[dict[str, Any]] = []
        for kind, pattern, found in ((ASSIGNMENT, _RECORD_NAME, assignments), (REFUSAL, _REFUSAL_NAME, refusals)):
            root = os.path.join(authority.path, kind.directory)
            for run in self._listed_or(root, _DIGEST_NAME, unread):
                directory = os.path.join(root, run)
                for name in self._listed_or(directory, pattern, unread):
                    if passed(_BESIDE.sub("", name)):
                        if kind == REFUSAL:
                            with contextlib.suppress(UnreadableRecord, codec.CodecError):
                                read = read_record(os.path.join(directory, name), None, authority.fs)
                                passed_refusals += [] if read is None else [kind.judged(read)]
                        continue
                    record = self._read_or(kind, os.path.join(directory, name), unread)
                    if record is not None:
                        found.append(record)
        retirements: list[dict[str, Any]] = []
        unread_retirements: list[str] = []
        names = [RETIREMENT.directory + ".json"]  # known, so it is looked at whatever the listing says
        listed = self._listed_or(authority.path, _RETIREMENT_BESIDE, unread_retirements)
        for name in [*names, *listed]:
            record = self._read_or(RETIREMENT, os.path.join(authority.path, name), unread_retirements)
            if record is not None:
                retirements.append(record)
        return Survey(assignments, refusals, retirements, unread, unread_retirements, passed_refusals)

    def _listed_or(self, directory: str, pattern: re.Pattern[str], unread: list[str]) -> list[str]:
        """`_matching`; a listing that fails is noted in `unread`."""
        try:
            return self._matching(directory, pattern)
        except UnreadableRecord:
            unread.append(directory)
            return []

    def _read_or(self, kind: Kind, path: str, unread: list[str]) -> dict[str, Any] | None:
        """The record at `path`, durable; a file that cannot be read is noted in `unread`."""
        try:
            return self._holding()._durable(kind, path)
        except UnreadableRecord:
            unread.append(path)
            return None

    def stored_refusals(self, run: str, assignment: str) -> tuple[list[dict[str, Any]], bool]:
        """The refusals of the assignment that can be read, and whether all that could be one of it were:
        for what a readable one proves, whatever else stands beside it."""
        authority = self._holding()
        directory = os.path.dirname(authority.path_of(REFUSAL, {"run": run, "assignment": assignment}))
        listed, complete = self._readable(REFUSAL, directory, _REFUSAL_NAME)
        found = [one for one in listed if one["assignment"] == assignment]
        try:
            first = self.read(REFUSAL, run=run, assignment=assignment)
        except UnreadableRecord:
            first, complete = None, False
        if first is not None and first not in found:
            found.insert(0, first)
        return found, complete

    def look(self, path: str) -> None:
        """Look anew at a file or a directory here that could not be read. It returns where that reads
        well and is durable, or is really absent, and raises `UnreadableRecord` otherwise."""
        authority = self._holding()
        if not path.endswith(".json"):
            self._matching(path, _RECORD_NAME)
            authority._confirm(os.path.join(path, ""))
            return
        top = os.path.relpath(path, authority.path).split(os.sep)[0]
        kinds = (ASSIGNMENT, PERMIT, REFUSAL, FENCE, FLOOR)
        authority._durable(next((kind for kind in kinds if kind.directory == top), RETIREMENT), path)

    def followed(self, finished: Callable[[str], bool]) -> tuple[set[str], bool]:
        """The runs with more than one assignment stored, so that one is of a lower epoch, and whether
        those are all: ``False`` as for `refused`. A run is left out where `finished` says of the name of
        each of its files, the digest of the assignment id with ``.json``, that nothing is owed of it. Of
        such a run, and of one with a single assignment, no file is read."""
        authority = self._holding()
        root = os.path.join(authority.path, ASSIGNMENT.directory)
        runs: set[str] = set()
        try:
            directories = [os.path.join(root, name) for name in self._matching(root, _DIGEST_NAME)]
        except UnreadableRecord:
            return runs, False
        complete = True
        for directory in directories:
            try:
                names = self._matching(directory, _RECORD_NAME)
            except UnreadableRecord:
                complete = False
                continue
            if len(names) < 2 or all(finished(name) for name in names):
                continue
            found, _ = self._readable(ASSIGNMENT, directory, _RECORD_NAME)
            runs.update(record["run"] for record in found)
            complete = complete and bool(found)  # else nothing says which run it is
        return runs, complete

    def _readable(
        self, kind: Kind, directory: str, pattern: re.Pattern[str]
    ) -> tuple[list[dict[str, Any]], bool]:
        """`_each`, but of the files that can be read, each durable, and whether those are all: ``False``
        where the listing failed or a file could not be read."""
        records: list[dict[str, Any]] = []
        try:
            names = self._matching(directory, pattern)
        except UnreadableRecord:
            return records, False
        complete = True
        for name in names:
            try:
                record = self._holding()._durable(kind, os.path.join(directory, name))
            except UnreadableRecord:
                record = None
            if record is None:  # nothing is removed without the lock
                complete = False
            else:
                records.append(record)
        return records, complete

    def bar(self, run: str, epoch: int, assignment: str) -> str | None:
        """What beside its permit bars a start of the assignment: ``retirement``, ``refusal``, ``fence``
        or ``floor``, ``None`` for nothing. What of these cannot be read is `UnreadableRecord`."""
        if self.retirements():
            return "retirement"
        if self.refusals(run, assignment):
            return "refusal"
        if epoch <= self.fence(run):
            return "fence"
        floor = self._holding().floor(run)
        return "floor" if floor is not None and epoch < floor else None

    def request(self, run: str, assignment: str) -> dict[str, Any] | None:
        """A new request for a start (P.5.6): write its number and the permit in one atomic write, and say
        what the request names, its run, assignment, epoch and number. It is durable when this returns,
        and only then is it sent.

        ``None``, with nothing written, where none may be made: the assignment is not stored here, its
        permit is ``consumed`` or ``revoked``, or something bars its start (`bar`). `UnreadableRecord`
        where something that decides it was not read: nothing is decided, and it is looked at again.
        """
        assigned = self.read(ASSIGNMENT, run=run, assignment=assignment)
        if assigned is None:
            return None
        epoch = assigned["epoch"]
        permit = self.permit(run, epoch, assignment)
        if permit is not None and permit.state in FINAL_PERMIT_STATES:
            return None
        if self.bar(run, epoch, assignment) is not None:
            return None
        # each request of the assignment has a number of its own, which the permit keeps
        number = permit.number + 1 if permit is not None and seam.enabled("request_number") else 1
        request = {"run": run, "assignment": assignment, "epoch": epoch, "number": number}
        self.write(PERMIT, {**request, "state": "asked", "reason": None})
        return request

    def listed(self, kind: Kind, run: str) -> list[dict[str, Any]]:
        """Every record of `kind` stored for `run`, each durable; of a kind that has a directory per
        run (`ASSIGNMENT`, `REFUSAL`). A listing that fails, and a record in it that cannot be read,
        is `UnreadableRecord`. The lock shuts the writers out for it, so what it lacks is absent."""
        authority = self._holding()
        directory = os.path.dirname(authority.path_of(kind, {"run": run, "assignment": ""}))
        return self._each(kind, directory, _REFUSAL_NAME if kind == REFUSAL else _RECORD_NAME)

    def _each(self, kind: Kind, directory: str, pattern: re.Pattern[str]) -> list[dict[str, Any]]:
        """The records of `kind` in the files of `directory` that `pattern` names (`listed`)."""
        authority = self._holding()
        records = []
        for name in self._matching(directory, pattern):
            path = os.path.join(directory, name)
            try:
                record = authority._durable(kind, path)
            except UnreadableRecord:
                if seam.enabled("unread_authority_bars"):
                    raise
                continue
            if record is None:  # nothing is removed without the lock
                raise UnreadableRecord(path, "gone")
            records.append(record)
        return records

    def _matching(self, directory: str, pattern: re.Pattern[str]) -> list[str]:
        """The names in `directory` that `pattern` names, in order. That there are none rests on a
        directory that is durable, as every absence here does."""
        names = sorted(name for name in self._listing(directory) if pattern.match(name))
        if not names:
            self._holding()._confirm(os.path.join(directory, ""))
        return names

    def _listing(self, directory: str) -> list[str]:
        """The names in `directory`, none where it is not there; `UnreadableRecord` otherwise."""
        authority = self._holding()
        try:
            return self._names(directory)
        except FileNotFoundError as exc:
            if is_there(directory, authority.fs):  # a link that points nowhere is no absence
                raise UnreadableRecord(directory, "io_error", str(exc)) from None
            return []
        except OSError as exc:
            raise UnreadableRecord(directory, "io_error", str(exc)) from None

    def _names(self, directory: str) -> list[str]:
        authority = self._holding()
        # a listing beside a replacement can miss the file: only one under the lock, which every writer
        # of the files listed here takes, shows that a file is absent
        if seam.enabled("listing_never_proves_absence") or self.lock is None:
            return authority.fs.list_dir(directory)
        authority.fs.unlock(self.lock)
        try:
            return authority.fs.list_dir(directory)
        finally:
            self.lock = authority.fs.lock_file(os.path.join(authority.path, LOCK_FILE))

    def fence(self, run: str) -> int:
        """The highest epoch of `run` that is known to be over, ``0`` for none."""
        stored = self.read(FENCE, run=run)
        below = [assigned["epoch"] - 1 for assigned in self.listed(ASSIGNMENT, run)]
        ended = [refusal["epoch"] for refusal in self.listed(REFUSAL, run) if refusal["kind"] != "stop"]
        return max([0 if stored is None else stored["epoch"], *below, *ended])

    def raise_fence(self, run: str, epoch: int) -> None:
        """Store that `epoch` of `run` is over, as a verdict or an abort of it says."""
        stored = self.read(FENCE, run=run)
        if stored is None or stored["epoch"] < epoch:
            self.write(FENCE, {"run": run, "epoch": epoch})

    def assign(self, assigned: Mapping[str, Any]) -> None:
        """Store an assignment, which raises its run's fence to the epoch below its own.

        One that is stored already is left as it is. `Refused`, with nothing written, for another one
        under the same assignment id, for one that was refused, on a retired installation and for an
        epoch at or below the fence. Whatever of the run, or a retirement, cannot be read is
        `UnreadableRecord`: it could bar this one.
        """
        run, epoch, assignment = assigned["run"], assigned["epoch"], assigned["assignment"]
        retired = self.retirements()
        refused = self.refusals(run, assignment)
        fence = self.fence(run)
        stored = self.read(ASSIGNMENT, run=run, assignment=assignment)
        if stored is not None:
            if not equality.same_assignment(
                manifest.compared_assignment(stored), manifest.compared_assignment(assigned)
            ):
                raise Refused(f"assignment {assignment} is stored otherwise")
            return
        if retired:
            raise Refused("the installation is retired")
        if refused:
            raise Refused(f"assignment {assignment} was refused")
        if epoch <= fence and seam.enabled("epoch_floor"):
            raise Refused(f"epoch {epoch} of run {run} is over: its fence is {fence}")
        self.write(ASSIGNMENT, {name: assigned[name] for name in STORED_ASSIGNMENT_FIELDS})
