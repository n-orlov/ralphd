"""The write routes the API shares with the admin socket, and its node routes (PRD D.2, B.1): submit,
resume, abort, commands, the issue of an enrolment token and a node's revocation, over the real
listener; one of each against a real worker."""

from __future__ import annotations

import asyncio
import functools
import itertools
from typing import Any
from urllib.parse import quote

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import audit, commands
from ralphd.dist.controller.controller import Controller, NodeLink
from ralphd.dist.protocol import codec, seam
from ralphd.dist.protocol import line as wire
from ralphd.dist.worker import start as worker_start
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from tests.component.distributed import test_dist_api_gate as gate
from tests.component.distributed.test_dist_admin import short  # noqa: F401 - fixture
from tests.component.distributed.test_dist_api_gate import ask, refusal, token, world  # noqa: F401 - fixture
from tests.component.distributed.test_dist_api_reads import at_once
from tests.component.distributed.test_dist_assignment import (  # noqa: F401  (`world` there is `working` here)
    world as working,
)
from tests.component.distributed.test_dist_closed_socket import FAMILY, running, state
from tests.component.distributed.test_dist_resume import FAILS, driven, verdict_of_epoch
from tests.event_wait import wait_for_event_async

pytestmark = pytest.mark.component

RUNS = "/api/v1/runs"
ENROLMENT = "/api/v1/nodes/enrolment-tokens"
JSON = "Content-Type: application/json"
_serial = itertools.count()


def listening(world):  # noqa: F811
    return gate.listening(world, max_body=4096)


async def post(
    port: int, path: str, body: Any, *, bearer: str | None = None, ident: str | None = "", method: str = "POST"
) -> tuple[int, Any]:
    """One write; an empty `ident` is a new one, ``None`` sends none."""
    ident = f"write-{next(_serial)}" if ident == "" else ident
    headers = (JSON,) if ident is None else (JSON, f"Idempotency-Key: {ident}")
    data = body if isinstance(body, bytes) else codec.canonical_dumps(body)
    return await ask(port, path, method=method, bearer=bearer, headers=headers, body=data)


def key_of(node: str) -> str:
    return f"/api/v1/nodes/{node}/key"


def of_the_line(verb: str, args: dict) -> tuple[str, dict]:
    """The path and body of the route that does what the line `verb` with `args` does."""
    body = dict(args)
    if verb == "submit":
        return RUNS, body
    run = body.pop("run")
    if verb == "command":
        return f"{RUNS}/{run}/commands/{body.pop('kind')}", body
    return f"{RUNS}/{run}/{verb}", body


def answered_as(reply: dict) -> tuple[int, dict]:
    """What the API says where the socket says `reply`."""
    if reply["ok"]:
        status = 202 if reply.get("state") == "pending" else 200
        return status, {name: value for name, value in reply.items() if name != "ok"}
    return reply["status"], reply


def in_the_loop(world) -> None:  # noqa: F811
    """The catalogue's own helpers, which ask the socket, work from within the running loop."""
    world.raw = functools.partial(at_once, world)


async def socket_says(world, verb: str, ident: str | None, args: dict) -> dict:  # noqa: F811
    return await world.admin.handle(wire.encode_line(verb, args, request_id=ident))


# what an abort's row holds of the arguments it has none of; the row of a write that is no command holds none
NO_ARGUMENTS = audit.digest(b"{}")
ROWS = "SELECT principal, action, target, request_id, outcome, reason, arguments_sha256, arguments_length FROM audit_log"


def rows_by(world, interface: str, after: int = 0) -> list[tuple]:  # noqa: F811
    return world.rows(f"{ROWS} WHERE interface = '{interface}' AND number > {after} ORDER BY number")


def audited(world) -> int:  # noqa: F811
    return len(world.rows("SELECT number FROM audit_log"))


# -- (1), (4): a real worker ------------------------------------------------------------------------------


@pytest.fixture
def real(monkeypatch, request):
    """node-a's installation and a new catalogue, whose id a token can name."""
    monkeypatch.setattr(manifests, "CATALOGUE", "a" * 32)
    return request.getfixturevalue("working")


