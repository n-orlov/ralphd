"""The controller's HTTP API (PRD Decision 9, B.1-B.3): its routes and the judgement each request passes.

`ROUTES` is the one table of what the API offers, each entry with the action of the policy it asks
(``ralphd.dist.controller.policy``); the start refuses one without an action. A request is judged in the
order of B.2, as a line of the admin socket is: a browser's is refused, then the credential
(``ralphd.dist.controller.credentials``), the policy, the shape (the body's size, its content type, what
it holds and a write's request id, the ``Idempotency-Key`` header) and, for a read, the credential again
in the catalogue snapshot it is answered from (``ralphd.dist.controller.authority``). A write is judged
on from there inside its own transition (``ralphd.dist.controller.writes``). A refused read, and a failure to authenticate, are counted
(``ralphd.dist.controller.refusals``); an authenticated principal's refused write has its own audit row.

The application sets no cookie and enables no CORS. The framework's generated documentation routes are
off, and so is its redirect of a path that differs by a trailing slash. The web libraries are imported
by `create_app` alone: a controller without an API listener needs none.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import parse_qsl

from ralphd.dist import admin
from ralphd.dist.controller import audit, authority, credentials, policy, reads, tokens, writes
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Ledger, View
from ralphd.dist.protocol import codec
from ralphd.dist.protocol.loopback import NAME, is_loopback
from ralphd.dist.store import listing, schema2

API_VERSION = 1
INTERFACE = "api"
# the one method of a read: a request of any other writes
READ = "GET"
JSON = "application/json"


@dataclass(frozen=True)
class Call:
    """One request that passed its judgement, as its route's `answer` takes it."""

    asked: audit.Request  # the principal, the action, the target, the peer and a write's request id
    auth: str
    view: View | None = None  # a read's snapshot
    query: Mapping[str, str] = field(default_factory=dict)  # a read's query parameters
    arguments: Mapping[str, Any] = field(default_factory=dict)  # what a write's body holds
    gate: Gate | None = None  # what judged it: the controller, and a write's ledger


@dataclass(frozen=True)
class Route:
    """One route of the API: a read's `answer` is called in its snapshot, a write's is awaited and makes
    its own transition. A read takes the query parameters `query` and no other. A write's `shape` types
    what its body holds into the request its transition takes, or refuses it."""

    method: str
    path: str
    action: str | None
    answer: Callable[[Call], Any]
    query: frozenset[str] = frozenset()
    shape: Callable[[audit.Request, Mapping[str, Any]], audit.Request] | None = None


def _healthz(call: Call) -> dict[str, Any]:
    return {}


def _meta(call: Call) -> dict[str, Any]:
    assert call.view is not None
    return {"controller_id": call.view.catalogue_id, "api_version": API_VERSION, "auth": call.auth}


def _whoami(call: Call) -> dict[str, Any]:
    who = call.asked.principal
    assert who is not None
    return {"id": who.id, "name": who.name, "role": who.role}


def _limit(value: str | None) -> Any:
    """A page's limit as a listing takes it: the number, or the text, which it refuses."""
    if value is not None and value.isascii() and value.isdigit() and len(value) < 10:
        return int(value)
    return value


PAGED = frozenset({"limit", "cursor"})


def _list_tokens(call: Call) -> dict[str, Any]:
    assert call.view is not None
    return tokens.page(call.view, limit=_limit(call.query.get("limit")), cursor=call.query.get("cursor"))


def _list(call: Call) -> dict[str, Any]:
    """The listing that the route's action is named for, filtered and ordered as the query says."""
    assert call.view is not None
    where = {name: call.query[name] for name in ("node", "principal", "action", "target") if name in call.query}
    if "target" in where:  # as a row holds it
        where["target"] = str(schema2.capped(where["target"]))
    order = call.query.get("order", "oldest")
    if order not in ("oldest", "newest"):
        raise admin.Refused("bad_request")
    return reads.page(
        call.view, str(call.asked.action), limit=_limit(call.query.get("limit")), cursor=call.query.get("cursor"),
        run=call.query.get("run"), where=where, newest=order == "newest",
    )


def _run(call: Call) -> dict[str, Any]:
    assert call.view is not None and call.asked.target is not None
    return reads.run(call.view, call.asked.target)


def _nodes(call: Call) -> dict[str, Any]:
    assert call.view is not None and call.gate is not None
    return reads.nodes(call.view, call.gate.controller.links)


def _catalogue(call: Call) -> dict[str, Any]:
    assert call.view is not None
    return reads.catalogue(call.view)


BY_RUN = PAGED | {"run"}


def _token_asked(asked: audit.Request, arguments: Mapping[str, Any]) -> audit.Request:
    given = tokens.shape(arguments)
    return replace(asked, target=given["name"], arguments=codec.canonical_dumps(given), given=given)


