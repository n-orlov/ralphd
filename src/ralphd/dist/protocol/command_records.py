"""Command records that carry the principal of their binding (PRD D.6), and the readers of a1's.

A command is recorded in the catalogue's binding, in the `command` and `lookup` frames, in the worker's
log, in a manifest's command entry, in refusal evidence and in the engine's inbox. Here each of these
holds ``principal``: ``{"id", "name"}`` of who bound the command, taken from the binding and never from
a caller's body, or ``null`` for a binding made before the upgrade, whose author is not known.

The encoders and the ``decode_*`` functions are strict: the member is there. The ``read_*`` functions
take a1's records too, which have no such member, and read it as ``null``.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from ralphd.dist.protocol import codec, engine_records, frames
from ralphd.dist.protocol.durable import (
    REAL,
    Filesystem,
    UnreadableRecord,
    read_record,
    write_record,
)

# the command kinds the fake engine knows from a1, and the ones D.6 adds; with `abort`, which is an
# action of its own and never a kind a client sends, these are all there are
A1_KINDS: tuple[str, ...] = ("note", "release")
FURTHER_KINDS: tuple[str, ...] = ("steer", "budget", "answer", "rule", "amend")
COMMAND_KINDS: tuple[str, ...] = (*A1_KINDS, *FURTHER_KINDS)

PRINCIPAL_FIELDS: dict[str, codec.Field] = {"id": codec.STR, "name": codec.STR}
PRINCIPAL = codec.nullable(frames.object_of(PRINCIPAL_FIELDS))

BINDING_FIELDS: dict[str, codec.Field] = {
    "run": codec.STR,
    "epoch": codec.POS,
    "assignment": codec.STR,
    "kind": codec.STR,
    "arguments": frames.ARGUMENTS,
    "principal": PRINCIPAL,
}
# what a `command` and a `lookup` frame carry beside their envelope
FRAME_FIELDS: dict[str, codec.Field] = {"command": codec.STR, **BINDING_FIELDS, "generation": codec.POS}
FRAME_TYPES: tuple[str, ...] = ("command", "lookup")
_FRAME_SCHEMA: dict[str, codec.Field] = {
    "type": frames.one_of(FRAME_TYPES), "link": codec.POS, "attempt": codec.POS, "number": codec.POS,
    **FRAME_FIELDS,
}
# the body of the evidence of a `command` frame refused for its logged binding
REFUSAL_FIELDS: dict[str, codec.Field] = {
    "command": codec.STR,
    "logged": frames.object_of(BINDING_FIELDS),
    "received": frames.object_of(BINDING_FIELDS),
}
INBOX_FIELDS: dict[str, codec.Field] = {**engine_records.COMMAND_FIELDS, "principal": PRINCIPAL}


def _with_principal(value: Any) -> Any:
    """An a1 record as this version reads it; anything else as it is, for the schema to judge."""
    if isinstance(value, Mapping) and "principal" not in value:
        return {**value, "principal": None}
    return value


def decode_binding(value: Any) -> dict[str, Any]:
    """A binding as a worker's log and a manifest's command entry hold it."""
    return codec.decode_object(value, BINDING_FIELDS)


def read_binding(value: Any) -> dict[str, Any]:
    """`decode_binding`, of either version's record."""
    return decode_binding(_with_principal(value))


def encode_binding(binding: Mapping[str, Any]) -> dict[str, Any]:
    """The binding as it is written into a log or an entry: typed, with its principal."""
    return decode_binding(dict(binding))


def encode_frame(frame_type: str, *, link: int, attempt: int, number: int, **fields: Any) -> bytes:
    """The canonical bytes of a `command` or `lookup` frame, its `FRAME_FIELDS` given by name."""
    data = codec.canonical_dumps(
        {"type": frame_type, "link": link, "attempt": attempt, "number": number, **fields}
    )
    decode_frame(data)
    return data


def decode_frame(data: bytes | str) -> dict[str, Any]:
    """The fields of a `command` or `lookup` frame, its envelope's among them."""
    return codec.decode_object(data, _FRAME_SCHEMA)


def decode_refusal(body: Any) -> dict[str, Any]:
    return codec.decode_object(body, REFUSAL_FIELDS)


def read_refusal(body: Any) -> dict[str, Any]:
    """The body of a binding refusal's evidence, of either version."""
    if isinstance(body, Mapping):
        body = {
            name: _with_principal(value) if name in ("logged", "received") else value
            for name, value in body.items()
        }
    return decode_refusal(body)


def send_command(
    run_dir: str | os.PathLike[str],
    *,
    inbox: int,
    command: str,
    assignment: str,
    epoch: int,
    kind: str,
    arguments: str,
    principal: Mapping[str, str] | None,
    fs: Filesystem = REAL,
) -> None:
    """`engine_records.send_command`, the entry holding the binding's principal."""
    record = codec.decode_object(
        {
            "command": command, "assignment": assignment, "epoch": epoch, "kind": kind,
            "arguments": arguments, "principal": None if principal is None else dict(principal),
        },
        INBOX_FIELDS,
    )
    directory = engine_records.inbox_dir(run_dir, inbox)
    engine_records.make_epoch_dir(directory, fs)
    write_record(os.path.join(directory, engine_records.command_name(command)), record, fs)


def read_inbox(path: str | os.PathLike[str], fs: Filesystem = REAL) -> dict[str, Any] | None:
    """The inbox entry at `path` of either version, ``None`` when there is none.

    An a1 entry is returned as it is, without ``principal``: an engine tells by it which commands came
    in this version's form. `UnreadableRecord` when it is neither.
    """
    record = read_record(path, None, fs)
    if record is None:
        return None
    fields = INBOX_FIELDS if "principal" in record else engine_records.COMMAND_FIELDS
    try:
        return codec.decode_object(record, fields)
    except codec.CodecError as exc:
        raise UnreadableRecord(os.fspath(path), exc.reason, exc.detail) from None
