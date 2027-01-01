"""The API's judgement of a request (PRD B.1-B.3), over the real listener in this process.

`listening` serves the application at a loopback port over one catalogue and its ledger, and `ask`
sends a request as bytes, so that its headers are exactly what a case says. The cases of a write's
judgement plant a route, behind the same judgement.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
from typing import Any

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import api, api_listener, audit, policy, start, tokens
from ralphd.dist.protocol import codec
from tests.component.distributed.test_dist_admin import Served, short  # noqa: F401 - fixtures
from tests.event_wait import wait_bound
from tests.component.distributed import journalled

pytestmark = pytest.mark.component

CAP = 64
TWO_DAYS = 2 * 24 * 60 * 60
WHOAMI, META, HEALTHZ = "/api/v1/whoami", "/api/v1/meta", "/healthz"
_serial = itertools.count()


@pytest.fixture
def world(short):  # noqa: F811
    served = Served(short)
    served.controller.auth = "token"
    yield served
    served.conn.close()


def token(world, role: str = "admin", **more: Any) -> str:
    """A new token of `role` that lives one day, made by the ledger's own write."""
    ident = f"mint-{next(_serial)}"
    given = tokens.shape({"name": ident, "role": role, "expires_days": 1, **more})
    request = audit.Request(
        audit.LOCAL, "api", "token_create", ident, codec.canonical_dumps(given), ident, given=given
    )
    return tokens.create(world.controller, world.ledger, request)["token"]


def revoke(world, presented: str) -> None:
    ident = f"revoke-{next(_serial)}"
    request = audit.Request(audit.LOCAL, "api", "token_revoke", presented.split("_")[3], request_id=ident)
    tokens.revoke(world.controller, world.ledger, request)


@contextlib.asynccontextmanager
async def listening(world, *, host: str = "127.0.0.1", names: tuple[str, ...] = (), routes=None, max_body=CAP):
    """The port of a listener that judges as one at `host` does; it is bound on loopback."""
    gate = api.Gate(world.controller, world.ledger, host=host, names=names, max_body=max_body)
    listener = await api_listener.open_listener(api.create_app(gate, routes), "127.0.0.1", 0, ssl=None)
    try:
        yield int(listener.url.rsplit(":", 1)[1])
    finally:
        await listener.close()


async def ask(
    port: int,
    path: str = WHOAMI,
    *,
    method: str = "GET",
    version: str = "1.1",
    host: str | None = "127.0.0.1",
    bearer: str | None = None,
    headers: tuple[str, ...] = (),
    body: bytes = b"",
) -> tuple[int, Any]:
    """The status and the decoded document that answer one request."""
    lines = [f"{method} {path} HTTP/{version}", "Connection: close"]
    lines += [] if host is None else [f"Host: {host}"]
    lines += [] if bearer is None else [f"Authorization: Bearer {bearer}"]
    lines += list(headers)
    # a body in chunks declares no length
    if body and "Transfer-Encoding: chunked" in headers:
        body = b"%x\r\n%s\r\n0\r\n\r\n" % (len(body), body)
    elif body:
        lines.append(f"Content-Length: {len(body)}")
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body)
        read = await asyncio.wait_for(reader.read(), wait_bound())
    finally:
        writer.close()
    head, _, said = read.partition(b"\r\n\r\n")
    assert b"set-cookie" not in head.lower() and b"access-control-" not in head.lower()
    return int(head.split()[1]), codec.decode(said)


def refusal(reason: str, status: int) -> tuple[int, dict]:
    return status, {"ok": False, "status": status, "reason": reason}


BROWSER = refusal("browser_request_refused", 403)
SHAPE = refusal("bad_credential_shape", 400)


def rows(world) -> list[tuple]:
    """Who, what and why of each audit row that refuses through the API."""
    return world.rows(
        "SELECT principal, action, outcome, reason FROM audit_log WHERE interface = 'api' AND outcome = 'refused'"
        " ORDER BY number"
    )


# -- (1) the three reads -------------------------------------------------------------------------------


