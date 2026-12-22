"""What the worker and the launcher say to each other over the launcher's Unix socket (PRD P.5).

One JSON object per line each way. A request names a `verb`, the run and the assignment id:

* ``start`` (with the assignment's epoch and payload) starts the assignment's engine;
* ``cancel`` and ``stop`` (with the epoch and the command id) end it;
* ``query`` reads its state.

Every request is idempotent. A reply is ``{"ok": true, "state": ..., "reason": ...}``, the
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

from typing import Any

from ralphd.dist.protocol import codec

# the states a launcher records for an assignment
RECORDED_STATES: tuple[str, ...] = ("starting", "live", "exited", "cancelled", "refused", "ambiguous")
STATES: tuple[str, ...] = ("none", *RECORDED_STATES, "unreadable")

# what the reply to `query` says of the run's lock
LOCK_READINGS: tuple[str, ...] = ("free", "held")

_ABOUT: dict[str, codec.Field] = {"verb": codec.STR, "run": codec.STR, "assignment": codec.STR}
_EFFECT: dict[str, codec.Field] = {**_ABOUT, "epoch": codec.POS, "command": codec.STR}

REQUEST_FIELDS: dict[str, dict[str, codec.Field]] = {
    "start": {**_ABOUT, "epoch": codec.POS, "payload": codec.STR},
    "cancel": _EFFECT,
    "stop": _EFFECT,
    "query": _ABOUT,
}


def decode_request(data: Any) -> dict[str, Any]:
    """The request in a line (or an object): `CodecError` when it is none of `REQUEST_FIELDS`."""
    value = codec.decode(data) if isinstance(data, (bytes, str)) else data
    if not isinstance(value, dict):
        raise codec.CodecError("not_object", type(value).__name__)
    verb = value.get("verb")
    if not isinstance(verb, str) or verb not in REQUEST_FIELDS:
        raise codec.CodecError("not_allowed_value", "verb")
    return codec.decode_object(value, REQUEST_FIELDS[verb])
