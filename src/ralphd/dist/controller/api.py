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
from ralphd.dist.controller import (
    audit,
    authority,
    credentials,
    enrolment,
    history,
    policy,
    reads,
    streaming,
    tokens,
    writes,
)
from ralphd.dist.controller.admin_server import Admin, typed
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Ledger, View
from ralphd.dist.protocol import codec, cursors
from ralphd.dist.protocol import line as wire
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
    path: Mapping[str, str] = field(default_factory=dict)  # the parameters of the route's path
    last_ids: Sequence[str] = ()  # the `Last-Event-ID` headers of a request for a stream


@dataclass(frozen=True)
class Route:
    """One route of the API: a read's `answer` is called in its snapshot, a write's is awaited and makes
    its own transition. A read takes the query parameters `query` and no other. A write's `shape` types
    what its body holds into the request its transition takes, or refuses it. The row of a write that is
    refused before that says of the body what `claimed` takes from it, else nothing. A route of `kinds`
    has no action of its own: the ``{kind}`` of its path is the action, one of the command kinds. A
    parameter of the type ``any`` takes any text, the empty one, a slash and a line break too, so that
    what is no kind or no node is refused in the order of judgement and not as an unknown path. The
    `answer` of a route of `history` reads nothing itself: it is the response the worker's answer is
    passed on as (``ralphd.dist.controller.history``), which judges the credential again. So is that of a
    `live` route, a stream (``ralphd.dist.controller.streaming``)."""

    method: str
    path: str
    action: str | None
    answer: Callable[[Call], Any]
    query: frozenset[str] = frozenset()
    shape: Callable[[audit.Request, Mapping[str, Any]], audit.Request] | None = None
    claimed: Callable[[audit.Request, Mapping[str, Any]], audit.Request] | None = None
    kinds: bool = False
    history: bool = False
    live: bool = False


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
# a page of a run's iterations or artifacts: how many it holds when the request says none, and the most
ITERATIONS = 100
MAX_ITERATIONS = 500
# how many bytes of the logs a window holds when the request says neither a limit nor a tail
LOG_WINDOW = 1 << 20


def _list_tokens(call: Call) -> dict[str, Any]:
    assert call.view is not None
    return tokens.page(call.view, limit=_limit(call.query.get("limit")), cursor=call.query.get("cursor"))


def _list(call: Call) -> dict[str, Any]:
    """The listing that the route's action is named for, filtered and ordered as the query says."""
    assert call.view is not None and call.gate is not None
    where = {name: call.query[name] for name in ("node", "principal", "action", "target") if name in call.query}
    if "target" in where:  # as a row holds it
        where["target"] = str(schema2.capped(where["target"]))
    order = call.query.get("order", "oldest")
    if order not in ("oldest", "newest"):
        raise admin.Refused("bad_request")
    return reads.page(
        call.view, str(call.asked.action), limit=_limit(call.query.get("limit")), cursor=call.query.get("cursor"),
        run=call.query.get("run"), where=where, newest=order == "newest", controller=call.gate.controller,
    )


def _run(call: Call) -> dict[str, Any]:
    assert call.view is not None and call.gate is not None and call.asked.target is not None
    return reads.run(call.view, call.asked.target, call.gate.controller)


def _nodes(call: Call) -> dict[str, Any]:
    assert call.view is not None and call.gate is not None
    return reads.nodes(call.view, call.gate.controller.links)


def _catalogue(call: Call) -> dict[str, Any]:
    assert call.view is not None
    return reads.catalogue(call.view)


def _named(call: Call) -> dict[str, Any]:
    return {name: value for name, value in call.path.items() if name == "name"}


def _page_asked(call: Call) -> dict[str, Any]:
    """What a page of iterations asks: the iteration it follows and how many it may hold."""
    limit = _limit(call.query.get("limit", str(ITERATIONS)))
    if not isinstance(limit, int) or not 1 <= limit <= MAX_ITERATIONS:
        raise admin.Refused("bad_limit")
    after = 0
    if (cursor := call.query.get("cursor")) is not None:
        found = cursors.iteration_of(cursor, str(call.asked.target))
        if found is None:
            raise admin.Refused("bad_cursor")
        after = found
    return {"after": after, "limit": limit}


