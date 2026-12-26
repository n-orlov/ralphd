"""The admin socket's line of version 2 (PRD D.1): ``{"token", "id", "verb", "args"}``.

``id`` is the request id of a write. ``token`` is the line's one credential and may be left out, as
``id`` may for a read. A line with any other member, a flat a1 line among them, is ``bad_request``.

A line is read in two steps, because the credential is judged before anything else is interpreted
(B.2): `decode_envelope` reads the codec and the four members, and `decode_args`, later, the verb, the
id it needs, its arguments and a command's kind (B.1).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any

from ralphd.dist.protocol import codec
from ralphd.dist.protocol.frames import ABORT_KIND

WRITE_VERBS: tuple[str, ...] = ("register", "submit", "resume", "command", "abort", "backup")
READ_VERBS: tuple[str, ...] = ("runs", "jobs", "assignments", "events", "commands", "nodes", "catalogue")

# each verb's `args`: (required, optional). ANY is judged by the verb itself
_PAGE: dict[str, codec.Field] = {"run": codec.STR, "limit": codec.ANY, "cursor": codec.ANY}
VERB_ARGS: dict[str, tuple[dict[str, codec.Field], dict[str, codec.Field]]] = {
    "register": ({"node": codec.STR, "identity": codec.STR}, {"public_key": codec.STR}),
    "submit": ({"run": codec.STR, "payload": codec.ANY}, {"node": codec.nullable(codec.STR)}),
    "resume": ({"run": codec.STR}, {"payload": codec.ANY}),
    "command": ({"run": codec.STR, "kind": codec.STR, "arguments": codec.ANY}, {}),
    "abort": ({"run": codec.STR}, {}),
    "runs": ({}, {"limit": codec.ANY, "cursor": codec.ANY}),
    "jobs": ({}, _PAGE),
    "assignments": ({}, _PAGE),
    "events": ({}, _PAGE),
    "commands": ({}, _PAGE),
    "nodes": ({}, {}),
    "catalogue": ({}, {}),
    "backup": ({"path": codec.STR}, {}),
}

_ENVELOPE: dict[str, codec.Field] = {"token": codec.STR, "id": codec.STR, "verb": codec.STR, "args": codec.ANY}


class LineRefused(Exception):
    """``reason`` is ``bad_request``, ``unknown_verb``, ``request_id_required`` or
    ``unknown_command_kind``."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


@dataclass(frozen=True)
class Line:
    token: str | None
    request_id: str | None
    verb: str
    args: Mapping[str, Any]


def encode_line(
    verb: str, args: Mapping[str, Any], *, token: str | None = None, request_id: str | None = None
) -> bytes:
    """One request line, without its newline."""
    line: dict[str, Any] = {"verb": verb, "args": dict(args)}
    if token is not None:
        line["token"] = token
    if request_id is not None:
        line["id"] = request_id
    return codec.canonical_dumps(line)


def decode_envelope(data: bytes | str) -> Line:
    """The members of a line, the verb not yet looked up and the arguments not yet typed."""
    try:
        value = codec.decode(data)
        if not isinstance(value, dict):
            raise codec.CodecError("not_object", "a line is one object")
        fields = {name: field for name, field in _ENVELOPE.items() if name in value or name in ("verb", "args")}
        found = codec.decode_object(value, fields)
    except codec.CodecError as exc:
        raise LineRefused("bad_request", str(exc)) from None
    if not isinstance(found["args"], dict):
        raise LineRefused("bad_request", "args is an object")
    return Line(found.get("token"), found.get("id"), found["verb"], found["args"])


def _named(text: str, names: Collection[str]) -> dict[str, list[str]]:
    """The texts of the values that the object `text` gives each of `names`."""
    found: dict[str, list[str]] = {}
    for name, value in codec.loose_members(text):
        if name in names:
            found.setdefault(name, []).append(value)
    return found


def _string(text: str) -> str | None:
    """The string `text` is, ``None`` when it is none the codec takes."""
    try:
        value = codec.decode(text) if text.startswith('"') else None
    except codec.CodecError:
        return None
    return value if isinstance(value, str) else None


