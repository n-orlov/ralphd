"""The journal (P.1.1, P.1.2): one append-only file of entries, one per line.

An entry is its position (1, 2, 3 …), the digest of the entry before it (``null`` for the first), its
own digest, the clock reading in microseconds, the statements of one catalogue change and the facts
that the change means. The line is a canonical JSON object ended by a newline, and its digest is the
SHA-256 of the canonical JSON of the object without ``digest``. An entry is all or nothing: a line
without its newline or with another digest is no entry.

Every format keeps that much of a line, so that an older version tells a newer entry from a damaged
one. `scan` reads a file's bytes and judges nothing that only a start can judge: what the mark counts
is the caller's to say (`Reading.torn_tail`).
"""

from __future__ import annotations

import base64
import hashlib
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ralphd.dist.protocol import codec
from ralphd.dist.protocol.durable import REAL, Filesystem, read_present

FORMAT = 1
NAME = "journal.jsonl"

# the closed list of P.1.2: a fact that is not here makes the journal one of a newer version
FACTS: tuple[str, ...] = (
    "init",
    "schema",
    "node",
    "reserve",
    "accept",
    "verdict",
    "outage",
    "outage_end",
    "command",
    "command_answer",
    "abort_intent",
    "abort_disposition",
    "hold",
    "hold_end",
    "hold_resolved",
    "restriction",
    "restriction_cleared",
    "gone_confirmed",
    "gone_refuted",
    "remove_node",
    "orphan",
    "orphan_stop",
    "orphan_gone",
)

# P.1.2 and H.4 give these their epoch: without it such a fact is none
_WITH_EPOCH = frozenset({"reserve", "verdict", "orphan"})
_WITH_EPOCHS = frozenset({"hold"})
# the abort of a queued run and its command have no epoch (P.8.8), and say so with null; no other fact may
_NULL_EPOCH = frozenset({"command", "command_answer", "abort_intent", "abort_disposition"})
_EPOCH_OR_NULL = codec.nullable(codec.POS)


_ENTRY = {
    "position": codec.POS,
    "previous": codec.nullable(codec.STR),
    "digest": codec.STR,
    "format": codec.POS,
    "clock": codec.UINT,
    "statements": codec.ANY,
    "facts": codec.ANY,
}
_STATEMENT = {"sql": codec.STR, "params": codec.ANY, "counted": codec.ANY}
_INIT = {"fact": codec.STR, "journal": codec.STR, "catalogue": codec.STR, "version": codec.POS}


@dataclass(frozen=True)
class Statement:
    """One statement of a catalogue change. ``counted`` is false for one of P.2.1's exceptions."""

    sql: str
    params: tuple[Any, ...] = ()  # each None, a string, a number of at least 0, a boolean or bytes
    counted: bool = True


@dataclass(frozen=True)
class Entry:
    position: int
    previous: str | None
    digest: str
    clock: int
    statements: tuple[Statement, ...]
    facts: tuple[Mapping[str, Any], ...]


@dataclass(frozen=True)
class BadLine:
    """The first line that is not the next entry."""

    position: int  # of the entry that should stand there
    offset: int  # where the line starts in the file
    why: str
    newer: bool = False  # a whole line of a newer format or with an unknown fact
    whole: bool = True  # false for what a power loss can leave: a piece of a line, or rubbish


@dataclass(frozen=True)
class Reading:
    entries: tuple[Entry, ...] = ()
    end: int = 0  # the bytes up to the end of the last of `entries`
    bad: BadLine | None = None
    whole_after: bool = False  # a whole line stands after the bad one

    def torn_tail(self, committed: int) -> bool:
        """Whether what follows `entries` is P.3's torn tail, where the mark counts `committed`."""
        bad = self.bad
        return bad is not None and not (bad.whole or self.whole_after) and len(self.entries) >= committed


class _Refused(Exception):
    def __init__(self, why: str, *, newer: bool = False, whole: bool = True) -> None:
        super().__init__(why)
        self.newer = newer
        self.whole = whole


def path_in(journal_dir: str) -> str:
    return os.path.join(journal_dir, NAME)


def init_fact(journal_id: str, catalogue_id: str) -> dict[str, Any]:
    """The one fact of the first entry."""
    return {"fact": "init", "journal": journal_id, "catalogue": catalogue_id, "version": FORMAT}


