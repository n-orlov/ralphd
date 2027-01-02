"""The manifest a `hello` carries: its schema and its digest (PRD P.6).

The manifest is what a worker knows from its durable state and its lock probes. It is the `hello`
frame but for its `type` and `digest`:

* the **header**: protocol `version`, `attempt`, node `name`, `identity`, bound `catalogue` id and
  highest `generation`, the welcome `watermarks`, the `scan` result and every unacked `evidence`
  entry, a `lock_observation` among them typed as the run it names and the lock it read;
* the **entries**, each of one of `ENTRY_KINDS`: an `assignment` entry per assignment record, a
  `lock` entry per run dir with a held lock and no record, and an `orphan_command` entry per command
  log entry whose assignment record is missing.

The `digest` is the SHA-256 of the manifest's canonical JSON [``manifest_digest_check``].

The frame schema (``ralphd.dist.protocol.frames``) leaves evidence and entries opaque;
`decode_manifest` types them, with the codec's refusals: an unknown or missing field, a bad number or
a value that does not fit is a `CodecError`.

In an assignment entry, `sha256` is the digest recomputed from the record's payload bytes (P.1,
`record_digest`), and
`lock` is how the worker read the run's lock, one of `LOCK_KINDS`: `free`, `own` (the engine of this
assignment), `other` (another identified engine of the run), `other_root` (an engine of another run
root) or `unidentified`. The three identified readings name their `holder`.

A manifest says each thing once: an entry, or a command entry anywhere in the manifest, repeated byte
for byte is an envelope failure, whichever entries carry it and whatever else they differ in.
A repeat that differs is the manifest contradicting itself, which the controller judges (P.7 step 5).
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Any

from ralphd.dist.protocol import codec, frames, seam
from ralphd.dist.protocol.codec import ANY, POS, STR, UINT, CodecError, Field, nullable
from ralphd.dist.protocol.frames import array_of, object_of, one_of

# every result but ``ok`` is a failed scan; ``launcher_mismatch``: of a launcher on another run root.
# ``manifest_too_large`` is the notice's, sent in place of a `hello` over the limit
SCAN_RESULTS: tuple[str, ...] = ("ok", "failed", "launcher_mismatch", frames.MANIFEST_TOO_LARGE)
RECORD_STATES: tuple[str, ...] = ("pending", "live", "finished", "never_started")
# the record states that hold a completion tuple
COMPLETE_STATES: tuple[str, ...] = ("finished", "never_started")
LOCK_KINDS: tuple[str, ...] = ("free", "own", "other", "other_root", "unidentified")
IDENTIFIED_LOCKS: tuple[str, ...] = ("own", "other", "other_root")
# what a lock with no assignment record can read as
UNRECORDED_LOCKS: tuple[str, ...] = ("other", "other_root", "unidentified")
COMMAND_STATES: tuple[str, ...] = ("begin", "done", "unfinished", "unreadable")
ENTRY_KINDS: tuple[str, ...] = ("assignment", "lock", "orphan_command")

# the `hello` fields the digest does not cover
_UNCOVERED = ("type", "digest")

_HOLDER: dict[str, Field] = {"assignment": STR, "epoch": POS}
_LOCK: dict[str, Field] = {"reading": one_of(LOCK_KINDS), "holder": nullable(object_of(_HOLDER))}
_BINDING: dict[str, Field] = {
    "run": STR,
    "epoch": POS,
    "assignment": STR,
    "kind": STR,
    "arguments": frames.ARGUMENTS,
    "principal": frames.PRINCIPAL,
}
_REPLY: dict[str, Field] = {"answer": STR, "result": ANY, "source": STR}
_COMMAND: dict[str, Field] = {
    "command": STR,
    "state": one_of(COMMAND_STATES),
    "binding": nullable(object_of(_BINDING)),  # null for an unreadable entry alone
    "reply": nullable(object_of(_REPLY)),  # of a `done` entry alone
}


def _lock(value: Any) -> dict[str, Any]:
    lock = object_of(_LOCK).check(value)
    if (lock["holder"] is not None) != (lock["reading"] in IDENTIFIED_LOCKS):
        raise CodecError("lock_holder", f"a {lock['reading']!r} lock and its holder do not fit")
    return lock


def _command(value: Any) -> dict[str, Any]:
    command = object_of(_COMMAND).check(value)
    state = command["state"]
    if (command["binding"] is None) != (state == "unreadable"):
        raise CodecError("command_binding", f"a {state!r} command entry and its binding do not fit")
    if (command["reply"] is not None) != (state == "done"):
        raise CodecError("command_reply", f"a {state!r} command entry and its reply do not fit")
    return command


LOCK = Field("lock", _lock)
COMMAND = Field("command", _command)

ENTRY_FIELDS: Mapping[str, Mapping[str, Field]] = {
    "assignment": {
        "entry": STR,
        "run": STR,
        "assignment": STR,
        "job": STR,
        "epoch": POS,
        "node": STR,
        "installation": STR,
        "catalogue": STR,
        "generation": POS,
        "sha256": STR,
        "state": one_of(RECORD_STATES),
        "completion": nullable(object_of(frames.TUPLE_FIELDS)),
        "launcher": object_of(frames.LAUNCHER_FIELDS),
        "lock": LOCK,
        "buffered": nullable(object_of({"first": POS, "last": POS})),
        "commands": array_of(COMMAND),
    },
    "lock": {"entry": STR, "run": STR, "lock": LOCK},
    "orphan_command": {"entry": STR, "run": STR, "assignment": STR, "command": COMMAND},
}

_EVIDENCE: dict[str, Field] = {"id": POS, "kind": STR, "body": ANY}
# the evidence kind of a logged lock reading (P.6): its body names the run dir and what was read
OBSERVATION_KIND = "lock_observation"
_OBSERVATION: dict[str, Field] = {"run": STR, "lock": LOCK}
# the evidence kind of an unavailable history (P.10), the hold cause it raises: its body names the
# assignment and the case the worker met
HISTORY_KIND = "history_unavailable"
_HISTORY: dict[str, Field] = {"run": STR, "epoch": POS, "assignment": STR, "case": STR}
# the evidence kind of a resumed assignment refused for its predecessor (P.4 renewal check), the hold
# cause it raises: its body names the refused assignment and what the worker found
PREDECESSOR_KIND = "stale_epoch_live"
_PREDECESSOR: dict[str, Field] = {"run": STR, "epoch": POS, "assignment": STR, "case": STR}
# the evidence kind of a position the worker refused (P.10): its body names the run, the epoch, the
# position it was given and why it could not be one of the worker's
ACK_REFUSAL_KIND = "ack_refusal"
_ACK_REFUSAL: dict[str, Field] = {"run": STR, "epoch": POS, "position": UINT, "case": STR}
# the evidence kind of a command frame refused because its id is logged with another binding (P.12): its
# body names the id, the binding logged and the one received
BINDING_REFUSAL_KIND = "binding_refusal"
_BINDING_REFUSAL: dict[str, Field] = {"command": STR, "logged": object_of(_BINDING), "received": object_of(_BINDING)}
_WATERMARK: dict[str, Field] = {"run": STR, "epoch": POS, "position": UINT}


def decode_entry(value: Any) -> dict[str, Any]:
    """One manifest entry, typed by its kind."""
    if not isinstance(value, dict):
        raise CodecError("not_object", type(value).__name__)
    kind = value.get("entry")
    if not isinstance(kind, str) or kind not in ENTRY_FIELDS:
        raise CodecError("not_allowed_value", "entry")
    entry = codec.decode_object(value, ENTRY_FIELDS[kind])
    if kind == "assignment":
        if (entry["completion"] is not None) != (entry["state"] in COMPLETE_STATES):
            raise CodecError("completion", f"a {entry['state']!r} record and its tuple do not fit")
        buffered = entry["buffered"]
        if buffered is not None and buffered["first"] > buffered["last"]:
            raise CodecError("buffered", "an empty buffered range")
    elif kind == "lock" and entry["lock"]["reading"] not in UNRECORDED_LOCKS:
        raise CodecError("lock_holder", f"a lock entry cannot read {entry['lock']['reading']!r}")
    return entry


def decode_history(body: Any) -> dict[str, Any]:
    """The body of a `HISTORY_KIND` evidence entry, a manifest's or an `evidence` frame's."""
    return object_of(_HISTORY).check(body)


def decode_predecessor(body: Any) -> dict[str, Any]:
    """The body of a `PREDECESSOR_KIND` evidence entry, a manifest's or an `evidence` frame's."""
    return object_of(_PREDECESSOR).check(body)


def decode_ack_refusal(body: Any) -> dict[str, Any]:
    """The body of an `ACK_REFUSAL_KIND` evidence entry, a manifest's or an `evidence` frame's."""
    return object_of(_ACK_REFUSAL).check(body)


def _evidence(value: Any) -> dict[str, Any]:
    logged = object_of(_EVIDENCE).check(value)
    if logged["kind"] == OBSERVATION_KIND:
        body = object_of(_OBSERVATION).check(logged["body"])
        if body["lock"]["reading"] not in UNRECORDED_LOCKS:
            raise CodecError("lock_holder", f"an observation cannot read {body['lock']['reading']!r}")
        logged = {**logged, "body": body}
    elif logged["kind"] == HISTORY_KIND:
        logged = {**logged, "body": decode_history(logged["body"])}
    elif logged["kind"] == PREDECESSOR_KIND:
        logged = {**logged, "body": decode_predecessor(logged["body"])}
    elif logged["kind"] == ACK_REFUSAL_KIND:
        logged = {**logged, "body": decode_ack_refusal(logged["body"])}
    elif logged["kind"] == BINDING_REFUSAL_KIND:
        logged = {**logged, "body": object_of(_BINDING_REFUSAL).check(logged["body"])}
    return logged


def entry_commands(entry: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The command entries one manifest entry carries."""
    if entry["entry"] == "assignment":
        return entry["commands"]
    return [entry["command"]] if entry["entry"] == "orphan_command" else []