async def _create_token(call: Call) -> dict[str, Any]:
    assert call.gate is not None
    return tokens.create(call.gate.controller, call.gate.ledger, call.asked)


def _nothing_asked(asked: audit.Request, arguments: Mapping[str, Any]) -> audit.Request:
    """The request of a write whose path says all: its body is empty or an empty object."""
    if arguments:
        raise admin.Refused("bad_request", "the request takes no arguments")
    return asked


async def _revoke_token(call: Call) -> dict[str, Any]:
    assert call.gate is not None
    return tokens.revoke(call.gate.controller, call.gate.ledger, call.asked)


ROUTES: tuple[Route, ...] = (
    Route(READ, "/healthz", "healthz", _healthz),
    Route(READ, "/api/v1/meta", "meta", _meta),
    Route(READ, "/api/v1/whoami", "whoami", _whoami),
    Route(READ, "/api/v1/runs", "runs", _list, query=PAGED | {"node"}),
    Route(READ, "/api/v1/runs/{id}", "runs", _run),
    Route(READ, "/api/v1/jobs", "jobs", _list, query=BY_RUN),
    Route(READ, "/api/v1/assignments", "assignments", _list, query=BY_RUN),
    Route(READ, "/api/v1/events", "events", _list, query=BY_RUN),
    Route(READ, "/api/v1/commands", "commands", _list, query=BY_RUN),
    Route(READ, "/api/v1/nodes", "nodes", _nodes),
    Route(READ, "/api/v1/catalogue", "catalogue", _catalogue),
    Route(READ, "/api/v1/audit", "audit", _list, query=PAGED | {"order", "principal", "action", "target"}),
    Route(READ, "/api/v1/tokens", "token_list", _list_tokens, query=PAGED),
    Route("POST", "/api/v1/tokens", "token_create", _create_token, shape=_token_asked),
    Route("DELETE", "/api/v1/tokens/{id}", "token_revoke", _revoke_token, shape=_nothing_asked),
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


def _request_id(values: Sequence[str]) -> str | None:
    """The request id of the one ``Idempotency-Key`` header, whose bytes are UTF-8 as a line of the
    admin socket is, so that one id is the same on both; ``None`` for what is none."""
    if len(values) != 1 or not values[0]:
        return None
    try:
        return values[0].encode("latin-1").decode("utf-8")
    except UnicodeDecodeError:
        return None


def _query(raw: bytes, taken: Collection[str]) -> dict[str, str]:
    """The query parameters of a request: each one that the route takes, given once; else
    ``bad_request``."""
    if not raw:
        return {}
    try:
        pairs = parse_qsl(raw.decode("ascii"), keep_blank_values=True, strict_parsing=True, errors="strict")
    except ValueError:
        raise admin.Refused("bad_request") from None
    found = dict(pairs)
    if len(found) != len(pairs) or not set(found) <= set(taken):
        raise admin.Refused("bad_request")
    return found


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
        target = request.path_params.get("id")
        asked = audit.Request(principal, INTERFACE, route.action, target, peer=peer, request_id=_request_id(ids))
        try:
            if principal is not None and not policy.allowed(principal, str(route.action)):
                raise admin.Refused("not_allowed")
            query, arguments = await self._shape(route, writing, request)
            if writing:
                if route.shape is not None:
                    asked = route.shape(asked, arguments)
                if asked.request_id is None:
                    raise admin.Refused("bad_request" if ids else "request_id_required")
        except admin.Refused as refused:
            if writing and principal is not None:
                writes.refused(self.controller, self.ledger, asked, refused.reason)
            else:
                self._tally(asked, refused.reason)
            return _refusal(refused.reason)

        auth = self.controller.auth
        try:
            if writing:  # its transition judges the credential again and writes its rows, a refusal's too
                return 200, await route.answer(Call(asked, auth, arguments=arguments, gate=self))

            def look(view: View) -> Any:
                authority.still_holds(view, principal, now=self.controller.clock.time())
                return route.answer(Call(asked, auth, view=view, query=query, gate=self))

            return 200, self.ledger.read(look)
        except (admin.Refused, listing.ListingRefused) as refused:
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

    async def _shape(
        self, route: Route, writing: bool, request: Any
    ) -> tuple[Mapping[str, str], Mapping[str, Any]]:
        """The query parameters and the arguments of a request whose size, content type and content are
        in order. A read has no arguments, and takes no body."""
        body = await self._body(request)
        if writing:
            kinds = [value.partition(";")[0].strip().lower() for value in _values(request, b"content-type")]
            if kinds != [JSON]:
                raise admin.Refused("content_type_not_json")
        query = _query(request.scope["query_string"], route.query)
        if not body:
            return query, {}
        if not writing:
            raise admin.Refused("bad_request")
        try:
            document = codec.decode(body)
        except codec.CodecError:
            raise admin.Refused("bad_request") from None
        if not isinstance(document, dict):
            raise admin.Refused("bad_request")
        return query, document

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
