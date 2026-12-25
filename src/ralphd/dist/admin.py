"""The admin interface (PRD Decision 9): its verbs, its wire and ``python -m ralphd.dist.admin``.

The controller serves it on a Unix socket beside the catalogue, mode ``0600``
(``ralphd.dist.controller.admin_server``). One request is one line holding one JSON object, its
``verb`` beside the verb's arguments, and gets one line back: ``{"ok": true, ...}`` with the verb's
answer, or ``{"ok": false, "status": <code>, "reason": "<word>"}``.

``python -m ralphd.dist.admin <socket> <verb> [json]`` sends one request, `json` being the object of
the verb's arguments, and prints the reply line. It exits 0 on an answer, 1 on a refusal and 2 when it
could not ask (usage, or no reply).
"""

from __future__ import annotations

import socket as sockets
import sys
from typing import Any

from ralphd.dist.protocol import codec
from ralphd.dist.store.backup import BACKUP_TARGET
from ralphd.dist.store.listing import BAD_CURSOR, BAD_LIMIT, RUN_REQUIRED

EXIT_ANSWERED = 0
EXIT_REFUSED = 1
EXIT_NO_ANSWER = 2

# each verb's arguments: (required, optional). ANY is judged by the verb itself
VERB_FIELDS: dict[str, tuple[dict[str, codec.Field], dict[str, codec.Field]]] = {
    "register": ({"node": codec.STR, "identity": codec.STR}, {}),
    "submit": ({"run": codec.STR, "payload": codec.ANY}, {"node": codec.nullable(codec.STR)}),
    "resume": ({"run": codec.STR}, {"payload": codec.ANY}),
    "command": ({"id": codec.STR, "run": codec.STR, "kind": codec.STR, "arguments": codec.ANY}, {}),
    "abort": ({"id": codec.STR, "run": codec.STR}, {}),
    "runs": ({}, {"limit": codec.ANY, "cursor": codec.ANY}),
    "jobs": ({}, {"run": codec.STR, "limit": codec.ANY, "cursor": codec.ANY}),
    "assignments": ({}, {"run": codec.STR, "limit": codec.ANY, "cursor": codec.ANY}),
    "events": ({}, {"run": codec.STR, "limit": codec.ANY, "cursor": codec.ANY}),
    "nodes": ({}, {}),
    "catalogue": ({}, {}),
    "backup": ({"path": codec.STR}, {}),
}

ADMIN_VERBS: tuple[str, ...] = tuple(VERB_FIELDS)

# every reason a verb refuses with, and its status. The listing's and the backup's are their modules'
STATUS: dict[str, int] = {
    "bad_request": 400,
    "unknown_verb": 400,
    "bad_run": 400,
    BAD_CURSOR: 400,
    BAD_LIMIT: 400,
    RUN_REQUIRED: 400,
    BACKUP_TARGET: 400,
    "node_registered": 409,
    "identity_registered": 409,
    "run_owned": 409,
    "held": 409,
    "not_settled": 409,
    "succeeded": 409,
    "node_absent": 503,
    "command_id_reused": 409,
    "not_assigned": 409,
    "node_unreachable": 503,
    "abort_not_accepted": 409,
    "already_finished": 409,
    "abort_unavailable_offline": 503,
    "backup_failed": 500,
    "stopped": 503,
}

REFUSAL_REASONS: tuple[str, ...] = tuple(STATUS)


class Refused(Exception):
    """A request a verb refuses: ``reason`` is one of :data:`REFUSAL_REASONS`."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


def refusal(reason: str) -> dict[str, Any]:
    return {"ok": False, "status": STATUS[reason], "reason": reason}


def decode_request(line: bytes | str) -> tuple[str, dict[str, Any]]:
    """The verb and arguments of one request line, or :class:`Refused`."""
    try:
        value = codec.decode(line)
    except codec.CodecError as exc:
        raise Refused("bad_request", str(exc)) from None
    if not isinstance(value, dict) or not isinstance(value.get("verb"), str):
        raise Refused("bad_request", "a request is an object with a verb")
    verb = value.pop("verb")
    if verb not in VERB_FIELDS:
        raise Refused("unknown_verb")
    required, optional = VERB_FIELDS[verb]
    fields = {**required, **{name: field for name, field in optional.items() if name in value}}
    try:
        return verb, codec.decode_object(value, fields)
    except codec.CodecError as exc:
        raise Refused("bad_request", str(exc)) from None


def _ask(path: str, line: bytes) -> bytes:
    """Send one request line and read the one reply line."""
    with sockets.socket(sockets.AF_UNIX, sockets.SOCK_STREAM) as client:
        client.connect(path)
        client.sendall(line + b"\n")
        with client.makefile("rb") as replies:
            reply = replies.readline()
    if not reply.endswith(b"\n"):
        raise ConnectionError("the controller closed the connection without a reply")
    return reply[:-1]


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 3):
        print("usage: python -m ralphd.dist.admin <socket> <verb> [json]", file=sys.stderr)
        return EXIT_NO_ANSWER
    path, verb = argv[0], argv[1]
    try:
        arguments = codec.decode(argv[2]) if len(argv) == 3 else {}
        if not isinstance(arguments, dict) or "verb" in arguments:
            raise codec.CodecError("not_object", "the arguments are an object without a verb")
        line = codec.canonical_dumps({**arguments, "verb": verb})
    except codec.CodecError as exc:
        print(f"admin: bad arguments: {exc}", file=sys.stderr)
        return EXIT_NO_ANSWER
    try:
        reply = _ask(path, line)
        answered = codec.decode(reply)["ok"] is True
    except (OSError, codec.CodecError, KeyError, TypeError) as exc:
        print(f"admin: no reply: {exc}", file=sys.stderr)
        return EXIT_NO_ANSWER
    sys.stdout.buffer.write(reply + b"\n")
    sys.stdout.flush()
    return EXIT_ANSWERED if answered else EXIT_REFUSED


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