def _artifacts_asked(call: Call) -> dict[str, Any]:
    """What a page of artifacts asks: the name it follows and how many it may hold."""
    limit = _limit(call.query.get("limit", str(ITERATIONS)))
    if not isinstance(limit, int) or not 1 <= limit <= MAX_ITERATIONS:
        raise admin.Refused("bad_limit")
    after = None
    if (cursor := call.query.get("cursor")) is not None:
        after = cursors.artifact_of(cursor, str(call.asked.target))
        if after is None:
            raise admin.Refused("bad_cursor")
    return {"after": after, "limit": limit}


def _count(value: str, least: int, reason: str) -> int:
    found = _limit(value)
    if not isinstance(found, int) or found < least:
        raise admin.Refused(reason)
    return found


def _window_asked(call: Call) -> dict[str, Any]:
    """What a window of the logs asks: one iteration's or all of them, and the last bytes, or those from
    a cursor's place up to a limit."""
    query = call.query
    asked: dict[str, Any] = {}
    if "iteration" in query:
        asked["iteration"] = _count(query["iteration"], 1, "bad_request")
    if "tail" in query:
        if "cursor" in query or "limit" in query:
            raise admin.Refused("bad_request")
        return {**asked, "tail": _count(query["tail"], 0, "bad_limit")}
    asked["limit"] = _count(query.get("limit", str(LOG_WINDOW)), 1, "bad_limit")
    if (cursor := query.get("cursor")) is not None:
        place = cursors.log_place(cursor, str(call.asked.target))
        if place is None:
            raise admin.Refused("bad_cursor")
        asked["place"] = list(place)
    return asked


def _history(
    operation: str, arguments: Callable[[Call], Mapping[str, Any]] = _named
) -> Callable[[Call], history.Read]:
    def answer(call: Call) -> history.Read:
        assert call.gate is not None
        return history.Read(call.gate.controller, call.gate.ledger, call.asked, operation, arguments(call))

    return answer


def _stream_asked(call: Call) -> tuple[str | None, int | None]:
    """Where a stream starts, as the request says: at a cursor, of `?cursor=` or of ``Last-Event-ID``, or
    else at the last so many, or else, with neither, at the start."""
    query = call.query
    if len(call.last_ids) > 1 or "cursor" in query and "tail" in query:
        raise admin.Refused("bad_request")
    cursor = query.get("cursor")
    if call.last_ids and call.last_ids[0]:
        if cursor not in (None, call.last_ids[0]):
            raise admin.Refused("bad_request", "the cursor and Last-Event-ID differ")
        cursor = call.last_ids[0]
    tail = None
    if "tail" in query:
        tail = _count(query["tail"], 0, "bad_limit")
        if cursor is not None:
            tail = None  # a resumed request names its place
    return cursor, tail


def _log_stream(call: Call) -> streaming.LogStream:
    """The stream of a run's logs from where the request says."""
    assert call.gate is not None
    cursor, tail = _stream_asked(call)
    return streaming.LogStream(call.gate.controller, call.gate.ledger, call.asked, cursor=cursor, tail=tail)


def _event_stream(call: Call) -> streaming.EventStream:
    """The stream of a run's events from where the request says."""
    assert call.gate is not None
    cursor, tail = _stream_asked(call)
    return streaming.EventStream(call.gate.controller, call.gate.ledger, call.asked, cursor=cursor, tail=tail)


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