@pytest.mark.parametrize("auth", ["token", "none"])
async def test_healthz_and_meta_need_no_credential_and_answer_only_what_b1_names(world, auth) -> None:
    world.controller.auth = auth
    async with listening(world) as port:
        assert await ask(port, HEALTHZ) == (200, {})
        assert await ask(port, META) == (200, {"controller_id": world.id, "api_version": 1, "auth": auth})
    assert rows(world) == []


@pytest.mark.parametrize("role", ["viewer", "operator", "admin"])
async def test_whoami_is_the_token_s_id_name_and_role(world, role) -> None:
    made = token(world, role)
    token_id = made.split("_")[3]
    [(name,)] = world.rows(f"SELECT name FROM api_tokens WHERE token_id = '{token_id}'")
    async with listening(world) as port:
        assert await ask(port, bearer=made) == (200, {"id": token_id, "name": name, "role": role})


async def test_whoami_is_local_under_auth_none(world) -> None:
    world.controller.auth = "none"
    async with listening(world) as port:
        assert await ask(port) == (200, {"id": "local", "name": "local", "role": "admin"})


# -- (2) the one credential ----------------------------------------------------------------------------


@pytest.mark.parametrize("path", [WHOAMI, META, HEALTHZ])
async def test_two_headers_or_another_scheme_are_a_bad_shape_on_every_route(world, path) -> None:
    made = token(world)
    async with listening(world) as port:
        assert await ask(port, path, bearer=made, headers=(f"Authorization: Bearer {made}",)) == SHAPE
        assert await ask(port, path, headers=("Authorization: Basic dXNlcjpw",)) == SHAPE


async def test_no_credential_is_required_and_a_query_string_is_never_read(world) -> None:
    made = token(world)
    async with listening(world) as port:
        required = refusal("credential_required", 401)
        assert await ask(port) == required
        for query in (f"token={made}", f"access_token={made}", f"Authorization=Bearer%20{made}"):
            assert await ask(port, f"{WHOAMI}?{query}") == required, query
        # beside a header it is a query of a read, which takes none
        assert await ask(port, f"{WHOAMI}?token=x", bearer=made) == refusal("bad_request", 400)
    assert {row[0] for row in rows(world) if row[3] == "credential_required"} == {None}


@pytest.mark.parametrize("path", [WHOAMI, META, HEALTHZ])
async def test_an_invalid_credential_never_falls_back_even_where_none_is_needed(world, path) -> None:
    gone = token(world)
    revoke(world, gone)
    async with listening(world) as port:
        assert await ask(port, path, bearer="rdc_t_nothing") == refusal("invalid", 401)
        assert await ask(port, path, bearer=gone) == refusal("revoked", 401)


@pytest.mark.parametrize("path", [WHOAMI, META, HEALTHZ])
async def test_under_auth_none_a_request_with_a_credential_is_refused(world, path) -> None:
    made = token(world)
    world.controller.auth = "none"
    async with listening(world) as port:
        assert await ask(port, path, bearer=made) == SHAPE


async def test_an_expired_token_and_a_token_of_a_narrower_list(world) -> None:
    narrowed, old = token(world, actions=["runs"]), token(world)
    async with listening(world) as port:
        assert await ask(port, bearer=narrowed) == refusal("not_allowed", 403)
        assert (await ask(port, META, bearer=narrowed))[0] == 200  # it needs no role
        world.controller.clock.advance(TWO_DAYS)
        assert await ask(port, bearer=old) == refusal("expired", 401)


# -- (3) browsers --------------------------------------------------------------------------------------


@pytest.mark.parametrize("auth", ["token", "none"])
@pytest.mark.parametrize("path", [WHOAMI, META, HEALTHZ, "/nowhere"])
async def test_a_browser_s_request_is_refused_in_both_modes(world, auth, path) -> None:
    world.controller.auth = auth
    bearer = token(world) if auth == "token" else None
    async with listening(world) as port:
        for headers in (
            ("Origin: http://127.0.0.1",), ("Origin: null",), ("Origin:",), ("Sec-Fetch-Site: same-origin",),
            ("Sec-Fetch-Site: same-site",), ("Sec-Fetch-Site: cross-site",),
            ("Sec-Fetch-Site: none", "Sec-Fetch-Site: cross-site"),
        ):
            assert await ask(port, path, bearer=bearer, headers=headers) == BROWSER, headers
        assert await ask(port, path, bearer=bearer, host="node-a") == BROWSER
        assert await ask(port, path, bearer=bearer, method="OPTIONS", headers=("Origin: http://node-b",)) == BROWSER
        if path != "/nowhere":
            assert (await ask(port, path, bearer=bearer, headers=("Sec-Fetch-Site: none",)))[0] == 200