def encode(
    position: int,
    previous: str | None,
    clock: int,
    statements: Sequence[Statement],
    facts: Sequence[Mapping[str, Any]],
) -> tuple[Entry, bytes]:
    """The entry that stands at `position` after the digest `previous`, and its line. `ValueError` for
    one that no reader would take."""
    body: dict[str, Any] = {
        "position": position,
        "previous": previous,
        "format": FORMAT,
        "clock": clock,
        "statements": [
            {"sql": one.sql, "params": [_stored(value) for value in one.params], "counted": one.counted}
            for one in statements
        ],
        "facts": [dict(fact) for fact in facts],
    }
    body["digest"] = _digest(body)
    line = codec.canonical_dumps(body)
    try:
        entry = _judge(line, position, previous)
    except _Refused as refused:
        raise ValueError(f"not a journal entry: {refused}") from None
    return entry, line + b"\n"


def scan(data: bytes) -> Reading:
    """The entries of the journal's bytes, and its first bad line."""
    *lines, rest = data.split(b"\n")
    entries: list[Entry] = []
    end = 0
    bad: BadLine | None = None
    for line in lines:
        if bad is not None:
            if _is_whole(line):
                return Reading(tuple(entries), end, bad, whole_after=True)
            continue
        position = len(entries) + 1
        try:
            entries.append(_judge(line, position, entries[-1].digest if entries else None))
        except _Refused as refused:
            bad = BadLine(position, end, str(refused), refused.newer, refused.whole)
        else:
            end += len(line) + 1
    if bad is None and rest:
        bad = BadLine(len(entries) + 1, end, "a line without its newline", whole=False)
    return Reading(tuple(entries), end, bad)


def read(path: str, fs: Filesystem = REAL) -> Reading | None:
    """`scan` of the file at `path`, ``None`` when nothing is there; `UnreadableRecord` otherwise."""
    data = read_present(path, fs)
    return None if data is None else scan(data)


def settle(path: str, reading: Reading, committed: int, fs: Filesystem = REAL) -> Reading:
    """What P.3 asks of the journal before anything acts on `reading`: cut the torn tail that follows
    its entries, and make the file and its name durable. Returns the reading of what is then there.

    `ValueError`, before any file is touched, where what follows the entries is no torn tail beside a
    mark that counts `committed`. An `OSError` leaves the whole of it to do again, from a new reading.
    """
    if reading.bad is not None and not reading.torn_tail(committed):
        raise ValueError(f"no torn tail follows entry {len(reading.entries)}: {reading.bad.why}")
    fd = fs.open_append(path)
    try:
        if reading.bad is not None:
            fs.truncate(fd, reading.end)
        fs.fsync(fd)
    finally:
        fs.close(fd)
    fs.fsync_dir(os.path.dirname(path))
    return Reading(reading.entries, reading.end)


def make(path: str, temporary: str, data: bytes, fs: Filesystem = REAL) -> None:
    """A new journal of the lines `data` at `path`, where nothing may be: written whole and synced under
    the name `temporary` in the same directory, then named, never over a file, and the name synced. An
    `OSError` leaves no journal at `path`, or, where the directory's sync failed, one that may be lost."""
    fd = fs.create(temporary)
    try:
        fs.write(fd, data)
        fs.fsync(fd)
    finally:
        fs.close(fd)
    fs.rename_new(temporary, path)
    fs.fsync_dir(os.path.dirname(path))


class Writer:
    """Appends to the journal at `path`, whose whole content `reading` is: no bad line, nothing to cut.

    A failed append leaves this writer unusable: what reached the file is for the next start to judge.
    """

    def __init__(self, path: str, reading: Reading, fs: Filesystem = REAL) -> None:
        if reading.bad is not None:
            raise ValueError(f"the journal has a bad line: {reading.bad.why}")
        self.position = len(reading.entries)
        self.digest = reading.entries[-1].digest if reading.entries else None
        self.path = path
        self._fs = fs
        self._failed = False
        self._fd = fs.open_append(path)

    def append(self, clock: int, statements: Sequence[Statement], facts: Sequence[Mapping[str, Any]]) -> Entry:
        """Append the next entry; it is durable when this returns. `ValueError` for an entry no reader
        would take, before anything is written; `OSError` where writing or syncing it fails."""
        if self._failed:
            raise RuntimeError("an append failed: this journal takes no further one")
        entry, line = encode(self.position + 1, self.digest, clock, statements, facts)
        self._failed = True
        self._fs.write(self._fd, line)
        self._fs.fsync(self._fd)
        self._failed = False
        self.position, self.digest = entry.position, entry.digest
        return entry

    def close(self) -> None:
        self._fs.close(self._fd)