def carries_token(data: bytes | str) -> bool:
    """Whether a line that `decode_envelope` refused has a member ``token``: its sender presents a
    credential, and is nobody until it is judged."""
    text = data if isinstance(data, str) else data.decode("utf-8", "surrogateescape")
    return "token" in _named(text, ("token",))


def refused_read(data: bytes | str) -> str | None:
    """The read that a line `decode_envelope` refused asks, for its counted refusal: ``None`` when no
    ``verb`` of it names a read, and the empty string when it names more than one."""
    text = data if isinstance(data, str) else data.decode("utf-8", "surrogateescape")
    verbs = {_string(value) for value in _named(text, ("verb",)).get("verb", [])}
    if verbs.isdisjoint(READ_VERBS):
        return None
    return verbs.pop() if len(verbs) == 1 else ""


def refused_write(data: bytes | str) -> Line | None:
    """What a line that `decode_envelope` refused says of the write it asks, for the refusal's audit row.

    ``None`` when no ``verb`` of it names a write, and when it has a member ``token``: whoever presents a
    credential is nobody until it is judged. The verb is empty when the line names more than one. The id,
    and of the arguments the names a row may hold, are there when each is given once, as a string.
    """
    text = data if isinstance(data, str) else data.decode("utf-8", "surrogateescape")
    found = _named(text, _ENVELOPE)
    verbs = {_string(value) for value in found.get("verb", [])}
    if "token" in found or verbs.isdisjoint(WRITE_VERBS):
        return None
    verb = verbs.pop() if len(verbs) == 1 else None
    ids, args = found.get("id", []), found.get("args", [])
    named = _named(args[0], ("node", "run", "kind")) if len(args) == 1 else {}
    once = {name: _string(values[0]) for name, values in named.items() if len(values) == 1}
    return Line(
        None,
        _string(ids[0]) if len(ids) == 1 else None,
        verb or "",
        {name: value for name, value in once.items() if value is not None},
    )


def refused_arguments(data: bytes | str) -> bytes:
    """The bytes of the ``arguments`` of a command whose line `decode_envelope` refused, for the digest and
    the length in the refusal's audit row: canonical, or as they were given when the codec does not take
    them, and empty unless the line gives them once."""
    # each byte that is no UTF-8 comes out as it went in, and so does each half of a pair in a text
    errors = "surrogatepass" if isinstance(data, str) else "surrogateescape"
    text = data if isinstance(data, str) else data.decode("utf-8", errors)
    args = _named(text, ("args",)).get("args", [])
    given = _named(args[0], ("arguments",)).get("arguments", []) if len(args) == 1 else []
    if len(given) != 1:
        return b""
    try:
        return codec.canonical_dumps(codec.decode(given[0]))
    except codec.CodecError:
        return given[0].strip(" \t\n\r").encode("utf-8", errors)


def check_kind(kind: str, offered: tuple[str, ...]) -> None:
    """A `command`'s kind against the closed list `offered`: empty, or `abort` sent as a kind, is
    ``bad_request``; any other that is not listed is ``unknown_command_kind``."""
    if not kind or kind == ABORT_KIND:
        raise LineRefused("bad_request", "kind is non-empty and no abort")
    if kind not in offered:
        raise LineRefused("unknown_command_kind")


def decode_args(line: Line, offered: tuple[str, ...]) -> dict[str, Any]:
    """The typed arguments of the line's verb, its request id and a command's kind judged."""
    if line.verb not in VERB_ARGS:
        raise LineRefused("unknown_verb")
    required, optional = VERB_ARGS[line.verb]
    fields = {**required, **{name: field for name, field in optional.items() if name in line.args}}
    try:
        args = codec.decode_object(dict(line.args), fields)
    except codec.CodecError as exc:
        raise LineRefused("bad_request", str(exc)) from None
    if line.verb in WRITE_VERBS:
        if line.request_id is None:
            raise LineRefused("request_id_required")
        if not line.request_id:
            raise LineRefused("bad_request", "id is non-empty")
    if line.verb == "command":
        check_kind(args["kind"], offered)
    return args