@pytest.mark.parametrize(("listener", "names", "served", "refused"), [
    (
        "127.0.0.1", (),
        ("127.0.0.1", "127.0.0.1:8443", "localhost", "LocalHost:80"),
        ("127.0.0.2", "node-a", "localhost.node-a", "127.0.0.1.node-a", "[::1]", "127.0.0.1:x", "[127.0.0.1]", ""),
    ),
    ("::1", (), ("[::1]", "[::1]:8443", "[0:0:0:0:0:0:0:1]", "localhost"), ("::1", "[::2]", "127.0.0.1", "[::1]x")),
    (
        "10.0.0.1", ("Controller.Example", "fd00::1"),
        ("10.0.0.1:1", "controller.example", "CONTROLLER.EXAMPLE:443", "[fd00::1]:443"),
        ("localhost", "127.0.0.1", "other.example", "controller.example:443:1"),
    ),
    ("0.0.0.0", (), ("0.0.0.0",), ("localhost", "127.0.0.1")),
], ids=["loopback", "loopback_v6", "configured_names", "wildcard"])
async def test_the_host_is_a_configured_name_the_literal_or_localhost_on_loopback(
    world, listener, names, served, refused
) -> None:
    world.controller.auth = "none"
    async with listening(world, host=listener, names=names) as port:
        for host in served:
            assert (await ask(port, host=host))[0] == 200, host
        for host in refused:
            assert await ask(port, host=host) == BROWSER, host
        assert await ask(port, host=None, version="1.0") == BROWSER


async def test_a_read_takes_no_body_and_a_body_over_the_cap_is_413(world) -> None:
    made = token(world)
    async with listening(world) as port:
        for headers in ((), ("Transfer-Encoding: chunked",)):
            over = await ask(port, bearer=made, headers=headers, body=b"x" * (CAP + 1))
            assert over == refusal("body_too_large", 413), headers
            within = await ask(port, bearer=made, headers=headers, body=b"x" * CAP)
            assert within == refusal("bad_request", 400), headers


# -- (3) writes, on a planted route --------------------------------------------------------------------

PLANTED = "/api/v1/planted"


async def _performed(call: api.Call) -> dict[str, Any]:
    return {"by": call.asked.principal.name, "given": call.arguments}


WRITES = (
    api.Route("POST", PLANTED, "submit", _performed),
    api.Route("DELETE", PLANTED, "submit", _performed),
)
JSON = ("Content-Type: application/json",)


async def test_a_write_is_application_json_and_within_the_cap_or_has_its_refusal_row(world) -> None:
    operator, viewer = token(world, "operator"), token(world, "viewer")
    async with listening(world, routes=WRITES) as port:
        async def post(bearer=operator, headers=JSON, body=b"{}", method="POST", path=PLANTED):
            keyed = (*headers, f"Idempotency-Key: planted-{next(_serial)}")
            return await ask(port, path, method=method, bearer=bearer, headers=keyed, body=body)

        for headers in ((), ("Content-Type: text/plain",), ("Content-Type: application/x-www-form-urlencoded",),
                        ("Content-Type: application/jsonx",), (*JSON, *JSON)):
            assert await post(headers=headers) == refusal("content_type_not_json", 415), headers
        assert await post(method="DELETE", headers=(), body=b"") == refusal("content_type_not_json", 415)
        assert await post(body=b" " * (CAP + 1)) == refusal("body_too_large", 413)
        for body in (b"{", b"[]", b'{"a":1,"a":1}', b'{"a":1.5}'):
            assert await post(body=body) == refusal("bad_request", 400), body
        assert await post(path=f"{PLANTED}?run=run-1") == refusal("bad_request", 400)
        assert await post(bearer=viewer) == refusal("not_allowed", 403)
        assert world.rows("SELECT COUNT(*) FROM audit_log WHERE outcome = 'refused'") == [(13,)]

        assert (await post(headers=("Content-Type: Application/JSON; charset=utf-8",)))[1]["given"] == {}
        assert (await post(body=b'{"run":"run-1"}'))[1]["given"] == {"run": "run-1"}
        assert (await post(method="DELETE", body=b""))[1]["given"] == {}

    made = rows(world)
    assert [(action, reason) for _, action, _, reason in made] == [
        ("submit", reason) for reason in
        ["content_type_not_json"] * 6 + ["body_too_large"] + ["bad_request"] * 5 + ["not_allowed"]
    ]
    assert {who for who, *_ in made} == {operator.split("_")[3], viewer.split("_")[3]}


