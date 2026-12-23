"""Reading a run's record for its callbacks: the wake-ups after a position,
and whether the latest launch has ended (`read_run`). What the launches need of
the record is here too (`record_size`, `record_ending`, `last_line_start`), so
that no other module opens it.

**The wake-ups.** Each is one line of `events.jsonl` that the table below
names, or the ending of a launch. The record is written inside the job, so
nothing from it is handed on unchecked: types and reasons come from the fixed
lists here, a task id must match `_TASK_ID`, and a time must parse and not lie
in the future.

**The position** is the byte offset after the last complete line covered, the
SHA-256 of that line and of the record's first line, and the number of launch
endings covered. When the line before the offset is no longer that line, the
record was cut or rewritten and is read again from the start position; when the
first line differs, or the run directory is gone, the run was deleted. So it
was when its control token is not the one it had (`run_incarnation`): that tells
a new run with the id of a deleted one also before a first line is known. Who
cannot tell whose the id is (`run_replaced`) has nothing called.

**Launches** are passed in, in order, as the run file lists them: `id`,
`offset` and, for an ending the record does not hold, `ending` (`reason`,
`time`). A launch covers the record from its offset up to the next one's.
"""

from __future__ import annotations

import bisect
import contextlib
import errno
import hashlib
import json
import os
import re
import stat
from collections.abc import Iterator, Mapping, MutableMapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO

from .callbacks_store import Run

# a longer line is skipped; a longer host.json or termination marker is missing
MAX_BYTES = 1024 * 1024
_CHUNK = 64 * 1024
_INCARNATION = re.compile(r"[0-9a-f]{64}")
_TASK_ID = re.compile(r"(cure-|retake-)?[0-9]{1,6}(-[0-9]{1,6}){0,3}[a-z]?")
# the values of a `state` event that end a launch
_RECORD_ENDINGS = ("succeeded", "failed", "aborted", "exhausted")
# and the two that only a resume or docker can tell
ENDING_REASONS = (*_RECORD_ENDINGS, "container_died", "stopped")

# -- the table ----------------------------------------------------------------

# the reason of a park: by `trigger` for findings, by `deadEndKind` for a dead
# end, else by `kind`
_FINDINGS_PARKS = {"incurable": "incurable",
                   "reviewer_escalation": "reviewer_escalation",
                   "last_cure_pass": "last_cure_pass",
                   "cure_rounds_spent": "cure_ceiling"}
_DEAD_END_PARKS = {"unreachable": "unreachable_tasks",
                   "no_selectable": "no_selectable_tasks",
                   "stagnation": "stagnation",
                   "validation_exhausted": "validation_exhausted"}
_OTHER_PARKS = {kind: kind for kind in ("secret", "petition_hold",
                                        "verified_unchanged")}
_DEAD_ENDS = {"stagnation": "stagnation",
              "no_selectable": "no_selectable_tasks"}
_VERDICT_CHANNELS = {"review": "final_review", "verdictGate": "peer_gate"}
_PHASE_JUDGES = {"review": "phase_review", "verdict_gate": "phase_peer_gate"}
_BUDGETS = {"iterations": "iterations", "deadline": "deadline"}


def _listed(reasons: dict[str, str], value: Any) -> str:
    """The reason for `value`, or `other`: the value itself is never handed on."""
    return reasons.get(value, "other") if isinstance(value, str) else "other"


def _park_reason(event: dict) -> str:
    kind = event.get("kind")
    if kind == "findings":
        return _listed(_FINDINGS_PARKS, event.get("trigger"))
    if kind == "dead_end":
        return _listed(_DEAD_END_PARKS, event.get("deadEndKind"))
    return _listed(_OTHER_PARKS, kind)