def _check_repeats(entries: list[Mapping[str, Any]]) -> None:
    seen: set[bytes] = set()
    commands: set[bytes] = set()
    for index, entry in enumerate(entries):
        data = codec.canonical_dumps(entry)
        if data in seen:
            raise CodecError("repeated_entry", f"entry {index}")
        seen.add(data)
        for command in entry_commands(entry):
            data = codec.canonical_dumps(command)
            if data in commands:
                raise CodecError("repeated_entry", f"a command entry of entry {index}")
            commands.add(data)


def decode_manifest(hello: Mapping[str, Any]) -> dict[str, Any]:
    """The fields of a decoded `hello` with its watermarks, evidence and entries typed. A notice has
    none of the three, and is given as it is, so that nothing takes it for an empty manifest."""
    one_of(SCAN_RESULTS).check(hello["scan"])
    if hello["scan"] == frames.MANIFEST_TOO_LARGE:
        return dict(hello)
    manifest = {
        **hello,
        "watermarks": array_of(object_of(_WATERMARK)).check(hello["watermarks"]),
        "evidence": array_of(Field("evidence", _evidence)).check(hello["evidence"]),
        "entries": array_of(Field("entry", decode_entry)).check(hello["entries"]),
    }
    _check_repeats(manifest["entries"])
    return manifest