async def test_a_node_enrolled_over_the_api_runs_what_is_submitted_and_resumed_there_until_revoked(
    real, tmp_path
) -> None:
    node, controller, _ = real
    seam.reset_hits()
    controller.controller = Controller(clock=FakeClock(), node_auth="key", auth="token")
    admin_token, operator = token(controller, "admin"), token(controller, "operator")

    def settled_as() -> list:
        return controller.ledger.read(lambda view: view.rows("SELECT outcome FROM verdicts ORDER BY epoch"))

    async with listening(controller) as port, controller.listening() as url:
        status, made = await post(port, ENROLMENT, {"node": "node-a"}, bearer=admin_token)
        assert (status, sorted(made), made["node"]) == (200, ["expires_at", "id", "node", "token"], "node-a")

        file = tmp_path / "enrolment-token"
        file.write_text(made["token"] + "\n")
        node.config(url)
        joined = ["join", str(node.config_file), "--token-file", str(file)]
        assert await asyncio.to_thread(worker_start.main, joined) == 0

        async with node.launching(), node.running(url):
            await controller.welcomed()
            status, answer = await post(
                port, RUNS, {"run": "run-1", "payload": FAILS, "node": "node-a"}, bearer=operator
            )
            assert (status, sorted(answer), answer["run"]) == (200, ["job", "run"], "run-1")
            await verdict_of_epoch(node, controller, 1)
            assert settled_as() == [("failed",)]

            status, answer = await post(port, f"{RUNS}/run-1/resume", {"payload": {"events": 1}}, bearer=operator)
            assert (status, sorted(answer), answer["epoch"]) == (200, ["assignment", "epoch", "run"], 2)
            await verdict_of_epoch(node, controller, 2)
            assert settled_as() == [("failed",), ("succeeded",)]

            linked = controller.controller.links["inst-a"]
            assert await post(port, key_of("node-a"), b"", method="DELETE", bearer=admin_token) == (
                200, {"node": "node-a"}
            )
            await wait_for_event_async(
                lambda: controller.controller.links.get("inst-a") is not linked or None, what="the link to end"
            )
            # the worker dials again, and is told why it is not let in
            await driven(
                node,
                lambda: any(reason == "node_revoked" for *_, reason in controller.connects) or None,
                what="the revoked node's dial",
            )
            assert not controller.eligible()

    assert controller.ledger.read(
        lambda view: view.rows(
            "SELECT action, outcome FROM audit_log WHERE interface = 'api' AND action != 'token_create' ORDER BY number"
        )
    ) == [
        ("enrolment_token", "accepted"), ("submit", "accepted"), ("resume", "accepted"), ("node_revoke", "accepted"),
    ]


# -- (2): the roles ---------------------------------------------------------------------------------------

# route -> the role it needs, the request, and what the row of a refusal names
ROUTES = {
    "submit": ("operator", "POST", RUNS, {"run": "run-9", "payload": {}}, "run-9"),
    "resume": ("operator", "POST", f"{RUNS}/run-1/resume", {}, "run-1"),
    "enrolment_token": ("admin", "POST", ENROLMENT, {"node": "node-a"}, "node-a"),
    "node_revoke": ("admin", "DELETE", key_of("node-a"), {}, "node-a"),
}


def arranged(served) -> None:
    """`run-1` assigned to `node-a`, under ``auth: token``."""
    in_the_loop(served)
    served.controller.auth = "none"
    served.controller.node_auth = "none"
    served.register()
    served.assign()
    served.controller.auth = "token"


@pytest.mark.parametrize("action", list(ROUTES))
async def test_a_weaker_role_is_refused_and_changes_nothing_but_the_audit_log(world, action: str) -> None:  # noqa: F811
    needed, method, path, body, target = ROUTES[action]
    arranged(world)
    weak = [token(world, "viewer")] + ([token(world, "operator")] if needed == "admin" else [])
    strong = token(world, needed)
    async with listening(world) as port:
        for presented in weak:
            before, rows = state(world), audited(world)
            refused = await post(port, path, body, method=method, bearer=presented, ident="k-1")
            assert refused == refusal("not_allowed", 403)
            assert state(world) == before
            assert rows_by(world, "api", rows) == [
                (presented.split("_")[3], action, target, "k-1", "refused", "not_allowed", None, None)
            ]
        # the role that has it gets past the policy: `resume` as far as the run, which runs still
        status, said = await post(port, path, body, method=method, bearer=strong)
        assert (status, said.get("reason")) == ((409, "not_settled") if action == "resume" else (200, None))


@pytest.mark.parametrize("body", [b"not json", b"[1]", b""], ids=["no-codec", "no-object", "empty"])
async def test_a_refusal_before_the_shape_has_its_row_whatever_the_body_is(world, body: bytes) -> None:  # noqa: F811
    viewer = token(world, "viewer")
    async with listening(world) as port:
        for path, action in ((RUNS, "submit"), (ENROLMENT, "enrolment_token"), (f"{RUNS}/run-1/commands/note", "note")):
            rows = audited(world)
            assert await post(port, path, body, bearer=viewer) == refusal("not_allowed", 403)
            [row] = rows_by(world, "api", rows)
            assert (row[1], row[4], row[5]) == (action, "refused", "not_allowed")
        rows = audited(world)
        big = b'{"run":"' + b"x" * 5000 + b'"}'
        assert await post(port, RUNS, big, bearer=viewer) == refusal("not_allowed", 403)
        assert [row[2] for row in rows_by(world, "api", rows)] == [None]  # over the cap, nothing of it is read