def _as_line(verb: str, asked: audit.Request, arguments: Mapping[str, Any], **of_path: Any) -> audit.Request:
    """The request of a write the admin socket offers too, typed as its line would be: `arguments` is
    the body, and `of_path` the arguments of the line that the path gives, which the body may not."""
    if set(arguments) & set(of_path):
        raise admin.Refused("bad_request", "the path names it")
    assert asked.principal is not None
    line = wire.Line(None, asked.request_id, verb, {**arguments, **of_path})
    return replace(typed(line, asked.principal), interface=asked.interface, peer=asked.peer)


def _submit_asked(asked: audit.Request, arguments: Mapping[str, Any]) -> audit.Request:
    return _as_line("submit", asked, arguments)


def _resume_asked(asked: audit.Request, arguments: Mapping[str, Any]) -> audit.Request:
    return _as_line("resume", asked, arguments, run=asked.target)


def _abort_asked(asked: audit.Request, arguments: Mapping[str, Any]) -> audit.Request:
    return _as_line("abort", asked, arguments, run=asked.target)


def _command_asked(asked: audit.Request, arguments: Mapping[str, Any]) -> audit.Request:
    return _as_line("command", asked, arguments, run=asked.target, kind=asked.action)


def _claimed_run(asked: audit.Request, arguments: Mapping[str, Any]) -> audit.Request:
    run = arguments.get("run")
    return replace(asked, target=run) if isinstance(run, str) else asked


def _claimed_arguments(asked: audit.Request, arguments: Mapping[str, Any]) -> audit.Request:
    """A command's row has the digest and length of its arguments, whatever they are."""
    if "arguments" not in arguments:
        return asked
    return replace(asked, arguments=codec.canonical_dumps(arguments["arguments"]))


async def _perform(call: Call) -> dict[str, Any]:
    """The write of the admin socket's verb, by the same transition and with the same answer."""
    assert call.gate is not None and call.asked.action is not None
    return await call.gate.admin.perform(call.asked.action, call.asked)


def _enrolment_asked(asked: audit.Request, arguments: Mapping[str, Any]) -> audit.Request:
    given = enrolment.shape(arguments)
    return replace(asked, target=given["node"], arguments=codec.canonical_dumps(given), given=given)


def _claimed_node(asked: audit.Request, arguments: Mapping[str, Any]) -> audit.Request:
    node = arguments.get("node")
    return replace(asked, target=node) if isinstance(node, str) else asked


async def _issue_enrolment(call: Call) -> dict[str, Any]:
    assert call.gate is not None
    return enrolment.issue(call.gate.controller, call.gate.ledger, call.asked)


async def _revoke_node(call: Call) -> dict[str, Any]:
    assert call.gate is not None
    return enrolment.revoke(call.gate.controller, call.gate.ledger, call.asked)


ROUTES: tuple[Route, ...] = (
    Route(READ, "/healthz", "healthz", _healthz),
    Route(READ, "/api/v1/meta", "meta", _meta),
    Route(READ, "/api/v1/whoami", "whoami", _whoami),
    Route(READ, "/api/v1/runs", "runs", _list, query=PAGED | {"node"}),
    Route(READ, "/api/v1/runs/{id}", "runs", _run),
    Route(READ, "/api/v1/runs/{id}/status", "history", _history("status"), history=True),
    Route(READ, "/api/v1/runs/{id}/tasks", "history", _history("tasks"), history=True),
    Route(READ, "/api/v1/runs/{id}/documents", "history", _history("documents"), history=True),
    Route(READ, "/api/v1/runs/{id}/documents/{name:any}", "history", _history("documents"), history=True),
    Route(
        READ, "/api/v1/runs/{id}/iterations", "history", _history("iterations", _page_asked), query=PAGED,
        history=True,
    ),
    Route(READ, "/api/v1/runs/{id}/cost", "history", _history("cost"), history=True),
    Route(
        READ, "/api/v1/runs/{id}/artifacts", "history", _history("artifacts", _artifacts_asked), query=PAGED,
        history=True,
    ),
    Route(READ, "/api/v1/runs/{id}/artifacts/{name:any}", "history", _history("artifact"), history=True),
    Route(
        READ, "/api/v1/runs/{id}/logs", "logs", _history("logs", _window_asked),
        query=frozenset({"cursor", "limit", "tail", "iteration"}), history=True,
    ),
    Route(
        READ, "/api/v1/runs/{id}/logs/stream", "logs", _log_stream, query=frozenset({"cursor", "tail"}),
        live=True,
    ),
    Route(
        READ, "/api/v1/runs/{id}/events/stream", "events", _event_stream, query=frozenset({"cursor", "tail"}),
        live=True,
    ),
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
    Route("POST", "/api/v1/runs", "submit", _perform, shape=_submit_asked, claimed=_claimed_run),
    Route("POST", "/api/v1/runs/{id}/resume", "resume", _perform, shape=_resume_asked),
    Route("POST", "/api/v1/runs/{id}/abort", "abort", _perform, shape=_abort_asked),
    Route(
        "POST", "/api/v1/runs/{id}/commands/{kind:any}", None, _perform, shape=_command_asked,
        claimed=_claimed_arguments, kinds=True,
    ),
    Route(
        "POST", "/api/v1/nodes/enrolment-tokens", "enrolment_token", _issue_enrolment,
        shape=_enrolment_asked, claimed=_claimed_node,
    ),
    Route("DELETE", "/api/v1/nodes/{name:any}/key", "node_revoke", _revoke_node, shape=_nothing_asked),
)


