"""What a worker keeps in its state directory about its work (PRD P.1 worker, P.2 lines 2 and 5-9).

`WorkerRecords` is the only writer. Every write is one `async` method that takes the serializer's
turn, so none runs while a scan is open; `WorkerRecords.scan` is that scan's own turn. A write is
durable when its method returns, and one that finds its record already there makes it durable again
before it says so. No record is deleted.

| Under the state directory | Holds |
|---|---|
| ``format.json`` | the directory's format mark (``ralphd.dist.protocol.upgrade``) |
| ``binding.json`` | the bound catalogue id and the highest generation seen |
| ``attempt.json`` | the connection attempt number |
| ``assignments/<h>.json`` | one assignment record; `<h>` is the SHA-256 of the assignment id |
| ``commands/<h>.key`` | a command id with its run and assignment; `<h>` is the SHA-256 of the id |
| ``commands/<h>.json`` | its log: ``begin``, ``done`` or ``unfinished``, the binding and the reply |
| ``evidence/<id>.json`` | one observation, ``acked`` once its ``evidence_ack`` came |
| ``events/<r>.<epoch>.jsonl`` | the event buffer of one run and epoch; `<r>` is the SHA-256 of the run id |
| ``watermarks/<r>.<epoch>.json`` | the position the controller committed for that run and epoch |
| ``sources/<r>.<epoch>.json`` | that run and epoch's event source (device and inode) as first read |

With an authority directory (``ralphd.dist.protocol.authority_dir``) a refusal, which is a verdict, an
abort, a stop or the installation's retirement, is taken there by one write (`refuse`, `retire`). From it
follow the ``revoked`` permits and the stops that are owed (`owed_stops`), each repeatable. A stop is owed
until its record holds its completion tuple; which are owed is held in memory, and a process that starts
finds them from the refusals and from what its records, by what memory holds of them, leave unfinished.

A record that cannot be read is never defaulted. A command's log that cannot be read is an
``unreadable`` command entry (the controller holds its run ``command_unproven``); any other
unreadable record, and a directory that cannot be listed, fails the scan (`ScanFailed`). The event
buffer alone is appended to: a torn last record was never sent, so reads drop it.

Of each buffer memory holds the seq of its first line, its last record, its length and whether a torn
line ends it (`_Buffer`), and only while the file and its directory are durably there as that says:
a write of it that fails, or a read that finds it unreadable, drops them. Without them the next use
reads the file whole and syncs it and its directory before anything is appended, advertised or sent
on top of it (`WorkerRecords._recover_buffer`). With them the last event is known without a read, and
`next_buffered` reads forward, a line at a time. Judged lines are kept only for a file of at most
`KEPT_LINES` bytes.

A committed position trims a buffer file of at most `TRIM_AT_ONCE` bytes at once. A longer one is
trimmed by a task of its own (`WorkerRecords._trim_later`), in steps that each take the serializer's
turn and read or write at most `TRIM_STEP` bytes of it: they find how much is below the watermark, and
once what they found is half of the file, or all but the last event, judge every line of it from the
first, copy what stays into a new file and put that in the buffer's place. No phase chases what goes on
meanwhile: half is of the file as it was when the finding started, what goes is what was found by then,
and what is left to copy grows by no append, before which as much is copied as it adds. So until then
events below the watermark stay in the file. What an earlier trim read says only where to read on: a line
is judged by the trim that removes it, and one that stays by its copying. An append judges what it has
copied before it writes its event: a line there that cannot be read refuses it.

The files are the truth. Of each assignment record, memory holds where it is and its assignment, run,
epoch and whether it is ``pending``, read from disk when the process starts and changed only once a
write is durable. A fact says where to look: what rests on a record reads that one record. After a
failed write or sync of a record its facts are void: the file is read again, and it and its directory
are made durable before anything is decided by what it says (`durable_assignment`, `pending`). A move
that is owed (`live_owed`, `completion_owed`) is made durable by the write that makes it again, and
until then only the run and epoch of a record that was durably there before are rested on: any other
move confirms the record before it is made or refused. A directory whose creation was not confirmed,
or that was once found not there, is made durable with what it holds before the next use of that. The
events directory is made durable alone: each buffer in it is owed by itself while no facts of it are
held, and no buffer is read but to be judged.

What is owed is removed by the syncs that make it durable, run after the path was read again
(`WorkerRecords._discharge`), or by a write that is durable itself. That last read is the one that
counts: where it cannot read the record, or finds it otherwise than the caller did, nothing rests on
the earlier reading and nothing is written over it. With the directory not there nothing can be
synced, so it stays owed. "Not found" says that a directory or a file is not there; a look that fails
otherwise ends the use, as a read that fails does (`is_there`). Of a command's files, a watermark and a
source nothing is held but that an operation on the file failed: the next reading of it makes it durable
first (`_filed`). A record that was held and is found not there, or cannot be read, has no facts any
more: whatever is found at its path later is made durable before it is used.

Of each evidence entry, memory holds its kind, whether it is acknowledged and a digest of its kind and
body, with the highest id seen: what finds a logged refusal, the unacked entries and the next id, so
that no new entry, ack or refusal reads the log. An entry that is used is read from its file. An unacked
one whose body cannot be read is unreadable, to every use (`_read_evidence`). After a
failed write or sync of an entry, or one found not there, its path is read again and made durable the
same way (where nothing is at it, by the directory's sync) before the next id is taken, any entry is written or anything of the log is sent; while it
cannot be read, none of these is done (`_evidence_unsynced`). One that was durable and became unreadable
stops only what is sent. A `hello` reads every entry.

Of the entries that report a lost history, memory also holds which assignment each is of. A loss is
logged once for an assignment, whatever its case and whoever finds it (`log_lost_history`): an entry that
is there, from a write that failed at its sync or from an earlier link or process, is that report.

A buffer, assignment record or evidence entry that a read found unreadable is remembered until a read
of it finds it whole or finds nothing there; meanwhile no outcome is sent (`found_unreadable`).
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import functools
import hashlib
import os
import re
import stat
import sys
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Generator,
    Iterable,
    Iterator,
    Mapping,
)
from dataclasses import dataclass, field
from typing import Any, NamedTuple, TypeVar

from ralphd.dist.protocol import (
    authority_dir,
    codec,
    command_records,
    equality,
    frames,
    manifest,
    seam,
    upgrade,
)
from ralphd.dist.protocol.authority_dir import ASSIGNED_FIELDS, AuthorityDir
from ralphd.dist.protocol.durable import (
    REAL,
    Filesystem,
    UnreadableRecord,
    is_absent,
    is_temporary,
    is_there,
    ranges_of,
    read_present,
    read_record,
    read_record_in_turns,
    replace,
    status_of,
    sync_file,
    write_record,
)
from ralphd.dist.protocol.frames import object_of, one_of
from ralphd.dist.worker.needs import Looked, Needs
from ralphd.dist.worker.serializer import ScanTurn, Serializer

T = TypeVar("T")

# the largest buffer file whose judged lines are kept, so that the next read does not decode them again
KEPT_LINES = 64 * 1024
# the largest buffer file that a committed position trims at once; a longer one is trimmed later
TRIM_AT_ONCE = 64 * 1024
# the most bytes of a buffer that one step of a delayed trim reads, and the most it writes
TRIM_STEP = 128 * 1024
# the most that a trim or an append copies at one turn of the serializer, and the most that a trim reads of a
# buffer to get to the end of a line, with `_LINE_REST` more: 256 KiB have room for what else is read. A line of
# a buffer has two hashes, a run's name and some numbers, so it is far shorter
_LONGEST_PIECE = 2 * TRIM_STEP - 4096
_LINE_REST = 1024
# the bytes appended while a trim runs after which the event loop gets a turn; with what is copied for one more
# event they stay below 256 KiB
_TOGETHER = 2048
# the bytes a forward read of a buffer asks for first, where it has read no line yet
_FIRST_LINE = 512

BINDING_FILE = "binding.json"
ATTEMPT_FILE = "attempt.json"
ASSIGNMENTS_DIR = "assignments"
COMMANDS_DIR = "commands"
EVIDENCE_DIR = "evidence"
EVENTS_DIR = "events"
WATERMARKS_DIR = "watermarks"
SOURCES_DIR = "sources"
# the records and logs: while no catalogue is bound, none of them holds anything
ENTRY_DIRS: tuple[str, ...] = (ASSIGNMENTS_DIR, COMMANDS_DIR, EVIDENCE_DIR, EVENTS_DIR, WATERMARKS_DIR, SOURCES_DIR)
# those of which a write that failed is itself remembered as owed (`_void`, `evidence_owed`)
_OWED_BY_ENTRY = (ASSIGNMENTS_DIR, EVIDENCE_DIR)

# the states an assignment record may move to; a state never moves back
MOVES: Mapping[str, tuple[str, ...]] = {
    "pending": ("live", "finished", "never_started"),
    "live": ("finished",),
    "finished": (),
    "never_started": (),
}

BINDING_FIELDS: dict[str, codec.Field] = {
    "catalogue": codec.nullable(codec.STR),
    "generation": codec.nullable(codec.UINT),
}
ATTEMPT_FIELDS: dict[str, codec.Field] = {"attempt": codec.POS}
def _bool(value: Any) -> bool:
    if not isinstance(value, bool):
        raise codec.CodecError("not_allowed_value", type(value).__name__)
    return value


# what a record takes from its frame is `ASSIGNED_FIELDS`; the authority directory keeps the stop timeout too
ASSIGNMENT_FIELDS: dict[str, codec.Field] = {
    **ASSIGNED_FIELDS,
    "state": one_of(manifest.RECORD_STATES),
    "completion": codec.nullable(object_of(frames.TUPLE_FIELDS)),
    "reason": codec.nullable(codec.STR),  # of `never_started`: why the launcher never started it
    # whether its engine records history (PRD C.8). A record without the member is a1's
    "history": codec.Field("bool", _bool),
}
BOUND_FIELDS: dict[str, codec.Field] = command_records.BINDING_FIELDS
REPLY_FIELDS: dict[str, codec.Field] = {"answer": codec.STR, "result": codec.STR, "source": codec.STR}
KEY_FIELDS: dict[str, codec.Field] = {"command": codec.STR, "run": codec.STR, "assignment": codec.STR}
COMMAND_FIELDS: dict[str, codec.Field] = {
    "command": codec.STR,
    "state": one_of(("begin", "done", "unfinished")),
    # a log written by a1 has no principal, and reads as legacy
    "binding": codec.Field("binding", command_records.read_binding),
    "reply": codec.nullable(object_of(REPLY_FIELDS)),  # its `result` is canonical JSON text
}


EVIDENCE_FIELDS: dict[str, codec.Field] = {
    "id": codec.POS,
    "kind": codec.STR,
    "body": codec.STR,  # canonical JSON
    "acked": codec.Field("bool", _bool),
}
WATERMARK_FIELDS: dict[str, codec.Field] = {"run": codec.STR, "epoch": codec.POS, "position": codec.UINT}
SOURCE_FIELDS: dict[str, codec.Field] = {"run": codec.STR, "epoch": codec.POS, "device": codec.STR, "inode": codec.STR}
# one buffered event: its source's identity, its line's offsets and hash, and the verified chain up to it
BUFFER_FIELDS: dict[str, codec.Field] = {
    "run": codec.STR,
    "epoch": codec.POS,
    "seq": codec.POS,
    "device": codec.STR,
    "inode": codec.STR,
    "start": codec.UINT,
    "end": codec.UINT,
    "sha256": codec.STR,
    "chain": codec.STR,
}

_HASHED = re.compile(r"([0-9a-f]{64})\.json\Z")
_KEYED = re.compile(r"([0-9a-f]{64})\.(json|key)\Z")
_NUMBERED = re.compile(r"([1-9][0-9]*)\.json\Z")
_BUFFER = re.compile(r"[0-9a-f]{64}\.[1-9][0-9]*\.jsonl\Z")
# the temporary file that a replacement of a buffer writes, and a crash of its process leaves behind
_TRIM_LEFTOVER = re.compile(r"\.[0-9a-f]{64}\.[1-9][0-9]*\.jsonl\.[a-z0-9_]+\.tmp\Z")
_WATERMARK = re.compile(r"[0-9a-f]{64}\.[1-9][0-9]*\.json\Z")


_NOTED = ("assignment", "run", "epoch", "state")  # what the facts of an assignment record are made of


class RecordConflict(Exception):
    """A write that would change what is recorded, or move a state back. The record stands as it was."""


class ScanFailed(Exception):
    """The durable state cannot all be read: no manifest entry can be built from it (P.6)."""


# the answer of an abort that its refusal proves ended the assignment before any process of it (P.8.4)
ABORTED = "aborted"
ABORTED_REPLY: Mapping[str, Any] = {"answer": ABORTED, "result": None, "source": "record"}


class OwedStop(NamedTuple):
    """A stop that is owed: of which assignment, under which command id the launcher is told, and the
    reason its permit is revoked with. One of a fenced copy, which is any but an abort's, says the seconds
    after which its engine is killed (P.7.3), where the authority directory gives them."""

    run: str
    epoch: int
    assignment: str
    command: str
    reason: str
    fenced: bool = False
    stop_timeout_seconds: int | None = None  # of a fenced one, as `owed_stops` gives it


def _own_command(assignment: str) -> str:
    """The command id of a stop that no abort named."""
    return f"refusal:{assignment}"


class _Assigned(NamedTuple):
    """What memory holds of one assignment record, beside whether it is ``pending``."""

    assignment: str
    run: str
    epoch: int


class _Entry(NamedTuple):
    """What memory holds of one evidence entry."""

    acked: bool
    kind: str
    same: str  # the digest of its kind and body (`_sameness`)


@dataclass
class _Front:
    """How much of the front of a buffer was read, in whole lines."""

    size: int = 0
    lines: int = 0


@dataclass
class _Buffer:
    """What memory holds of one buffer, however much it holds."""

    first: int  # the seq of its first line, 0 where it has none
    last: Mapping[str, Any] | None  # its last record
    size: int  # the file's length
    torn: int  # the bytes of a torn last record at its end, which an append removes first
    gone: int = 0  # the bytes trimmed off its front since these facts were made
    # what of its front lies below the watermark, as far as delayed trims have read: it tells when a trim
    # is due, and never that a line can still be read
    below: _Front = field(default_factory=_Front)


@dataclass
class _Trim:
    """How far the delayed trim of one buffer has come (`WorkerRecords._advance_trim`)."""

    run: str
    epoch: int
    of: _Buffer | None = None  # the facts it goes by: with others, it starts over
    # the start of a line past the lines it has judged: one that is longer than what one turn reads, or one that
    # an append reads on in at its next turn. The next append reads that line again from its start: it judges
    # none by what the file held before
    carry: bytes = b""
    until: int | None = None  # the seq of the first line that stays, once it is due
    size: int = 0  # the file's length when it started to measure for the end it is after
    # where the watermark was when half of the file, or all but the last event, was found below it: the
    # trim that this made due is followed by one more at most, up to there
    aim: int = 0
    judged: _Front = field(default_factory=_Front)  # what it has judged of the lines before that
    temp: str = ""  # the new file, while it is not in place
    fd: int | None = None  # that file, while it is written
    at: int = 0  # how far it is read for the copy, `carry` included, counting the bytes trimmed off before
    # lines that it has judged and not written yet, or not all of them: they end where `carry` starts
    out: bytes = b""
    # how much of `out` was read by the turn that wrote it, as it was judged. An append starts over with that,
    # also over what is written
    seen: int = 0
    wrote: int = 0  # how much of `out` is in the new file
    piece: int = 0  # the bytes that a step copies: more once a longer line was appended meanwhile
    kept: _Front = field(default_factory=_Front)  # what it has judged of the lines that stay, as it copies them
    last: Mapping[str, Any] | None = None  # the last of those
    appended: int = 0  # the bytes appended to the buffer since an append gave the event loop a turn


class _CopyFailed(OSError):
    """The new file of a delayed trim could not be written. That says nothing of the buffer."""


@dataclass
class Place:
    """How far one reader has read a buffer forward (`WorkerRecords.next_buffered`)."""

    of: _Buffer | None = None  # the facts it was read by: with others, it starts over
    at: int = 0  # where the next line starts, counting the bytes trimmed off before it
    seq: int | None = None  # of the line before that
    ask: int = _FIRST_LINE  # the bytes to read first: the last line's length, and some


@dataclass(frozen=True)
class LoggedCommand:
    """One command-log entry as a manifest carries it, with the run and assignment it belongs to."""

    run: str
    assignment: str
    entry: Mapping[str, Any]


@dataclass(frozen=True)
class Header:
    """The worker's own part of a `hello`'s header."""

    binding: Mapping[str, Any]
    watermarks: list[Mapping[str, Any]]
    evidence: list[Mapping[str, Any]]  # unacked, oldest first


@dataclass(frozen=True)
class Snapshot:
    """Everything a manifest is built from that is the worker's own."""

    binding: Mapping[str, Any]
    watermarks: list[Mapping[str, Any]]
    evidence: list[Mapping[str, Any]]  # unacked, oldest first
    assignments: list[Mapping[str, Any]]
    commands: list[LoggedCommand]
    buffered: Mapping[tuple[str, int], list[Mapping[str, Any]]]  # by (run, epoch), in seq order


