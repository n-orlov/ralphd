"""Frame types, link ids and numbers, versioning and the reserved types (PRD P.3, P.11, Decisions 5, 7).

One frame is one text message holding one canonical JSON object, but for the run service's data frames,
which are binary (below). Every text frame is decoded through
`ralphd.dist.protocol.codec` (strict numbers, duplicate keys, unknown and missing fields) before any
field is compared, and encoded back to canonical bytes, so a retransmission of the same frame is
byte for byte identical.

Envelope. Every frame carries `type`. The frames of the opening (`OPENING_TYPES`, PRD C.2) and a
`hello` carry no link id (the `welcome` assigns one); every
other frame carries the controller-chosen `link` id and the connection `attempt`, both at least 1. A
**numbered** frame, one that changes durable state at its receiver, also carries `number`, the link
number from 1 in the order of the sender's durable changes. Link acks, event acks, nacks, position
queries and heartbeats carry no number and are never acknowledged.

Generation. Every frame a ledger commit causes carries that commit's `generation` (P.3): `welcome`,
`assignment` and `resend` (the issue generation), `command` and `lookup` (the binding commit's, however
late they are sent), the `evidence_ack` and the `event_ack`.

Arguments. A `command` or `lookup` carries the binding's canonical argument bytes as text, decoded
through `codec.decode_arguments`: a float form, a duplicate key, a non-finite number or bytes that
are not their own canonical form are codec failures, in the frame as in the store.

The run service (PRD E.1). The frames of `SERVICE_TYPES` open a call, grant it credit, cancel it and
answer it. They name their call by `call` beside the link id and attempt, and are unnumbered. A **data
frame** is binary: the call id in `CALL_ID_BYTES` bytes, most significant first, then at most
`MAX_DATA_BYTES` bytes of a body. It has no link id: it belongs to the connection it arrives on.

Judged fields. A field a schema types as judged (`JUDGED`: a tuple's `evidence`, the launcher's
outcome, evidence and mark) decodes whatever its value and its depth and is judged by its own rule (P.9,
`tuple_form_cause`), never as a codec failure; a missing one is a codec failure. A numeric `null`
appears only in an unbound worker's `hello`, the catalogue id and the generation, together
(`decode_frame` refuses one without the other).

The opening. Its frames are at most `OPENING_MAX_BYTES` bytes, judged on the frame received
[``opening_always_fits``]; a refusal of the opening is not a frame but the close of the connection with
its reason, as a refused `hello` is.

Versioning. `connect`, `join` and `hello` carry the protocol version. `check_version` refuses an unsupported one with the
reason `unsupported_version`; the worker retries at its backoff. The frame types `log` and `service`
are reserved and refused with the reason `reserved_frame_type`; any other unknown type is
`unknown_frame_type`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, NamedTuple

from ralphd.dist.protocol import codec, seam
from ralphd.dist.protocol.codec import ANY, BOOL, POS, STR, UINT, CodecError, Field, nullable

PROTOCOL_VERSION = 2
SUPPORTED_VERSIONS: tuple[int, ...] = (PROTOCOL_VERSION,)

# the frames of the opening's stages 1 and 2 (PRD C.2), which come before the `hello`
OPENING_TYPES: tuple[str, ...] = ("connect", "join", "challenge", "proof", "proceed", "enrol", "enrolled")
# the most bytes of one of them
OPENING_MAX_BYTES = 4096
# the frame types whose version is judged before anything else of them
_VERSIONED: tuple[str, ...] = ("connect", "join", "hello")

# the frames of the run service: what the controller sends, then what the worker answers with
SERVICE_TYPES: tuple[str, ...] = ("open", "grant", "cancel", "head", "mark", "end", "error")
# a data frame's header, and the most bytes of a body behind it
CALL_ID_BYTES = 8
_SERVICE_TEXTS: Mapping[str, str] = {f'"{name}"': name for name in SERVICE_TYPES}
MAX_DATA_BYTES = 16 * 1024

# the frame types the protocol defines, in the order the docs list them
FRAME_TYPES: tuple[str, ...] = (
    *OPENING_TYPES,
    "hello",
    "welcome",
    "assignment",
    "resend",
    "command",
    "lookup",
    "accepted",
    "live",
    "events",
    "finished",
    "result",
    "evidence",
    "evidence_ack",
    "link_ack",
    "event_ack",
    "nack",
    "position_query",
    "heartbeat",
    *SERVICE_TYPES,
)
# types a peer may never send (Decision 5)
RESERVED_FRAME_TYPES: tuple[str, ...] = ("log", "service")
# wire refusals this module raises
REFUSAL_REASONS: tuple[str, ...] = (
    "unsupported_version",
    "reserved_frame_type",
    "unknown_frame_type",
    "wrong_sender",
)

WORKER = "worker"
CONTROLLER = "controller"
BOTH = "both"

DISPOSITIONS: tuple[str, ...] = ("applied", "refused")
# the command kind that ends an assignment: admitted and answered by rules of its own (P.12)
ABORT_KIND = "abort"


class FrameRefusal(ValueError):
    """A frame or hello refused with a stable `reason` (a wire refusal, not a codec failure)."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


