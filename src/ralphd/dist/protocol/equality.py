"""The one equality function of each record kind (PRD P.1) [``record_equality``].

Every comparison of two readings of a record goes through here: an assignment on its tuple and the
SHA-256 of its payload bytes (``ralphd.dist.protocol.manifest.record_digest``), a command binding
byte for byte in canonical JSON, an event on its canonical content, a completion tuple on every field.
Values are compared as canonical bytes, so a judged field of any depth compares without recursion.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ralphd.dist.protocol import codec, seam

# an assignment's tuple and its payload digest, by the names a manifest entry carries
ASSIGNMENT_FIELDS: tuple[str, ...] = (
    "assignment",
    "run",
    "job",
    "epoch",
    "node",
    "installation",
    "catalogue",
    "generation",
    "sha256",
)
BINDING_FIELDS: tuple[str, ...] = ("run", "epoch", "assignment", "kind", "arguments")
# the part of a binding a `result` names: what the command was bound to
TARGET_FIELDS: tuple[str, ...] = ("run", "epoch", "assignment")


def _same(one: Mapping[str, Any], other: Mapping[str, Any], fields: tuple[str, ...], identity: tuple[str, ...]) -> bool:
    # disabled, two records of one identity are taken for equal whatever else they say
    compared = fields if seam.enabled("record_equality") else identity
    return codec.canonical_dumps([one[name] for name in compared]) == codec.canonical_dumps(
        [other[name] for name in compared]
    )


def same_assignment(one: Mapping[str, Any], other: Mapping[str, Any]) -> bool:
    return _same(one, other, ASSIGNMENT_FIELDS, ("assignment",))


def same_binding(one: Mapping[str, Any], other: Mapping[str, Any]) -> bool:
    """Two bindings of one command id."""
    return _same(one, other, BINDING_FIELDS, ())


def same_principal_binding(one: Mapping[str, Any], other: Mapping[str, Any]) -> bool:
    """`same_binding` of records that hold their principal (``protocol.command_records``)."""
    return _same(one, other, (*BINDING_FIELDS, "principal"), ())


def same_target(one: Mapping[str, Any], other: Mapping[str, Any]) -> bool:
    """The run, epoch and assignment two readings of one command id name."""
    return _same(one, other, TARGET_FIELDS, ())


def same_event(committed: str, content: Any) -> bool:
    """The canonical content committed at a position and another reading of that position's content."""
    return not seam.enabled("record_equality") or committed == codec.canonical_dumps(content).decode()


def answer_record(reply: Mapping[str, Any]) -> str:
    """What the catalogue keeps of a command's answer: the answer and its result in canonical JSON.
    Where the worker read them (`source`) is not part of the answer. Two answers are equal when
    their records are."""
    return codec.canonical_dumps({"answer": reply["answer"], "result": reply["result"]}).decode()


def same_tuple(one: Mapping[str, Any], other: Mapping[str, Any]) -> bool:
    """Two completion tuples, on every field either carries."""
    fields = tuple(sorted(set(one) | set(other)))
    return _same(dict.fromkeys(fields) | dict(one), dict.fromkeys(fields) | dict(other), fields, ("assignment", "epoch"))
