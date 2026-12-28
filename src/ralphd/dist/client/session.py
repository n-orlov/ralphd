"""The requests of one command. Before a request of a context's controller, that controller says its id on
the same connection: the first one a context meets is remembered, and a controller with another id is
refused before a credential is sent (PRD G.1). What was said on one connection says nothing of the next, so
a request that finds its connection closed is not sent. The id is a consistency check and authenticates nothing."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from ralphd.dist.client import connection, contexts, selection
from ralphd.dist.client.failure import DENIED, REFUSED, UNREACHABLE, Failed

META = "/api/v1/meta"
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
        known = self.target.context is not None
        if known:
            self._same_controller()
        headers = {} if self.target.token is None else {"Authorization": f"Bearer {self.target.token}"}
        return answered(*self.connection.ask("GET", path, headers=headers, same=known))

    def _same_controller(self) -> None:
        found = answered(*self.connection.ask("GET", META)).get("controller_id")
        if not isinstance(found, str) or not _ID.match(found):
            raise Failed(UNREACHABLE, f"{self.target.address} is no controller: it says no controller id")
        name = self.target.context
        held = contexts.load(self.env).contexts.get(str(name))
        if held is not None and held.url == self.target.url and held.controller_id is None:
            with contexts.editing(self.env) as store:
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
    reason = document.get("reason") if isinstance(document, dict) else None
    said = reason if isinstance(reason, str) and _REASON.match(reason) else "no reason given"
    raise Failed(DENIED if status in (401, 403) else REFUSED, f"refused: {status} {said}")