# -- the shape, as the socket's ---------------------------------------------------------------------------

PAYLOAD: dict = {"run": "run-9", "payload": {}}
AS_THE_SOCKET = {
    "bad_run": ("submit", {"run": "../x", "payload": {}}),
    "payload_no_object": ("submit", PAYLOAD | {"payload": 1}),
    "no_payload": ("submit", {"run": "run-9"}),
    "extra_member": ("submit", PAYLOAD | {"extra": 1}),
    "empty_node": ("submit", PAYLOAD | {"node": ""}),
    "long_node": ("submit", PAYLOAD | {"node": "n" * 256}),
    "run_owned": ("submit", {"run": "run-1", "payload": {}}),
    "not_settled": ("resume", {"run": "run-1"}),
    "resume_payload_no_object": ("resume", {"run": "run-1", "payload": []}),
    "resume_absent_run": ("resume", {"run": "run-7"}),
}


@pytest.mark.parametrize("case", [*AS_THE_SOCKET, "stopped", "held", "no_id"])
async def test_submit_and_resume_are_refused_as_the_socket_refuses_them(world, case: str) -> None:  # noqa: F811
    arranged(world)
    world.controller.auth = "none"
    verb, args = AS_THE_SOCKET.get(case, ("submit", PAYLOAD))
    if case == "held":
        world.hold("run-9")
    elif case == "stopped":
        world.stop()
    ident = None if case == "no_id" else "k-1"
    path, body = of_the_line(verb, args)
    before, rows = state(world), audited(world)
    said = await socket_says(world, verb, ident, args)
    assert said["ok"] is False
    async with listening(world) as port:
        assert await post(port, path, body, ident=ident) == answered_as(said)
    assert state(world) == before
    [by_socket], [by_api] = rows_by(world, "socket", rows), rows_by(world, "api", rows)
    assert by_api == by_socket


async def test_the_path_s_members_and_two_ids_are_bad_requests(world) -> None:  # noqa: F811
    arranged(world)
    world.controller.auth = "none"
    before = state(world)
    bad = refusal("bad_request", 400)
    async with listening(world) as port:
        assert await post(port, f"{RUNS}/run-1/resume", {"run": "run-1"}) == bad
        assert await post(port, f"{RUNS}/run-1/abort", {"run": "run-1"}) == bad
        assert await post(port, f"{RUNS}/run-1/commands/note", {"kind": "note", "arguments": {}}) == bad
        assert await post(port, RUNS, PAYLOAD, ident="") != bad
        two = (JSON, "Idempotency-Key: a", "Idempotency-Key: b")
        data = codec.canonical_dumps({"run": "run-8", "payload": {}})
        assert await ask(port, RUNS, method="POST", headers=two, body=data) == bad
        assert await post(port, RUNS, {"run": "run-8", "payload": {}}, ident="   ") == refusal("bad_request", 400)
    # the two that were taken: the runs run-9 and no other
    assert [name for name, rows in state(world).items() if rows != before[name] and name != "sqlite_sequence"] == [
        "jobs", "queue", "request_bindings"
    ]


# -- (3): abort and commands -------------------------------------------------------------------------------

# case -> the refusal of an operator's `abort` and `command` in it; the other cases are accepted
REFUSALS = {
    "conflicting_command": ("command_id_reused", 409),
    "conflicting_write": ("command_id_reused", 409),
    "malformed": ("bad_request", 400),
    "no_id": ("request_id_required", 400),
    "absent_run": ("run_not_found", 404),
    "stopped": ("stopped", 503),
    "held": ("held", 409),
}
CASES = ["new", "repeated", *REFUSALS]