async def test_a_refused_write_s_row_names_its_request_id_and_peer_and_a_stranger_s_is_counted(world) -> None:
    made = token(world, "operator")
    async with listening(world, routes=WRITES) as port:
        await ask(port, PLANTED, method="POST", bearer=made, headers=("Idempotency-Key: id-1",))
        for _ in range(3):
            assert await ask(port, PLANTED, method="POST", headers=JSON) == refusal("credential_required", 401)
            assert await ask(port, PLANTED, method="POST", bearer=made, headers=("Origin: null",)) == BROWSER
    assert world.rows("SELECT request_id, peer, reason FROM audit_log WHERE request_id = 'id-1'") == [
        ("id-1", "127.0.0.1", "content_type_not_json")
    ]
    world.controller.refusals.write_counts(world.ledger)
    counted = world.rows(
        "SELECT principal, peer, action, reason, count FROM audit_log WHERE reason IN"
        " ('credential_required', 'browser_request_refused') ORDER BY number"
    )
    assert counted == [
        (None, "127.0.0.1", "submit", reason, count)
        for count in (1, 2) for reason in ("credential_required", "browser_request_refused")
    ]


# -- (4) the order of B.2's steps 1 to 4, on a read ----------------------------------------------------


@pytest.mark.parametrize(("headers", "earlier"), [
    (("Origin: null", "Authorization: Basic x", "Authorization: Basic x"), BROWSER),
    (("Sec-Fetch-Site: cross-site",), BROWSER),
], ids=["browser-before-bad_credential_shape", "browser-before-credential_required"])
async def test_a_browser_is_refused_before_its_credential_is_judged(world, headers, earlier) -> None:
    async with listening(world) as port:
        assert await ask(port, headers=headers) == earlier


@pytest.mark.parametrize(("path", "extra", "body"), [
    (WHOAMI, "", b""),  # before step 2: the token's list has no `whoami`
    (f"{WHOAMI}?a=b", "", b""),  # before step 3
    (META, "", b"x" * (CAP + 1)),  # before step 3, where step 2 asks no role
], ids=["credential-before-not_allowed", "credential-before-bad_request", "credential-before-body_too_large"])
async def test_the_credential_is_judged_before_the_policy_and_the_shape(world, path, extra, body) -> None:
    gone = token(world, actions=["runs"])
    revoke(world, gone)
    async with listening(world) as port:
        assert await ask(port, path, bearer=gone, body=body) == refusal("revoked", 401)


@pytest.mark.parametrize(("query", "body"), [("?a=b", b""), ("", b"x" * (CAP + 1))], ids=["bad_request", "too_large"])
async def test_the_policy_is_judged_before_the_shape(world, query, body) -> None:
    narrowed = token(world, actions=["runs"])
    async with listening(world) as port:
        assert await ask(port, WHOAMI + query, bearer=narrowed, body=body) == refusal("not_allowed", 403)


async def test_the_size_is_judged_before_the_content(world) -> None:
    made = token(world)
    async with listening(world) as port:
        assert await ask(port, f"{WHOAMI}?a=b", bearer=made, body=b"x" * (CAP + 1)) == refusal("body_too_large", 413)


