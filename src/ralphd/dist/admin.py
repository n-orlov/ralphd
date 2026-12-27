"""The admin interface (PRD Decision 9): its verbs, its wire and ``python -m ralphd.dist.admin``.

The controller serves it on a Unix socket beside the catalogue, mode ``0600``
(``ralphd.dist.controller.admin_server``). One request is one line holding one JSON object,
``{"token", "id", "verb", "args"}`` (``ralphd.dist.protocol.line``), and gets one line back: ``{"ok": true, ...}`` with the verb's
answer, or ``{"ok": false, "status": <code>, "reason": "<word>"}``.

``python -m ralphd.dist.admin [--token-file <file>] <socket> <verb> [json]`` sends one request, `json`
being the object of the verb's arguments, and prints the reply line. The line's ``token`` is what the
file of ``--token-file`` holds, else ``RALPHD_TOKEN`` if it is set, else there is none; no argument takes
a token itself, and a file or a set variable that holds none, a blank one too, is exit 2 with nothing
sent. A member ``id`` of `json` is the request id; a write without one is given a new id, which is printed
to stderr so that it can be asked again. It exits 0 on an answer, 1 on a refusal and 2 when it could not
ask (usage, no token where one is given, or no reply).
"""

from __future__ import annotations

import os
import socket as sockets
import sys
import uuid
from typing import Any

from ralphd.dist.protocol import codec
from ralphd.dist.protocol import line as wire
from ralphd.dist.store.backup import BACKUP_TARGET
from ralphd.dist.store.listing import BAD_CURSOR, BAD_LIMIT, RUN_REQUIRED

EXIT_ANSWERED = 0
EXIT_REFUSED = 1
EXIT_NO_ANSWER = 2

ADMIN_VERBS: tuple[str, ...] = tuple(wire.VERB_ARGS)

TOKEN_ENV = "RALPHD_TOKEN"
TOKEN_FILE = "--token-file"
MAX_TOKEN_BYTES = 4096  # no token is near it
USAGE = "usage: python -m ralphd.dist.admin [--token-file <file>] <socket> <verb> [json]"

# every reason a verb refuses with, and its status. The listing's and the backup's are their modules'
STATUS: dict[str, int] = {
    "bad_request": 400,
    "unknown_verb": 400,
    "request_id_required": 400,
    "unknown_command_kind": 400,
    "bad_credential_shape": 400,
    "credential_required": 401,
    "invalid": 401,
    "expired": 401,
    "revoked": 401,
    "wrong_controller": 401,
    "not_allowed": 403,
    "run_not_found": 404,
    "bad_run": 400,
    BAD_CURSOR: 400,
    BAD_LIMIT: 400,
    RUN_REQUIRED: 400,
    BACKUP_TARGET: 400,
    "node_registered": 409,
    "identity_registered": 409,
    "node_key_missing": 400,
    "key_not_acceptable": 409,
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
    # the token writes' and the node revocation's, which only the API offers
    "token_not_found": 404,
    "token_name_taken": 409,
    "node_not_found": 404,
    # the API's judgement of a request, which no line of the socket meets
    "browser_request_refused": 403,
    "body_too_large": 413,
    "content_type_not_json": 415,
    # the run service's limits (E.2), of the API alone
    "busy": 503,
    "worker_silent": 503,
    # a history read's (E.4, E.5), of the API alone
    "not_found": 404,
    "not_recorded": 404,
    "history_incomplete": 502,
    "history_unreadable": 502,
    "range_not_satisfiable": 416,
    "link_lost": 503,
    # the refusal an absent node stands under, which a history read names (E.5)
    "node_revoked": 503,
    "manifest_too_large": 503,
}

REFUSAL_REASONS: tuple[str, ...] = tuple(STATUS)


class Refused(Exception):
    """A request a verb refuses: ``reason`` is one of :data:`REFUSAL_REASONS`."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


def refusal(reason: str) -> dict[str, Any]:
    return {"ok": False, "status": STATUS[reason], "reason": reason}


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


def _token(token_file: str | None) -> str | None:
    """The token the line carries: the file's, else the environment's, else none. Only a variable that
    is not set is no credential: one that is set, blank included, holds a token or is refused as a file
    is. What is no token is a `ValueError`, which says where it was found and nothing of what was there."""
    if token_file is None:
        value = os.environ.get(TOKEN_ENV)
        if value is None:
            return None
        source, text = TOKEN_ENV, value.strip()
    else:
        source = token_file
        with open(token_file, "rb") as found:
            text = found.read(MAX_TOKEN_BYTES + 1).decode("ascii", "replace").strip()
    if not text or len(text) > MAX_TOKEN_BYTES or not all("!" <= one <= "~" for one in text):
        raise ValueError(f"{source} holds no token")
    return text


def main(argv: list[str]) -> int:
    argv = list(argv)
    token_file = None
    if TOKEN_FILE in argv[:-1]:
        at = argv.index(TOKEN_FILE)
        token_file = argv[at + 1]
        del argv[at : at + 2]
    if len(argv) not in (2, 3) or any(one.startswith("--") for one in argv):
        print(USAGE, file=sys.stderr)
        return EXIT_NO_ANSWER
    path, verb = argv[0], argv[1]
    try:
        token = _token(token_file)
    except (OSError, ValueError) as exc:
        print(f"admin: no token: {exc}", file=sys.stderr)
        return EXIT_NO_ANSWER
    try:
        arguments = codec.decode(argv[2]) if len(argv) == 3 else {}
        if not isinstance(arguments, dict) or "verb" in arguments:
            raise codec.CodecError("not_object", "the arguments are an object without a verb")
        request_id = arguments.pop("id", None)
        if request_id is None and verb in wire.WRITE_VERBS:
            request_id = uuid.uuid4().hex
            print(f"admin: request id {request_id}", file=sys.stderr, flush=True)
        line = wire.encode_line(verb, arguments, token=token, request_id=request_id)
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