@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("name", list(FAMILY))
async def test_under_token_auth_an_operator_s_abort_and_command_are_answered(
    world, monkeypatch, name: str, case: str  # noqa: F811
) -> None:
    in_the_loop(world)
    link = running(world)
    verb, args = FAMILY[name]
    action = "abort" if verb == "abort" else args["kind"]
    ident: str | None = None if case == "no_id" else "c-1"
    operator = token(world, "operator")

    async def none_yet(controller, ledger, command, principal):
        return ledger.read(lambda view: commands._answer(view, command))

    monkeypatch.setattr(commands, "answered", none_yet)

    async def by_socket(verb: str, args: dict) -> dict:
        return await world.admin.handle(wire.encode_line(verb, args, token=operator, request_id=ident))

    if case == "conflicting_command":
        assert (await by_socket("command", FAMILY["note"][1] | {"arguments": {"t": 1}}))["ok"]
    elif case == "conflicting_write":
        assert (await by_socket("submit", {"run": "run-2", "payload": {}}))["ok"]
    elif case == "malformed":
        args = args | ({"extra": 1} if verb == "abort" else {"arguments": "text"})
    elif case == "absent_run":
        args = args | {"run": "run-7"}
    elif case == "stopped":
        world.stop()
    elif case == "held":
        world.hold("run-1")
    while not link.outbox.empty():
        link.outbox.get_nowait()
    before, rows = state(world), audited(world)
    path, body = of_the_line(verb, args)

    times = 2 if case == "repeated" else 1
    refused = case in REFUSALS
    async with listening(world) as port:
        for _ in range(times):
            answer = await post(port, path, body, bearer=operator, ident=ident)
            if refused:
                assert answer == refusal(*REFUSALS[case])
            else:
                assert answer == (202, {"id": "c-1", "state": "pending"})

    given = None if verb == "abort" else codec.canonical_dumps(args["arguments"])
    digest = (NO_ARGUMENTS, 2) if given is None else (audit.digest(given), len(given))
    who = (operator.split("_")[3], action, args["run"], ident)
    if refused:
        assert rows_by(world, "api", rows) == [(*who, "refused", REFUSALS[case][0], *digest)]
        assert state(world) == before and link.outbox.empty()
    else:
        assert rows_by(world, "api", rows) == [
            (*who, "accepted", None, *digest), (*who, "replayed", None, *digest)
        ][:times]
        assert world.rows("SELECT command_id, principal FROM command_bindings") == [("c-1", who[0])]
        assert not link.outbox.empty()


@pytest.mark.parametrize("name", list(FAMILY))
async def test_a_bad_credential_and_a_weak_role_are_refused_an_abort_and_a_command(
    world, name: str  # noqa: F811
) -> None:
    in_the_loop(world)
    link = running(world)
    verb, args = FAMILY[name]
    path, body = of_the_line(verb, args)
    viewer, operator = token(world, "viewer"), token(world, "operator")
    while not link.outbox.empty():
        link.outbox.get_nowait()
    async with listening(world) as port:
        assert await post(port, path, body) == refusal("credential_required", 401)
        assert await post(port, path, body, bearer=operator[:-4] + "0000") == refusal("invalid", 401)
        assert await post(port, path, body, bearer=viewer) == refusal("not_allowed", 403)
    assert world.rows("SELECT * FROM command_bindings") == [] and link.outbox.empty()


# what is no command kind -> its refusal
NO_KINDS = {
    "": "bad_request",
    "abort": "bad_request",
    **dict.fromkeys(
        ("shout", "NOTE", "note/", "/note", "a/b", "note/abort", "note\n", "no\nte", " ", "n\u00f6te", "?"),
        "unknown_command_kind",
    ),
}


@pytest.mark.parametrize("auth", ["token", "none"])
async def test_a_kind_that_is_none_is_refused_by_the_policy_as_on_the_socket(world, auth: str) -> None:  # noqa: F811
    in_the_loop(world)
    link = running(world)
    world.controller.auth = auth
    operator = token(world, "operator") if auth == "token" else None
    while not link.outbox.empty():
        link.outbox.get_nowait()
    before = state(world)
    async with listening(world) as port:
        for kind, reason in NO_KINDS.items():
            path = f"{RUNS}/run-1/commands/{quote(kind, safe='')}"
            args = {"run": "run-1", "kind": kind, "arguments": {}}
            if operator is not None:  # the credential is judged first
                assert await post(port, path, {"arguments": {}}) == refusal("credential_required", 401), kind
            rows = audited(world)
            said = await world.admin.handle(wire.encode_line("command", args, token=operator, request_id="c-1"))
            answer = await post(port, path, {"arguments": {}}, bearer=operator, ident="c-1")
            assert answer == refusal(reason, 400) == answered_as(said), kind
            [by_socket], [by_api] = rows_by(world, "socket", rows), rows_by(world, "api", rows)
            assert by_api == by_socket, kind
            assert (by_api[1], by_api[2], by_api[4], by_api[5]) == (None, "run-1", "refused", reason), kind
    assert state(world) == before and link.outbox.empty()


