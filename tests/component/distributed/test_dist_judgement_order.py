"""The order of judgement on both authenticated interfaces, pair by pair (PRD B.2).

`ROWS` has one row for each pair of neighbouring steps of B.2: a fault that earns the refusal of each.
The request is sent with `auth: token` over the real admin socket or the real API listener, with each
fault alone and then with both, and the earlier step's status and reason must answer. `STEPS` is B.2's
table, written apart from the controller: `REQUIRED` names the pairs, and one without a row is reported.
"""

from __future__ import annotations

import asyncio
import functools
import itertools
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import admin_server, api
from ralphd.dist.protocol import codec
from ralphd.dist.protocol import line as wire
from tests.component.distributed import test_dist_api_gate as gate
from tests.component.distributed.test_dist_admin import Served, short  # noqa: F401 - fixture
from tests.component.distributed.test_dist_api_reads import at_once
from tests.event_wait import wait_bound

pytestmark = pytest.mark.component

READ, RUN, ADMIN = "read", "run", "admin"
# B.2's table of steps: whether each applies to reads, to run writes and to admin writes (False: a dash)
STEPS = {
    1: (True, True, True),  # the credential
    2: (True, True, True),  # the policy
    3: (True, True, True),  # the shape
    4: (True, True, True),  # the credential again
    5: (False, True, True),  # the request id
    6: (True, True, True),  # the target exists
    7: (False, True, True),  # the stop, then the hold
    8: (True, True, True),  # the action's own rules
}
CLASSES = (READ, RUN, ADMIN)
# each action's class and the steps of its class it does not have: no target that must exist (6), a
# write that B.7 lets through the stop and has no hold (7), no rule of its own (8)
ACTIONS: dict[str, tuple[str, frozenset[int]]] = {
    "events": (READ, frozenset({6})),  # a listing
    "runs": (READ, frozenset()),  # `GET /runs/{id}`
    "command": (RUN, frozenset()),
    "resume": (RUN, frozenset()),
    "abort": (RUN, frozenset()),
    "submit": (RUN, frozenset({6})),
    "token_revoke": (ADMIN, frozenset({7, 8})),
    "node_revoke": (ADMIN, frozenset({7, 8})),
    "token_create": (ADMIN, frozenset({6, 7})),
    "enrolment_token": (ADMIN, frozenset({6})),
    "register": (ADMIN, frozenset({6})),
    "backup": (ADMIN, frozenset({6, 7})),
}
STOP_HOLD = "7-stop-hold"  # within step 7 the stop is judged first


def neighbours(action: str) -> list[str]:
    """The pairs of neighbouring steps that `action` has."""
    kind, without = ACTIONS[action]
    steps = [step for step, applies in STEPS.items() if applies[CLASSES.index(kind)] and step not in without]
    return [f"{first}-{second}" for first, second in itertools.pairwise(steps)]


BOTH = ("api", "socket")
_REQUIRED: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = [
    ("events", BOTH, ("1-2", "2-3", "3-4")),
    ("runs", ("api",), ("4-6",)),  # the socket's reads are listings, which never meet step 6
    ("command", BOTH, ("1-2", "2-3", "3-4", "4-5", "5-6", "6-7", STOP_HOLD, "7-8")),
    ("resume", BOTH, ("5-6", "6-7", "7-8")),
    ("abort", BOTH, ("5-6", "6-7", "7-8")),
    ("submit", BOTH, ("5-7", "7-8")),
    ("token_revoke", ("api",), ("1-2", "2-3", "3-4", "4-5", "5-6")),
    ("node_revoke", ("api",), ("5-6",)),
    ("token_create", ("api",), ("5-8",)),
    ("enrolment_token", ("api",), ("5-7", "7-8")),
    ("register", ("socket",), ("1-2", "2-3", "3-4", "4-5", "5-7", "7-8")),
    ("backup", ("socket",), ("5-8",)),
]
REQUIRED = [
    f"{action}-{interface}-{pair}"
    for action, interfaces, pairs in _REQUIRED for interface in interfaces for pair in pairs
]


# -- the request and its faults ---------------------------------------------------------------------------


