"""One write of the command line (PRD D.3, D.4, G.1): one request under one request id, asked until it is
answered or ``--timeout`` passed.

It is asked again by itself only when a connection was lost, or the answer is ``pending``, and always
under the same id, so it has one effect however often it is sent. Once something of it has been sent, an
end without the controller's answer says the id, with which the same command can be run again.
"""

from __future__ import annotations

import json
import sys
import uuid
from collections.abc import Mapping
from typing import Any

from ralphd.dist.client.failure import DENIED, TIMEOUT, UNKNOWN, USAGE, Failed, Lost, Refusal
from ralphd.dist.client.output import one_line
from ralphd.dist.client.session import Session, refusal
from ralphd.dist.protocol import codec

DEFAULT_TIMEOUT = 120.0  # of a whole command that writes, when `--timeout` gives none
# how long one request may take: `abort` and a command are answered only after the controller's own wait
ANSWER_TIMEOUT = 90.0
FIRST_DELAY = 0.1
MOST_DELAY = 2.0


def request_id(given: str | None) -> str:
    """The id of `--request-id`, else a new one."""
    if given is None:
        return uuid.uuid4().hex
    # a header's value: the server strips blanks at its ends, and a line break is no part of one
    if not given or given != given.strip() or not given.isprintable():
        raise Failed(USAGE, "--request-id is a text of one line, without blanks at its ends")
    return given


def again(ident: str) -> str:
    return (
        f"the outcome of the write is unknown: run the same command again with "
        f"--request-id {one_line(ident)}"
    )


def send(
    session: Session, method: str, path: str, body: Mapping[str, Any], ident: str
) -> dict[str, Any]:
    """The controller's answer to the write, which for ``pending`` is not there yet and waited for. The
    connection has the command's deadline already: it began before the write's input was read."""
    try:
        data = codec.canonical_dumps(dict(body))
    except codec.CodecError as error:
        raise Failed(USAGE, f"the arguments cannot be sent: {error}") from None
    headers = {"Content-Type": "application/json", "Idempotency-Key": ident.encode("utf-8").decode("latin-1")}
    session.connection.timeout = ANSWER_TIMEOUT
    unknown = False  # an attempt may have had an effect that no answer has told of
    sent = False
    delay = FIRST_DELAY
    try:
        while True:
            sent = False
            try:
                same = session.reach()
                sent = True
                answer = session.send(method, path, headers, data, same=same)
                status = answer.status
                document = _answered(status, session.connection.read(answer))
                if status != 202 or document.get("state") != "pending":
                    return document
                unknown = True
            except Refusal as refused:
                # the retry's credential was judged before its id was looked at
                if unknown and refused.code == DENIED:
                    raise Failed(UNKNOWN, f"{refused}, of a retry; {again(ident)}") from None
                raise
            except Lost as lost:
                if not (unknown or sent):
                    raise  # nothing of it was ever sent
                if not unknown:
                    print(f"ralphd client: {one_line(str(lost))}; asking again", file=sys.stderr, flush=True)
                unknown = True
            except Failed as failed:
                if failed.code == TIMEOUT and (unknown or sent):
                    raise Failed(TIMEOUT, f"{failed}; {again(ident)}") from None
                if unknown or failed.code == UNKNOWN:
                    raise Failed(UNKNOWN, f"{failed}; {again(ident)}") from None
                raise
            try:
                session.connection.sleep(delay)
            except Failed as failed:
                raise Failed(failed.code, f"{failed}; {again(ident)}") from None
            delay = min(delay * 2, MOST_DELAY)
    except KeyboardInterrupt:
        if unknown or sent:
            print(f"ralphd client: {again(ident)}", file=sys.stderr, flush=True)
        raise


def _answered(status: int, body: bytes) -> dict[str, Any]:
    """The document of a success, else the controller's refusal; an answer that is neither does not tell
    what became of the write."""
    try:
        document = json.loads(body)
    except (ValueError, RecursionError):
        document = None
    said = isinstance(document, dict)
    if 200 <= status < 300 and said:
        return document
    if status < 300 or status >= 500 and not (said and isinstance(document.get("reason"), str)):
        raise Failed(UNKNOWN, f"the answer is none of a controller (status {status})")
    raise refusal(status, document)
