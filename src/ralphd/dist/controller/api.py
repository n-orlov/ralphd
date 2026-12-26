"""The controller's HTTP API (PRD Decision 9, B.1-B.3): its routes and the judgement each request passes.

`ROUTES` is the one table of what the API offers, each entry with the action of the policy it asks
(``ralphd.dist.controller.policy``); the start refuses one without an action. A request is judged in the
order of B.2, as a line of the admin socket is: a browser's is refused, then the credential
(``ralphd.dist.controller.credentials``), the policy, the shape (the body's size, its content type, what
it holds) and, for a read, the credential again in the catalogue snapshot it is answered from
(``ralphd.dist.controller.authority``). A refused read, and a failure to authenticate, are counted
(``ralphd.dist.controller.refusals``); an authenticated principal's refused write has its own audit row.

The application sets no cookie and enables no CORS. The framework's generated documentation routes are
off, and so is its redirect of a path that differs by a trailing slash. The web libraries are imported
by `create_app` alone: a controller without an API listener needs none.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ralphd.dist import admin
from ralphd.dist.controller import audit, authority, credentials, policy, writes
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Ledger, View
from ralphd.dist.protocol import codec
from ralphd.dist.protocol.loopback import NAME, is_loopback

API_VERSION = 1
INTERFACE = "api"
# the one method of a read: a request of any other writes
READ = "GET"
JSON = "application/json"


@dataclass(frozen=True)
class Call:
    """One request that passed its judgement, as its route's `answer` takes it."""

    asked: audit.Request  # the principal, the action, the peer and a write's request id
    auth: str
    view: View | None = None  # a read's snapshot
    arguments: Mapping[str, Any] = field(default_factory=dict)  # what a write's body holds


@dataclass(frozen=True)
class Route:
    """One route of the API: a read's `answer` is called in its snapshot, a write's is awaited and makes
    its own transition."""

    method: str
    path: str
    action: str | None
    answer: Callable[[Call], Any]


def _healthz(call: Call) -> dict[str, Any]:
    return {}


def _meta(call: Call) -> dict[str, Any]:
    assert call.view is not None
    return {"controller_id": call.view.catalogue_id, "api_version": API_VERSION, "auth": call.auth}


def _whoami(call: Call) -> dict[str, Any]:
    who = call.asked.principal
    assert who is not None
    return {"id": who.id, "name": who.name, "role": who.role}


ROUTES: tuple[Route, ...] = (
    Route(READ, "/healthz", "healthz", _healthz),
    Route(READ, "/api/v1/meta", "meta", _meta),
    Route(READ, "/api/v1/whoami", "whoami", _whoami),
)


def dispatched() -> dict[str, str | None]:
    """Each route of the table and its action."""
    return {f"{route.method} {route.path}": route.action for route in ROUTES}


def _normal(host: str) -> str:
    """One spelling of a host: an address's shortest form, a name in lower case."""
    try:
        return ipaddress.ip_address(host).compressed
    except ValueError:
        return host.lower()


def host_of(value: str) -> str | None:
    """The host of a ``Host`` header's value without its port; ``None`` for what is no host and port."""
    if value.startswith("["):
        host, closed, port = value[1:].partition("]")
        if not closed or ":" not in host or (port and not port.startswith(":")):
            return None
        port = port[1:]
    else:
        host, _, port = value.partition(":")
    if port and not (port.isascii() and port.isdigit()):
        return None
    return host


def _values(request: Any, name: bytes) -> list[str]:
    """The values of each header `name` of the request."""
    return [value.decode("latin-1") for key, value in request.scope["headers"] if key == name]