@dataclass
class Case:
    """One request, and what is done to the world around it."""

    action: str
    args: dict[str, Any]
    target: str = ""  # what an admin route's path names
    ident: str = "fresh"
    role: str = "admin"
    narrowed: list[str] | None = None
    wrong_secret: bool = False
    ends_after_authentication: bool = False  # the token is revoked between steps 3 and 5
    stopped: bool = False
    held: bool = False  # the run that the request names


@dataclass(frozen=True)
class Fault:
    step: int
    status: int
    reason: str
    apply: Callable[[Case], None] = field(compare=False)


def _sets(**values: Any) -> Callable[[Case], None]:
    def apply(case: Case) -> None:
        for name, value in values.items():
            setattr(case, name, value)

    return apply


def _args(**values: Any) -> Callable[[Case], None]:
    return lambda case: case.args.update(values)


WRONG_SECRET = Fault(1, 401, "invalid", _sets(wrong_secret=True))
VIEWER = Fault(2, 403, "not_allowed", _sets(role="viewer"))
NARROWED = Fault(2, 403, "not_allowed", _sets(narrowed=["runs"]))
ENDED = Fault(4, 401, "revoked", _sets(ends_after_authentication=True))
USED_ID = Fault(5, 409, "command_id_reused", _sets(ident="used"))
UNKNOWN_RUN = Fault(6, 404, "run_not_found", _args(run="run-9"))
UNKNOWN_TOKEN = Fault(6, 404, "token_not_found", _sets(target="0" * 32))
UNKNOWN_NODE = Fault(6, 404, "node_not_found", _sets(target="node-9"))
STOPPED = Fault(7, 503, "stopped", _sets(stopped=True))
HELD = Fault(7, 409, "held", _sets(held=True))


def shape(**values: Any) -> Fault:
    return Fault(3, 400, "bad_request", _args(**values))


def own(status: int, reason: str, **values: Any) -> Fault:
    """A refusal by the action's own rules; without `values` the plain request earns it."""
    return Fault(8, status, reason, _args(**values))


UNTAKEN = shape(a="b")  # an argument that no read and no revocation takes
NOT_AN_OBJECT = shape(arguments=[1])

# run-1 is assigned and accepted on node-a, which has no link; run-q is queued, and its id is `used`
NOTE = {"run": "run-1", "kind": "note", "arguments": {}}
PLAIN: dict[str, dict[str, Any]] = {
    "events": {"run": "run-1"},
    "runs": {"run": "run-1"},
    "command": NOTE,
    "resume": {"run": "run-1"},
    "abort": {"run": "run-1"},
    "submit": {"run": "run-2", "payload": {}},
    "token_revoke": {},
    "node_revoke": {},
    "token_create": {"name": "new", "role": "viewer"},
    "enrolment_token": {"node": "node-a"},
    "register": {"node": "node-b", "identity": "inst-b"},
    "backup": {},
}

ROWS: dict[str, tuple[Fault, Fault]] = {}


def _rows(action: str, interfaces: tuple[str, ...], **pairs: tuple[Fault, Fault]) -> None:
    for interface in interfaces:
        for pair, faults in pairs.items():
            name = STOP_HOLD if pair == "stop_hold" else pair.removeprefix("s").replace("_", "-")
            ROWS[f"{action}-{interface}-{name}"] = faults