def _wakeup_of(event: dict) -> tuple[str, str | None, str | None] | None:
    """`(type, reason, task)` of the table's row the event meets, or None. The
    `state` rows are the endings of launches and are not here."""
    match event["type"]:
        case "input.parked" if event.get("timeoutAtPark") is not True:
            return "input_needed", _park_reason(event), None
        case "dead_end.detected":
            kind = event.get("kind")
            if isinstance(kind, str) and kind in _DEAD_ENDS:
                return "input_needed", _DEAD_ENDS[kind], None
        case "task" if event.get("newStatus") == "failed":
            task = event.get("taskId")
            if not (isinstance(task, str) and _TASK_ID.fullmatch(task)):
                task = None
            return "task_failed", None, task
        case "plan_review.rejected":
            return "plan_rejected", "peer_plan_review", None
        case "approach.verdict_recorded" if event.get("verdict") == "rejected":
            return ("review_rejected",
                    _listed(_VERDICT_CHANNELS, event.get("channel")), None)
        case "phase_gate.rejected":
            return ("review_rejected",
                    _listed(_PHASE_JUDGES, event.get("judge")), None)
        case "approach.mid_plan_review_cure":
            return "review_rejected", "mid_plan_review", None
        case "budget.warning":
            return "budget_near", _listed(_BUDGETS, event.get("budget")), None
        case "spend.warning":
            return "budget_near", "spend", None
    return None


# -- what is handed out -------------------------------------------------------

@dataclass(frozen=True)
class Position:
    offset: int = 0
    line: str | None = None   # SHA-256 of the line before `offset`
    first: str | None = None  # SHA-256 of the record's first line
    endings: int = 0          # how many launches' endings are covered

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, record: dict[str, Any]) -> Position:
        return cls(record["offset"], record["line"], record["first"],
                   record["endings"])


@dataclass(frozen=True)
class Wakeup:
    id: str
    time: str
    type: str
    reason: str | None = None
    task: str | None = None


@dataclass(frozen=True)
class Reading:
    events: list[Wakeup]     # after the position, in the record's order
    position: Position       # covers them all
    latest_ended: bool       # the latest launch has its ending
    size: int = 0            # of the record, in bytes
    skipped: int = 0         # bad lines after the position
    deleted: bool = False    # the run is gone, or its id is used again


def event_object(run: Run, wakeup: Wakeup) -> dict[str, str]:
    """The wake-up as a call's JSON holds it."""
    event = {"id": wakeup.id, "run": run.run_id, "time": wakeup.time,
             "type": wakeup.type}
    if wakeup.reason is not None:
        event["reason"] = wakeup.reason
    if wakeup.task is not None:
        event["task"] = wakeup.task
    state_dir = state_dir_field(run)
    if state_dir is not None:
        event["stateDir"] = state_dir
    return event


def state_dir_field(run: Run) -> str | None:
    """The `stateDir` of a run's entries: None for the default state directory,
    else its path, as text that can always be encoded."""
    if run.state_dir == os.path.realpath(Path.home() / ".ralphd"):
        return None
    return os.fsencode(run.state_dir).decode("utf-8", "replace")


# -- the files of a run directory ---------------------------------------------

@contextlib.contextmanager
def _open_regular(path: Path) -> Iterator[BinaryIO | None]:
    """`path` opened for reading if it is a regular file and no symlink, else
    None: the job can write there, and could point anywhere."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        yield None
        return
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        yield None
        return
    with os.fdopen(fd, "rb") as handle:
        yield handle


def read_document(path: Path) -> dict[str, Any] | None:
    """`host.json` or `operator-termination.json`: the JSON object, or None for
    one that counts as missing or holds none."""
    with _open_regular(path) as handle:
        if handle is None:
            return None
        data = handle.read(MAX_BYTES + 1)
    return None if len(data) > MAX_BYTES else _json_object(data)


def _no_json(token: str) -> None:
    raise ValueError(f"{token} is not JSON")


def _json_object(data: bytes) -> dict[str, Any] | None:
    """The JSON object `data` is, or None. `json.loads` alone would also take
    `NaN`, `Infinity` and bytes that are not UTF-8."""
    try:
        document = json.loads(data.decode("utf-8"), parse_constant=_no_json)
    except (ValueError, RecursionError):
        return None
    return document if isinstance(document, dict) else None


def _lines(handle: BinaryIO, offset: int) -> Iterator[tuple[int, int, str, bytes | None]]:
    """`(start, end, SHA-256, bytes)` of each complete line from `offset`, the
    bytes without the newline and None for a line over the limit. A half line
    at the end is left for the next look."""
    handle.seek(offset)
    while True:
        chunk = handle.readline(MAX_BYTES + 2)
        whole = chunk.endswith(b"\n")
        if not whole and len(chunk) < MAX_BYTES + 2:
            return
        body = chunk.removesuffix(b"\n")
        digest = hashlib.sha256(body)
        length = len(chunk)
        while not chunk.endswith(b"\n"):
            chunk = handle.readline(_CHUNK)
            if not chunk:
                return
            digest.update(chunk.removesuffix(b"\n"))
            length += len(chunk)
        content = body if whole and len(body) <= MAX_BYTES else None
        yield offset, offset + length, digest.hexdigest(), content
        offset += length


def _line_before(handle: BinaryIO, offset: int, size: int) -> str | None:
    """SHA-256 of the line that ends at `offset`, or None if none does."""
    if not 0 < offset <= size:
        return None
    handle.seek(offset - 1)
    if handle.read(1) != b"\n":
        return None
    start, at = 0, offset - 1
    while at > 0:
        step = min(_CHUNK, at)
        handle.seek(at - step)
        found = handle.read(step).rfind(b"\n")
        if found >= 0:
            start = at - step + found + 1
            break
        at -= step
    digest = hashlib.sha256()
    handle.seek(start)
    left = offset - 1 - start
    while left > 0:
        data = handle.read(min(_CHUNK, left))
        if not data:
            return None
        digest.update(data)
        left -= len(data)
    return digest.hexdigest()


def _event(content: bytes | None) -> dict | None:
    """The line's event, or None for a line that is skipped."""
    if content is None:
        return None
    event = _json_object(content)
    if (event is None or type(event.get("id")) is not int
            or event["id"] < 1 or not isinstance(event.get("type"), str)):
        return None
    return event