def superseded(record: Mapping[str, Any], records: Iterable[Mapping[str, Any]]) -> bool:
    """Whether `records` hold a later epoch of `record`'s run, which ends its authority
    [``epoch_check``]."""
    later = any(one["run"] == record["run"] and one["epoch"] > record["epoch"] for one in records)
    return later and seam.enabled("epoch_check")


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _body_of(kind: str, text: str) -> Any:
    """An evidence entry's body as it is carried; `codec.CodecError` when it cannot be."""
    body = codec.decode_canonical(text.encode("utf-8"))
    if kind == manifest.BINDING_REFUSAL_KIND:  # a1's names no principal
        body = command_records.read_refusal(body)
    return body


def _sameness(kind: str, text: str) -> str:
    """What two evidence entries of the same observation share."""
    with contextlib.suppress(codec.CodecError):
        text = codec.canonical_dumps(_body_of(kind, text)).decode("utf-8")
    return _digest(f"{kind}\0{text}")


def _writes(step: Callable[..., T]) -> Callable[..., T]:
    """Marks a step of `WorkerRecords` that writes records: it writes nothing over a record that it
    failed to read, also where it passed over that failure and then read the record well
    (`_put`)."""

    @functools.wraps(step)
    def writing(self: WorkerRecords, *args: Any, **kwargs: Any) -> T:
        before = self._writing
        self._writing = set() if before is None else before
        try:
            return step(self, *args, **kwargs)
        finally:
            self._writing = before

    return writing


def _identity(path: str) -> int:
    """The id of the evidence entry filed at `path`."""
    return int(os.path.basename(path).partition(".")[0])


def _unreadable_entry(command: str) -> dict[str, Any]:
    return {"command": command, "state": "unreadable", "binding": None, "reply": None}