# ---------------------------------------------------------------------------------------------
# nested field types


def object_of(fields: Mapping[str, Field]) -> Field:
    """A nested object typed by `fields`: unknown and missing fields refused, as at top level."""

    def check(value: Any) -> Any:
        if not isinstance(value, dict):
            raise CodecError("not_object", type(value).__name__)
        return codec.decode_object(value, fields)

    return Field("object", check)


def array_of(inner: Field) -> Field:
    """An array whose every item passes `inner`."""

    def check(value: Any) -> Any:
        if not isinstance(value, list):
            raise CodecError("not_array", type(value).__name__)
        result = []
        for index, item in enumerate(value):
            try:
                result.append(inner.check(item))
            except CodecError as exc:
                raise CodecError(exc.reason, f"[{index}] {exc.detail}".rstrip()) from None
        return result

    return Field("array", check)


def _object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise CodecError("not_object", type(value).__name__)
    return value


# an object whose members are its operation's to judge
OBJECT = Field("object", _object)


def one_of(allowed: tuple[str, ...]) -> Field:
    def check(value: Any) -> Any:
        text = STR.check(value)
        if text not in allowed:
            raise CodecError("not_allowed_value", repr(text))
        return text

    return Field("enum", check)


def _judged(value: Any) -> Any:
    return value


# a field the codec passes whatever its value (it must still be present, and the whole frame still
# obeys the codec's number, key and UTF-8 rules); its own rule judges it later (P.9)
JUDGED = Field("judged", _judged)


def _arguments(value: Any) -> str:
    text = STR.check(value)
    try:
        data = text.encode("utf-8")
    except UnicodeEncodeError:
        raise CodecError("invalid_utf8", "lone surrogate") from None
    codec.decode_arguments(data)  # an object, canonical, no float form, duplicate key or NaN
    return text


# a command binding's canonical arguments, carried as text (P.3: refused in frames as in the store)
ARGUMENTS = Field("arguments", _arguments)

# a completion tuple (P.9): `evidence` is judged by its own rule (`tuple_form_cause`), never by
# the codec, so a `null` or another non-kind there holds `completion_unproven` instead of ending
# the link
TUPLE_FIELDS: dict[str, Field] = {
    "assignment": STR,
    "epoch": POS,
    "outcome": STR,
    "evidence": JUDGED,
    "final": UINT,
}
# the launcher's state, outcome and exit evidence read for one delivery; `mark` is the exit record's
# final mark (count, byte length, chained hash) when it has one. The readings are judged by the
# launcher-agreement rule (P.9), never by the codec.
LAUNCHER_FIELDS: dict[str, Field] = {
    "state": STR,
    "outcome": JUDGED,
    "evidence": JUDGED,
    "mark": JUDGED,
}
_POSITION = object_of({"run": STR, "epoch": POS, "position": UINT})