def dispatched() -> dict[str, str | None]:
    """Each route of the table and its action, a route of `kinds` once for each command kind."""
    found: dict[str, str | None] = {}
    for route in ROUTES:
        for kind in policy.KINDS if route.kinds else ():
            found[f"{route.method} {route.path.replace('{kind:any}', kind)}"] = kind
        if not route.kinds:
            found[f"{route.method} {route.path}"] = route.action
    return found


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
        # performs the writes both interfaces offer; no route offers `backup`, which needs the catalogue's path
        self.admin = Admin(controller, ledger, catalogue="")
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
        kind = request.path_params.get("kind") if route.kinds else None
        action = route.action
        if kind in policy.KINDS:
            action = kind
        nobody = audit.Request(None, INTERFACE, action, peer=peer)
        try:
            if self.from_a_browser(request):
                raise admin.Refused("browser_request_refused")
            principal = self._authenticate(action, request)
        except admin.Refused as refused:
            self._tally(nobody, refused.reason)
            return _refusal(refused.reason)

        writing = route.method != READ
        ids = _values(request, b"idempotency-key") if writing else []
        target = request.path_params.get("id", request.path_params.get("name"))
        # a command's row has a digest of the arguments it gave, and none when it gave none
        asked = audit.Request(
            principal, INTERFACE, action, target, b"" if route.kinds else b"{}", _request_id(ids), peer
        )
        body = None
        try:
            if route.kinds:
                wire.check_kind(str(kind), policy.KINDS)
            if principal is not None and not policy.allowed(principal, str(action)):
                raise admin.Refused("not_allowed")
            body = await self._body(request)
            query, arguments = self._shape(route, writing, request, body)
            if writing:
                if route.shape is not None:
                    asked = route.shape(asked, arguments)
                if asked.request_id is None:
                    raise admin.Refused("request_id_required")
                if schema2.token_shaped(asked.request_id):  # an id is kept, logged and sent to the worker
                    raise admin.Refused("bad_request", "a request id is no token")
        except (admin.Refused, wire.LineRefused) as refused:
            reason = refused.reason
            if reason == "request_id_required" and ids:  # given, but not one that is any
                reason = "bad_request"
            if writing and principal is not None:
                if route.claimed is not None and reason != "body_too_large":
                    asked = route.claimed(asked, await self._claims(request, body))
                writes.refused(self.controller, self.ledger, asked, reason)
            else:
                self._tally(asked, reason)
            return _refusal(reason)

        auth = self.controller.auth
        try:
            if route.history or route.live:  # it judges the credential again as it admits the call
                last_ids = _values(request, b"last-event-id") if route.live else ()
                call = Call(asked, auth, query=query, gate=self, path=request.path_params, last_ids=last_ids)
                return 200, route.answer(call)
            if writing:  # its transition judges the credential again and writes its rows, a refusal's too
                answer = await route.answer(Call(asked, auth, arguments=arguments, gate=self))
                return _accepted(str(asked.action), answer), answer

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

    def _authenticate(self, action: str | None, request: Any) -> audit.Principal | None:
        """The principal of the request's one credential. ``None`` for a route that needs no role when
        none is presented; one that is presented is judged on every route."""
        presented = credentials.from_headers(_values(request, b"authorization"))
        if not presented.given and policy.ACTIONS.get(str(action), "") is None:
            return None

        def judged(view: View) -> audit.Principal:
            return credentials.judge(view, presented, auth=self.controller.auth, now=self.controller.clock.time())

        return self.ledger.read(judged)

    def _shape(
        self, route: Route, writing: bool, request: Any, body: bytes
    ) -> tuple[Mapping[str, str], Mapping[str, Any]]:
        """The query parameters and the arguments of a request whose size, content type and content are
        in order. A read has no arguments, and takes no body."""
        if writing:
            kinds = [value.partition(";")[0].strip().lower() for value in _values(request, b"content-type")]
            if kinds != [JSON]:
                raise admin.Refused("content_type_not_json")
        query = _query(request.scope["query_string"], route.query)
        if not body:
            return query, {}
        if not writing:
            raise admin.Refused("bad_request")
        document = _object(body)
        if document is None:
            raise admin.Refused("bad_request")
        return query, document

    async def _claims(self, request: Any, body: bytes | None) -> Mapping[str, Any]:
        """What the body of a refused write holds, read now if the refusal came before it was; nothing
        of one that cannot be read, is over the cap or is no object."""
        from starlette.requests import ClientDisconnect

        if body is None:
            try:
                body = await self._body(request)
            except (admin.Refused, ClientDisconnect):  # the refusal has its row all the same
                return {}
        return _object(body) or {}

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