@pytest.fixture
def revoked_after_the_policy(world, monkeypatch):
    """A token whose revocation commits between the request's authentication and its snapshot."""
    made = token(world)
    decide = policy.allowed

    def and_then_revoke(principal, action, run=None):
        verdict = decide(principal, action, run)
        revoke(world, made)
        return verdict

    monkeypatch.setattr(policy, "allowed", and_then_revoke)
    return made


@pytest.mark.parametrize(("query", "answer"), [
    ("?a=b", refusal("bad_request", 400)),  # step 3
    ("", refusal("revoked", 401)),  # step 4, met alone
], ids=["shape-before-the-credential-again", "the-credential-again"])
async def test_the_shape_is_judged_before_the_credential_again(world, revoked_after_the_policy, query, answer) -> None:
    async with listening(world) as port:
        assert await ask(port, WHOAMI + query, bearer=revoked_after_the_policy) == answer
    assert rows(world) == [(revoked_after_the_policy.split("_")[3], "whoami", "refused", answer[1]["reason"])]


# -- the table of routes -------------------------------------------------------------------------------


def test_the_application_serves_the_table_s_routes_and_no_other(world) -> None:
    gate = api.Gate(world.controller, world.ledger, host="127.0.0.1", names=(), max_body=CAP)
    served = [(route.path, sorted(route.methods)) for route in api.create_app(gate).router.routes]
    assert served == [(route.path, [route.method]) for route in api.ROUTES]
    assert {(route.method, route.path, route.action) for route in api.ROUTES} == {
        ("GET", HEALTHZ, "healthz"), ("GET", META, "meta"), ("GET", WHOAMI, "whoami"),
        ("GET", "/api/v1/tokens", "token_list"), ("POST", "/api/v1/tokens", "token_create"),
        ("DELETE", "/api/v1/tokens/{id}", "token_revoke"),
        *(("GET", f"/api/v1/{name}", name) for name in (
            "runs", "jobs", "assignments", "events", "commands", "nodes", "catalogue", "audit",
        )),
        ("GET", "/api/v1/runs/{id}", "runs"),
        *(("GET", f"/api/v1/runs/{{id}}/{path}", "history")
          for path in (
                  "status", "tasks", "documents", "documents/{name:any}", "iterations", "cost", "artifacts",
                  "artifacts/{name:any}",
              )),
        ("GET", "/api/v1/runs/{id}/logs", "logs"), ("GET", "/api/v1/runs/{id}/logs/stream", "logs"),
        ("GET", "/api/v1/runs/{id}/events/stream", "events"),
        ("POST", "/api/v1/runs", "submit"), ("POST", "/api/v1/runs/{id}/resume", "resume"),
        ("POST", "/api/v1/runs/{id}/abort", "abort"), ("POST", "/api/v1/runs/{id}/commands/{kind:any}", None),
        ("POST", "/api/v1/nodes/enrolment-tokens", "enrolment_token"),
        ("DELETE", "/api/v1/nodes/{name:any}/key", "node_revoke"),
    }


@pytest.mark.parametrize("action", [None, "purge", "delete"], ids=["none", "unknown", "reserved"])
def test_a_route_without_an_action_stops_the_start(short, monkeypatch, capsys, action) -> None:  # noqa: F811
    journalled.init_catalogue(str(short / "catalogue.db"))
    config = short / "controller.json"
    config.write_bytes(codec.canonical_dumps({
        "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": str(short / "catalogue.db"), **journalled.directories(str(short / "catalogue.db")),
        "admin_socket": str(short / "admin.sock"), "heartbeat_interval": 5, "heartbeat_deadline": 15,
        "auth": "none", "node_auth": "none",
    }))
    monkeypatch.setattr(api, "ROUTES", (*api.ROUTES, api.Route("GET", "/planted", action, lambda call: {})))
    served: list[str] = []

    async def serve(controller, config, ledger) -> None:
        served.append("controller")

    assert (start.main([str(config)], serve=serve), served) == (start.EXIT_REFUSED, [])
    assert "unlisted_route: no action of the policy: GET /planted" in capsys.readouterr().err