_ASSIGNMENT_FIELDS: dict[str, Field] = {
    "run": STR,
    "assignment": STR,
    "job": STR,
    "epoch": POS,
    "node": STR,
    "installation": STR,
    "catalogue": STR,
    "generation": POS,
    "payload": STR,
    "sha256": STR,
}
# who bound a command (PRD D.6): ``null`` for a binding made before the upgrade
PRINCIPAL_FIELDS: dict[str, Field] = {"id": STR, "name": STR}
PRINCIPAL = nullable(object_of(PRINCIPAL_FIELDS))
_COMMAND_FIELDS: dict[str, Field] = {
    "command": STR,
    "run": STR,
    "epoch": POS,
    "assignment": STR,
    "kind": STR,
    "arguments": ARGUMENTS,  # the binding's canonical argument bytes, as text
    "principal": PRINCIPAL,  # of who bound it, ``null`` for a legacy binding (PRD D.6)
    "generation": POS,  # the binding commit's
}
_RUN_EPOCH_ASSIGNMENT: dict[str, Field] = {"run": STR, "epoch": POS, "assignment": STR}


@dataclass(frozen=True)
class FrameSpec:
    """One frame type: who sends it, whether it is numbered and its own fields."""

    type: str
    sender: str
    numbered: bool
    fields: Mapping[str, Field]
    linked: bool = True  # carries link id and attempt (every frame but the opening's and `hello`)

    def envelope(self) -> dict[str, Field]:
        env: dict[str, Field] = {"type": STR}
        if self.linked:
            env["link"] = POS
            env["attempt"] = POS
        if self.numbered:
            env["number"] = POS
        return env

    def schema(self) -> dict[str, Field]:
        return {**self.envelope(), **self.fields}


_HELLO_FIELDS: dict[str, Field] = {
    "version": POS,
    "attempt": POS,
    "name": STR,
    "identity": STR,
    "catalogue": nullable(STR),
    "generation": nullable(POS),
    "scan": STR,
    "watermarks": array_of(_POSITION),
    "evidence": array_of(ANY),
    "entries": array_of(ANY),
    "digest": STR,
}

# the scan result of the notice a worker sends in place of a `hello` over the frame limit (PRD C.3):
# a `hello` of the fields below, all of bounded size, which says what it leaves out
MANIFEST_TOO_LARGE = "manifest_too_large"
NOTICE_MISSING: tuple[str, ...] = ("watermarks", "evidence", "entries")


def _missing(value: Any) -> list[str]:
    if value != list(NOTICE_MISSING):
        raise CodecError("not_allowed_value", f"a notice leaves out {', '.join(NOTICE_MISSING)}")
    return value


_NOTICE_FIELDS: dict[str, Field] = {
    **{name: _HELLO_FIELDS[name] for name in ("version", "attempt", "name", "identity", "catalogue", "generation")},
    "scan": STR,
    "size": POS,
    "limit": POS,
    "missing": Field("missing", _missing),
}
_NOTICE = FrameSpec("hello", WORKER, False, _NOTICE_FIELDS, linked=False)

_HEX_KEY = re.compile(r"[0-9a-f]{64}\Z")


def _hex_key(value: Any) -> str:
    text = STR.check(value)
    if not _HEX_KEY.match(text):
        raise CodecError("not_allowed_value", "64 lowercase hexadecimal characters")
    return text


# a key id, and the random bytes of a challenge
HEX_64 = Field("hex_64", _hex_key)
_OPENING_FIELDS: dict[str, Field] = {"version": POS, "name": STR, "identity": STR, "key": nullable(HEX_64)}