LOCAL_CASES = [
    "new", "repeated", "answered", "conflicting_command", "conflicting_write", "malformed", "no_id", "absent_run",
    "stopped", "held", "not_assigned", "offline",
]


@pytest.mark.parametrize("case", LOCAL_CASES)
@pytest.mark.parametrize("name", list(FAMILY))
async def test_under_auth_none_an_abort_and_a_command_answer_as_the_socket_does(
    world, monkeypatch, name: str, case: str  # noqa: F811
) -> None:
    in_the_loop(world)
    link = running(world)
    world.controller.auth = "none"
    verb, args = FAMILY[name]

    async def none_yet(controller, ledger, command, principal):
        return ledger.read(lambda view: commands._answer(view, command))

    monkeypatch.setattr(commands, "answered", none_yet)
    ident: str | None = None if case == "no_id" else "c-1"
    if case in ("repeated", "answered"):
        assert (await socket_says(world, verb, ident, args))["ok"]
        if case == "answered":
            record = codec.canonical_dumps({"answer": "ok", "result": {"seen": 1}}).decode()
            world.write(*((write.sql, write.params) for write in audit.answer_writes("c-1", record)))
    elif case == "conflicting_command":
        assert (await socket_says(world, "command", ident, FAMILY["note"][1] | {"arguments": {"t": 1}}))["ok"]
    elif case == "conflicting_write":
        assert (await socket_says(world, "submit", ident, {"run": "run-2", "payload": {}}))["ok"]
    elif case == "malformed":
        args = args | ({"extra": 1} if verb == "abort" else {"arguments": "text"})
    elif case == "absent_run":
        args = args | {"run": "run-7"}
    elif case == "stopped":
        world.stop()
    elif case == "held":
        world.hold("run-1")
    elif case == "not_assigned":
        queued = {"run": "run-2", "payload": {}, "node": "node-z"}  # for a node that is not there
        assert (await socket_says(world, "submit", "s-1", queued))["ok"]
        args = args | {"run": "run-2"}
    elif case == "offline":
        del world.controller.links["inst-a"]

    path, body = of_the_line(verb, args)
    async with listening(world) as port:
        by_api = await post(port, path, body, ident=ident)
        by_socket = await socket_says(world, verb, ident, args)
    assert by_api == answered_as(by_socket)
    accepted = case in ("new", "repeated", "answered")
    assert by_socket["ok"] is accepted, by_socket
    if case == "new":
        assert by_api == (202, {"id": "c-1", "state": "pending"}) and not link.outbox.empty()
        assert world.rows("SELECT command_id, principal FROM command_bindings") == [("c-1", "local")]
    if case == "answered":
        assert by_api == (200, {"id": "c-1", "state": "answered", "answer": "ok", "result": {"seen": 1}})


# -- the node routes ---------------------------------------------------------------------------------------


async def test_the_node_routes_refuse_as_their_transitions_do(world) -> None:  # noqa: F811
    admin_token = token(world)
    async with listening(world) as port:
        for body in ({}, {"node": ""}, {"node": "node-a", "expires_hours": 0}, {"node": "node-a", "extra": 1},
                     {"node": "node-a", "expires_hours": 721}):
            assert await post(port, ENROLMENT, body, bearer=admin_token) == refusal("bad_request", 400), body
        assert await post(port, key_of("node-z"), b"", method="DELETE", bearer=admin_token) == refusal(
            "node_not_found", 404
        )
        world.stop()
        assert await post(port, ENROLMENT, {"node": "node-a"}, bearer=admin_token) == refusal("stopped", 503)
    assert world.rows("SELECT COUNT(*) FROM enrolment_tokens") == [(0,)]


@pytest.mark.parametrize("name", ["rack/1", "rack\n1"], ids=["slash", "line-break"])
async def test_a_node_of_any_name_is_revoked_over_the_api(world, name: str) -> None:  # noqa: F811
    world.controller.node_auth = "none"
    admin_token = token(world)
    world.controller.auth = "none"
    assert (await socket_says(world, "register", "r-1", {"node": name, "identity": "inst-r"}))["ok"]
    world.controller.auth = "token"
    world.controller.links["inst-r"] = NodeLink(1, True, attempt=1, installation="inst-r", node=name)
    async with listening(world) as port:
        answer = await post(port, key_of(quote(name, safe="")), b"", method="DELETE", bearer=admin_token)
    assert answer == (200, {"node": name})
    assert world.rows("SELECT name, revoked_generation IS NOT NULL FROM nodes") == [(name, 1)]
    assert "inst-r" not in world.controller.links