# -- what the launches need of the record --------------------------------------

def run_directory(run: Run) -> Path:
    return Path(run.state_dir) / "runs" / run.run_id


def record_size(directory: Path) -> int:
    """The size of the run directory's `events.jsonl` in bytes, 0 for one that
    counts as missing."""
    with _open_regular(directory / "events.jsonl") as handle:
        return 0 if handle is None else os.fstat(handle.fileno()).st_size


def _events_from(run: Run, offset: int) -> Iterator[tuple[int, dict, bytes]]:
    """`(start, event, bytes)` of each complete line from `offset` that is one."""
    with _open_regular(run_directory(run) / "events.jsonl") as handle:
        if handle is None:
            return
        for begin, _end, _digest, content in _lines(handle, offset):
            event = _event(content)
            if event is not None:
                yield begin, event, content


def _ending_of(event: dict) -> str | None:
    """The ending a `state` event with an ending's value says, or None."""
    state = event.get("state")
    return state if event["type"] == "state" and state in _RECORD_ENDINGS else None


def record_ending(run: Run, offset: int, end: int | None = None) -> str | None:
    """The first ending a line that starts in `[offset, end)` holds, or None:
    with `end` None, up to the end of the record."""
    for begin, event, _content in _events_from(run, offset):
        if end is not None and begin >= end:
            break
        ending = _ending_of(event)
        if ending is not None:
            return ending
    return None


def last_line_start(run: Run, type_: str) -> int | None:
    """The offset of the last line whose event is of `type_`, or None."""
    found = None
    for begin, event, _content in _events_from(run, 0):
        if event["type"] == type_:
            found = begin
    return found


def check_readable(run: Run) -> None:
    """Raise OSError when the run directory or its record may not be read. A
    record that counts as missing is no error."""
    directory = run_directory(run)
    os.listdir(directory)
    try:
        os.close(os.open(directory / "events.jsonl",
                         os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK))
    except PermissionError:
        raise
    except OSError:
        pass


def open_park(run: Run, end: int, *, now: datetime) -> Wakeup | None:
    """The wake-up of the park that is open at offset `end`: the last
    `input.parked` before it that waits for an answer, if neither an answer, a
    timeout nor another state follows it. A resume of a parked run writes
    `awaiting_input` again, which leaves the question open."""
    park = None
    for begin, event, content in _events_from(run, 0):
        if begin >= end:
            break
        match event["type"]:
            case "input.parked" if event.get("timeoutAtPark") is not True:
                park = event, content
            case "input.answered" | "input.timed_out":
                park = None
            case "state" if event.get("state") != "awaiting_input":
                park = None
    if park is None:
        return None
    event, content = park
    return Wakeup(_event_id(run, b"line", content),
                  _checked_time(event.get("ts"), now) or _format_time(now),
                  "input_needed", _park_reason(event))


# -- reading ------------------------------------------------------------------

def _event_id(run: Run, source: bytes, data: bytes) -> str:
    digest = hashlib.sha256()
    for part in (os.fsencode(run.state_dir), os.fsencode(run.run_id), source):
        digest.update(part + b"\0")
    digest.update(data)
    return f"ev-{digest.hexdigest()[:24]}"