_SPECS: tuple[FrameSpec, ...] = (
    FrameSpec("connect", WORKER, False, _OPENING_FIELDS, linked=False),
    FrameSpec("join", WORKER, False, _OPENING_FIELDS, linked=False),
    FrameSpec("challenge", CONTROLLER, False, {"catalogue": STR, "random": HEX_64}, linked=False),
    FrameSpec("proof", WORKER, False, {"signature": STR}, linked=False),
    FrameSpec("proceed", CONTROLLER, False, {"catalogue": STR}, linked=False),
    FrameSpec("enrol", WORKER, False, {"public_key": STR, "signature": STR, "token": STR}, linked=False),
    FrameSpec("enrolled", CONTROLLER, False, {}, linked=False),
    FrameSpec("hello", WORKER, False, _HELLO_FIELDS, linked=False),
    FrameSpec(
        "welcome",
        CONTROLLER,
        False,
        {
            "version": POS,
            "catalogue": STR,
            "generation": POS,
            "positions": array_of(_POSITION),
        },
    ),
    FrameSpec("assignment", CONTROLLER, True, _ASSIGNMENT_FIELDS),
    FrameSpec("resend", CONTROLLER, True, _ASSIGNMENT_FIELDS),
    FrameSpec("command", CONTROLLER, True, _COMMAND_FIELDS),
    FrameSpec("lookup", CONTROLLER, True, _COMMAND_FIELDS),
    FrameSpec("accepted", WORKER, True, _RUN_EPOCH_ASSIGNMENT),
    FrameSpec("live", WORKER, True, _RUN_EPOCH_ASSIGNMENT),
    FrameSpec(
        "events",
        WORKER,
        True,
        {**_RUN_EPOCH_ASSIGNMENT, "events": array_of(object_of({"seq": POS, "content": ANY}))},
    ),
    FrameSpec(
        "finished",
        WORKER,
        True,
        {
            "run": STR,
            "tuple": object_of(TUPLE_FIELDS),
            "launcher": object_of(LAUNCHER_FIELDS),
        },
    ),
    FrameSpec(
        "result",
        WORKER,
        True,
        {**_RUN_EPOCH_ASSIGNMENT, "command": STR, "answer": STR, "result": ANY, "source": STR},
    ),
    FrameSpec("evidence", WORKER, True, {"id": POS, "kind": STR, "body": ANY}),
    FrameSpec("evidence_ack", CONTROLLER, True, {"id": POS, "generation": POS}),
    FrameSpec(
        "link_ack",
        BOTH,
        False,
        {"dispositions": array_of(object_of({"number": POS, "disposition": one_of(DISPOSITIONS)}))},
    ),
    FrameSpec(
        "event_ack",
        CONTROLLER,
        False,
        {"run": STR, "epoch": POS, "position": UINT, "generation": POS},
    ),
    FrameSpec("nack", BOTH, False, {"missing": POS}),
    FrameSpec("position_query", WORKER, False, {"run": STR, "epoch": POS}),
    FrameSpec("heartbeat", BOTH, False, {}),
    # `budget` is the milliseconds one step of the call may spend on the worker's disk (E.2)
    FrameSpec("open", CONTROLLER, False, {"call": POS, "operation": STR, "arguments": OBJECT, "budget": POS}),
    FrameSpec("grant", CONTROLLER, False, {"call": POS, "credit": POS}),  # in data frames
    FrameSpec("cancel", CONTROLLER, False, {"call": POS}),
    # `length` is the body's, exact; ``null`` for a follower's, which announces none
    FrameSpec("head", WORKER, False, {"call": POS, "length": nullable(UINT), "about": OBJECT}),
    # all there is for now has been sent; `complete` names the epoch whose log is complete, when one is
    FrameSpec("mark", WORKER, False, {"call": POS, "cursor": STR, "complete": nullable(POS)}),
    FrameSpec("end", WORKER, False, {"call": POS}),
    FrameSpec("error", WORKER, False, {"call": POS, "reason": STR}),
)

SPECS: Mapping[str, FrameSpec] = {spec.type: spec for spec in _SPECS}
assert tuple(SPECS) == FRAME_TYPES

NUMBERED_TYPES: frozenset[str] = frozenset(s.type for s in _SPECS if s.numbered)


def is_numbered(frame_type: str) -> bool:
    """Whether `frame_type` carries a link number (and is acknowledged by a link ack)."""
    return SPECS[frame_type].numbered


# ---------------------------------------------------------------------------------------------
# decoding and encoding


@dataclass(frozen=True)
class Frame:
    """A decoded frame: its type and its checked fields (the envelope fields included)."""

    type: str
    fields: Mapping[str, Any]

    @property
    def link(self) -> int | None:
        return self.fields.get("link")

    @property
    def attempt(self) -> int:
        return self.fields["attempt"]

    @property
    def number(self) -> int | None:
        return self.fields.get("number")

    @property
    def numbered(self) -> bool:
        return self.type in NUMBERED_TYPES

    def __getitem__(self, name: str) -> Any:
        return self.fields[name]


def _check_hello_nulls(fields: Mapping[str, Any]) -> None:
    # the only numeric null in the protocol: catalogue id and generation of an unbound worker, together
    if (fields["catalogue"] is None) != (fields["generation"] is None):
        raise CodecError("null_not_together", "catalogue and generation are null together or not at all")


