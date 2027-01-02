"""What the worker and the launcher say to each other over the launcher's Unix socket (PRD P.5).

One JSON object per line each way. Every request and every answer says the wire's `version`: the
launcher refuses a line without it, or with another, as ``bad_request``, and a worker takes such an
answer for none and sends nothing more on that connection [`line_of`, `message_of`]. The first request on a connection is ``root``: the ``device``,
``inode`` and ``marker`` of the worker's run root. The launcher answers ``{"ok": true, ...}`` with
those three of its own, or refuses ``launcher_mismatch`` when they differ and ``marker_missing`` when
its run root has no marker. The worker sends nothing further unless the reply is its own three
[``run_root_binding``].

Every other request names a `verb`, the run and the assignment id:

* ``start`` (with the assignment's epoch and payload, and ``history`` ``true`` when its record says
  its engine records history) starts the assignment's engine;
* ``cancel`` and ``stop`` (with the epoch and the command id) end it;
* ``query`` reads its state.

A start that belongs to a request of the worker (PRD P.5.6 to P.5.10) has two steps. Its ``start``
also says the request ``number`` and ``stop_timeout_seconds``; it arms the request and starts nothing.
``commit`` (with the epoch and the number) releases the armed start. The reply to either is
``{"ok": true, "state": ..., "reason": ..., "number": ..., "armed": ...}``: ``armed`` is true while the
request of that number waits for its ``commit``, and ``reason`` is ``predecessor_alive`` while an engine
of a lower epoch is not gone. The same ``start`` sent again says how far its request is. A request
that is not the current one of the assignment's permit, as it arrives or at a later step, ends there:
no step, no record and no answer; so does a ``commit`` of an assignment that the authority directory
bars. The connection goes on, and the ``number`` of an answer says which
request it is to; whoever replaces a request waits no longer for the older one. A ``cancel`` or
``stop`` of a fenced copy says ``stop_timeout_seconds``, where its sender has it, and one of an abort does
not: the launcher sends the engine ``SIGKILL`` so long after the first order that says it.

Every request is idempotent. Any other reply is ``{"ok": true, "state": ..., "reason": ...}``, the
assignment's launcher state after the request, or ``{"ok": false, "reason": ...}``, a request that
was refused and changed no state. A caller that lost a reply asks again with ``query``.

``state`` is one of `STATES`: ``none`` (the launcher holds nothing for the id), the recorded states,
and ``unreadable`` when the record of the id cannot be read. ``reason`` says why a state is
``refused`` or ``ambiguous`` and is ``null`` otherwise.

A reply to ``cancel`` and ``stop`` also carries ``effect``, what the command id did (``cancelled``,
``signalled``, ``none``, ``uncertain`` or ``not_acted``), and ``acting``, of a ``none``, the command
id that acts on the assignment (``null`` when none does). Both are ``null`` for an ``unreadable``
state. A retry of an id repeats its effect.

A reply with the state ``exited``, and every reply to ``query``, also carries ``outcome``,
``evidence`` (``child`` or ``record``) and ``mark`` (the exit record's final mark, or ``null``), all
``null`` in any other state.

A reply to ``query`` alone carries the run's lock as the launcher read it with that state:
``lock``, ``free`` or ``held``, and ``holder``. The holder is ``null`` for a free lock and for a
holder nothing identifies; otherwise it is the ``assignment``, ``epoch`` and run-root ``marker`` of
the run dir's identity record, whose process is running.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ralphd.dist.protocol import codec, engine_records
from ralphd.dist.protocol.frames import EXIT_OUTCOMES, JUDGED, object_of, one_of

VERSION = 3

# the seconds an engine is given to end where nothing says otherwise (P.7.3)
STOP_TIMEOUT_DEFAULT = 30

# the states a launcher records for an assignment
RECORDED_STATES: tuple[str, ...] = ("starting", "live", "exited", "cancelled", "refused", "ambiguous")
STATES: tuple[str, ...] = ("none", *RECORDED_STATES, "unreadable")

# what the reply to `query` says of the run's lock
LOCK_READINGS: tuple[str, ...] = ("free", "held")

# why the reply to `root` says the two have different run roots
DIFFERENT_ROOT: tuple[str, ...] = ("launcher_mismatch", "marker_missing")

_ROOT: dict[str, codec.Field] = {"device": codec.STR, "inode": codec.STR, "marker": codec.STR}

_ABOUT: dict[str, codec.Field] = {"verb": codec.STR, "run": codec.STR, "assignment": codec.STR}
_EFFECT: dict[str, codec.Field] = {**_ABOUT, "epoch": codec.POS, "command": codec.STR}

REQUEST_FIELDS: dict[str, dict[str, codec.Field]] = {
    "root": {"verb": codec.STR, **_ROOT},
    "start": {**_ABOUT, "epoch": codec.POS, "payload": codec.STR},
    "cancel": _EFFECT,
    "stop": _EFFECT,
    "query": _ABOUT,
    "commit": {**_ABOUT, "epoch": codec.POS, "number": codec.POS},
}

# what an end of the wire adds to a request, by verb: all of the members, or none
_STOPPING: dict[str, codec.Field] = {"stop_timeout_seconds": codec.POS}
NUMBERED_START: dict[str, codec.Field] = {"number": codec.POS, **_STOPPING}


def _accepted(value: Any) -> bool:
    if value is not True:
        raise codec.CodecError("not_allowed_value", "ok")
    return value


_HOLDER: dict[str, codec.Field] = {"assignment": codec.STR, "epoch": codec.POS, "marker": codec.STR}
_QUERY_REPLY: dict[str, codec.Field] = {
    "ok": codec.Field("true", _accepted),
    "state": one_of(STATES),
    "reason": codec.nullable(codec.STR),
    # judged by the controller's launcher-agreement rule (P.9), never here
    "outcome": JUDGED,
    "evidence": JUDGED,
    "mark": JUDGED,
    "lock": one_of(LOCK_READINGS),
    "holder": codec.nullable(object_of(_HOLDER)),
}


# what a command id did, as the reply to its `cancel` or `stop` says it
REPLIED_EFFECTS: tuple[str, ...] = ("cancelled", "signalled", "none", "uncertain", "not_acted")

_END_REPLY: dict[str, codec.Field] = {
    "ok": codec.Field("true", _accepted),
    "state": one_of(STATES),
    "reason": codec.nullable(codec.STR),
    "effect": codec.nullable(one_of(REPLIED_EFFECTS)),
    "acting": codec.nullable(codec.STR),
}
_EXIT: dict[str, codec.Field] = {"outcome": one_of(EXIT_OUTCOMES), "evidence": JUDGED, "mark": JUDGED}


def _flag(value: Any) -> bool:
    if not isinstance(value, bool):
        raise codec.CodecError("not_allowed_value", type(value).__name__)
    return value


_START_REPLY: dict[str, codec.Field] = {
    "ok": codec.Field("true", _accepted),
    "state": one_of(STATES),
    "reason": codec.nullable(codec.STR),
    "number": codec.POS,
    "armed": codec.Field("bool", _flag),
}

_ROOT_REPLY: dict[str, codec.Field] = {"ok": codec.Field("true", _accepted), **_ROOT}


def decode_root_reply(value: Any) -> dict[str, str]:
    """The launcher's device, inode and marker: `CodecError` for a refusal and for anything else."""
    if not isinstance(value, dict):
        raise codec.CodecError("not_object", type(value).__name__)
    reply = codec.decode_object(value, _ROOT_REPLY)
    del reply["ok"]
    return reply