_rows(
    "events", BOTH,
    s1_2=(WRONG_SECRET, NARROWED), s2_3=(NARROWED, UNTAKEN), s3_4=(UNTAKEN, ENDED),
)
_rows("runs", ("api",), s4_6=(ENDED, UNKNOWN_RUN))
_rows(
    "command", BOTH,
    s1_2=(WRONG_SECRET, VIEWER), s2_3=(VIEWER, NOT_AN_OBJECT), s3_4=(NOT_AN_OBJECT, ENDED),
    s4_5=(ENDED, USED_ID), s5_6=(USED_ID, UNKNOWN_RUN), s6_7=(UNKNOWN_RUN, STOPPED),
    stop_hold=(STOPPED, HELD), s7_8=(HELD, own(409, "not_assigned", run="run-q")),
)
_rows(
    "resume", BOTH,
    s5_6=(USED_ID, UNKNOWN_RUN), s6_7=(UNKNOWN_RUN, STOPPED), s7_8=(HELD, own(409, "not_settled")),
)
_rows(
    "abort", BOTH,
    s5_6=(USED_ID, UNKNOWN_RUN), s6_7=(UNKNOWN_RUN, STOPPED),
    s7_8=(HELD, own(409, "abort_not_accepted", run="run-q")),
)
_rows("submit", BOTH, s5_7=(USED_ID, STOPPED), s7_8=(HELD, own(409, "run_owned", run="run-1")))
_rows(
    "token_revoke", ("api",),
    s1_2=(WRONG_SECRET, VIEWER), s2_3=(VIEWER, UNTAKEN), s3_4=(UNTAKEN, ENDED), s4_5=(ENDED, USED_ID),
    s5_6=(USED_ID, UNKNOWN_TOKEN),
)
_rows("node_revoke", ("api",), s5_6=(USED_ID, UNKNOWN_NODE))
_rows("token_create", ("api",), s5_8=(USED_ID, own(409, "token_name_taken", name="taken")))
_rows(
    "enrolment_token", ("api",),
    s5_7=(USED_ID, STOPPED), s7_8=(STOPPED, own(400, "bad_request", expires_hours=100_000)),
)
_rows(
    "register", ("socket",),
    s1_2=(WRONG_SECRET, VIEWER), s2_3=(VIEWER, shape(node="")), s3_4=(shape(node=""), ENDED),
    s4_5=(ENDED, USED_ID), s5_7=(USED_ID, STOPPED), s7_8=(STOPPED, own(409, "node_registered", node="node-a")),
)
_rows("backup", ("socket",), s5_8=(USED_ID, own(400, "backup_target", path="relative")))


# -- the two interfaces -----------------------------------------------------------------------------------


def _arranged(directory: Path, case: Case) -> tuple[Served, str]:
    """The world a case is asked in, and the token it presents."""
    directory.mkdir()
    world = Served(directory)
    world.raw = functools.partial(at_once, world)
    world.register()
    world.assign()
    assert world.ask("submit", id="used", run="run-q", payload={})["ok"]
    victim = gate.token(world, "viewer", name="taken").split("_")[3]
    if case.action == "token_revoke" and not case.target:
        case.target = victim
    elif case.action == "node_revoke" and not case.target:
        case.target = "node-a"
    elif case.action == "backup":
        case.args.setdefault("path", str(directory / "copy.db"))
    world.controller.auth = "token"
    narrowed = {} if case.narrowed is None else {"actions": case.narrowed}
    presented = gate.token(world, case.role, **narrowed)
    if case.held:
        world.hold(case.args["run"])
    if case.stopped:
        world.stop()
    return world, presented


def _ending_after(monkeypatch, world: Served, presented: str) -> None:
    """The token is revoked as soon as a request has been authenticated, on either interface."""
    on_line = admin_server.Admin._authenticate
    on_request = api.Gate._authenticate

    def line(interface, asked):
        principal = on_line(interface, asked)
        gate.revoke(world, presented)
        return principal

    def request(interface, action, asked):
        principal = on_request(interface, action, asked)
        gate.revoke(world, presented)
        return principal

    monkeypatch.setattr(admin_server.Admin, "_authenticate", line)
    monkeypatch.setattr(api.Gate, "_authenticate", request)


async def _over_the_socket(world: Served, case: Case, bearer: str) -> tuple[int, str]:
    verb = case.action
    ident = case.ident if verb in wire.WRITE_VERBS else None
    path = str(world.directory / "a.sock")
    server = await admin_server.serve(world.admin, path)
    try:
        reader, writer = await asyncio.open_unix_connection(path)
        try:
            writer.write(wire.encode_line(verb, case.args, token=bearer, request_id=ident) + b"\n")
            reply = codec.decode((await asyncio.wait_for(reader.readline(), wait_bound()))[:-1])
        finally:
            writer.close()
    finally:
        server.close()
    assert reply["ok"] is False, reply
    return reply["status"], reply["reason"]