class WorkerRecords:
    def __init__(
        self, state_dir: str | os.PathLike[str], *, serializer: Serializer | None = None, fs: Filesystem = REAL,
        format_mark: int = upgrade.FORMAT, authority: AuthorityDir | None = None,
    ) -> None:
        """Make durable what a process before this one left, creating nothing. `format_mark` is the
        format of the state directory's mark that this process is of. Nothing is touched here: that waits
        until `require_format` has judged the mark, and until then everything is owed, as it is after a
        failure. With an `authority` (PRD P.6) an assignment is stored there first and is refused by its
        fence; no process of the product passes one yet."""
        self.authority = authority
        self.state_dir = os.path.abspath(state_dir)
        self.serializer = serializer or Serializer()
        self.fs = fs
        self.format_mark = format_mark
        self._held: dict[str, _Buffer] = {}  # buffer path -> its facts, while it is durably as they say
        self._trims: dict[str, _Trim] = {}  # buffer path -> its delayed trim, while one runs
        self._trimming: set[asyncio.Task[None]] = set()  # the tasks of those
        # what a link may have to send anew, each at the count of its latest change (`changed_since`)
        self._changes = 0
        self._appended: dict[tuple[str, int], int] = {}  # run and epoch an event was appended for
        self._completions: dict[str, int] = {}  # assignment a completion tuple was written for
        self._accepted: dict[str, int] = {}  # assignment a frame made or confirmed a record of
        # where those tasks run, so that they end with what made this; None: in the running loop
        self.task_group: asyncio.TaskGroup | None = None
        # buffer path -> each line it held when last read -> the record that line was found to be; of a
        # file of at most `KEPT_LINES` bytes
        self._lines: dict[str, dict[bytes, dict[str, Any]]] = {}
        self._marking: set[str] = set()  # assignments whose `mark_live` has not succeeded yet
        self._completed: set[str] = set()  # those whose completion tuple this process made durable
        # told when a record that could not be read, or was not there, leaves such a tuple to be made
        # durable again
        self.owed_again: Callable[[], None] | None = None
        # told when a stop may have become owed
        self.stop_due: Callable[[], None] | None = None
        # told when what a refusal owes is taken up again, also with a launcher that was told it
        self.tell_again: Callable[[], None] | None = None
        self._needs = Needs()  # the files of the authority directory that a scan cannot do without
        self._owed: dict[str, OwedStop] = {}  # assignment -> the stop that is owed of it
        self._stop_timeouts: dict[str, int] = {}  # assignment -> its stored stop timeout, once read
        self._unrevoked: set[str] = set()  # those of them whose permit may not say so yet
        self._owed_lower: set[str] = set()  # the runs whose lower epochs are still to be looked up
        # whether every refusal was read that is stored and that this process did not take itself
        self._owed_found = False
        # whether the last `owed_stops` could not read all of what may be owed: a stop it does not say
        # may be owed, and it is to be asked again
        self.owed_unread = False
        self._evidence_synced = False  # whether this process made the logged entries durable
        self._evidence: dict[int, _Entry] = {}  # id -> its facts
        self._same: dict[str, set[int]] = {}  # `_sameness` -> the ids of its entries
        self._unacked: dict[str, set[int]] = {}  # kind -> the ids of its unacked entries
        self._highest = 0  # the highest id of an entry seen or durably written
        self._losses: dict[str, int] = {}  # assignment -> the id of the entry that reports its history lost
        self._seen: set[int] = set()  # the ids of the entries whose facts this process has once held
        self._evidence_void: set[str] = set()  # the entry paths to read again and make durable
        # those of them that a power loss may take back: nothing is written while one cannot be read
        self._evidence_unsynced: set[str] = set()
        self._evidence_loaded = False  # whether every entry's facts were read
        self._assigned: dict[str, _Assigned] = {}  # assignment record path -> its facts
        self._of_run: dict[str, set[str]] = {}  # run -> the paths of its records
        self._pending: set[str] = set()  # the paths of the records last found ``pending``
        self._unfinished: set[str] = set()  # those last found without a completion tuple
        # the paths of the records a look may have something to do for (`owing`)
        self._to_visit: set[str] = set()
        # the record paths to read again and make durable before the next use, with their run where known
        self._void: dict[str, str | None] = {}
        # directories not made durable: made and not yet seen durably there, or found not there
        self._unconfirmed: set[str] = set()
        # those of them that this process made, with nothing in them, and no write since was durable
        self._new: set[str] = set()
        # the commands', watermarks' and sources' files of which a read, a write or a sync failed: each is
        # read well, and it and its directory synced, before the next use of it (`_filed`)
        self._files_owed: set[str] = set()
        # in a step that writes (`_writes`), the paths of the records that it failed to read
        self._writing: set[str] | None = None
        self._loaded = False  # whether every record's facts were read
        # the record and evidence entry paths found unreadable and not read well since; the buffer paths
        # found so, or whose recovery a failed step left owed, and not recovered since
        self._found_unreadable: set[str] = set()
        self._opened = False  # whether `_open` was done
        self._unconfirmed.update(ENTRY_DIRS)  # all is owed until the mark is judged

    def _open(self) -> None:
        """Read the facts of what a process before this one left, and make it durable. Where a sync
        fails, all of it is owed."""
        self._unconfirmed.clear()  # `_settle` says what stays owed
        try:
            with contextlib.suppress(ScanFailed):  # listed again at the first use
                self._load(start=True)
            with contextlib.suppress(ScanFailed):  # as above
                self._load_evidence(start=True)
            self._settle()  # after the reading, so that what was read is durable
        except BaseException:
            self._unconfirmed.update(ENTRY_DIRS)
            raise
        self._opened = True

    def _settle(self) -> None:
        # a record renamed or a line appended but not yet synced when its writer died
        for name in ENTRY_DIRS:
            directory = self._path(name)
            try:
                found = status_of(directory, self.fs)
            except OSError:
                found = None
            if found is None or not stat.S_ISDIR(found.st_mode):
                # owed, also where the look failed: it is made durable before its first use
                self._unconfirmed.add(name)
                continue
            if name == EVENTS_DIR:
                for path in self._buffers(self.fs.list_dir(directory)):
                    self._sync_file(path)
            self.fs.fsync_dir(directory)
        self.fs.fsync_dir(self.state_dir)

    def _buffers(self, entries: list[str]) -> list[str]:
        """The buffers among the `entries` of their directory. One that could not be looked at is left
        out: as every one, it is owed its recovery before its first use."""
        found = []
        for path in (self._path(EVENTS_DIR, entry) for entry in entries if _BUFFER.match(entry)):
            with contextlib.suppress(OSError):
                status = status_of(path, self.fs)
                if status is not None and stat.S_ISREG(status.st_mode):
                    found.append(path)
        return found

    def _discharge(
        self,
        name: str,
        read: Mapping[str, Mapping[str, Any] | None] | None = None,
        moved: Iterable[Mapping[str, Any]] = (),
        *,
        logged: bool = False,
        used: Iterable[str] = (),
        every: bool = False,
        looked: bool = False,
    ) -> dict[str, Mapping[str, Any] | None]:
        """Make durable what is owed in the directory `name`, and only then remove what was owed: a
        durable write apart (`_write_assignment`, `_written`), nothing else removes it.

        `read` holds what the caller read at each assignment record or evidence entry path, ``None`` for
        nothing. Each is read again here: one that cannot be read, or reads otherwise, raises with
        nothing removed (`_read_again`). Each record's file is synced, then the state directory and the
        directory. A directory that is itself owed has all it holds read and synced with it, but the
        events directory: nothing of a buffer is read here, so nothing of one is rested on before
        `_recover_buffer` judged it. In a directory of commands, watermarks or sources, one that cannot
        be read leaves the directory owed, and raises with nothing synced where the caller goes on to
        use it: it is one of `used`, or the caller uses `every` one. `moved` are those of the records whose
        move, to ``live`` or to its tuple, these syncs make durable. `logged` says that the evidence log as a whole is owed. An evidence entry
        path with nothing there is done with once its directory is synced; an assignment record path with
        nothing there stays owed: what is found at it later may not be durable. With the directory not
        there nothing is synced, so nothing is removed. What each path was last read to hold is
        returned. Where it cannot be told whether the directory is there, this raises (`_is_there`).
        `looked` says that the caller saw it there, before it read what these syncs make durable."""
        found = {path: self._read_again(name, path, was) for path, was in (read or {}).items()}
        directory = self._path(name)
        files = [path for path, record in found.items() if record is not None]
        if not looked and not self._is_there(name):
            self._gone(name)
            if not files:
                for path in found:
                    self._note_at(name, path, None)
                return found
        unconfirmed, entries, unread = name in self._unconfirmed, [], {}
        if unconfirmed and name != EVENTS_DIR:
            entries = [entry for entry in self.fs.list_dir(directory) if not is_temporary(entry)]
            if name == ASSIGNMENTS_DIR:
                listed = (os.path.join(directory, entry) for entry in entries if _HASHED.match(entry))
                found.update(self._read_facts(path for path in listed if path not in found))
                files = [path for path, record in found.items() if record is not None]
            elif name == EVIDENCE_DIR:
                listed = [os.path.join(directory, entry) for entry in entries if _NUMBERED.match(entry)]
                found.update(self._read_evidence_facts(path for path in listed if path not in found))
                files = [path for path, record in found.items() if record is not None]
                self._owe_evidence(path for path in listed if path not in found)  # unreadable
            else:
                files, unread = self._read_files(os.path.join(directory, entry) for entry in entries)
                for path in unread if every else used:
                    if path in unread:
                        raise unread[path]
        if name == EVIDENCE_DIR:
            self._owe_evidence(files)  # until the syncs succeed
        for path in files:
            self._sync_file(path)
        self.fs.fsync_dir(self.state_dir)
        self.fs.fsync_dir(directory)
        if not unread:
            self._unconfirmed.discard(name)
            self._new.discard(name)
        if unconfirmed and name == ASSIGNMENTS_DIR:
            self._lose_unlisted(entries)
        elif unconfirmed and name == EVIDENCE_DIR:
            self._lose_unlisted_evidence(entries)
        for path, record in found.items():
            self._note_at(name, path, record)  # before the removal: it owes a held entry that went
            if name == EVIDENCE_DIR:
                self._evidence_durable(path)  # nothing there too: the directory's sync made that durable
            elif record is not None:
                self._void.pop(path, None)
        if logged and not unread:
            self._evidence_synced = True
        for record in moved:
            if record["state"] == "live":
                self._marking.discard(record["assignment"])
            elif record["state"] in manifest.COMPLETE_STATES:
                self._completed.add(record["assignment"])
                self._to_visit.discard(self._assignment_path(record["assignment"]))
        return found

    def _note_at(self, name: str, path: str, record: Mapping[str, Any] | None) -> None:
        """Keep the facts of what was found at `path` in the directory `name`."""
        if name == EVIDENCE_DIR:
            self._note_evidence(_identity(path), record)
        else:
            self._note(path, record)

    def _read_again(self, name: str, path: str, was: Mapping[str, Any] | None) -> dict[str, Any] | None:
        """The record at `path`, which must read as `was`, in as much as `was` holds. No earlier
        reading of one that cannot be read (`UnreadableRecord`), or reads otherwise (`OSError`), may be
        acted on: it has no facts any more."""
        evidence = name == EVIDENCE_DIR
        record = self._read_evidence(_identity(path)) if evidence else self._read_assignment(path)
        if (record is None) != (was is None) or any(record[field] != value for field, value in (was or {}).items()):
            self._note_at(name, path, None)
            if evidence:
                self._owe_evidence([path])
            else:
                self._void[path] = None
            raise OSError(errno.ESTALE, "the record reads otherwise than it just did", path)
        return record

    def _read_facts(self, paths: Iterable[str]) -> dict[str, dict[str, Any] | None]:
        """What `_note` keeps of each assignment record. One that cannot be read becomes void."""
        found: dict[str, dict[str, Any] | None] = {}
        for path in paths:
            with contextlib.suppress(UnreadableRecord):
                record = self._read_assignment(path)
                found[path] = None if record is None else {name: record[name] for name in _NOTED}
        return found

    def _read_files(self, paths: Iterable[str]) -> tuple[list[str], dict[str, UnreadableRecord]]:
        """The regular files among `paths` that could be read, and why each of the others could not, or
        could not be looked at: it may be read later, so its directory stays owed."""
        files, unread = [], {}
        for path in paths:
            try:
                status = status_of(path, self.fs)
                if status is None or not stat.S_ISREG(status.st_mode):
                    continue
                if read_present(path, self.fs) is not None:
                    files.append(path)
            except OSError as exc:
                unread[path] = UnreadableRecord(path, "io_error", str(exc))
            except UnreadableRecord as exc:
                unread[path] = exc
        for path, why in unread.items():
            self._not_read(path, why)
        return files, unread

    def _check(self, name: str, *used: str, every: bool = False) -> None:
        """Before what the directory `name` holds is used, and of it the files at the paths `used`, or
        `every` one: where the recovery of the directory cannot read one of these, the use fails
        (`UnreadableRecord`), also if it could read it a moment later. A directory that is not there is
        owed from now on. One that this process made holds only what its own failed writes left: it stays
        owed, and where each of those is owed by itself, that is what the use waits for."""
        there = self._is_there(name)
        owed = name in self._unconfirmed and not (name in self._new and name in _OWED_BY_ENTRY)
        if owed or not there:
            self._discharge(name, used=used, every=every)

    def _is_there(self, name: str) -> bool:
        """Whether the directory `name` is there. Where the look fails, the entries of it that are to be
        read again could not be: they are found unreadable. So is each buffer, for the events directory:
        what is held of one says that it is durably there."""
        try:
            return is_there(self._path(name), self.fs)
        except UnreadableRecord:
            owed: Iterable[str] = {ASSIGNMENTS_DIR: self._void, EVIDENCE_DIR: self._evidence_void}.get(name, ())
            self._found_unreadable.update(owed)
            if name == EVENTS_DIR:
                self._buffers_unreadable()
            raise

    def _gone(self, name: str) -> None:
        """The directory `name` is not there. Whatever is found there later is owed, read or not."""
        self._unconfirmed.add(name)
        self._new.discard(name)
        if name == EVENTS_DIR:
            self._held.clear()

    def _check_listed(self, name: str) -> None:
        """`_check` before a listing: what cannot be made durable fails the scan, and is never taken
        for a directory that holds nothing. What is listed is used, but for a command's log that cannot
        be read: that is an entry of its own (`_logged`)."""
        try:
            self._check(name, every=name != COMMANDS_DIR)
        except (OSError, UnreadableRecord) as exc:
            raise ScanFailed(f"{self._path(name)} cannot be made durable: {exc}") from None

    # ---- paths ----------------------------------------------------------------------------------

    def _path(self, *parts: str) -> str:
        return os.path.join(self.state_dir, *parts)

    def _assignment_path(self, assignment: str) -> str:
        return self._path(ASSIGNMENTS_DIR, _digest(assignment) + ".json")

    def _command_path(self, command: str, suffix: str = "json") -> str:
        return self._path(COMMANDS_DIR, f"{_digest(command)}.{suffix}")

    def _evidence_path(self, identity: int) -> str:
        return self._path(EVIDENCE_DIR, f"{identity}.json")

    def _buffer_path(self, run: str, epoch: int) -> str:
        return self._path(EVENTS_DIR, f"{_digest(run)}.{epoch}.jsonl")

    def _watermark_path(self, run: str, epoch: int) -> str:
        return self._path(WATERMARKS_DIR, f"{_digest(run)}.{epoch}.json")

    def _source_path(self, run: str, epoch: int) -> str:
        return self._path(SOURCES_DIR, f"{_digest(run)}.{epoch}.json")

    def _directory(
        self, name: str, read: Mapping[str, Mapping[str, Any] | None] | None = None, *, used: Iterable[str] = ()
    ) -> None:
        """Before a write into the directory `name`: it is durably there. One that this makes, and that
        holds nothing, stays owed until that write is durable, which `_written` is then told. `read` and
        `used` are `_discharge`'s: what the write rests on. A write of a command, a watermark or a source
        names at least the file it is to."""
        directory = self._path(name)
        if not self._is_there(name):
            self._gone(name)
            self.fs.make_dir(directory)
            if not self.fs.list_dir(directory):
                self.fs.fsync_dir(self.state_dir)
                self._new.add(name)
                for path, was in (read or {}).items():
                    self._read_again(name, path, was)  # what was read there went with the directory
                return
        if name in self._unconfirmed:
            self._discharge(name, read, used=used, looked=True)

    def _written(self, name: str) -> None:
        """A write into the directory `name` was just made durable: its file, then the directory. One
        that `_directory` made for it, and made durable in the state directory, is no longer owed."""
        if name in self._new:
            self._unconfirmed.discard(name)
            self._new.discard(name)

    def _replace(self, path: str, record: Mapping[str, Any], *used: str) -> None:
        """Write `record` at `path`, resting on what was read there and at the paths `used` beside it."""
        self._directory(os.path.basename(os.path.dirname(path)), used=(path, *used))
        self._files_owed.add(path)  # until the write is durable
        self._put(path, record)
        self._files_owed.discard(path)

    def _filed(self, path: str, fields: Mapping[str, codec.Field]) -> dict[str, Any] | None:
        """The record at `path` in a directory of commands, watermarks or sources, which `_check` was
        called for. Where an operation on the file failed, it is made durable by this reading: nothing
        else says that what was renamed there stays. With its directory not there it stays owed."""
        owed = path in self._files_owed
        self._files_owed.add(path)  # until it is read well
        record = read_record(path, fields, self.fs)
        if owed:
            if record is None and os.path.basename(os.path.dirname(path)) in self._unconfirmed:
                return None
            if record is not None:
                self._sync_file(path)
            self._confirm(path)
        self._files_owed.discard(path)
        return record

    def _not_read(self, path: str, exc: UnreadableRecord) -> None:
        """A step fails to read the record at `path`. One that was read and is damaged is no such failure:
        it stays as it is, and every reading of it says so."""
        if self._writing is not None and exc.reason == "io_error":
            self._writing.add(path)

    def _confirm_filed(self, path: str) -> None:
        """`_confirm` of a file that `_filed` just read, before it is said to be recorded."""
        self._files_owed.add(path)
        self._confirm(path)
        self._files_owed.discard(path)

    def _put(self, path: str, record: Mapping[str, Any]) -> None:
        """Write `record` durably into its directory, which `_directory` was called for."""
        if self._writing is not None and path in self._writing:
            raise OSError(errno.EIO, "this step failed to read what it is about to write over", path)
        write_record(path, record, self.fs)
        self._written(os.path.basename(os.path.dirname(path)))

    def _confirm(self, path: str) -> None:
        """The directory of the record at `path`, and its own entry, are made durable."""
        self.fs.fsync_dir(os.path.dirname(path))
        self.fs.fsync_dir(self.state_dir)

    def _sync_file(self, path: str) -> None:
        sync_file(path, self.fs)

    def _entries(self, name: str) -> list[str]:
        """The names in the directory `name`, none where it is not there. A listing that fails fails the
        scan, as does a link there that points nowhere."""
        directory = self._path(name)
        try:
            try:
                return self.fs.list_dir(directory)
            except FileNotFoundError:
                found = status_of(directory, self.fs)
                if found is not None and stat.S_ISLNK(found.st_mode):
                    raise
                return []
        except OSError as exc:
            if name == EVENTS_DIR:
                self._buffers_unreadable()
            raise ScanFailed(f"{directory} cannot be listed: {exc}") from None

    def _listing(self, name: str, pattern: re.Pattern[str]) -> list[re.Match[str]]:
        """The record names of one directory. One that is no such name fails the scan."""
        directory = self._path(name)
        self._check_listed(name)
        entries = self._entries(name)
        found = []
        for entry in sorted(entries):
            if is_temporary(entry):
                continue
            match = pattern.match(entry)
            if match is None:
                raise ScanFailed(f"{os.path.join(directory, entry)} is no record")
            found.append(match)
        return found

    # ---- the format mark ------------------------------------------------------------------------

    def _undrained(self) -> list[str]:
        """What keeps an a1 or a b1 state directory from being upgraded: each assignment record that is
        neither ``finished`` nor ``never_started``, or cannot be shown to be one of them. A command log
        without its answer is no cause."""
        try:
            matches = self._listing(ASSIGNMENTS_DIR, _HASHED)
        except ScanFailed as exc:
            return [str(exc)]
        causes = []
        for match in matches:
            try:
                record = self._assignment_at(self._path(ASSIGNMENTS_DIR, match.string))
            except UnreadableRecord as exc:
                causes.append(f"an assignment record cannot be read: {exc}")
                continue
            if record is not None and record["state"] not in manifest.COMPLETE_STATES:
                causes.append(upgrade.cause(record["assignment"], record["run"], record["state"]))
        return causes

    def _require_format(self) -> None:
        upgrade.admit(self._path(upgrade.STATE_MARK), self.format_mark, self._undrained, self.fs)
        if not self._opened:
            self._open()

    async def require_format(self) -> None:
        """Before anything else is made of the directory (C.8, B.5): mark one that may be upgraded, and
        raise `upgrade.Refused` for any other that this process may not keep, changing nothing. The mark
        is read and judged before anything in the directory is synced."""
        await self.serializer.write(self._require_format)

    # ---- what a process before this one left ----------------------------------------------------

    def _drop_trim_leftovers(self) -> None:
        directory = self._path(EVENTS_DIR)
        try:
            entries = self.fs.list_dir(directory)
        except FileNotFoundError:
            return
        except OSError as exc:  # no reader takes one for a buffer: the next start tries again
            print(f"worker: {directory} is not listed: {exc}", file=sys.stderr, flush=True)
            return
        for path in (os.path.join(directory, entry) for entry in entries if _TRIM_LEFTOVER.match(entry)):
            try:
                self.fs.unlink(path)
            except OSError as exc:  # as above
                print(f"worker: {path} is not removed: {exc}", file=sys.stderr, flush=True)

    async def drop_trim_leftovers(self) -> None:
        """Remove the files that trims of buffers left behind when their process ended. Only the start of
        the worker process calls this, under its lock and with the format admitted: another process's trim
        may be writing such a file, and opening the records removes nothing."""
        await self.serializer.write(self._drop_trim_leftovers)

    # ---- the binding and the attempt number -----------------------------------------------------

    def binding(self) -> dict[str, Any]:
        """`catalogue` (``None`` while unbound) and `generation`, the highest seen."""
        found = read_record(self._path(BINDING_FILE), BINDING_FIELDS, self.fs)
        return {"catalogue": None, "generation": None} if found is None else found

    def _see_generation(self, generation: int | None, catalogue: str | None = None) -> None:
        held = self.binding()
        if catalogue is not None and held["catalogue"] not in (None, catalogue):
            raise RecordConflict(f"bound to catalogue {held['catalogue']}, not {catalogue}")
        seen = held["generation"]
        if generation is not None and (seen is None or generation > seen):
            seen = generation
        record = {"catalogue": held["catalogue"] if catalogue is None else catalogue, "generation": seen}
        path = self._path(BINDING_FILE)
        if record != held:
            write_record(path, record, self.fs)
        elif is_there(path, self.fs):
            self.fs.fsync_dir(self.state_dir)

    async def bind(self, catalogue: str, generation: int) -> None:
        """Bind the installation to `catalogue`. It never binds to another."""
        await self.serializer.write(lambda: self._see_generation(generation, catalogue))

    async def see_generation(self, generation: int) -> None:
        await self.serializer.write(lambda: self._see_generation(generation))

    def attempt(self) -> int:
        """The attempt number of the last dial, 0 before the first."""
        found = read_record(self._path(ATTEMPT_FILE), ATTEMPT_FIELDS, self.fs)
        return 0 if found is None else found["attempt"]

    def _next_attempt(self) -> int:
        attempt = self.attempt() + 1
        write_record(self._path(ATTEMPT_FILE), {"attempt": attempt}, self.fs)
        return attempt

    async def next_attempt(self) -> int:
        return await self.serializer.write(self._next_attempt)

    async def dial(self, connect: Callable[[int], Awaitable[T]]) -> T:
        """Every dial: the attempt number is incremented, durably, before `connect` is called with it."""
        return await connect(await self.next_attempt())

    # ---- assignment records ---------------------------------------------------------------------

    def assignment(self, assignment: str) -> dict[str, Any] | None:
        """The record as it reads. One whose move is owed may not be durable yet: what decides
        something by it asks `durable_assignment`."""
        return self._assignment_at(self._assignment_path(assignment), self._not_owed)

    def durable_assignment(self, assignment: str) -> dict[str, Any] | None:
        """The record that a decision rests on: read from disk, and made durable first where a write
        or sync of it failed."""
        return self._assignment_at(self._assignment_path(assignment))

    def assignment_in_turns(self, assignment: str, limit: int) -> Generator[bytes, None, dict[str, Any] | None]:
        """`assignment`, with at most `limit` bytes read between two empty pieces: a record holds its job's
        payload, so it may be long.

        This may run in a reader's thread: it adds to what is owed, and leaves the rest to the others."""
        path = self._assignment_path(assignment)
        try:
            record = yield from read_record_in_turns(path, limit, self.fs)
            if record is not None:
                record = self._judged(path, record)
        except UnreadableRecord:
            self._void[path] = None  # no fact of it is rested on until it is read and made durable
            self._found_unreadable.add(path)
            raise
        if record is None:
            if path in self._assigned:
                self._void[path] = None  # as one that cannot be read
            if not is_there(os.path.dirname(path), self.fs):
                self._gone(ASSIGNMENTS_DIR)
            return None
        if path in self._void or path not in self._assigned or ASSIGNMENTS_DIR in self._unconfirmed:
            self._sync_file(path)
            self._confirm(path)
        return record

    def assignment_stamp(self, assignment: str) -> tuple[int, int, int] | None:
        """What changes when the record of `assignment` is written anew, None when there is none: a
        follower reads the record again only then."""
        found = status_of(self._assignment_path(assignment), self.fs)
        return None if found is None else (found.st_ino, found.st_mtime_ns, found.st_size)

    def _assignment_at(
        self, path: str, confirm: Callable[[Mapping[str, Any]], bool] = lambda record: True
    ) -> dict[str, Any] | None:
        """The record at `path`, read from disk and noted. One whose facts are void, or that has none,
        is made durable before it is returned or found absent, unless `confirm` says that the caller
        does that itself: its facts then stay void. So do they while nothing is there."""
        record = self._read_assignment(path)
        if record is not None and path not in self._assigned:
            self._void.setdefault(path, record["run"])
        # void with no run: a reader found it not there or unreadable, or the start did
        if record is not None and self._void.get(path) is not None and not confirm(record):
            return record
        if path in self._void or ASSIGNMENTS_DIR in self._unconfirmed:
            return self._discharge(ASSIGNMENTS_DIR, {path: record})[path]
        else:
            self._note(path, record)
            if record is None:
                self._check(ASSIGNMENTS_DIR)  # which may not be there itself
        return record

    def _read_assignment(self, path: str) -> dict[str, Any] | None:
        """The record at `path` as it reads. One that cannot be read has no facts any more."""
        try:
            record = read_record(path, None, self.fs)
            record = None if record is None else self._judged(path, record)
        except UnreadableRecord as exc:
            self._not_read(path, exc)
            self._lose(path)
            self._void.setdefault(path, None)
            self._found_unreadable.add(path)
            raise
        self._found_unreadable.discard(path)
        return record

    def _lose(self, path: str) -> None:
        """Drop the facts of a record that is not there or cannot be read. Its check is owed until a
        record is found at `path` and made durable, and each use of its run looks for one."""
        held = self._forget(path)
        if held is not None:
            self._void[path] = held.run
            if held.assignment in self._completed:
                self._completed.discard(held.assignment)
                if self.owed_again is not None:
                    self.owed_again()

    def _lose_unlisted(self, entries: Iterable[str]) -> None:
        """`_lose` each record that is held and not among the `entries` of its directory."""
        listed = {self._path(ASSIGNMENTS_DIR, entry) for entry in entries}
        for path in self._assigned.keys() - listed:
            self._lose(path)

    def _forget(self, path: str) -> _Assigned | None:
        held = self._assigned.pop(path, None)
        if held is not None:
            self._pending.discard(path)
            self._unfinished.discard(path)
            self._to_visit.discard(path)
            self._of_run[held.run].discard(path)
            if not self._of_run[held.run]:
                del self._of_run[held.run]
        return held

    def _note(self, path: str, record: Mapping[str, Any] | None) -> None:
        """Keep the facts of the record found at `path`, ``None`` for nothing there."""
        if record is None:
            self._lose(path)
            return
        self._forget(path)
        self._assigned[path] = _Assigned(record["assignment"], record["run"], record["epoch"])
        self._of_run.setdefault(record["run"], set()).add(path)
        if record["state"] == "pending":
            self._pending.add(path)
        if record["state"] not in manifest.COMPLETE_STATES:
            self._unfinished.add(path)
        if record["state"] not in manifest.COMPLETE_STATES or self.completion_owed(record["assignment"]):
            self._to_visit.add(path)

    def _load(self, *, start: bool = False) -> None:
        """Read the facts of every assignment record that has none, and make those records durable: at
        the `start`, `_settle` does. An unreadable one, whose run is unknown, is read again at each use
        of the facts."""
        listed = (self._path(ASSIGNMENTS_DIR, match.string) for match in self._listing(ASSIGNMENTS_DIR, _HASHED))
        found = self._read_facts(path for path in listed if path not in self._assigned)
        if start:
            for path, record in found.items():
                self._note(path, record)
        elif found:
            self._discharge(ASSIGNMENTS_DIR, found)
        self._loaded = True

    def _resolve(self, run: str | None, confirm: Callable[[Mapping[str, Any]], bool]) -> None:
        """Before the facts of `run` are used, those of every run when ``None``: read again each record
        whose facts are void and may be among them."""
        self._check(ASSIGNMENTS_DIR)  # one that came back has its facts read anew
        if not self._loaded:
            self._load()
        for path, of in list(self._void.items()):
            if run is None or of is None or of == run:
                self._assignment_at(path, confirm)

    def _judged(self, path: str, record: dict[str, Any]) -> dict[str, Any]:
        """The record read at `path`, when it is the assignment record that belongs there."""
        try:
            record = codec.decode_object({"history": False, **record}, ASSIGNMENT_FIELDS)
        except codec.CodecError as exc:
            raise UnreadableRecord(path, exc.reason, exc.detail) from None
        if path != self._assignment_path(record["assignment"]):
            raise UnreadableRecord(path, "misnamed")
        if (record["completion"] is not None) != (record["state"] in manifest.COMPLETE_STATES):
            raise UnreadableRecord(path, "completion", f"a {record['state']!r} record and its tuple do not fit")
        return record

    def later(self, run: str, epoch: int) -> list[dict[str, Any]]:
        """The record of the latest epoch of `run` above `epoch`, read from disk, alone in the list;
        empty when there is none (`superseded`). Its run and epoch can be rested on, its state as
        `assignment` gives it."""
        self._resolve(run, self._not_owed)
        found = [(self._assigned[path].epoch, path) for path in self._of_run.get(run, ())]
        for _, path in sorted((one for one in found if one[0] > epoch), reverse=True):
            record = self._assignment_at(path, self._not_owed)
            if record is not None and record["run"] == run and record["epoch"] > epoch:
                return [record]
        return []

    def at_epoch(self, run: str, epoch: int) -> dict[str, Any] | None:
        """The record of `run` at `epoch`, read from disk: as `later`'s, its run and epoch can be
        rested on, its state as `assignment` gives it."""
        self._resolve(run, self._not_owed)
        for path in sorted(path for path in self._of_run.get(run, ()) if self._assigned[path].epoch == epoch):
            record = self._assignment_at(path, self._not_owed)
            if record is not None and (record["run"], record["epoch"]) == (run, epoch):
                return record
        return None

    def assigned(self, run: str, epoch: int) -> str | None:
        """The assignment of `run` at `epoch` as the facts have it, None where they have none: no file is
        read."""
        for path in sorted(self._of_run.get(run, ())):
            if self._assigned[path].epoch == epoch:
                return self._assigned[path].assignment
        return None

    def pending(self) -> list[str]:
        """The assignments whose record was last found ``pending``, in the order of `assignments`."""
        self._resolve(None, lambda record: True)  # the state decides here
        return [self._assigned[path].assignment for path in sorted(self._pending)]

    def assignments(self) -> list[dict[str, Any]]:
        return self._every_record(self._not_owed)

    def owing(self) -> list[dict[str, Any]]:
        """The records a look may have something to do for, in the order of `assignments`: those last
        found ``pending`` or ``live``, and those with a tuple this process has not made durable. Each is
        read from disk. Of the others, only one that is owed a new reading is read."""
        self._resolve(None, self._not_owed)
        found = [self._assignment_at(path, self._not_owed) for path in sorted(self._to_visit)]
        return [record for record in found if record is not None]

    def _not_owed(self, record: Mapping[str, Any]) -> bool:
        """Whether a read confirms a void `record` itself. One whose move to ``live`` or whose tuple is
        owed, and which was durably there before that move, is left to the write that makes the move
        again."""
        assignment = record["assignment"]
        if self._assignment_path(assignment) not in self._assigned:  # it was never seen durably there
            return True
        if record["state"] in manifest.COMPLETE_STATES:
            return not self.completion_owed(assignment)
        return not self.live_owed(assignment)

    def _every_record(self, confirm: Callable[[Mapping[str, Any]], bool]) -> list[dict[str, Any]]:
        records = []
        matches = self._listing(ASSIGNMENTS_DIR, _HASHED)
        self._lose_unlisted(match.string for match in matches)
        for match in matches:
            record = self._assignment_at(self._path(ASSIGNMENTS_DIR, match.string), confirm)
            if record is None:
                raise ScanFailed(f"{match.string} went while it was read")
            records.append(record)
        return records

    @_writes
    def _accept(self, frame: Mapping[str, Any]) -> dict[str, Any]:
        assigned = codec.decode_object({name: frame[name] for name in ASSIGNED_FIELDS}, ASSIGNED_FIELDS)
        if superseded(assigned, self.later(assigned["run"], assigned["epoch"])):
            raise RecordConflict(f"assignment {assigned['assignment']} is of an older epoch of its run")
        if self.authority is not None:
            self._owed_lower.add(assigned["run"])  # a lower epoch is owed its stop from that write on
            try:
                # first: the record follows from it
                self._store_authority({**assigned, "stop_timeout_seconds": frame["stop_timeout_seconds"]})
            finally:
                self._stop_due()  # whatever becomes of the record, and of a write whose outcome is open
        self._see_generation(assigned["generation"])
        path = self._assignment_path(assigned["assignment"])
        held = self._assignment_at(path)  # confirmed, where its facts were void
        if held is None:
            held = {**assigned, "state": "pending", "completion": None, "reason": None, "history": True}
            self._write_assignment(path, held, None)
        else:
            if not equality.same_assignment(
                manifest.compared_assignment(held), manifest.compared_assignment(assigned)
            ):
                raise RecordConflict(f"assignment {assigned['assignment']} is recorded otherwise")
            self._confirm_assignment(path, held)
        self._note_change(self._accepted, assigned["assignment"])
        return held

    async def accept(self, frame: Mapping[str, Any]) -> dict[str, Any]:
        """The ``pending`` record of an `assignment` or `resend` frame, durable before ``accepted``.

        The same assignment again returns the record as it stands. One of an older epoch than a
        recorded one of its run is a `RecordConflict` [``epoch_check``].
        """
        return await self.serializer.write(lambda: self._accept(frame))

    def _number_request(self, run: str, assignment: str) -> dict[str, Any] | None:
        with self.authority.locked() as held:
            return held.request(run, assignment)

    async def number_request(self, run: str, assignment: str) -> dict[str, Any] | None:
        """A new request for a start of an assignment, its number and permit durable in the authority
        directory before it is given (`authority_dir.Held.request`); ``None`` where none may be made.
        `OSError` or `UnreadableRecord` where nothing is decided."""
        return await self.serializer.write(lambda: self._number_request(run, assignment))

    def _store_authority(self, assigned: Mapping[str, Any]) -> None:
        with self.authority.locked() as held:
            try:
                held.assign(assigned)
            except authority_dir.Refused as exc:
                raise RecordConflict(str(exc)) from None
            except UnreadableRecord as exc:
                self._needs.bar(exc.path)  # the check failed: nothing is accepted past this file
                raise

    # ---- completed from the authority directory ---------------------------------------------------

    @_writes
    def _complete_from_authority(self) -> None:
        """Make the records say what the authority directory's writes said (P.6): the ``pending`` record
        of each assignment stored there, and the answer of each abort that its refusal proves
        [``authority_completes_records``]; then what a refusal still owes is taken up again. What cannot
        be done leaves the rest done, and `ScanFailed` says so: as for a needed file that cannot be read
        (`Needs`)."""
        if self.authority is None:
            return
        with contextlib.suppress(ScanFailed, UnreadableRecord, OSError):  # such a record fails the scan itself
            self._resolve(None, self._not_owed)
        unfinished = {
            os.path.basename(path): (held.run, held.epoch, held.assignment)
            for path, held in self._assigned.items() if not self._known_finished(path)
        }
        try:
            with self.authority.locked() as held:
                looked = self._needs.look(
                    held, unfinished, lambda name: self._known_finished(self._path(ASSIGNMENTS_DIR, name)),
                    {self._assigned[path].run for path in self._pending},
                )
        except (UnreadableRecord, OSError) as exc:  # the lock
            raise ScanFailed(f"the authority directory cannot be looked at: {exc}") from None
        failed = list(looked.failed)
        if seam.enabled("authority_completes_records"):
            failed += self._complete_records(looked)
        self._take_up(looked)
        if failed:
            raise ScanFailed(f"not completed from the authority directory: {', '.join(failed)}")

    def _complete_records(self, looked: Looked) -> list[str]:
        """Write each record that a stored write holds and that is not there; what could not be."""
        failed = []
        for assigned in sorted(looked.stored.assignments, key=lambda one: (one["run"], one["epoch"])):
            path = self._assignment_path(assigned["assignment"])
            if path in self._assigned and path not in self._void:
                continue
            try:
                if self._assignment_at(path) is None:
                    self._see_generation(assigned["generation"])
                    record = {name: assigned[name] for name in ASSIGNED_FIELDS}
                    record.update(state="pending", completion=None, reason=None, history=True)
                    self._write_assignment(path, record, None)
                    self._note_change(self._accepted, assigned["assignment"])
            except (ScanFailed, UnreadableRecord, OSError) as exc:
                failed.append(f"{path} ({exc})")
        aborts = {one["command"]: one["binding"] for one in looked.stored.refusals if one["kind"] == "abort"}
        # of a finished record, whose stop may have ended it before the command had its log
        past = {one["command"]: one["binding"] for one in looked.stored.passed_refusals if one["kind"] == "abort"}
        try:
            for record in self._command_logs():
                past.pop(record["command"], None)
                if record["state"] == "begin" and record["binding"]["kind"] == frames.ABORT_KIND:
                    aborts.setdefault(record["command"], record["binding"])
        except (ScanFailed, OSError) as exc:
            failed.append(f"{self._path(COMMANDS_DIR)} ({exc})")
        aborts = {**past, **aborts}
        for command, binding in aborts.items():
            try:
                # no file of a finished record fails an inventory: its abort is answered once they can be read
                if not self._answer_abort(command, binding) and not self._known_finished(
                    self._assignment_path(binding["assignment"])
                ):
                    failed.append(f"{self._command_path(command)} (what decides it cannot be read)")
            except (ScanFailed, UnreadableRecord, OSError) as exc:
                if not self._says_unreadable(command):
                    failed.append(f"{self._command_path(command)} ({exc})")
        return failed

    def _says_unreadable(self, command: str) -> bool:
        """Whether the command's entry reads ``unreadable``, which an inventory says (a1's case). A failure
        after which it reads again is one of the completion."""
        try:
            entry = self.command(command)
        except (ScanFailed, UnreadableRecord, OSError):
            return False
        return entry is not None and entry["state"] == "unreadable"

    def _answer_abort(self, command: str, binding: Mapping[str, Any]) -> bool:
        """Answer ``aborted`` for a proven abort whose log holds no answer, its ``begin`` written or not.
        False where what says whether it is proven cannot be read, so that it may be owed its answer."""
        held = self._log_at(command)
        if held is not None and (held["state"] != "begin" or not equality.same_binding(held["binding"], binding)):
            return True
        proven = self._abort_proof(command, binding)
        if proven:
            self._log(command, binding, "done", ABORTED_REPLY, None)
        return proven is not None

    def _abort_proof(self, command: str, binding: Mapping[str, Any]) -> bool | None:
        """Whether the stored refusal of the abort `command` proves that no process of its assignment was
        made (P.8.4): its permit, read or really absent, is not ``consumed``. ``None`` where what says so
        cannot be read: nothing is decided by it. ``False`` without an authority directory, and where the
        abort is decided as any other: no refusal of it, an engine that the record says has run, a
        ``consumed`` permit."""
        if self.authority is None:
            return False
        run, epoch, assignment = binding["run"], binding["epoch"], binding["assignment"]
        try:
            record = self.durable_assignment(assignment)
            if record is not None and record["state"] in ("live", "finished"):
                return False
            with self.authority.locked() as held:
                refusals, complete = held.stored_refusals(run, assignment)
                if not any(
                    one["kind"] == "abort" and one["command"] == command and one["epoch"] == epoch
                    for one in refusals
                ):
                    return False if complete else None
                permit = held.permit(run, epoch, assignment)
        except (ScanFailed, UnreadableRecord, OSError):
            return None
        return permit is None or permit.state != "consumed"

    async def abort_proven(self, command: str, binding: Mapping[str, Any]) -> bool | None:
        """`_abort_proof`: whether the abort `command` is answered ``aborted``."""
        return await self.serializer.write(lambda: self._abort_proof(command, binding))

    async def complete_from_authority(self) -> None:
        """At a worker's start, before a1's handling of unfinished commands: `_complete_from_authority`,
        which every scan does too (`Scan.complete`). Doing it again changes nothing."""
        await self.serializer.write(self._complete_from_authority)

    # ---- refusals -------------------------------------------------------------------------------

    @_writes
    def _refuse(
        self, kind: str, run: str, epoch: int, assignment: str, reason: str,
        command: str | None, binding: Mapping[str, Any] | None,
    ) -> None:
        refusal = {"run": run, "epoch": epoch, "assignment": assignment, "kind": kind, "reason": reason}
        if kind == "abort":
            refusal.update(command=command, binding=dict(binding))
        elif kind == "verdict":
            # by what memory holds, which needs no record to be read
            refusal["owes"] = "finished" if self._finished(assignment) else "stop"
        stop = OwedStop(run, epoch, assignment, command or _own_command(assignment), reason, kind != "abort")
        try:
            with self.authority.locked() as held:
                # the one write that names what is refused, before anything that follows from it: disabled,
                # a permit is changed first, and a crash there leaves a refusal half taken
                if not seam.enabled("refusal_one_write"):
                    self._revoke(held, stop)
                found, self._owed_found = self._owed_found, False  # a write that fails may have stored it
                held.refuse(refusal)
                self._owed_found = found
                self._owe(stop)
                self._revoke(held, stop)
        finally:
            self._stop_due()

    async def refuse(
        self, kind: str, run: str, epoch: int, assignment: str, reason: str, *,
        command: str | None = None, binding: Mapping[str, Any] | None = None,
    ) -> None:
        """Take a ``verdict``, an ``abort``, with its command id and binding, or a ``stop`` of one
        assignment (P.7.1): one atomic durable write in the authority directory, and then what follows
        from it. `OSError` or `UnreadableRecord` where the write fails: it counts as not received, and what
        it stored all the same is found at the next `owed_stops`."""
        await self.serializer.write(
            lambda: self._refuse(kind, run, epoch, assignment, reason, command, binding)
        )

    @_writes
    def _retire(self, reason: str, stops: Iterable[Mapping[str, Any]]) -> None:
        named = [
            OwedStop(one["run"], one["epoch"], one["assignment"], _own_command(one["assignment"]), reason, True)
            for one in stops
        ]
        retirement = {
            "reason": reason,
            "stops": [{"run": one.run, "epoch": one.epoch, "assignment": one.assignment} for one in named],
        }
        try:
            with self.authority.locked() as held:
                if not seam.enabled("refusal_one_write"):
                    for stop in named:
                        self._revoke(held, stop)
                found, self._owed_found = self._owed_found, False  # as in `_refuse`
                held.retire(retirement)
                self._needs.retired()
                self._owed_found = found
                for stop in named:
                    self._owe(stop)
                    self._revoke(held, stop)
        finally:
            self._stop_due()

    async def retire(self, reason: str, stops: Iterable[Mapping[str, Any]]) -> None:
        """Take the installation's retirement with its exact list of stops (`run`, `epoch`,
        `assignment` of each), as `refuse` takes a refusal: one write names them all."""
        await self.serializer.write(lambda: self._retire(reason, stops))

    def _stop_due(self) -> None:
        if self.stop_due is not None:
            self.stop_due()

    def _owe(self, stop: OwedStop) -> None:
        held = self._owed.get(stop.assignment)
        if held is None or held.command == _own_command(stop.assignment):  # an abort's id is kept
            self._owed[stop.assignment] = stop._replace(fenced=stop.fenced or (held is not None and held.fenced))
            self._unrevoked.add(stop.assignment)
        elif stop.fenced:  # the copy that the abort stops is fenced too
            self._owed[stop.assignment] = held._replace(fenced=True)

    def _revoke(self, held: authority_dir.Held, stop: OwedStop) -> None:
        """Mark the permit of a refused assignment; what fails is tried again at `owed_stops`."""
        try:
            held.revoke(stop.run, stop.epoch, stop.assignment, stop.reason)
        except (OSError, UnreadableRecord) as exc:
            print(f"worker: the permit of {stop.assignment} is not revoked yet: {exc}", file=sys.stderr, flush=True)
        else:
            self._unrevoked.discard(stop.assignment)

    def _finished(self, assignment: str) -> bool:
        """Whether the record of `assignment` holds its completion tuple. One that is not there, or
        cannot be read, does not. It is read only where no facts of it can be rested on."""
        path = self._assignment_path(assignment)
        if path in self._void or not self._loaded:
            try:
                record = self.durable_assignment(assignment)
            except (ScanFailed, UnreadableRecord, OSError):
                return False
            return record is not None and record["state"] in manifest.COMPLETE_STATES
        return self._known_finished(path)

    def _known_finished(self, path: str) -> bool:
        """Whether the facts held of the record at `path` say so, without a look at it."""
        return path in self._assigned and path not in self._unfinished and path not in self._void

    def _find_owed(self, records_read: bool) -> None:
        """What was owed before this process: every refusal and retirement stored, each run that has more
        than one assignment stored, not all of them finished, and of each run with an unfinished record its
        refusals, by name, and its lower epochs. It reads no record of an assignment: one that cannot be
        read keeps nothing from being found here. Once is enough where all of that, and every record, could
        be read."""
        with self.authority.locked() as held:
            refusals, retirements, complete = held.refused()
            runs, whole = held.followed(lambda name: self._known_finished(self._path(ASSIGNMENTS_DIR, name)))
            self._owed_lower |= runs
            complete = complete and whole
            for path in sorted(self._unfinished):
                record = self._assigned[path]
                self._owed_lower.add(record.run)
                try:
                    refusals += held.refusals(record.run, record.assignment)
                except UnreadableRecord:
                    complete = False
        self._owe_stored(refusals, retirements)
        self._owed_found = complete and records_read

    def _take_up(self, looked: Looked) -> None:
        """What a stored refusal still owes is taken up again (P.6): its permit revoked, and its stop told
        anew, also to the launcher that had it."""
        self._owe_stored(looked.stored.refusals, looked.stored.retirements)
        if self._unrevoked:
            with contextlib.suppress(OSError):  # the lock: `owed_stops` tries again
                with self.authority.locked() as held:
                    for assignment in sorted(self._unrevoked):
                        self._revoke(held, self._owed[assignment])
        if self._owed and self.tell_again is not None:
            self.tell_again()

    def _owe_stored(
        self, refusals: Iterable[Mapping[str, Any]], retirements: Iterable[Mapping[str, Any]]
    ) -> None:
        """Owe the stops that stored refusals and retirements name."""
        for one in refusals:
            if one["kind"] == "verdict" and one["owes"] == "finished":
                continue
            command = one["command"] if one["kind"] == "abort" else _own_command(one["assignment"])
            self._owe(OwedStop(
                one["run"], one["epoch"], one["assignment"], command, one["reason"], one["kind"] != "abort"
            ))
        for retirement in retirements:
            for one in retirement["stops"]:
                self._owe(OwedStop(
                    one["run"], one["epoch"], one["assignment"], _own_command(one["assignment"]),
                    retirement["reason"], True,
                ))

    @_writes
    def _stops(self) -> list[OwedStop]:
        records_read = False
        with contextlib.suppress(ScanFailed, UnreadableRecord, OSError):  # what cannot be read is not finished
            self._resolve(None, self._not_owed)
            records_read = True
        if not self._owed_found:
            try:
                self._find_owed(records_read)
            except (UnreadableRecord, OSError) as exc:  # the lock: what is known already is told all the same
                print(f"worker: what is owed a stop is not looked up yet: {exc}", file=sys.stderr, flush=True)
        for run in list(self._owed_lower):
            try:
                lower, complete = self._lower_owed(run)
            except (UnreadableRecord, OSError) as exc:  # the lock: the run is looked at again
                print(f"worker: what run {run!r} is owed is not read yet: {exc}", file=sys.stderr, flush=True)
                continue
            if complete:
                self._owed_lower.discard(run)
            for epoch, assignment in lower:
                self._owe(OwedStop(run, epoch, assignment, _own_command(assignment), "superseded", True))
        for assignment in [one for one in self._owed if self._finished(one)]:
            del self._owed[assignment]
            self._unrevoked.discard(assignment)
            self._stop_timeouts.pop(assignment, None)
        if self._unrevoked:
            try:
                with self.authority.locked() as held:
                    for assignment in sorted(self._unrevoked):
                        self._revoke(held, self._owed[assignment])
            except OSError as exc:  # the lock: as `_revoke`
                print(f"worker: no permit is revoked yet: {exc}", file=sys.stderr, flush=True)
        self.owed_unread = not self._owed_found or bool(self._owed_lower)
        return [self._timed(self._owed[assignment]) for assignment in sorted(self._owed)]

    def _timed(self, stop: OwedStop) -> OwedStop:
        """`stop`, where its copy is fenced with the stop timeout that the authority directory keeps of its
        assignment (P.5.9). Where that cannot be read now, or is not there, the stop goes without one, and
        no other value stands in for it: the engine is told to end, and nothing kills it after a guessed
        time. It is read again the next time, and the stop that then says it is another one, told anew."""
        if not stop.fenced:
            return stop
        seconds = self._stop_timeouts.get(stop.assignment)
        if seconds is None:
            try:
                with self.authority.locked() as held:
                    stored = held.read(authority_dir.ASSIGNMENT, run=stop.run, assignment=stop.assignment)
            except (UnreadableRecord, OSError) as exc:
                print(f"worker: the stop timeout of {stop.assignment} is not read: {exc}", file=sys.stderr, flush=True)
                stored = None
            if stored is not None:
                seconds = self._stop_timeouts[stop.assignment] = stored["stop_timeout_seconds"]
        return stop._replace(stop_timeout_seconds=seconds)

    async def owed_stops(self) -> list[OwedStop]:
        """The stops that are owed (P.7.2), each until its record holds its completion tuple: of what
        was refused and of each lower epoch of a run. What follows from a refusal and is not done yet is
        done first. Where not all that says it could be read, `owed_unread` says so after it. None without an
        authority directory."""
        if self.authority is None:
            return []
        return await self.serializer.write(self._stops)

    def stops_owed(self, run: str) -> list[str]:
        """The assignments of `run` that are owed a stop for a later epoch: each stored in the authority
        directory with a lower epoch than another there, until its record holds its completion tuple. The
        one write of the higher epoch owes it, whatever became of this process since. None without an
        authority directory."""
        if self.authority is None:
            return []
        owed, complete = self._lower_owed(run)
        if not complete:
            raise ScanFailed(f"not every assignment stored of run {run!r} can be read")
        return [assignment for _, assignment in owed]

    def _lower_owed(self, run: str) -> tuple[list[tuple[int, str]], bool]:
        """Epoch and assignment of each that a later epoch of `run` owes a stop, and whether every
        assignment stored of it could be read. Which epochs there are is said by the authority directory
        and by the facts of the records, which follow from it: what one of them cannot say the other may.
        A record that cannot be read is not known to be finished: its stop is owed."""
        with self.authority.locked() as held:
            stored, complete = held.assignments(run)
        known = [self._assigned[path] for path in self._of_run.get(run, ())]
        epochs = {one.assignment: one.epoch for one in known}
        epochs.update((one["assignment"], one["epoch"]) for one in stored)
        highest = max(epochs.values(), default=0)
        return [
            (epoch, assignment) for epoch, assignment in sorted((epochs[one], one) for one in epochs)
            if epoch < highest and not self._finished(assignment)
        ], complete

    def _write_assignment(
        self, path: str, record: Mapping[str, Any], held: Mapping[str, Any] | None
    ) -> None:
        """Write `record` over `held`, what was read at `path`."""
        # which confirms what the directory holds, where it is itself owed
        self._directory(ASSIGNMENTS_DIR, {path: held})
        self._void[path] = record["run"]  # until the write is durable
        self._put(path, record)
        # the write is durable: what was owed of the record, and of the move it shows, is done
        del self._void[path]
        if record["state"] == "live":
            self._marking.discard(record["assignment"])
        elif record["state"] in manifest.COMPLETE_STATES:
            self._completed.add(record["assignment"])
        self._note(path, record)

    def _confirm_assignment(self, path: str, record: Mapping[str, Any], *, moved: bool = False) -> None:
        """Make durable the `record` just read at `path`, and with it its move when `moved`."""
        self._void[path] = record["run"]  # until the syncs succeed
        self._discharge(ASSIGNMENTS_DIR, {path: record}, [record] if moved else ())

    def _move(self, assignment: str, state: str, *, again: bool = False, **changes: Any) -> dict[str, Any]:
        """Move the record to `state`. Whether it may is decided by a record that is durable: one whose
        facts are void is confirmed first. `again` says that this very move failed before: a record
        that was durably there and does not show the move is then confirmed by the write alone."""
        path = self._assignment_path(assignment)

        def confirm(record: Mapping[str, Any]) -> bool:
            if record["state"] == state:
                return False  # confirmed below, void or not
            return not (again and path in self._assigned and state in MOVES[record["state"]])

        held = self._assignment_at(path, confirm)
        if held is None:
            raise RecordConflict(f"no record of assignment {assignment}")
        completion = changes.get("completion")
        if held["state"] == state:
            # confirmed whatever was asked; its move counts as made when it is this very one
            same = completion is None or (
                completion["epoch"] == held["epoch"] and equality.same_tuple(held["completion"], completion)
            )
            self._confirm_assignment(path, held, moved=same)
        if completion is not None and completion["epoch"] != held["epoch"]:
            raise RecordConflict(f"the tuple is not of a recorded assignment {assignment}")
        if held["state"] == state:
            if completion is not None and not equality.same_tuple(held["completion"], completion):
                raise RecordConflict(f"the tuple of assignment {assignment} never changes")
            return held
        if state not in MOVES[held["state"]]:
            raise RecordConflict(f"assignment {assignment} cannot move from {held['state']} to {state}")
        record = {**held, **changes, "state": state}
        self._write_assignment(path, record, held)
        return record

    @_writes
    def _mark_live(self, assignment: str) -> dict[str, Any]:
        again = self.live_owed(assignment)
        self._marking.add(assignment)  # until the write or the syncs that make the move durable
        return self._move(assignment, "live", again=again)

    async def mark_live(self, assignment: str) -> dict[str, Any]:
        return await self.serializer.write(lambda: self._mark_live(assignment))

    def live_owed(self, assignment: str) -> bool:
        """Whether a `mark_live` of it failed and none has succeeded since. Its record may read
        ``live`` already and not be durable."""
        return assignment in self._marking

    def completion_owed(self, assignment: str) -> bool:
        """Whether this process has yet to make its completion tuple durable. Its record may hold the
        tuple already: from a write whose directory sync failed, here or in a process before this one."""
        return assignment not in self._completed

    def _settle_moves(self, records: Iterable[Mapping[str, Any]]) -> None:
        """Make durable, for a `hello` to carry, every record that reads ``live`` after a failed
        `mark_live` and every completion tuple this process has not made durable yet."""
        moved = []
        for record in records:
            assignment = record["assignment"]
            if (record["state"] == "live" and self.live_owed(assignment)) or (
                record["state"] in manifest.COMPLETE_STATES and self.completion_owed(assignment)
            ):
                moved.append(record)
        if not moved and not self._void:
            return
        found = {self._assignment_path(record["assignment"]): record for record in records}
        owed = {self._assignment_path(record["assignment"]): record for record in moved}
        owed.update((path, found[path]) for path in found.keys() & self._void.keys())
        try:
            for path in sorted(self._void.keys() - found.keys()):  # the scan saw none: read it again
                owed[path] = self._read_assignment(path)
            self._discharge(ASSIGNMENTS_DIR, owed, moved)
        except OSError as exc:
            for path, record in owed.items():
                if record is not None:
                    self._void[path] = record["run"]
            raise ScanFailed(f"{self._path(ASSIGNMENTS_DIR)} cannot be made durable: {exc}") from None

    @_writes
    def _complete(
        self, assignment: str, state: str, completion: Mapping[str, Any], reason: str | None
    ) -> dict[str, Any]:
        completion = codec.decode_object(dict(completion), frames.TUPLE_FIELDS)
        if completion["assignment"] != assignment:
            raise RecordConflict(f"the tuple is not of a recorded assignment {assignment}")
        forms = frames.EXIT_EVIDENCE if state == "finished" else tuple(frames.NEVER_STARTED_OUTCOME)
        if frames.tuple_form_cause(completion) is not None or completion["evidence"] not in forms:
            raise RecordConflict(f"no tuple of a {state} record: {completion['evidence']!r}")
        self._note_change(self._completions, assignment)  # also of a write that fails: it is made again
        return self._move(assignment, state, completion=completion, reason=reason)

    async def finish(self, assignment: str, completion: Mapping[str, Any]) -> dict[str, Any]:
        """``finished``, holding the complete tuple of an exit, durably before it is reported."""
        return await self.serializer.write(lambda: self._complete(assignment, "finished", completion, None))

    async def never_start(
        self, assignment: str, completion: Mapping[str, Any], reason: str | None = None
    ) -> dict[str, Any]:
        """``never_started``, holding its tuple (``cancelled`` or ``refused``) and the reason."""
        return await self.serializer.write(
            lambda: self._complete(assignment, "never_started", completion, reason)
        )

    # ---- the command log ------------------------------------------------------------------------

    def _log_at(self, command: str) -> dict[str, Any] | None:
        """The log of `command`, ``None`` when it has none; `UnreadableRecord` when torn or wrong."""
        path = self._command_path(command)
        self._check(COMMANDS_DIR, path, self._command_path(command, "key"))
        record = self._filed(path, COMMAND_FIELDS)
        if record is None:
            return None
        if record["command"] != command or (record["reply"] is not None) != (record["state"] == "done"):
            raise UnreadableRecord(path, "command", "the log does not fit its command")
        key = self._filed(self._command_path(command, "key"), KEY_FIELDS)
        if key is not None and any(record["binding"][name] != key[name] for name in ("run", "assignment")):
            raise UnreadableRecord(path, "command", "the log does not fit its key")
        reply = record["reply"]
        if reply is not None:
            try:
                result = codec.decode_canonical(reply["result"].encode("utf-8"))
            except codec.CodecError as exc:
                raise UnreadableRecord(path, exc.reason, exc.detail) from None
            record["reply"] = {**reply, "result": result}
        return record

    def command(self, command: str) -> dict[str, Any] | None:
        """The command entry of `command` as a manifest carries it, ``None`` when it has no log."""
        try:
            return self._log_at(command)
        except UnreadableRecord:
            return _unreadable_entry(command)

    def commands(self) -> list[LoggedCommand]:
        """Every logged command. A key without a log never began."""
        names: dict[str, set[str]] = {}
        for match in self._listing(COMMANDS_DIR, _KEYED):
            names.setdefault(match[1], set()).add(match[2])
        found = []
        for name, suffixes in names.items():
            if "json" in suffixes:
                found.append(self._logged(name))
        return found

    def _logged(self, name: str) -> LoggedCommand:
        """The entry filed as `name`: its key says whose it is even when its log cannot be read."""
        key_path = self._path(COMMANDS_DIR, name + ".key")
        log_path = self._path(COMMANDS_DIR, name + ".json")
        try:
            self._check(COMMANDS_DIR, key_path)
            key = self._filed(key_path, KEY_FIELDS)
            if key is None:  # the log's own binding names it
                key = self._filed(log_path, COMMAND_FIELDS)
                if key is None:
                    raise ScanFailed(f"{log_path} went while it was read")
                key = {**key["binding"], "command": key["command"]}
        except UnreadableRecord as exc:
            raise ScanFailed(f"a command cannot be named: {exc}") from None
        if _digest(key["command"]) != name:
            raise ScanFailed(f"{key_path} is misnamed")
        entry = self.command(key["command"])
        assert entry is not None
        return LoggedCommand(key["run"], key["assignment"], entry)

    @_writes
    def _log(
        self,
        command: str,
        binding: Mapping[str, Any],
        state: str,
        reply: Mapping[str, Any] | None,
        generation: int | None,
    ) -> dict[str, Any]:
        binding = codec.decode_object(dict(binding), BOUND_FIELDS)
        if reply is not None:
            reply = {**reply, "result": codec.canonical_dumps(reply["result"]).decode("utf-8")}
            reply = codec.decode_object(reply, REPLY_FIELDS)
        self._see_generation(generation)
        path = self._command_path(command)
        key_path = self._command_path(command, "key")
        held = self._log_at(command)
        if held is not None:
            if not equality.same_binding(held["binding"], binding):
                raise RecordConflict(f"command {command} is logged with another binding")
            if held["state"] == state or (state == "begin" and held["state"] != "begin"):
                if state == "done" and equality.answer_record(held["reply"]) != equality.answer_record(
                    {**reply, "result": codec.decode(reply["result"])}
                ):
                    raise RecordConflict(f"command {command} is answered already")
                self._confirm_filed(path)
                return held
            if held["state"] != "begin":
                raise RecordConflict(f"command {command} is {held['state']}, which is final")
        else:
            key = {"command": command, "run": binding["run"], "assignment": binding["assignment"]}
            self._replace(key_path, key, path)
        self._replace(path, {"command": command, "state": state, "binding": binding, "reply": reply}, key_path)
        logged = self._log_at(command)
        assert logged is not None
        return logged

    async def begin_command(
        self, command: str, binding: Mapping[str, Any], generation: int | None = None
    ) -> dict[str, Any]:
        """``begin``, durable before the command is forwarded. A logged command stays as it is."""
        return await self.serializer.write(lambda: self._log(command, binding, "begin", None, generation))

    async def answer_command(
        self,
        command: str,
        binding: Mapping[str, Any],
        reply: Mapping[str, Any],
        generation: int | None = None,
    ) -> dict[str, Any]:
        """``done`` with its `answer`, `result` and evidence `source`, after ``begin`` or without one
        (a negative answer). Durable before the answer is sent."""
        return await self.serializer.write(lambda: self._log(command, binding, "done", reply, generation))

    @_writes
    def _unfinish(self, command: str) -> dict[str, Any]:
        held = self._log_at(command)
        if held is None:
            raise RecordConflict(f"command {command} never began")
        return self._log(command, held["binding"], "unfinished", None, None)

    async def mark_unfinished(self, command: str) -> dict[str, Any]:
        """A ``begin`` whose process is gone: ``unfinished`` for good."""
        return await self.serializer.write(lambda: self._unfinish(command))

    def _command_logs(self) -> Iterator[dict[str, Any]]:
        """Each command log that can be read and is filed under its command. `ScanFailed` when the
        log cannot be listed. An unreadable log stays as it is: the manifest says `unreadable`."""
        self._check_listed(COMMANDS_DIR)
        for entry in sorted(self._entries(COMMANDS_DIR)):
            match = _HASHED.match(entry)
            if match is None:
                continue
            record = None
            with contextlib.suppress(UnreadableRecord):
                path = self._path(COMMANDS_DIR, entry)
                record = read_record(path, COMMAND_FIELDS, self.fs)
            if record is not None and _digest(record["command"]) == match[1]:
                yield record

    def _unfinish_begun(self) -> set[str]:
        marked = set()
        for record in self._command_logs():
            if record["state"] != "begin":
                continue
            binding = record["binding"]
            if binding["kind"] == frames.ABORT_KIND and self._abort_proof(record["command"], binding) is not False:
                continue  # what proves it is answered from there, and what cannot be read decides nothing
            with contextlib.suppress(UnreadableRecord):
                if seam.enabled("unfinished_is_final"):
                    self._unfinish(record["command"])
                    marked.add(record["command"])
        return marked

    async def unfinish_begun(self) -> set[str]:
        """At a worker's start, before its first hello: every ``begin`` without a ``done`` is
        ``unfinished`` [``unfinished_is_final``], and the ids marked so are returned. `ScanFailed`
        when the log cannot be listed."""
        return await self.serializer.write(self._unfinish_begun)

    def unfinished_commands(self) -> list[tuple[str, Mapping[str, Any]]]:
        """The id and binding of every ``unfinished`` command whose log can be read."""
        found = []
        for record in self._command_logs():
            entry = self.command(record["command"])
            if entry is not None and entry["state"] == "unfinished":
                found.append((record["command"], entry["binding"]))
        return found

    # ---- the evidence log -----------------------------------------------------------------------

    def _read_evidence(self, identity: int, *, acknowledging: bool = False) -> dict[str, Any] | None:
        """The entry at `identity`'s path as it reads. One that cannot be read has no facts any more,
        is owed, and its id is taken. An unacked entry reads well only when its body does, as a `hello`
        carries it: every use judges an entry the same. The body of an acked one is never sent again, so
        it is not judged, nor is that of the entry whose ack is being written (`acknowledging`)."""
        path = self._evidence_path(identity)
        try:
            record = read_record(path, EVIDENCE_FIELDS, self.fs)
            if record is not None and record["id"] != identity:
                raise UnreadableRecord(path, "misnamed")
            if record is not None and not record["acked"] and not acknowledging:
                self._as_sent(record)
        except UnreadableRecord as exc:
            self._not_read(path, exc)
            self._forget_evidence(identity)
            self._evidence_void.add(path)
            self._highest = max(self._highest, identity)
            self._found_unreadable.add(path)
            raise
        if record is None or record["acked"] or not acknowledging:  # else its body was not judged
            self._found_unreadable.discard(path)
        return record

    def _owe_evidence(self, paths: Iterable[str]) -> None:
        """What is at each of the `paths` may not be durable: it is read well and synced before the next
        id is taken, an entry is written or one of these is sent."""
        paths = set(paths)
        self._evidence_void |= paths
        self._evidence_unsynced |= paths

    def _evidence_durable(self, path: str) -> None:
        """What `path` holds, an entry or nothing, was just made durable: by `_discharge`, or by the
        entry's own write."""
        self._evidence_void.discard(path)
        self._evidence_unsynced.discard(path)

    def _read_evidence_facts(self, paths: Iterable[str]) -> dict[str, dict[str, Any] | None]:
        """`_read_evidence` of each path. One that cannot be read is left out, and is owed."""
        found: dict[str, dict[str, Any] | None] = {}
        for path in paths:
            with contextlib.suppress(UnreadableRecord):
                found[path] = self._read_evidence(_identity(path))
        return found

    def _forget_evidence(self, identity: int) -> _Entry | None:
        held = self._evidence.pop(identity, None)
        if held is not None:
            for index, key in ((self._same, held.same), (self._unacked, held.kind)):
                index.get(key, set()).discard(identity)
                if not index.get(key):
                    index.pop(key, None)
        return held

    def _note_evidence(self, identity: int, record: Mapping[str, Any] | None) -> None:
        """Keep the facts of the entry found at `identity`'s path, ``None`` for nothing there. One that
        was held and is not there is owed until an entry is found there and made durable."""
        held = self._forget_evidence(identity)
        if record is None:
            if held is not None:
                self._owe_evidence([self._evidence_path(identity)])
            return
        entry = _Entry(record["acked"], record["kind"], _sameness(record["kind"], record["body"]))
        self._evidence[identity] = entry
        self._same.setdefault(entry.same, set()).add(identity)
        if not entry.acked:
            self._unacked.setdefault(entry.kind, set()).add(identity)
        self._highest = max(self._highest, identity)
        self._seen.add(identity)
        if entry.kind == manifest.HISTORY_KIND:
            with contextlib.suppress(codec.CodecError):  # an acked one's body is not judged
                lost = manifest.decode_history(_body_of(entry.kind, record["body"]))
                self._losses.setdefault(lost["assignment"], identity)

    def _lose_unlisted_evidence(self, entries: Iterable[str]) -> None:
        """Each entry that is held and not among the `entries` of its directory is not there."""
        listed = {int(match[1]) for match in map(_NUMBERED.match, entries) if match}
        for identity in self._evidence.keys() - listed:
            self._note_evidence(identity, None)

    def _list_evidence(self) -> list[int]:
        """The id of every entry. From a listing that fails on, the log is not used until one succeeds."""
        loaded, self._evidence_loaded = self._evidence_loaded, False
        identities = sorted(int(match[1]) for match in self._listing(EVIDENCE_DIR, _NUMBERED))
        self._evidence_loaded = loaded
        return identities

    def _load_evidence(self, *, start: bool = False) -> None:
        """Read the facts of every entry that has none, and make those entries durable: at the `start`,
        `_settle` does."""
        identities = self._list_evidence()
        self._highest = max([self._highest, *identities])
        unknown = (self._evidence_path(identity) for identity in identities if identity not in self._evidence)
        found = self._read_evidence_facts(unknown)
        if start:
            for path, record in found.items():
                self._note_evidence(_identity(path), record)
        elif found:
            self._discharge(EVIDENCE_DIR, found)
        self._evidence_loaded = True

    def _resolve_evidence(self, passing: Callable[[str], bool] = lambda path: False) -> None:
        """Before the log is used: read again each entry that is owed, and make it durable. One that
        cannot be read stays owed, and fails the use unless the use is `passing` it."""
        self._check(EVIDENCE_DIR)  # one that came back has its entries read anew
        if not self._evidence_loaded:
            self._load_evidence()
        if not self._evidence_void:
            return
        read = {}
        for path in sorted(self._evidence_void):
            try:
                read[path] = self._read_evidence(_identity(path))
            except UnreadableRecord:
                if not passing(path):
                    raise
        self._discharge(EVIDENCE_DIR, read)

    def _resolve_before_write(self) -> None:
        """`_resolve_evidence` before an entry is written. An entry that was durable and became
        unreadable does not stop the log; one that a power loss may take back does."""
        self._resolve_evidence(lambda path: path not in self._evidence_unsynced)

    def _used_evidence(self, identity: int, *, acknowledging: bool = False) -> dict[str, Any] | None:
        """The entry that is used, read from its file and noted; ``None`` when it is not there."""
        record = self._read_evidence(identity, acknowledging=acknowledging)
        self._note_evidence(identity, record)
        return record

    def _as_sent(self, record: Mapping[str, Any]) -> dict[str, Any]:
        """The entry as a manifest carries it; `UnreadableRecord` when its body cannot be."""
        try:
            body = _body_of(record["kind"], record["body"])
        except codec.CodecError as exc:
            raise UnreadableRecord(self._evidence_path(record["id"]), exc.reason, exc.detail) from None
        return {"id": record["id"], "kind": record["kind"], "body": body}

    def evidence(self, kind: str | None = None, *, settled: bool = False) -> list[dict[str, Any]]:
        """Every unacked entry, or those of one `kind`, oldest first, as a manifest carries it, as it
        reads. Beside them only the owed ones are read. What sends them calls `settle_evidence` first
        and asks for `settled` ones: one that is still owed then fails, also where it now reads well."""
        self._check(EVIDENCE_DIR)
        if not self._evidence_loaded:
            self._load_evidence()
        kinds = self._unacked if kind is None else (kind,)
        identities = {identity for one in kinds for identity in self._unacked.get(one, ())}
        identities.update(map(_identity, self._evidence_void))
        found = []
        for identity in sorted(identities):
            record = self._read_evidence(identity)
            if record is None:
                self._note_evidence(identity, None)
            elif settled and (path := self._evidence_path(identity)) in self._evidence_void:
                raise OSError(errno.ESTALE, "the entry was not made durable since it was last unreadable", path)
            elif not record["acked"] and kind in (None, record["kind"]):
                found.append(self._as_sent(record))
        return found

    def _every_evidence(self) -> list[dict[str, Any]]:
        """`evidence` for a `hello`, which reads every entry: what became unreadable is found."""
        identities = self._list_evidence()
        self._lose_unlisted_evidence(f"{identity}.json" for identity in identities)
        self._highest = max([self._highest, *identities])
        for identity in identities:
            if identity not in self._evidence:  # not seen yet: durable before it is sent
                self._evidence_void.add(self._evidence_path(identity))
        self._resolve_evidence()
        found = []
        for identity in identities:
            record = self._used_evidence(identity)
            if record is None:
                raise UnreadableRecord(self._evidence_path(identity), "misnamed")  # went while it was read
            if not record["acked"]:
                found.append(self._as_sent(record))
        return found

    def _matching(self, kind: str, body: Any) -> Iterator[dict[str, Any]]:
        """Each logged entry of this kind and body, read from its file."""
        self._resolve_evidence()
        same = _sameness(kind, codec.canonical_dumps(body).decode("utf-8"))
        for identity in sorted(self._same.get(same, ())):
            record = self._used_evidence(identity)
            if record is not None and _sameness(record["kind"], record["body"]) == same:
                yield record

    def evidence_acknowledged(self, kind: str, body: Any) -> bool:
        """Whether an entry of this kind and body was logged and has had its ``evidence_ack``."""
        return any(record["acked"] for record in self._matching(kind, body))

    def logged_evidence(self, kind: str, body: Any) -> int | None:
        """The id of the oldest unacked entry of this kind and body, ``None`` when there is none."""
        return next((record["id"] for record in self._matching(kind, body) if not record["acked"]), None)

    def _next_evidence_id(self) -> int:
        self._resolve_before_write()
        # an id is never used again, whether or not its record can be read
        while not is_absent(path := self._evidence_path(self._highest + 1), self.fs):
            self._highest += 1
            self._evidence_void.add(path)  # nothing is known of it
            self._resolve_before_write()
        return self._highest + 1

    def _write_evidence(self, record: Mapping[str, Any]) -> None:
        path = self._evidence_path(record["id"])
        self._directory(EVIDENCE_DIR)
        self._owe_evidence([path])  # until the write is durable
        self._put(path, record)
        self._evidence_durable(path)  # what was owed of the entry is done with it
        self._note_evidence(record["id"], record)

    @_writes
    def _log_evidence(self, kind: str, body: Any) -> int:
        identity = self._next_evidence_id()
        text = codec.canonical_dumps(body).decode("utf-8")
        self._write_evidence({"id": identity, "kind": kind, "body": text, "acked": False})
        return identity

    async def log_evidence(self, kind: str, body: Any) -> int:
        """Append an observation, durably before it is sent, and return its id."""
        return await self.serializer.write(lambda: self._log_evidence(kind, body))

    @_writes
    def _log_lost_history(self, body: Mapping[str, Any]) -> dict[str, Any] | None:
        assignment = body["assignment"]

        def passing(path: str) -> bool:
            """An entry that cannot be read stops this one too where it may be the report of this loss."""
            identity = _identity(path)
            unlike = identity in self._seen and identity != self._losses.get(assignment)
            return unlike and path not in self._evidence_unsynced

        self._resolve_evidence(passing)
        known = self._losses.get(assignment)
        record = None if known is None else self._used_evidence(known)
        if record is None:
            self._losses.pop(assignment, None)  # nothing is there any more
            return {"id": self._log_evidence(manifest.HISTORY_KIND, body), "kind": manifest.HISTORY_KIND, "body": body}
        if self.evidence_owed():
            self._settle_evidence()
        return None if record["acked"] else self._as_sent(record)

    async def log_lost_history(self, body: Mapping[str, Any]) -> dict[str, Any] | None:
        """The durable entry that reports the history of `body`'s assignment lost, to be sent: the one
        that was logged for it before, else a new one with this `body`. ``None`` once it is acknowledged."""
        return await self.serializer.write(lambda: self._log_lost_history(body))

    def evidence_owed(self) -> bool:
        """Whether an entry may be logged and not durable: from a write whose directory sync failed,
        here or in a process before this one. `settle_evidence` comes before any entry is sent."""
        return not self._evidence_synced or bool(self._evidence_void) or EVIDENCE_DIR in self._unconfirmed

    def _settle_evidence(self) -> None:
        self._resolve_evidence(lambda path: True)
        if not self._evidence_synced:
            try:
                self._discharge(EVIDENCE_DIR, logged=True)  # still owed while there is no directory
            except (OSError, UnreadableRecord):
                self._unconfirmed.add(EVIDENCE_DIR)  # with all it holds, also for the next write
                raise

    async def settle_evidence(self) -> None:
        """Make every logged entry durable."""
        await self.serializer.write(self._settle_evidence)

    @_writes
    def _ack_evidence(self, identity: int, generation: int | None) -> None:
        self._see_generation(generation)
        self._resolve_before_write()
        record = self._used_evidence(identity, acknowledging=True)
        if record is None:
            raise RecordConflict(f"no evidence {identity} is logged")
        if record["acked"]:
            self._discharge(EVIDENCE_DIR, {self._evidence_path(identity): record})
        else:
            self._write_evidence({**record, "acked": True})

    async def ack_evidence(self, identity: int, generation: int | None = None) -> None:
        await self.serializer.write(lambda: self._ack_evidence(identity, generation))

    # ---- the event buffer and the watermarks ----------------------------------------------------

    def _watermark_at(self, path: str) -> dict[str, Any] | None:
        self._check(WATERMARKS_DIR, path)
        record = self._filed(path, WATERMARK_FIELDS)
        if record is not None and path != self._watermark_path(record["run"], record["epoch"]):
            raise UnreadableRecord(path, "misnamed")
        return record

    def watermark(self, run: str, epoch: int) -> int:
        record = self._watermark_at(self._watermark_path(run, epoch))
        return 0 if record is None else record["position"]

    def watermarks(self) -> list[dict[str, Any]]:
        found = []
        for match in self._listing(WATERMARKS_DIR, _WATERMARK):
            path = self._path(WATERMARKS_DIR, match.string)
            if (record := self._watermark_at(path)) is None:
                raise UnreadableRecord(path, "misnamed")  # went while it was read
            found.append(record)
        return found

    def _buffer_unreadable(self, path: str) -> None:
        """The buffer at `path` is found unreadable, or a step over it failed: nothing held of it is
        used again, and until it is recovered no outcome is sent (`found_unreadable`)."""
        self._found_unreadable.add(path)
        self._held.pop(path, None)
        self._lines.pop(path, None)

    def _buffers_unreadable(self) -> None:
        """`_buffer_unreadable` for every buffer that is held: their directory could not be looked at."""
        for path in list(self._held):
            self._buffer_unreadable(path)

    @contextlib.contextmanager
    def _owing(self, path: str) -> Iterator[None]:
        """Steps over the buffer at `path`: where a look, a read, a write or a sync among them fails,
        its recovery is owed."""
        try:
            yield
        except (OSError, UnreadableRecord):
            self._buffer_unreadable(path)
            raise

    def _read_buffer(self, path: str) -> tuple[list[dict[str, Any]], bytes | None, bytes | None]:
        """`_judged_buffer`, noting a buffer that cannot be read."""
        with self._owing(path):
            return self._judged_buffer(path)

    def _judged_line(self, path: str, line: bytes) -> dict[str, Any]:
        """The record that the line of the buffer at `path` is; `codec.CodecError` when it is none."""
        record = codec.decode_object(codec.decode_canonical(line), BUFFER_FIELDS)
        if path != self._buffer_path(record["run"], record["epoch"]):
            raise UnreadableRecord(path, "out_of_order", f"seq {record['seq']}")
        return record

    def _judged_buffer(self, path: str) -> tuple[list[dict[str, Any]], bytes | None, bytes | None]:
        """A buffer's records, its bytes up to the last of them and all its bytes, both ``None`` when
        it is not there.

        The file is read each time, but of one of at most `KEPT_LINES` bytes a line that was judged at
        the last read is not decoded again."""
        data = read_present(path, self.fs)
        if data is None:
            self._lines.pop(path, None)
            return [], None, None
        *lines, rest = data.split(b"\n")
        records: list[dict[str, Any]] = []
        judged = self._lines.get(path, {})
        seen: dict[bytes, dict[str, Any]] = {}
        clean = 0
        for index, line in enumerate(lines):
            record = judged.get(line)
            if record is None:
                try:
                    record = self._judged_line(path, line)
                except codec.CodecError as exc:
                    if index == len(lines) - 1 and not rest:
                        break  # a torn last record
                    raise UnreadableRecord(path, exc.reason, exc.detail) from None
            if records and record["seq"] != records[-1]["seq"] + 1:
                raise UnreadableRecord(path, "out_of_order", f"seq {record['seq']}")
            seen[line] = record
            records.append(dict(record))
            clean += len(line) + 1
        if len(data) <= KEPT_LINES:
            self._lines[path] = seen
        else:
            self._lines.pop(path, None)
        return records, data[:clean], data

    def _recover_buffer(self, path: str) -> tuple[_Buffer, list[dict[str, Any]], bytes | None]:
        """The one recovery of a buffer: look for the events directory, read the buffer at `path` whole
        and judge it, make it and the directory durable, and hold the facts of that very reading; what
        `_read_buffer` gives of records and clean bytes is returned beside them. Only this and a write
        that is durable itself hold facts of a buffer. Facts that are held when it starts, as of a
        buffer that a torn line ends, go first: where any step of it fails, the buffer is owed. With the
        directory not there nothing can be synced, so none are held."""
        with self._owing(path):
            self._held.pop(path, None)
            there = self._is_there(EVENTS_DIR)  # every look at it comes before the read
            if not there:
                self._gone(EVENTS_DIR)
            records, clean, data = self._read_buffer(path)
            held = _Buffer(
                records[0]["seq"] if records else 0,
                records[-1] if records else None,
                len(data or b""),
                len(data or b"") - len(clean or b""),
            )
            if data is not None:
                self._sync_file(path)
            # a buffer that was read is synced with its directory; in a directory just made, which holds
            # nothing, there is nothing yet to sync
            if data is not None or (there and EVENTS_DIR not in self._new):
                self._discharge(EVENTS_DIR, looked=True)  # the state directory and the events directory
            if EVENTS_DIR not in self._unconfirmed:
                self._held[path] = held
            self._found_unreadable.discard(path)
        return held, records, clean

    def _facts(self, path: str) -> _Buffer | None:
        """What is held of the buffer at `path`: nothing while the events directory is not there. Where the
        look at that fails, the buffer is found unreadable."""
        try:
            there = self._is_there(EVENTS_DIR)
        except UnreadableRecord:
            self._buffer_unreadable(path)
            raise
        if not there:
            self._gone(EVENTS_DIR)
        return self._held.get(path)

    def _buffer_records(self, path: str) -> list[dict[str, Any]]:
        """The buffer at `path` read whole; one with no facts is recovered first."""
        return self._recover_buffer(path)[1] if self._facts(path) is None else self._read_buffer(path)[0]

    def _buffered(self, path: str) -> _Buffer:
        """The facts of the buffer at `path`, which is read only where none are held."""
        held = self._facts(path)
        return self._recover_buffer(path)[0] if held is None else held

    def buffer(self, run: str, epoch: int) -> list[dict[str, Any]]:
        """The buffered events of one run and epoch in seq order, a torn last one dropped, read whole
        from the file."""
        return self._buffer_records(self._buffer_path(run, epoch))

    def last_buffered(self, run: str, epoch: int) -> dict[str, Any] | None:
        """The last buffered event of one run and epoch, ``None`` when there is none. Reading of the
        source resumes at its `end`."""
        last = self._buffered(self._buffer_path(run, epoch)).last
        return None if last is None else dict(last)

    def more_buffered(self, run: str, epoch: int, after: int) -> bool:
        """Whether there may be an event above `after` in the buffer, by what is held of it: True where
        nothing is. No file is read."""
        held = self._held.get(self._buffer_path(run, epoch))
        return held is None or (held.last is not None and held.last["seq"] > after)

    def _note_change(self, changed: dict[Any, int], key: Any) -> None:
        self._changes += 1
        changed.pop(key, None)  # the latest last
        changed[key] = self._changes

    def changed_since(self, mark: int) -> tuple[int, list[tuple[str, int]], list[str]]:
        """What this process changed after `mark`, the oldest change first: the runs and epochs an event
        was appended for, and the assignments a completion tuple was written for. With them the mark to
        ask from the next time. The work is that of what changed."""
        return self._changes, self._newer(self._appended, mark), self._newer(self._completions, mark)

    def accepted_since(self, mark: int) -> tuple[int, list[str]]:
        """The assignments that an `assignment` or `resend` frame made a durable record of, or found one,
        after `mark`, the oldest first, with the mark to ask from the next time (as `changed_since`)."""
        return self._changes, self._newer(self._accepted, mark)

    @staticmethod
    def _newer(changed: Mapping[Any, int], mark: int) -> list[Any]:
        newer = []
        for key, at in reversed(changed.items()):
            if at <= mark:
                break
            newer.append(key)
        return newer[::-1]

    def next_buffered(self, run: str, epoch: int, after: int, place: Place) -> dict[str, Any] | None:
        """The first buffered event above `after`, ``None`` when there is none, read forward from
        `place`, which moves past it: each line on the way is judged, as of this run and epoch and
        next in order."""
        path = self._buffer_path(run, epoch)
        held = self._facts(path)
        if held is None:  # the one reading that recovers the buffer gives the event too
            held, records, clean = self._recover_buffer(path)
            passed = sum(record["seq"] <= after for record in records)
            if passed == len(records):
                return None
            *lines, rest = clean.split(b"\n", passed + 1)
            place.of, place.seq = held, records[passed]["seq"]
            place.at, place.ask = held.gone + len(clean) - len(rest), len(lines[-1]) + 64
            return records[passed]
        if held.last is None or held.last["seq"] <= after:
            return None
        if place.of is not held or place.at < held.gone or (place.seq is not None and place.seq > after):
            place.of, place.at, place.seq = held, held.gone, None
        try:
            return self._read_forward(path, held, after, place)
        except UnreadableRecord:
            self._buffer_unreadable(path)
            raise

    def _read_forward(self, path: str, held: _Buffer, after: int, place: Place) -> dict[str, Any] | None:
        with ranges_of(path, self.fs) as read:
            if read is None:
                return None
            ask = place.ask
            while True:
                start = place.at - held.gone
                data = read(start, start + ask)
                *lines, rest = data.split(b"\n")
                for index, line in enumerate(lines):
                    try:
                        record = self._judged_line(path, line)
                    except codec.CodecError as exc:
                        end = start + len(data)
                        if index == len(lines) - 1 and not rest and not read(end, end + 1):
                            return None  # a torn last record
                        raise UnreadableRecord(path, exc.reason, exc.detail) from None
                    if record["seq"] != (held.first if place.seq is None else place.seq + 1):
                        raise UnreadableRecord(path, "out_of_order", f"seq {record['seq']}")
                    place.at += len(line) + 1
                    place.seq = record["seq"]
                    place.ask = len(line) + 64
                    if record["seq"] > after:
                        return record
                if len(data) < ask:
                    return None  # the end of the file
                # lines that are passed over are read in growing pieces, a long one until it ends
                ask = min(ask * 2, KEPT_LINES) if lines else ask * 2

    def _buffer_event(self, event: Mapping[str, Any], owed: int | None = None) -> int:
        """Append one event's record durably. Where a trim is copying the buffer, as many bytes of what is there
        are copied on and judged first (`_copy_for`): so what is left to copy grows by no append, and none is
        written after a line that was found unreadable on the way. `owed`: how many of them are still to be
        copied, ``None`` for all. Where one turn does not copy that many, nothing is appended and how many are
        left is returned, to be given to the next call."""
        record = codec.decode_object(dict(event), BUFFER_FIELDS)
        path = self._buffer_path(record["run"], record["epoch"])
        with self._owing(path):
            self._directory(EVENTS_DIR)  # before the buffer is read or changed
            held = self._held.get(path)
            cold = held is None or held.torn  # the file may not be durably there, or a torn record ends it
            if cold:
                held, _, clean = self._recover_buffer(path)
                if held.torn:
                    self._held.pop(path, None)
                    replace(path, clean, self.fs)
                    held.size, held.torn = len(clean), 0
            last = held.last
            if record != last and last is not None and record["seq"] != last["seq"] + 1:
                raise RecordConflict(f"event {record['seq']} does not follow {last['seq']}")
            line = codec.canonical_dumps(record) + b"\n"
            if record != last:
                # the last look that can refuse this append comes before the copy can replace the buffer
                made = not is_there(path, self.fs)
                if owed is None and (job := self._trims.get(path)) is not None and job.fd is not None:
                    # what the trim has read and not all written may not be what the file holds by now: a line
                    # that is begun, and those that wait to be written
                    job.at, job.carry, job.seen = job.at - len(job.carry), b"", 0
                if owed := self._copy_for(path, len(line) if owed is None else owed):
                    return owed
            # noted before the write: also one that fails may leave the event in the file
            self._note_change(self._appended, (record["run"], record["epoch"]))
            self._held.pop(path, None)  # back only once this write is whole
            if record == last:
                self._sync_file(path)
                self.fs.fsync_dir(os.path.dirname(path))
                self._held[path] = held
                return 0
            fd = self.fs.create(path) if made else self.fs.open_append(path)
            try:
                self.fs.write(fd, line)
                self.fs.fsync(fd)
            finally:
                self.fs.close(fd)
            if cold or made:
                self.fs.fsync_dir(os.path.dirname(path))
                self._written(EVENTS_DIR)
            if made:
                held = _Buffer(record["seq"], record, len(line), 0)
            else:
                held.first = held.first if held.last is not None else record["seq"]
                held.last, held.size = record, held.size + len(line)
            self._held[path] = held
            if held.size > KEPT_LINES:
                self._lines.pop(path, None)
        if (job := self._trims.get(path)) is not None:
            job.appended += len(line)
        return 0

    def _copy_for(self, path: str, size: int) -> int:
        """Before `size` bytes are appended to the buffer at `path`: where a trim is copying it, copy as many
        on of what is there, in whole lines that are judged first. One turn copies `_LONGEST_PIECE` bytes at
        most and the rest of a line; how many are left for the next ones, at least one while a line is only
        begun or not all written. What an earlier turn has judged and not all written comes first: it is
        compared with the buffer (`_compare`). Where that reaches the end of the file, the new file takes its
        place now: what is left to copy is not moved further on.

        This is a step of the trim. A buffer that cannot be read ends the trim and refuses the append; what
        fails on the new file ends the trim alone, and the append copies no further. As nothing is done to the
        new file while a line is only begun, every line that the append took from the buffer was judged by
        then. What a read finds past the end of the line it was for, less than `_FIRST_LINE` bytes, is not
        taken."""
        job, held = self._trims.get(path), self._held.get(path)
        if not size or job is None or job.fd is None or held is None or job.of is not held or held.torn:
            return 0  # with a torn line, the append reads the file whole first
        job.piece = max(job.piece, min(size, _LONGEST_PIECE))
        judged = job.kept.size
        try:
            read = self._copy_piece(path, held, job, min(size, _LONGEST_PIECE), appending=True)
            job.appended += max(read - size, 0)  # beyond the event's own length, it counts for the turns too
            if job.carry or job.out or job.at < held.gone + held.size:
                return max(size - (job.kept.size - judged), 1 if job.carry or job.out else 0)
            self._seal(job)
        except _CopyFailed as exc:  # the next committed position tries again
            print(f"worker: {path} is not trimmed: {exc}", file=sys.stderr, flush=True)
            self._drop_trim(path)
            return 0
        except (OSError, UnreadableRecord):
            self._drop_trim(path)
            raise
        self._install_trim(path, held, job)
        return 0

    async def buffer_event(self, event: Mapping[str, Any], *, unless: Callable[[], bool] = lambda: False) -> bool:
        """Append one event's record (`BUFFER_FIELDS`), durably before the event is sent. While a trim of the
        buffer runs, that and the rest of the loop get a turn after `_TOGETHER` bytes of events at most, or one
        event, and one that is longer than what is copied at one turn is appended after the turns that copy as
        much: so events of any number and length that follow each other do not put the trim off. `unless` is
        asked in each of the writer's turns that this waits for: once it is true, nothing is appended. Whether
        the event is in the buffer."""
        owed: int | None = None
        while (owed := await self.serializer.write(lambda: None if unless() else self._buffer_event(event, owed))) != 0:
            if owed is None:
                return False
            await asyncio.sleep(0)
        job = self._trims.get(self._buffer_path(event["run"], event["epoch"]))
        if job is not None and job.appended >= _TOGETHER:
            job.appended = 0
            await asyncio.sleep(0)  # a write that need not wait does not yield by itself
        return True

    @_writes
    def _move_watermark(self, run: str, epoch: int, position: int, generation: int | None) -> None:
        self._see_generation(generation)
        path = self._watermark_path(run, epoch)
        record = codec.decode_object({"run": run, "epoch": epoch, "position": position}, WATERMARK_FIELDS)
        found = self._watermark_at(path)
        held = 0 if found is None else found["position"]
        if found is None or position > held:
            self._replace(path, record)
        else:
            self._confirm_filed(path)
        self._trim(run, epoch, max(position, held))

    def _trim(self, run: str, epoch: int, watermark: int) -> None:
        """Let the buffer go of what is below `watermark`, which is durable: at once where its file is at
        most `TRIM_AT_ONCE` bytes, in a task of its own otherwise."""
        path = self._buffer_path(run, epoch)
        held = self._facts(path)
        recovered = None
        if held is None:
            held, *recovered = self._recover_buffer(path)
        if held.size > TRIM_AT_ONCE:
            self._trim_later(run, epoch, path)
            return
        self._drop_trim(path)
        records, clean = recovered if recovered is not None else self._read_buffer(path)[:2]
        if not records:
            return
        # the event at the watermark stays: only those below it go, and never the last. The seqs follow
        # each other, so those that go are the first lines
        gone = min(sum(record["seq"] < watermark for record in records), len(records) - 1)
        lines = clean.split(b"\n", gone)[-1]  # a line that was read is canonical, so it is kept as it is
        if lines != clean or held.torn:
            with self._owing(path):
                self._held.pop(path, None)  # back only once the new file is durably there
                replace(path, lines, self.fs)
                held.first, held.last = records[gone]["seq"], records[-1]
                held.size, held.torn = len(lines), 0
                held.gone += len(clean) - len(lines)
                held.below = _Front()
                self._held[path] = held

    def _trim_later(self, run: str, epoch: int, path: str) -> None:
        """Start the delayed trim of the buffer at `path`, unless one runs: that one looks at the
        watermark again at each step that judges, and once its new file is in place."""
        if path in self._trims:
            return
        job = self._trims[path] = _Trim(run, epoch)
        tasks = self.task_group or asyncio.get_running_loop()
        task = tasks.create_task(self._run_trim(path, job))
        self._trimming.add(task)
        task.add_done_callback(self._trimming.discard)

    async def _run_trim(self, path: str, job: _Trim) -> None:
        """One step at a turn of the serializer: waiting writes, and a scan, run between two."""
        try:
            while await self.serializer.write(lambda: self._trim_step(path, job)):
                await asyncio.sleep(0)
        except (OSError, UnreadableRecord) as exc:  # the next committed position tries again
            print(f"worker: {path} is not trimmed: {exc}", file=sys.stderr, flush=True)
        finally:
            if self._trims.get(path) is job:
                self._drop_trim(path)

    def _trim_step(self, path: str, job: _Trim) -> bool:
        """One step of `job`; whether it has more to do. One that has none is dropped in this turn, so
        that a later position starts another."""
        if self._trims.get(path) is not job:
            return False
        more = False
        try:
            more = self._advance_trim(path, job)
        finally:
            if not more:
                self._drop_trim(path)
        return more

    def _advance_trim(self, path: str, job: _Trim) -> bool:
        """One step of one phase of `job`: measure, judge or copy. Each phase has an end that is fixed
        when it starts, or one that neither an append nor a committed position moves on without bound."""
        held = self._facts(path)
        if held is None or held.last is None:  # what recovers the buffer comes first
            return False
        if job.of is not held:
            self._discard(job)
            job.of = held
        if job.until is None:
            job.size = job.size or held.size
            last = held.last["seq"]
            target = min(self.watermark(job.run, job.epoch), last)
            if held.first + held.below.lines < target:
                with self._owing(path):
                    self._read_below(path, held.first, held.below, target, job)
            # asked after each piece: positions that are committed as fast as it reads do not put it off
            end = held.first + held.below.lines
            if self._trim_due(held, job.size, whole=end == last):
                job.aim = target
            elif not held.first < job.aim <= end:
                return end < target
            job.until, job.carry = end, b""  # with an aim that is reached: it alone makes no further trim due
        elif held.first + job.judged.lines < job.until:
            with self._owing(path):
                self._read_below(path, held.first, job.judged, job.until, job)
        else:
            self._copy_above(path, held, job)
        if job.until is not None:
            return True
        return held.first < min(self.watermark(job.run, job.epoch), held.last["seq"])

    def _trim_due(self, held: _Buffer, size: int, *, whole: bool) -> bool:
        """Whether a delayed trim of the buffer is due by what `held.below` says lies below the
        watermark. `whole`: that is all but the last event, so nothing but this event stays, and no torn
        line after it either. `size` is the file's length when the measuring started: what half is
        measured against, so that what is appended meanwhile does not put the trim off."""
        if whole and held.torn:
            return True
        if not held.below.lines:
            return False
        # one that a trim before this has made short is trimmed at once, as any short one
        return whole or 2 * held.below.size >= size or held.size <= TRIM_AT_ONCE

    def _read_below(self, path: str, first: int, front: _Front, until: int, job: _Trim) -> None:
        """Move `front` on over the next lines of those from the seq `first` up to `until`, that one not
        included, and judge each: it is canonical, of this run and epoch and next in order. What was read of
        a line that did not end is read again next time, unless no line ended: that one takes some turns."""
        with ranges_of(path, self.fs) as read:
            done, ask, passed = 0, _FIRST_LINE, front.lines
            while first + front.lines < until:
                budget = (TRIM_STEP if front.lines > passed else _LONGEST_PIECE + _LINE_REST) - done
                if budget <= 0:
                    break
                start = front.size + len(job.carry)
                data = b"" if read is None else read(start, start + min(ask, budget))
                if not data:
                    raise UnreadableRecord(path, "io_error", "it ends below the watermark")
                done, ask = done + len(data), ask * 2
                *lines, job.carry = (job.carry + data).split(b"\n")
                self._pass_lines(path, first, front, lines[: until - first - front.lines])
        if front.lines > passed:
            job.carry = b""

    def _pass_lines(self, path: str, first: int, front: _Front, lines: list[bytes]) -> dict[str, Any] | None:
        """Judge `lines`, the next ones after `front`, whose first line is of the seq `first`, and move it
        over them; the record of the last."""
        record = None
        for line in lines:
            try:
                record = self._judged_line(path, line)
            except codec.CodecError as exc:
                raise UnreadableRecord(path, exc.reason, exc.detail) from None
            if record["seq"] != first + front.lines:
                raise UnreadableRecord(path, "out_of_order", f"seq {record['seq']}")
            front.size += len(line) + 1
            front.lines += 1
        return record

    def _copy_piece(self, path: str, held: _Buffer, job: _Trim, most: int, *, appending: bool = False) -> int:
        """One turn of the copy: read and judge the next lines, or go on with those that are judged, and
        write them. How many bytes of the buffer were read. What a turn writes it has read from the buffer
        itself: what only an earlier turn has read is compared with the buffer first, as much as one turn may
        read. While a line is only begun nothing is written, also of the lines before it: it is judged before
        the new file can fail."""
        read, limit = 0, _LONGEST_PIECE + _LINE_REST
        if job.carry or not job.out:
            fresh = not job.carry
            read = self._read_on(path, held, job, most, appending=appending)
            job.seen = len(job.out) if fresh and not job.carry else 0
        if not job.carry and job.seen < len(job.out) and read < limit:
            read += self._compare(path, held, job, limit - read)
        if not job.carry and (data := job.out[job.wrote : min(job.seen, job.wrote + limit)]):
            with self._new_file():
                self.fs.write(job.fd, data)
            job.wrote += len(data)
        if job.wrote == len(job.out):
            job.out, job.seen, job.wrote = b"", 0, 0
        return read

    def _compare(self, path: str, held: _Buffer, job: _Trim, most: int) -> int:
        """Find the next `most` bytes of `job.out` in the buffer, as they were when they were judged, and
        the buffer's end where they are its last. How many bytes were read."""
        wanted = job.out[job.seen : job.seen + most]
        stop = job.at - len(job.out) + job.seen + len(wanted)
        beyond = 1 if stop == held.gone + held.size else 0
        with self._owing(path):
            with ranges_of(path, self.fs) as read:
                start = stop - len(wanted) - held.gone
                data = b"" if read is None else read(start, stop + beyond - held.gone)
            if data != wanted:
                raise UnreadableRecord(path, "io_error", "it does not hold what was read of it any more")
        job.seen += len(wanted)
        return len(data)

    def _read_on(self, path: str, held: _Buffer, job: _Trim, most: int, *, appending: bool) -> int:
        """Read the next lines of what stays of the buffer, `most` bytes and on to the end of the line they
        stop in, or only to the end of one that is begun, and judge them: they are added to `job.out`, what
        is to be written. How many bytes were read. Each line that stays is judged like one that goes, also
        one that was appended since the copy started: a file is not cut down to lines that cannot be read.

        Where the last line does not end within `_LINE_REST` beyond `_LONGEST_PIECE` bytes, the next step
        reads it again from its start, and only one that is longer by itself is read in more turns than one
        (`job.carry`). An append reads on in it at its next turn: it takes nothing that it does not judge. A
        torn line after them is read too, and left out."""
        end = held.gone + held.size
        whole = end - held.torn
        start = job.at
        stop = min(start + (1 if job.carry and start < whole else most), whole if start < whole else end)
        with self._owing(path):
            with ranges_of(path, self.fs) as read:
                data = b"" if read is None else read(start - held.gone, stop - held.gone)
                limit = _LONGEST_PIECE + _LINE_REST
                ended = data.endswith(b"\n")
                while stop < whole and not ended and len(data) < limit:
                    further = min(stop + min(_FIRST_LINE, limit - len(data)), whole)
                    more = read(stop - held.gone, further - held.gone) if read is not None else b""
                    data, stop, ended = data + more, further, b"\n" in more
                    if not more:  # too short, which is found below
                        break
                # at the end: the file is as long as what was appended to it, no more and no less
                ends = b"" if read is None or stop < end else read(held.size - 1, held.size + 1)
            # what would be lost of a file of another length may be its last event
            if len(data) != stop - start or (stop == end and len(ends) != 1):
                raise UnreadableRecord(path, "io_error", "it is not as long as what was appended")
            done = len(data)
            if start < whole:
                if stop < whole and (ended or not appending) and (cut := data.rfind(b"\n") + 1):
                    data, stop = data[:cut], start + cut  # what follows is read again
                taken = job.carry + data
                *lines, job.carry = taken.split(b"\n")
                if lines:
                    job.last = self._pass_lines(path, held.first + job.judged.lines, job.kept, lines)
                    job.out += taken[: len(taken) - len(job.carry)]
                if stop == whole and (job.carry or job.last != held.last):  # the whole record, not its seq alone
                    raise UnreadableRecord(path, "io_error", "it does not end with the last event")
            else:  # the torn line, which does not stay
                job.carry += data
        job.at = stop
        return done

    def _copy_above(self, path: str, held: _Buffer, job: _Trim) -> None:
        """Copy the next piece of what stays of the buffer into the new file, and sync it. The copy ends
        where the file does; before an append, as much is copied as it adds (`_copy_for`). After the last
        piece the new file takes the buffer's place. An error on the new file is none of the buffer."""
        if job.fd is None:
            with self._new_file():
                job.fd, job.temp = self.fs.create_temp(os.path.dirname(path), os.path.basename(path))
            job.at, job.piece = held.gone + job.judged.size, TRIM_STEP
        self._copy_piece(path, held, job, job.piece)
        if job.out or job.at < held.gone + held.size:
            if not job.carry:  # else nothing was written
                with self._new_file():
                    self.fs.fsync(job.fd)
            return
        if held.torn:  # nothing was appended since: an append to such a file recovers the buffer
            with self._owing(path):
                self._judge_torn(path, job.carry)
        self._seal(job)
        self._install_trim(path, held, job)

    @contextlib.contextmanager
    def _new_file(self) -> Iterator[None]:
        """Steps on the new file of a trim: an error of them is none of the buffer."""
        try:
            yield
        except OSError as exc:
            raise _CopyFailed(*exc.args) from exc

    def _seal(self, job: _Trim) -> None:
        """The new file holds all that stays: sync and close it."""
        with self._new_file():
            self.fs.fsync(job.fd)
            fd, job.fd = job.fd, None
            self.fs.close(fd)

    def _install_trim(self, path: str, held: _Buffer, job: _Trim) -> None:
        """Put the new file of `job`, durable and whole, in the buffer's place."""
        with self._owing(path):
            self._held.pop(path, None)  # back only once the new file is durably there
            self.fs.rename(job.temp, path)
            job.temp = ""
            self.fs.fsync_dir(os.path.dirname(path))
        cut = held.gone + job.judged.size
        held.first += job.judged.lines
        held.size, held.torn, held.gone = held.size - job.judged.size - held.torn, 0, cut
        held.below, job.judged, job.kept, job.until, job.size = _Front(), _Front(), _Front(), None, 0
        job.carry = b""  # the torn line, if there was one
        self._held[path] = held
        self._lines.pop(path, None)

    def _judge_torn(self, path: str, rest: bytes) -> None:
        """That `rest`, after the last event of the buffer at `path`, is a torn last line, as a read judges
        it: one that can be read by now is an event, and more than one is no torn line."""
        line, ended, beyond = rest.partition(b"\n")
        if not ended:
            return
        if not beyond:
            try:
                self._judged_line(path, line)
            except codec.CodecError:
                return
        raise UnreadableRecord(path, "io_error", "it does not end in a torn line any more")

    def _drop_trim(self, path: str) -> None:
        if (job := self._trims.pop(path, None)) is not None:
            self._discard(job)

    def _discard(self, job: _Trim) -> None:
        """Let go of what `job` has read, and made and not put in place."""
        fd, temp, job.fd, job.temp, job.carry, job.out = job.fd, job.temp, None, "", b"", b""
        job.until, job.judged, job.kept, job.size, job.aim = None, _Front(), _Front(), 0, 0
        job.seen = job.wrote = 0
        if fd is not None:
            with contextlib.suppress(OSError):
                self.fs.close(fd)
        if temp:
            with contextlib.suppress(OSError):
                self.fs.unlink(temp)

    async def move_watermark(self, run: str, epoch: int, position: int, generation: int | None = None) -> None:
        """Take a position the controller committed (an event ack or `welcome`): the watermark never
        moves down. Buffered events strictly below it are trimmed, never the last record: from a long
        file later, which this does not wait for (`_trim`)."""
        await self.serializer.write(lambda: self._move_watermark(run, epoch, position, generation))

    # ---- the event sources ------------------------------------------------------------------------

    def _source_at(self, path: str) -> dict[str, Any] | None:
        self._check(SOURCES_DIR, path)
        record = self._filed(path, SOURCE_FIELDS)
        if record is not None and path != self._source_path(record["run"], record["epoch"]):
            raise UnreadableRecord(path, "misnamed")
        return record

    def source(self, run: str, epoch: int) -> tuple[str, str] | None:
        """The device and inode of the event source as first read, ``None`` before that."""
        record = self._source_at(self._source_path(run, epoch))
        return None if record is None else (record["device"], record["inode"])

    @_writes
    def _record_source(self, run: str, epoch: int, device: str, inode: str) -> None:
        path = self._source_path(run, epoch)
        record = codec.decode_object(
            {"run": run, "epoch": epoch, "device": device, "inode": inode}, SOURCE_FIELDS
        )
        held = self._source_at(path)
        if held is None:
            self._replace(path, record)
        elif held != record:
            raise RecordConflict(f"the source of run {run} at epoch {epoch} was another file")
        else:
            self._confirm_filed(path)

    async def record_source(self, run: str, epoch: int, device: str, inode: str) -> None:
        """Keep which file the event source was at its first read. It never changes."""
        await self.serializer.write(lambda: self._record_source(run, epoch, device, inode))

    # ---- what was found unreadable --------------------------------------------------------------

    def found_unreadable(self, *, again: bool = True) -> bool:
        """Whether a buffer, an assignment record or an evidence entry that was found unreadable has
        not been read well since, or a buffer is still owed its recovery after a failed step; while so,
        no outcome is sent. Each record or entry such is read again here and each buffer recovered
        (`_recover_buffer`), unless `again` is false, and no other file: with none found, nothing is
        read. A read that finds nothing at the path is one that reads well: a buffer or an entry may be
        found unreadable by a read that fails where nothing is."""
        for path in sorted(self._found_unreadable) if again else ():
            directory = os.path.basename(os.path.dirname(path))
            with contextlib.suppress(OSError, UnreadableRecord, ScanFailed):
                if directory == ASSIGNMENTS_DIR:
                    self._read_assignment(path)
                elif directory == EVIDENCE_DIR:
                    self._read_evidence(_identity(path))
                else:
                    self._recover_buffer(path)
        return bool(self._found_unreadable)

    # ---- the scan -------------------------------------------------------------------------------

    def _header(self) -> Header:
        """A watermark or evidence list that cannot all be read, or evidence that cannot be made
        durable, is left empty: the snapshot that meets it fails its scan, and a failed scan's header
        applies nothing."""
        watermarks: list[Mapping[str, Any]] = []
        evidence: list[Mapping[str, Any]] = []
        with contextlib.suppress(ScanFailed, UnreadableRecord, OSError):
            watermarks = self.watermarks()
        with contextlib.suppress(ScanFailed, UnreadableRecord, OSError):
            self._settle_evidence()
            evidence = self._every_evidence()
        return Header(self.binding(), watermarks, evidence)

    def _snapshot(self) -> Snapshot:
        try:
            buffered = {}
            for match in self._listing(EVENTS_DIR, _BUFFER):
                path = self._path(EVENTS_DIR, match.string)
                records = self._buffer_records(path)
                if records:
                    buffered[records[0]["run"], records[0]["epoch"]] = records
            for match in self._listing(SOURCES_DIR, _WATERMARK):  # none is reported; each must read
                self._source_at(self._path(SOURCES_DIR, match.string))
            assignments = self._every_record(lambda record: False)
            self._settle_moves(assignments)  # which makes durable what is void
            try:
                self._settle_evidence()
            except OSError as exc:
                raise ScanFailed(f"the evidence log cannot be made durable: {exc}") from None
            return Snapshot(
                binding=self.binding(),
                watermarks=self.watermarks(),
                evidence=self._every_evidence(),
                assignments=assignments,
                commands=self.commands(),
                buffered=buffered,
            )
        except (UnreadableRecord, OSError) as exc:  # an OSError: what cannot be made durable
            raise ScanFailed(str(exc)) from None

    @contextlib.asynccontextmanager
    async def scan(self) -> AsyncIterator[Scan]:
        """Hold the serializer for one scan and its hello: no other write runs until this closes."""
        async with self.serializer.scan() as turn:
            yield Scan(self, turn)


class Scan:
    """What an open scan may do: read the durable state and append what it observes."""

    def __init__(self, records: WorkerRecords, turn: ScanTurn) -> None:
        self._records = records
        self._turn = turn

    def complete(self) -> None:
        """Complete the records from the authority directory before they are read
        (`WorkerRecords.complete_from_authority`); `ScanFailed` where that cannot all be done."""
        self._turn.write(self._records._complete_from_authority)

    def snapshot(self) -> Snapshot:
        """`ScanFailed` when any of it cannot be read, a command's log excepted."""
        return self._records._snapshot()

    def header(self) -> Header:
        """What a `hello`'s header takes from the state directory, a failed scan's too."""
        return self._records._header()

    def log_evidence(self, kind: str, body: Any) -> int:
        return self._turn.write(lambda: self._records._log_evidence(kind, body))

    def next_evidence_id(self) -> int:
        """The id the next `log_evidence` gives."""
        return self._records._next_evidence_id()