_CROSS_CHECKS: Mapping[str, Callable[[Mapping[str, Any]], None]] = {"hello": _check_hello_nulls}


def decode_frame(data: bytes | bytearray | memoryview | str, *, sender: str | None = None) -> Frame:
    """Decode one frame through the codec and check it against its type's schema.

    Raises `CodecError` for anything the codec or the schema refuses (unknown or missing field, a
    bad number, a numeric `null` outside the unbound hello) and `FrameRefusal` for a reserved or
    unknown type or, when `sender` is given, a type that sender may not send.
    """
    try:
        value = codec.decode(data)
    except CodecError:
        if seam.enabled("codec_before_compare"):
            raise
        value = json.loads(data)  # disabled, what the codec refuses is judged as plain JSON
    if not isinstance(value, dict):
        raise CodecError("not_object", type(value).__name__)
    if "type" not in value:
        raise CodecError("missing_field", "type")
    frame_type = STR.check(value["type"])
    if frame_type in RESERVED_FRAME_TYPES:
        raise FrameRefusal("reserved_frame_type", frame_type)
    spec = SPECS.get(frame_type)
    if spec is None:
        raise FrameRefusal("unknown_frame_type", frame_type)
    if sender is not None and spec.sender not in (BOTH, sender):
        raise FrameRefusal("wrong_sender", f"{frame_type} is sent by the {spec.sender}")
    if frame_type in _VERSIONED and "version" in value:
        # a frame of another version may carry other fields: refuse its version, with the reason,
        # before judging its schema
        check_version(POS.check(value["version"]))
    if frame_type == "hello" and value.get("scan") == MANIFEST_TOO_LARGE:
        spec = _NOTICE
    fields = codec.decode_object(value, spec.schema())
    check = _CROSS_CHECKS.get(frame_type)
    if check is not None:
        check(fields)
    return Frame(frame_type, fields)


def service_type(message: str | bytes) -> str | None:
    """The type of a run service's text frame, read without decoding it: nothing else of the text is
    read or judged, and a data frame or any other text has none."""
    if not isinstance(message, str):
        return None
    for name, value in codec.loose_members(message):
        if name == "type" and (found := _SERVICE_TEXTS.get(value.strip())) is not None:
            return found
    return None


def encode_data(call: int, data: bytes) -> bytes:
    """One data frame of call `call`."""
    if len(data) > MAX_DATA_BYTES:
        raise CodecError("data_frame_too_long", f"{len(data)} bytes of body")
    return POS.check(call).to_bytes(CALL_ID_BYTES, "big") + data


def decode_data(message: bytes) -> tuple[int, bytes]:
    """The call id and the body of a data frame."""
    if len(message) < CALL_ID_BYTES:
        raise CodecError("data_frame_too_short", f"{len(message)} bytes")
    if len(message) > CALL_ID_BYTES + MAX_DATA_BYTES:
        raise CodecError("data_frame_too_long", f"{len(message)} bytes")
    return int.from_bytes(message[:CALL_ID_BYTES], "big"), message[CALL_ID_BYTES:]


# a follower's data frame (PRD E.4): its header, canonical JSON and a newline, then the log's bytes, all of
# them within the frame's body. The bytes end a line, or are a piece of one, or are the last of their
# iteration; `inside` when they begin after a line's start
LINE, PIECE, LAST = "line", "piece", "last"
_RECORD: dict[str, Field] = {
    "iteration": POS, "offset": UINT, "next": STR, "part": one_of((LINE, PIECE, LAST)), "inside": BOOL,
}


class Record(NamedTuple):
    """One data frame of a follower: bytes of the log of iteration `iteration` from `offset`, `next` the
    cursor of the place after them."""

    iteration: int
    offset: int
    next: str
    part: str
    inside: bool
    data: bytes


def encode_record(iteration: int, offset: int, after: str, part: str, inside: bool, data: bytes) -> bytes:
    said = {"iteration": iteration, "offset": offset, "next": after, "part": part, "inside": inside}
    return codec.canonical_dumps(said) + b"\n" + data


def decode_record(body: bytes) -> Record:
    """The record in a follower's data frame's body; raises `CodecError` for any other bytes."""
    header, newline, data = body.partition(b"\n")
    if not newline or not data:
        raise CodecError("not_a_record", f"{len(body)} bytes")
    return Record(**codec.decode_object(header, _RECORD), data=data)