def _digest(body: Mapping[str, Any]) -> str:
    return hashlib.sha256(codec.canonical_dumps(body)).hexdigest()


def _whole(line: bytes) -> dict[str, Any]:
    """The object of a line that is canonical and carries its own digest."""
    try:
        body = codec.decode_canonical(line)
    except codec.CodecError as exc:
        raise _Refused(str(exc), whole=False) from None
    if not isinstance(body, dict):
        raise _Refused("not an object", whole=False)
    if body.get("digest") != _digest({key: value for key, value in body.items() if key != "digest"}):
        raise _Refused("the digest is not the line's", whole=False)
    return body


def _is_whole(line: bytes) -> bool:
    try:
        _whole(line)
    except _Refused:
        return False
    return True


def _judge(line: bytes, position: int, previous: str | None) -> Entry:
    body = _whole(line)
    try:
        # the format first: a newer one may hold what this one refuses
        if codec.POS.check(body.get("format")) > FORMAT:
            raise _Refused("a newer format", newer=True)
        body = codec.decode_object(body, _ENTRY)
        if body["position"] != position:
            raise _Refused(f"position {body['position']} where {position} belongs")
        if body["previous"] != previous:
            raise _Refused("the chain of digests is broken")
        statements = tuple(_statement(one) for one in _list(body["statements"]))
        facts = tuple(_fact(one) for one in _list(body["facts"]))
        _check_init(position, facts)
    except codec.CodecError as exc:
        raise _Refused(str(exc)) from None
    return Entry(position, previous, body["digest"], body["clock"], statements, facts)


def _list(value: Any) -> list[Any]:
    if not isinstance(value, list):
        raise _Refused("not a list")
    return value


def _statement(value: Any) -> Statement:
    if not isinstance(value, dict):
        raise _Refused("a statement is not an object")
    value = codec.decode_object(value, _STATEMENT)
    if not isinstance(value["counted"], bool):
        raise _Refused("a statement's mark is not a boolean")
    return Statement(value["sql"], tuple(_loaded(one) for one in _list(value["params"])), value["counted"])


def _stored(value: Any) -> Any:
    """A parameter as the line holds it: bytes, which JSON has none of, as ``{"bytes": <base64>}``."""
    if isinstance(value, bytes):
        return {"bytes": base64.b64encode(value).decode("ascii")}
    if value is None or isinstance(value, (str, int)):
        return value
    raise ValueError(f"not a journal entry: a parameter of type {type(value).__name__}")


def _loaded(value: Any) -> Any:
    if value is None or isinstance(value, (str, int)):
        return value
    if isinstance(value, dict) and set(value) == {"bytes"} and isinstance(value["bytes"], str):
        try:
            return base64.b64decode(value["bytes"], validate=True)
        except ValueError:
            pass
    raise _Refused("a parameter that no statement takes")


def _fact(value: Any) -> Mapping[str, Any]:
    if not isinstance(value, dict) or not isinstance(value.get("fact"), str):
        raise _Refused("a fact is not an object with its name")
    name = value["fact"]
    if name not in FACTS:
        raise _Refused(f"unknown fact {name!r}", newer=True)
    if "epoch" in value or name in _WITH_EPOCH:
        (_EPOCH_OR_NULL if name in _NULL_EPOCH else codec.POS).check(value.get("epoch"))
    if "epochs" in value or name in _WITH_EPOCHS:
        for epoch in _list(value.get("epochs")):
            codec.POS.check(epoch)
    return value


def _check_init(position: int, facts: tuple[Mapping[str, Any], ...]) -> None:
    """The first entry is `init` and no other is."""
    names = [fact["fact"] for fact in facts]
    if position > 1:
        if "init" in names:
            raise _Refused("`init` after the first entry")
    elif names != ["init"]:
        raise _Refused("the first entry is not `init`")
    elif codec.POS.check(facts[0].get("version")) > FORMAT:
        raise _Refused("a newer format", newer=True)
    else:
        codec.decode_object(dict(facts[0]), _INIT)