def compared_assignment(assigned: Mapping[str, Any]) -> dict[str, Any]:
    """An assignment's tuple and the digest of the payload it holds now (P.1)."""
    digest = record_digest(assigned["payload"].encode("utf-8"), assigned["sha256"])
    return {**assigned, "sha256": digest}


def record_digest(payload: bytes, stored: str) -> str:
    """An assignment entry's `sha256`: of the payload bytes the record holds now, never of what the
    record says their digest is [``payload_digest_check``]."""
    if not seam.enabled("payload_digest_check"):
        return stored
    return hashlib.sha256(payload).hexdigest()


def warns(size: int, limit: int) -> bool:
    """Whether a manifest of `size` bytes is warned of: from half of the `limit` (PRD C.3)."""
    return size * 2 >= limit


def manifest_digest(hello: Mapping[str, Any]) -> str:
    """The SHA-256 of the canonical JSON of everything a `hello` carries but its type and digest."""
    covered = {name: value for name, value in hello.items() if name not in _UNCOVERED}
    return hashlib.sha256(codec.canonical_dumps(covered)).hexdigest()


def digest_verifies(hello: Mapping[str, Any]) -> bool:
    """Whether the `digest` a `hello` carries is that of its manifest."""
    if not seam.enabled("manifest_digest_check"):
        return True
    return hello["digest"] == manifest_digest(hello)