def _object(body: bytes) -> dict[str, Any] | None:
    """The one JSON object the codec takes that `body` is, ``None`` for anything else."""
    try:
        document = codec.decode(body)
    except codec.CodecError:
        return None
    return document if isinstance(document, dict) else None


def _accepted(action: str, answer: Mapping[str, Any]) -> int:
    """The status of a write's answer: ``202`` for an abort or a command whose answer has not come
    (D.4), else ``200``."""
    return 202 if action in schema2.COMMAND_ACTIONS and answer["state"] == "pending" else 200


def _refusal(reason: str) -> tuple[int, dict[str, Any]]:
    return admin.STATUS[reason], admin.refusal(reason)


def create_app(gate: Gate, routes: Sequence[Route] | None = None) -> Any:
    """The application that serves `routes`, `ROUTES` when left out, behind `gate`."""
    from fastapi import FastAPI
    from fastapi.exception_handlers import http_exception_handler
    from starlette.convertors import PathConvertor, register_url_convertor
    from starlette.exceptions import HTTPException
    from starlette.requests import ClientDisconnect, Request
    from starlette.responses import Response
    from starlette.routing import Route as Served

    class Anything(PathConvertor):
        regex = r"[\s\S]*"  # the library's `path` ends at a line break

    register_url_convertor("any", Anything())

    def answered(status: int, document: Any) -> Response:
        # a body over the cap is not read to its end, so the connection is not used again
        headers = {"connection": "close"} if status == admin.STATUS["body_too_large"] else None
        return Response(codec.canonical_dumps(document), status, headers, media_type=JSON)

    def endpoint(route: Route) -> Callable[[Request], Any]:
        async def serve(request: Request) -> Any:
            try:
                status, document = await gate.handle(route, request)
                if isinstance(document, (history.Read, streaming.LogStream, streaming.EventStream)):
                    return document
                return answered(status, document)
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