def _checked_time(value: Any, now: datetime) -> str | None:
    """`value` as `2026-01-02T03:04:05Z`, if it is a time with a zone that is
    not in the future."""
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value)
        if at.tzinfo is None:
            return None
        at = at.astimezone(UTC)
    except (ValueError, OverflowError):
        return None
    return None if at > now else _format_time(at)


def _format_time(at: datetime) -> str:
    return at.astimezone(UTC).replace(tzinfo=None, microsecond=0).isoformat() + "Z"


class _Endings:
    """The one ending of each launch whose ending is not yet covered."""

    def __init__(self, run: Run, launches: Sequence[dict], covered: int) -> None:
        self.run = run
        self.launches = launches
        self.offsets = [launch["offset"] for launch in launches]
        self.covered = covered
        self.count = covered
        self.seen: set[int] = set()
        # endings the run file holds win over any line, and follow all the
        # other events of their launch
        self.stored = [(i, launches[i]["ending"])
                       for i in range(covered, len(launches))
                       if launches[i].get("ending")]
        self.seen.update(i for i, _ in self.stored)

    def scan_from(self, offset: int) -> int:
        """Where reading starts: an ending not yet covered can lie before the
        position, as for a run that had ended when it was registered."""
        if self.covered < len(self.launches):
            return max(0, min(offset, self.offsets[self.covered]))
        return offset

    def of_line(self, start: int) -> int | None:
        """The launch an ending line at `start` ends, if it is the first one."""
        index = bisect.bisect_right(self.offsets, start) - 1
        if index < self.covered or index in self.seen:
            return None
        self.seen.add(index)
        return index

    def cover(self, index: int) -> str:
        """Count the launch's ending as handed out and give its event id."""
        self.count = max(self.count, index + 1)
        launch = str(self.launches[index]["id"]).encode()
        return _event_id(self.run, b"launch", launch)

    def stored_before(self, start: int | None) -> Iterator[tuple[int, dict]]:
        """The stored endings of the launches over before a line at `start`;
        with None, all that are left."""
        while self.stored:
            index = self.stored[0][0]
            if start is not None and (index + 1 >= len(self.offsets)
                                      or start < self.offsets[index + 1]):
                return
            yield self.stored.pop(0)

    @property
    def latest_ended(self) -> bool:
        latest = len(self.launches) - 1
        return latest >= 0 and (latest < self.covered or latest in self.seen)


