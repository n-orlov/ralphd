"""``logs --follow`` (PRD G.1, F.1): the log stream of a run, read from the cursor after the last bytes it
gave. A stream that is cut, is dropped as stalled, or whose controller cannot be reached is asked for again
from there, for as long as it takes, so that what is written is the log's bytes, each once. Only a stream's
own `end` or `error`, or a refusal that waiting does not change, ends the following."""

from __future__ import annotations

import base64
import binascii
import json
import sys
import time
from collections.abc import Callable
from http.client import HTTPException, IncompleteRead
from typing import Any
from urllib.parse import urlencode

from ralphd.dist.client.failure import DENIED, DONE, REFUSED, UNREACHABLE, Failed, Refusal
from ralphd.dist.client.output import Out, one_line
from ralphd.dist.client.session import Session

# the longest line of a stream that is taken: no message of a controller is near it
MAX_LINE = 32 << 20
FIRST_DELAY = 0.1
MOST_DELAY = 2.0
SOURCES = {
    "offline": "the node is offline: what was followed may be stale",
    "waiting": "waiting for the run to start on its node",
    "online": "the node is online again",
}


class Following:
    """One run's log stream, over as many requests as it takes."""

    def __init__(
        self, session: Session, out: Out, path: str, cursor: str | None, *,
        only: int | None = None, as_json: bool = False, connected: bool = False,
    ) -> None:
        self.session = session
        self.out = out
        self.path = path
        self.cursor = cursor
        self.only = only  # the one iteration that is wanted
        self.as_json = as_json
        self.connected = connected  # the controller has answered: from then on it is waited for
        self.cut = False
        self.ending: dict[str, Any] | None = None  # what the stream's `end` said

    def run(self, sleep: Callable[[float], None] = time.sleep) -> int:
        delay = FIRST_DELAY
        while True:
            try:
                if (ended := self._stream()) is not None:
                    return ended
                delay = FIRST_DELAY  # dropped as stalled: asked for again at once
            except Failed as failed:
                if not self.connected or not passes(failed):
                    raise
                if not self.cut:
                    print(f"ralphd client: {one_line(str(failed))}; reconnecting", file=sys.stderr, flush=True)
                    self.cut, delay = True, FIRST_DELAY
                sleep(delay)
                delay = min(delay * 2, MOST_DELAY)
            finally:
                self.session.close()

    def _stream(self) -> int | None:
        """One request's stream, to its ending: the exit code of the following, ``None`` to go on."""
        query = "" if self.cursor is None else "?" + urlencode({"cursor": self.cursor})
        answer = self.session.open(self.path + query, {"Accept": "text/event-stream"})
        if answer.status != 200:
            raise self.session.refused(answer)
        self.connected, self.cut = True, False
        name = ident = None
        data = b""
        while True:
            self.session.connection.arm()
            try:
                line = answer.readline(MAX_LINE)
                if not line.endswith(b"\n"):
                    raise IncompleteRead(b"")
            except (OSError, HTTPException) as error:
                raise self.session.connection.broken(error) from None
            line = line[:-1]
            if line:
                field, _, value = line.partition(b": ")
                if field == b"event":
                    name = value
                elif field == b"data":
                    data = value
                elif field == b"id":
                    ident = value
                continue
            if name is None:
                continue  # after a comment
            if name == b"dropped":
                return None
            if (ended := self._event(name, ident, data)) is not None:
                return ended
            name = ident = None

    def _event(self, name: bytes, ident: bytes | None, data: bytes) -> int | None:
        try:
            said: dict[str, Any] = json.loads(data)
            kind = name.decode("ascii")
            cursor = None if ident is None else ident.decode("ascii")
            if kind == "log":
                return self._log(said, str(cursor))
            if kind == "source":
                state = str(said["state"])
                if self.as_json:
                    self.out.document({"event": kind, **said})
                else:
                    print(f"ralphd client: {SOURCES.get(state, one_line(state))}", file=sys.stderr, flush=True)
            elif kind == "end":
                self.ending = said
                if self.as_json:
                    self.out.document({"event": kind, **said})
                return DONE
            elif kind == "error":
                if self.as_json:
                    self.out.document({"event": kind, **said})
                raise _failure(said)
        except (ValueError, KeyError, TypeError, binascii.Error):
            raise Failed(REFUSED, "the stream holds what is no event of a controller") from None
        return None

    def _log(self, said: dict[str, Any], cursor: str) -> int | None:
        if self.only is not None and said["iteration"] != self.only:
            return DONE
        if self.as_json:
            self.out.document({"event": "log", "id": cursor, **said})
        elif "text" in said:
            self.out.data(said["text"].encode("utf-8"))
        else:
            self.out.data(base64.b64decode(said["base64"], validate=True))
        self.cursor = cursor
        return None


class _Ended(Failed):
    """The stream's own `error`, which ends the following."""


def passes(failed: Failed) -> bool:
    """Whether asking again later may do better: nothing answered, or the controller was too busy."""
    if isinstance(failed, Refusal):
        return failed.status == 503
    return failed.code == UNREACHABLE and not isinstance(failed, _Ended)


def _failure(said: dict[str, Any]) -> Failed:
    reason = str(said["reason"])
    code = UNREACHABLE
    if reason in ("revoked", "expired"):
        code = DENIED
    elif reason == "bad_cursor":
        code = REFUSED
    where = "" if said.get("iteration") is None else f" at iteration {said['iteration']}"
    return _Ended(code, f"the stream ended: {reason[:64]}{where}")