def _request(case: Case) -> tuple[str, str, Any]:
    """The method, path and body of the route that does what `case` asks."""
    args = dict(case.args)
    if case.action == "events":
        return "GET", f"/api/v1/events?{urlencode(args)}", None
    if case.action == "runs":
        return "GET", f"/api/v1/runs/{args['run']}", None
    if case.action in ("command", "resume", "abort"):
        run = args.pop("run")
        last = f"commands/{args.pop('kind')}" if case.action == "command" else case.action
        return "POST", f"/api/v1/runs/{run}/{last}", args
    if case.action == "token_revoke":
        return "DELETE", f"/api/v1/tokens/{case.target}", args
    if case.action == "node_revoke":
        return "DELETE", f"/api/v1/nodes/{case.target}/key", args
    paths = {"submit": "runs", "token_create": "tokens", "enrolment_token": "nodes/enrolment-tokens"}
    return "POST", f"/api/v1/{paths[case.action]}", args


async def _over_the_api(world: Served, case: Case, bearer: str) -> tuple[int, str]:
    method, path, body = _request(case)
    headers = () if body is None else ("Content-Type: application/json", f"Idempotency-Key: {case.ident}")
    data = b"" if body is None else codec.canonical_dumps(body)
    async with gate.listening(world, max_body=4096) as port:
        status, said = await gate.ask(port, path, method=method, bearer=bearer, headers=headers, body=data)
    assert said.get("ok") is False and said["status"] == status, (status, said)
    return status, said["reason"]


async def judged(directory: Path, monkeypatch, name: str, faults: Iterable[Fault]) -> tuple[int, str]:
    """The status and reason that answer the request of the row `name` with `faults` in it."""
    action, interface = name.split("-")[:2]
    case = Case(action, dict(PLAIN[action]))
    for fault in faults:
        fault.apply(case)
    world, presented = _arranged(directory, case)
    bearer = f"{presented.rsplit('_', 1)[0]}_{'1' * 64}" if case.wrong_secret else presented
    try:
        with monkeypatch.context() as patch:
            if case.ends_after_authentication:
                _ending_after(patch, world, presented)
            asked = _over_the_api if interface == "api" else _over_the_socket
            return await asked(world, case, bearer)
    finally:
        world.conn.close()


@pytest.mark.parametrize("name", ROWS)
async def test_the_earlier_of_two_neighbouring_refusals_answers(short, monkeypatch, name) -> None:  # noqa: F811
    earlier, later = ROWS[name]
    assert earlier.reason != later.reason, "the row could not tell the two apart"
    for label, faults in (("first", (earlier,)), ("second", (later,)), ("both", (earlier, later))):
        expected = faults[0].status, faults[0].reason
        assert await judged(short / label[0], monkeypatch, name, faults) == expected, f"{label} of the two"


# -- every pair has a row ---------------------------------------------------------------------------------


def missing(rows: Iterable[str]) -> list[str]:
    """The required pairs that no row of `rows` is for."""
    held = set(rows)
    return [name for name in REQUIRED if name not in held]


def test_every_required_pair_has_a_row_for_the_steps_it_names() -> None:
    assert missing(ROWS) == []
    assert set(ROWS) == set(REQUIRED)
    for name, (earlier, later) in ROWS.items():
        action, _, pair = name.split("-", 2)
        steps = "7-7" if pair == STOP_HOLD else pair
        assert steps == f"{earlier.step}-{later.step}", name
        assert pair == STOP_HOLD or pair in neighbours(action), f"{name} is no pair of neighbouring steps"


@pytest.mark.parametrize("action", ["command", "register"])
def test_the_actions_judged_at_every_step_require_every_pair_of_the_table(action) -> None:
    [pairs] = [pairs for listed, _, pairs in _REQUIRED if listed == action]
    assert [pair for pair in pairs if pair != STOP_HOLD] == neighbours(action)


@pytest.mark.parametrize("name", ["command-api-7-stop-hold", "register-socket-4-5"])
def test_a_planted_removal_of_a_row_is_reported_by_its_name(name) -> None:
    assert missing(row for row in ROWS if row != name) == [name]