def run_gone(run: Run) -> bool:
    """Whether the run directory is certainly not there any more."""
    try:
        return not stat.S_ISDIR(os.stat(run_directory(run)).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False


def token_incarnation(token: bytes) -> str:
    """The incarnation of the run with this control token."""
    return hashlib.sha256(token).hexdigest()


def run_incarnation(run: Run) -> str:
    """What tells the run from any other that ever has its id: the SHA-256 of
    the control token, which `start` makes anew before the run directory and no
    later command changes. `start` and `resume` note it in `host.json` too, for
    who may read the run directory and not the token. Empty for a run of an
    older `start`, which has no token. Raises OSError when neither tells it."""
    unread = None
    try:
        token = _control_token(run)
    except OSError as exc:
        token, unread = None, exc
    if token:
        return token_incarnation(token)
    noted = (read_document(run_directory(run) / "host.json") or {}).get("incarnation")
    if isinstance(noted, str) and _INCARNATION.fullmatch(noted):
        return noted
    if token is None and unread is None:
        return ""
    raise unread or OSError(errno.ENODATA, "the control token is empty")


def _control_token(run: Run) -> bytes | None:
    """The run's control token, or None when it has none. Raises OSError for one
    that is there and cannot be read."""
    path = Path(run.state_dir) / "control" / run.run_id / ".control-token"
    legacy = run_directory(run) / ".control-token"
    for _ in range(2):  # again: `resume` moves the one in the run directory
        with contextlib.suppress(FileNotFoundError):
            return path.read_bytes()
        with _open_regular(legacy) as handle:  # the job can write there
            if handle is not None:
                return handle.read(MAX_BYTES)
    if os.path.lexists(legacy):
        raise OSError(errno.EACCES, "the control token cannot be read")
    return None


def run_replaced(run: Run, registration: Mapping[str, Any]) -> bool:
    """Whether the id is used by another run than the one the registration was
    made for. A registered run that has no token now is not known to be another
    one. Raises OSError when it cannot be told for the moment.

    A registration without an `incarnation` is of a run whose token could not be
    read and whose `host.json` did not tell it: it knows the run by the record's
    first line, and by nothing while the record holds none."""
    incarnation = registration.get("incarnation")
    if isinstance(incarnation, str):
        return bool(now := run_incarnation(run)) and now != incarnation
    start = registration.get("start")
    known = start.get("first") if isinstance(start, dict) else None
    with _open_regular(run_directory(run) / "events.jsonl") as handle:
        first = None if handle is None else _first_line(handle)
    if known is None or first is None:
        raise OSError(errno.ENODATA, "it cannot be told whose the run id is")
    return first != known


def _first_line(handle: BinaryIO) -> str | None:
    """SHA-256 of the record's first line, None while it holds no complete one."""
    return next((line[2] for line in _lines(handle, 0)), None)


def read_run(run: Run, position: Position, *, launches: Sequence[dict] = (),
             start: Position | None = None, now: datetime | None = None,
             first_seen: MutableMapping[str, str] | None = None) -> Reading:
    """The wake-ups of `run` after `position` and the state of its latest
    launch.

    `start` is the registration's start position, read from again when the
    record was cut. `first_seen` keeps, by event id, the time an event was given
    when it was first read, so that it stays the same while the event waits:
    pass the same mapping at every look."""
    now = datetime.now(UTC) if now is None else now
    first_seen = {} if first_seen is None else first_seen
    directory = run_directory(run)
    if run_gone(run):
        return Reading([], position, False, deleted=True)
    with _open_regular(directory / "events.jsonl") as handle:
        size = 0 if handle is None else os.fstat(handle.fileno()).st_size
        first = None if handle is None else _first_line(handle)
        if first is not None and position.first not in (None, first):
            return Reading([], position, False, size=size, deleted=True)
        if (first is not None and position.offset
                and _line_before(handle, position.offset, size) != position.line):
            position = _rewound(handle, size, start, first)
        return _read(run, handle, size, first, position, launches, now, first_seen)


def _rewound(handle: BinaryIO, size: int, start: Position | None, first: str) -> Position:
    """The start position if the record still holds it, else the beginning."""
    if start is None:
        return Position(first=first)
    if start.offset and _line_before(handle, start.offset, size) != start.line:
        return Position(first=first, endings=start.endings)
    return Position(start.offset, start.line, first, start.endings)


def _read(run: Run, handle: BinaryIO | None, size: int, first: str | None,
          position: Position, launches: Sequence[dict], now: datetime,
          first_seen: MutableMapping[str, str]) -> Reading:
    endings = _Endings(run, launches, position.endings)
    events: list[Wakeup] = []
    offset, last, skipped = position.offset, position.line, 0

    def timed(event_id: str, value: Any) -> str:
        # kept also when a source time that lay in the future has passed since
        return first_seen.setdefault(
            event_id, _checked_time(value, now) or _format_time(now))

    def add_stored(before: int | None) -> None:
        for index, ending in endings.stored_before(before):
            reason = ending.get("reason")
            add_ending(index, reason if reason in ENDING_REASONS else "other",
                       ending.get("time"))

    def add_ending(index: int, reason: str, value: Any) -> None:
        event_id = endings.cover(index)
        events.append(Wakeup(event_id, timed(event_id, value), "run_ended", reason))

    lines = () if handle is None else _lines(handle, endings.scan_from(position.offset))
    for begin, end, digest, content in lines:
        # of a line covered before, only an ending can still be due
        new = begin >= position.offset
        if new:
            offset, last = end, digest
        add_stored(begin)
        event = _event(content)
        if event is None:
            skipped += new
            continue
        if event["type"] == "state":
            state = _ending_of(event)
            if state is not None:
                index = endings.of_line(begin)
                if index is not None:
                    add_ending(index, state, event.get("ts"))
        elif new:
            row = _wakeup_of(event)
            if row is not None:
                event_id = _event_id(run, b"line", content)
                kind, reason, task = row
                events.append(Wakeup(event_id, timed(event_id, event.get("ts")),
                                     kind, reason, task))
    add_stored(None)
    after = Position(offset, last, first or position.first, endings.count)
    return Reading(events, after, endings.latest_ended, size=size, skipped=skipped)