def encode_frame(frame_type: str, **fields: Any) -> bytes:
    """Canonical bytes of one frame; the fields are checked against the type's schema first."""
    if frame_type in RESERVED_FRAME_TYPES:
        raise FrameRefusal("reserved_frame_type", frame_type)
    spec = SPECS.get(frame_type)
    if spec is None:
        raise FrameRefusal("unknown_frame_type", frame_type)
    data = codec.canonical_dumps({"type": frame_type, **fields})
    decode_frame(data)  # the same checks a receiver applies
    return data


def peek_envelope(data: bytes | bytearray | memoryview | str) -> tuple[int, int]:
    """The (link id, attempt) of a frame, for classification step 1 (P.3).

    Raises `CodecError` when the text carries no decodable link id and attempt, which ends the link;
    nothing else of the frame is read or judged, malformed or not.
    """
    found = codec.peek_members(data, ("link", "attempt"))
    return found["link"], found["attempt"]


def is_superseded(message: str, *, link: int | None, attempt: int) -> bool:
    """Whether a frame names another connection attempt than `attempt`, or another link than `link`
    when that is known: a superseded link's, of which nothing is read or counted. One without a
    decodable envelope is not known to be."""
    try:
        named, tried = peek_envelope(message)
    except codec.CodecError:
        return False
    return tried != attempt or link not in (None, named)


# ---------------------------------------------------------------------------------------------
# a tuple's own rule (P.9)

# the outcomes an engine run can end with (P.5)
EXIT_OUTCOMES: tuple[str, ...] = ("succeeded", "failed", "aborted")
# the evidence kinds of an `exited` tuple (P.5): a matched child or an adopted engine's record
EXIT_EVIDENCE: tuple[str, ...] = ("child", "record")
# a never-started tuple's evidence is the launcher state, and its outcome follows from it (P.9)
NEVER_STARTED_OUTCOME: Mapping[str, str] = {"cancelled": "aborted", "refused": "failed"}

COMPLETION_UNPROVEN = "completion_unproven"


def tuple_form_cause(completion: Mapping[str, Any]) -> str | None:
    """P.9's own rule for a decoded tuple's form, evidence and outcome.

    Returns `completion_unproven` for a bad form, evidence or outcome (a `null` or non-string
    evidence included), else `None`. Two forms: `exited` (evidence `child` or `record`, an exit
    outcome) and never-started (evidence `cancelled` with `aborted`, or `refused` with `failed`,
    final 0). Ids, epoch, installation and launcher agreement need the catalogue and are the
    controller's checks; this is only what the tuple says of itself.
    """
    evidence = completion.get("evidence")
    outcome = completion.get("outcome")
    if not isinstance(evidence, str) or not isinstance(outcome, str):
        return COMPLETION_UNPROVEN
    if evidence in EXIT_EVIDENCE:
        return None if outcome in EXIT_OUTCOMES else COMPLETION_UNPROVEN
    if evidence in NEVER_STARTED_OUTCOME:
        if outcome != NEVER_STARTED_OUTCOME[evidence] or completion.get("final") != 0:
            return COMPLETION_UNPROVEN
        return None
    return COMPLETION_UNPROVEN


# ---------------------------------------------------------------------------------------------
# versioning


def check_version(version: int) -> None:
    """Refuse a protocol version this code cannot drive, with the reason `unsupported_version`."""
    if version not in SUPPORTED_VERSIONS:
        supported = ", ".join(str(v) for v in SUPPORTED_VERSIONS)
        raise FrameRefusal("unsupported_version", f"version {version}; supported: {supported}")


def fits_the_opening(message: str) -> bool:
    """Whether a received frame of the opening is within its bound [``opening_always_fits``]."""
    return len(message.encode("utf-8")) <= OPENING_MAX_BYTES or not seam.enabled("opening_always_fits")


def check_hello_version(hello: Frame) -> None:
    """Check the protocol version a decoded `hello` carries."""
    if hello.type != "hello":
        raise FrameRefusal("unknown_frame_type", f"{hello.type} is not a hello")
    check_version(hello["version"])
