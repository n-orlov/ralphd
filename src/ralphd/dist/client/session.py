"""The requests of one command. Before a request of a context's controller, that controller says its id on
the same connection: the first one a context meets is remembered, and a controller with another id is
refused before a credential is sent (PRD G.1). What was said on one connection says nothing of the next, so
a request that finds its connection closed is not sent. The id is a consistency check and authenticates nothing."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from http.client import HTTPException, HTTPResponse, IncompleteRead
from typing import Any
from urllib.parse import urlencode

from ralphd.dist.client import connection, contexts, selection
from ralphd.dist.client.failure import DENIED, REFUSED, UNREACHABLE, Failed, Refusal

META = "/api/v1/meta"
PAGE = 100  # rows of a listing that one request asks for
_REASON = re.compile(r"[a-z0-9_]{1,64}\Z")
_ID = re.compile(r"[0-9A-Za-z_-]{1,128}\Z")


class Session:
    def __init__(self, env: Mapping[str, str], target: selection.Target) -> None:
        self.env = env
        self.target = target
        self.connection = connection.Connection(target.address, ca_file=target.ca_file)

    def close(self) -> None:
        self.connection.close()

    def get(self, path: str) -> dict[str, Any]:
        """The document that answers a read of `path`."""
        answer = self.open(path)
        return answered(answer.status, self.connection.read(answer))

    def open(self, path: str, headers: Mapping[str, str] | None = None) -> HTTPResponse:
        """A read of `path` as far as its answer's head (``Connection.open``)."""
        return self.send("GET", path, headers, same=self.reach())

    def reach(self) -> bool:
        """Connect, and have a context's controller say its id: nothing of a request is sent yet. The
        answer is whether the request has to go on this connection or not at all."""
        if self.target.context is not None:
            self._same_controller()
            return True
        self.connection.reach()
        return False

    def send(
        self,
        method: str,
        path: str,
        headers: Mapping[str, str] | None = None,
        body: bytes | None = None,
        *,
        same: bool,
    ) -> HTTPResponse:
        """One request with the credential, after `reach`, whose answer `same` is."""
        sent = dict(headers or {})
        if self.target.token is not None:
            sent["Authorization"] = f"Bearer {self.target.token}"
        return self.connection.open(method, path, headers=sent, body=body, same=same)

    def refused(self, answer: HTTPResponse) -> Failed:
        """The refusal that `answer`, which is no success, says in its body."""
        try:
            answered(answer.status, self.connection.read(answer))
        except Failed as failed:
            return failed
        return Failed(UNREACHABLE, f"{self.target.address} answered {answer.status} where it was not to")

    def body(self, answer: HTTPResponse) -> bytes:
        """The whole body of a success, however long; one that is cut is none."""
        parts = []
        try:
            while part := answer.read(1 << 16):
                parts.append(part)
            if answer.length:
                raise IncompleteRead(b"")
        except (OSError, HTTPException) as error:
            raise self.connection.broken(error) from None
        return b"".join(parts)

    def pages(self, path: str, query: Mapping[str, str] | None = None) -> Iterator[list[Any]]:
        """The items of the listing at `path`, page by page."""
        asked = {**(query or {}), "limit": str(PAGE)}
        while True:
            document = self.get(f"{path}?{urlencode(asked)}")
            items, cursor = document.get("items"), document.get("cursor")
            if not isinstance(items, list) or not isinstance(cursor, (str, type(None))):
                raise Failed(UNREACHABLE, f"{self.target.address} answered what is no page")
            yield items
            if cursor is None or cursor == asked.get("cursor"):
                return
            asked["cursor"] = cursor

    def _same_controller(self) -> None:
        found = answered(*self.connection.ask("GET", META)).get("controller_id")
        if not isinstance(found, str) or not _ID.match(found):
            raise Failed(UNREACHABLE, f"{self.target.address} is no controller: it says no controller id")
        name = self.target.context
        held = contexts.load(self.env).contexts.get(str(name))
        if held is not None and held.url == self.target.url and held.controller_id is None:
            with contexts.editing(self.env, self.connection.sleep) as store:
                held = store.contexts.get(str(name))
                if held is not None and held.url == self.target.url and held.controller_id is None:
                    held = store.contexts[str(name)] = contexts.Context(
                        held.url, held.ca_file, held.token_file, found
                    )
        if held is None or held.url != self.target.url:
            raise Failed(REFUSED, f"the context {name} changed while it was used")
        if held.controller_id != found:
            raise Failed(
                REFUSED,
                f"controller_changed: the context {name} knows the controller {held.controller_id}, and "
                f"{self.target.address} is {found}: nothing was sent to it. `context rm` and `context add` "
                "the context again if that is meant",
            )


def answered(status: int, body: bytes) -> dict[str, Any]:
    """The document of a success, else the refusal it says."""
    try:
        document = json.loads(body)
    except (ValueError, RecursionError):
        document = None
    if 200 <= status < 300:
        if not isinstance(document, dict):
            raise Failed(UNREACHABLE, f"the answer is none of a controller (status {status})")
        return document
    raise refusal(status, document)


def refusal(status: int, document: Any) -> Refusal:
    """What a controller's refusal says, `document` being its body: a history that is not to be had is
    said so, with what the controller knows of the node (E.5)."""
    document = document if isinstance(document, dict) else {}
    reason = document.get("reason")
    said = reason if isinstance(reason, str) and _REASON.match(reason) else "no reason given"
    message = f"refused: {status} {said}"
    code = DENIED if status in (401, 403) else REFUSED
    if document.get("history") == "unavailable":
        code = UNREACHABLE
        node = document.get("node")
        stale = f"; {node} is stale, last contact {document.get('last_contact') or 'unknown'}"
        message += f": the history is unavailable{stale if document.get('stale') is True else ''}"
    elif status == 502:
        code = UNREACHABLE
        where = document.get("iteration")
        message += f": the history is unavailable{'' if where is None else f' at iteration {where}'}"
    return Refusal(code, message, status, document)