def decode_query_reply(value: Any) -> dict[str, Any]:
    """The reply to a `query`: `CodecError` for a refused request and for anything else."""
    if not isinstance(value, dict):
        raise codec.CodecError("not_object", type(value).__name__)
    reply = codec.decode_object(value, _QUERY_REPLY)
    if reply["lock"] == "free" and reply["holder"] is not None:
        raise codec.CodecError("lock_holder", "a free lock has no holder")
    return reply


def decode_end_reply(value: Any) -> dict[str, Any]:
    """The reply to a `cancel` or `stop`: `CodecError` for a refused request and for anything else."""
    if not isinstance(value, dict):
        raise codec.CodecError("not_object", type(value).__name__)
    exited = value.get("state") == "exited"
    reply = codec.decode_object(value, {**_END_REPLY, **(_EXIT if exited else {})})
    if (reply["effect"] is None) != (reply["state"] == "unreadable"):
        raise codec.CodecError("not_allowed_value", "effect")
    return reply


def decode_start_reply(value: Any) -> dict[str, Any]:
    """The reply to a numbered `start` or a `commit`: `CodecError` for a refused request and for
    anything else."""
    if not isinstance(value, dict):
        raise codec.CodecError("not_object", type(value).__name__)
    exited = value.get("state") == "exited"
    return codec.decode_object(value, {**_START_REPLY, **(_EXIT if exited else {})})


def line_of(message: Mapping[str, Any]) -> bytes:
    """The line of the wire that says `message`, a request or an answer, with this version."""
    return codec.canonical_dumps({**message, "version": VERSION}) + b"\n"


def message_of(line: bytes) -> dict[str, Any]:
    """The request or answer in a line of the wire, without its version: `CodecError` for one that is
    no object, says no version or says another."""
    value = codec.decode(line)
    if not isinstance(value, dict):
        raise codec.CodecError("not_object", type(value).__name__)
    if codec.POS.check(value.pop("version", None)) != VERSION:
        raise codec.CodecError("not_allowed_value", "version")
    return value


def decode_request(data: Any) -> dict[str, Any]:
    """The request in a line (or an object), its version taken off: `CodecError` when it is none of
    `REQUEST_FIELDS`."""
    value = codec.decode(data) if isinstance(data, (bytes, str)) else data
    if not isinstance(value, dict):
        raise codec.CodecError("not_object", type(value).__name__)
    verb = value.get("verb")
    if not isinstance(verb, str) or verb not in REQUEST_FIELDS:
        raise codec.CodecError("not_allowed_value", "verb")
    fields = REQUEST_FIELDS[verb]
    if verb == "start" and "history" in value:
        fields = {**fields, **engine_records.HISTORY_FIELDS}
    if verb == "start" and ("number" in value or "stop_timeout_seconds" in value):
        fields = {**fields, **NUMBERED_START}
    if verb in ("cancel", "stop") and "stop_timeout_seconds" in value:
        fields = {**fields, **_STOPPING}
    return codec.decode_object(value, fields)