class Gate:
    """What judges the requests of one listener, at the address `host` with the further names `names`."""

    def __init__(
        self, controller: Controller, ledger: Ledger, *, host: str, names: Collection[str], max_body: int
    ) -> None:
        self.controller = controller
        self.ledger = ledger
        self.max_body = max_body
        local = (NAME,) if is_loopback(host) else ()
        self._hosts = frozenset(_normal(one) for one in (host, *names, *local))

    def from_a_browser(self, request: Any) -> bool:
        """Whether the request may be a web page's: it has an ``Origin``, a ``Sec-Fetch-Site`` other
        than ``none``, or not the one ``Host`` that names this listener (B.3)."""
        hosts = _values(request, b"host")
        return (
            bool(_values(request, b"origin"))
            or any(value != "none" for value in _values(request, b"sec-fetch-site"))
            or len(hosts) != 1
            or _normal(host_of(hosts[0]) or "") not in self._hosts
        )

    async def handle(self, route: Route, request: Any) -> tuple[int, Any]:
        """The status and the document that answer the request."""
        peer = None if request.client is None else request.client.host
        nobody = audit.Request(None, INTERFACE, route.action, peer=peer)
        try:
            if self.from_a_browser(request):
                raise admin.Refused("browser_request_refused")
            principal = self._authenticate(route, request)
        except admin.Refused as refused:
            self._tally(nobody, refused.reason)
            return _refusal(refused.reason)

        writing = route.method != READ
        ids = _values(request, b"idempotency-key") if writing else []
        asked = audit.Request(principal, INTERFACE, route.action, peer=peer, request_id=ids[0] if ids else None)
        try:
            if principal is not None and not policy.allowed(principal, str(route.action)):
                raise admin.Refused("not_allowed")
            arguments = await self._shape(writing, request)
        except admin.Refused as refused:
            if writing and principal is not None:
                writes.refused(self.controller, self.ledger, asked, refused.reason)
            else:
                self._tally(asked, refused.reason)
            return _refusal(refused.reason)

        auth = self.controller.auth
        try:
            if writing:  # its transition judges the credential again and writes its rows, a refusal's too
                return 200, await route.answer(Call(asked, auth, arguments=arguments))

            def look(view: View) -> Any:
                authority.still_holds(view, principal, now=self.controller.clock.time())
                return route.answer(Call(asked, auth, view=view))

            return 200, self.ledger.read(look)
        except admin.Refused as refused:
            if not writing:
                self._tally(asked, refused.reason)
            return _refusal(refused.reason)

    def _tally(self, request: audit.Request, reason: str) -> None:
        self.controller.refusals.tally(self.ledger, request, reason)

    def _authenticate(self, route: Route, request: Any) -> audit.Principal | None:
        """The principal of the request's one credential. ``None`` for a route that needs no role when
        none is presented; one that is presented is judged on every route."""
        presented = credentials.from_headers(_values(request, b"authorization"))
        if not presented.given and policy.ACTIONS.get(str(route.action), "") is None:
            return None

        def judged(view: View) -> audit.Principal:
            return credentials.judge(view, presented, auth=self.controller.auth, now=self.controller.clock.time())

        return self.ledger.read(judged)

    async def _shape(self, writing: bool, request: Any) -> Mapping[str, Any]:
        """The arguments of a request whose size, content type and content are in order. A read has
        none: it takes no query and no body."""
        body = await self._body(request)
        if writing:
            kinds = [value.partition(";")[0].strip().lower() for value in _values(request, b"content-type")]
            if kinds != [JSON]:
                raise admin.Refused("content_type_not_json")
        if request.scope["query_string"]:
            raise admin.Refused("bad_request")
        if not body:
            return {}
        if not writing:
            raise admin.Refused("bad_request")
        try:
            document = codec.decode(body)
        except codec.CodecError:
            raise admin.Refused("bad_request") from None
        if not isinstance(document, dict):
            raise admin.Refused("bad_request")
        return document

    async def _body(self, request: Any) -> bytes:
        """The request's body, of which no more than the cap is read."""
        declared = _values(request, b"content-length")
        if declared and declared[0].isdigit() and int(declared[0]) > self.max_body:
            raise admin.Refused("body_too_large")
        read = bytearray()
        async for chunk in request.stream():
            read += chunk
            if len(read) > self.max_body:
                raise admin.Refused("body_too_large")
        return bytes(read)


def _refusal(reason: str) -> tuple[int, dict[str, Any]]:
    return admin.STATUS[reason], admin.refusal(reason)


def create_app(gate: Gate, routes: Sequence[Route] | None = None) -> Any:
    """The application that serves `routes`, `ROUTES` when left out, behind `gate`."""
    from fastapi import FastAPI
    from fastapi.exception_handlers import http_exception_handler
    from starlette.exceptions import HTTPException
    from starlette.requests import ClientDisconnect, Request
    from starlette.responses import Response
    from starlette.routing import Route as Served

    def answered(status: int, document: Any) -> Response:
        # a body over the cap is not read to its end, so the connection is not used again
        headers = {"connection": "close"} if status == admin.STATUS["body_too_large"] else None
        return Response(codec.canonical_dumps(document), status, headers, media_type=JSON)

    def endpoint(route: Route) -> Callable[[Request], Any]:
        async def serve(request: Request) -> Response:
            try:
                return answered(*await gate.handle(route, request))
            except ClientDisconnect:  # nobody is left to answer
                return Response(status_code=400)

        return serve

    async def unrouted(request: Request, refused: Exception) -> Response:
        """A path or a method the table has not: a browser is refused there as everywhere."""
        if gate.from_a_browser(request):
            return answered(*_refusal("browser_request_refused"))
        assert isinstance(refused, HTTPException)
        return await http_exception_handler(request, refused)

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    for route in ROUTES if routes is None else routes:
        served = Served(route.path, endpoint(route), methods=[route.method])
        served.methods = {route.method}  # the library adds HEAD to a GET, which the table does not name
        app.router.routes.append(served)
    app.add_exception_handler(HTTPException, unrouted)
    return app
