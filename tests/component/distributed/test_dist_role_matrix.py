"""The role matrix (PRD G.4): every action of the policy table, crossed with every credential, on every
interface and route that offers it.

`ROWS` has one row for each action; an action without one fails. A cell is one request of one credential
over the real admin interface or the real API listener, on a catalogue of its own where the request
writes. The worker's link is watched: a frame put on it, or a call opened on it, is seen. What a cell
expects comes from B.1's table as `test_dist_policy.B1` writes it, not from the code's own.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist import admin
from ralphd.dist.controller import api, audit, commands, policy, tokens
from ralphd.dist.controller.controller import NodeLink
from ralphd.dist.protocol import codec
from ralphd.dist.protocol import line as wire
from tests.component.distributed import test_dist_api_gate as gate
from tests.component.distributed.test_dist_admin import Served
from tests.component.distributed.test_dist_api_reads import at_once
from tests.component.distributed.test_dist_authority import foreign
from tests.component.distributed.test_dist_policy import B1, RANK
from tests.event_wait import wait_bound

pytestmark = pytest.mark.component

NEEDED: dict[str, str | None] = {action: role for role, listed in B1.items() for action in listed.split()}
# the credentials G.4 lists, then the two narrowed to one action and to all but one
G4 = ("none", "malformed", "expired", "revoked", "foreign", "viewer", "operator", "admin", "narrowed", "local")
SINGLE = ("alone", "lacking")
CREDENTIALS = (*G4, *SINGLE)
NARROWED = frozenset({"runs", "events", "submit", "note", "token_create"})
TWO_DAYS = 2 * 24 * 60 * 60


@dataclass(frozen=True)
class Row:
    """How one action is asked: by each line of the socket (verb and arguments), by each route of the
    API (and the body of a write), and what shows that the ledger did it."""

    lines: tuple[tuple[str, dict], ...] = ()
    routes: dict[str, dict | None] = field(default_factory=dict)
    # a query of the catalogue and what it answers once the write is done; `{victim}` is a token's id
    effect: tuple[str, list] | None = None


def _read(verb: str, *templates: str, **arguments: Any) -> Row:
    return Row(((verb, arguments),) if verb else (), {f"GET {template}": None for template in templates})


def _history(*tails: str) -> Row:
    return _read("", *(f"/api/v1/runs/{{id}}/{tail}" for tail in tails))


def _command(kind: str) -> Row:
    return Row(
        (("command", {"run": "run-1", "kind": kind, "arguments": {}}),),
        {f"POST /api/v1/runs/{{id}}/commands/{kind}": {"arguments": {}}},
        ("SELECT kind FROM command_bindings", [(kind,)]),
    )


ROWS: dict[str, Row] = {
    "healthz": _read("", "/healthz"),
    "meta": _read("", "/api/v1/meta"),
    "whoami": _read("", "/api/v1/whoami"),
    "runs": _read("runs", "/api/v1/runs", "/api/v1/runs/{id}"),
    "jobs": _read("jobs", "/api/v1/jobs"),
    "assignments": _read("assignments", "/api/v1/assignments"),
    "events": Row(
        (("events", {"run": "run-1"}),),
        {"GET /api/v1/events": None, "GET /api/v1/runs/{id}/events/stream": None},
    ),
    "commands": _read("commands", "/api/v1/commands", run="run-1"),
    "nodes": _read("nodes", "/api/v1/nodes"),
    "catalogue": _read("catalogue", "/api/v1/catalogue"),
    "history": _history(
        "status", "tasks", "documents", "documents/{name:any}", "iterations", "cost", "artifacts",
        "artifacts/{name:any}",
    ),
    "logs": _history("logs", "logs/stream"),
    "submit": Row(
        (("submit", {"run": "run-9", "payload": {}}),),
        {"POST /api/v1/runs": {"run": "run-9", "payload": {}}},
        ("SELECT run_id FROM jobs WHERE run_id = 'run-9'", [("run-9",)]),
    ),
    "resume": Row(
        (("resume", {"run": "run-2"}),),
        {"POST /api/v1/runs/{id}/resume": {}},
        ("SELECT epoch FROM assignments WHERE run_id = 'run-2' ORDER BY epoch", [(1,), (2,)]),
    ),
    "abort": Row(
        (("abort", {"run": "run-1"}),),
        {"POST /api/v1/runs/{id}/abort": {}},
        ("SELECT kind FROM command_bindings", [("abort",)]),
    ),
    **{kind: _command(kind) for kind in ("note", "release", "steer", "budget", "answer", "rule", "amend")},
    "register": Row(
        (("register", {"node": "node-b", "identity": "inst-b"}),),
        effect=("SELECT name FROM nodes WHERE name = 'node-b'", [("node-b",)]),
    ),
    "backup": Row(
        (("backup", {"path": "{directory}/copy.db"}),),
        effect=("SELECT action FROM request_bindings WHERE state = 'final' AND action = 'backup'", [("backup",)]),
    ),
    "token_create": Row(
        routes={"POST /api/v1/tokens": {"name": "made", "role": "admin", "actions": ["token_create"]}},
        effect=("SELECT name FROM api_tokens WHERE name = 'made'", [("made",)]),
    ),
    "token_list": _read("", "/api/v1/tokens"),
    "token_revoke": Row(
        routes={"DELETE /api/v1/tokens/{id}": {}},
        effect=("SELECT token_id FROM api_tokens WHERE revoked_at IS NOT NULL AND token_id = '{victim}'", []),
    ),
    "enrolment_token": Row(
        routes={"POST /api/v1/nodes/enrolment-tokens": {"node": "node-c"}},
        effect=("SELECT node FROM enrolment_tokens WHERE state = 'open'", [("node-c",)]),
    ),
    "node_revoke": Row(
        routes={"DELETE /api/v1/nodes/{name:any}/key": {}},
        effect=("SELECT name FROM nodes WHERE revoked_generation IS NOT NULL", [("node-a",)]),
    ),
    "audit": _read("", "/api/v1/audit"),
    # reserved (B.1): no verb, kind or route
    "delete": Row(),
}


def row_of(action: str) -> Row:
    """The row of `action`, whose lines and routes are all that the live tables offer of it."""
    assert action in ROWS, f"the action {action!r} has no row in the matrix"
    row = ROWS[action]
    verbs = {verb for verb, of in policy.VERB_ACTIONS.items() if of == action}
    verbs |= {"command"} if action in policy.KINDS else set()
    assert {verb for verb, _ in row.lines} == verbs, f"the socket's lines of {action}"
    routes = {route for route, of in api.dispatched().items() if of == action}
    assert set(row.routes) == routes, f"the routes of {action}"
    return row


# ---- the world --------------------------------------------------------------------------------------


class Watched:
    """The run service of a link: what would be opened on the worker is noted, and answered ``busy``."""

    def __init__(self) -> None:
        self.opened: list[str] = []

    def open(self, operation: str, arguments: dict) -> Any:
        self.opened.append(operation)
        raise admin.Refused("busy")

    def lose(self) -> None:
        """The link ends, as at a node's revocation."""


class World(Served):
    """`run-1` live and `run-2` failed on `node-a`, whose link is watched; the tokens of each
    credential, and one more to revoke."""

    def raw(self, line: bytes | str) -> dict:
        return at_once(self, line)  # the cells run in a loop

    def __init__(self, directory: Path, action: str) -> None:
        directory.mkdir()
        super().__init__(directory)
        self.register()
        self.assign()
        self.assign("run-2")
        [(assignment,)] = self.rows("SELECT assignment_id FROM assignments WHERE run_id = 'run-2'")
        ended = {"assignment": assignment, "epoch": 1, "outcome": "failed", "evidence": "child", "final": 0}
        self.write((
            "INSERT INTO verdicts (run_id, epoch, assignment_id, outcome, tuple_json, final_position, committed_generation) VALUES ('run-2', 1, ?, 'failed', ?, 0, (SELECT generation + 1 FROM catalogue_meta))",
            (assignment, codec.canonical_dumps(ended).decode()),
        ))
        self.controller.links["inst-a"] = self.link = NodeLink(1, True, attempt=1, installation="inst-a", node="node-a")
        self.link.service = self.watched = Watched()
        self.controller.auth = "token"
        self.presented = self._credentials(action)
        self.victim = gate.token(self, "viewer").split("_")[3]

    def _credentials(self, action: str) -> dict[str, str | None]:
        expired = gate.token(self)
        self.controller.clock.advance(TWO_DAYS)
        revoked = gate.token(self)
        gate.revoke(self, revoked)
        every = sorted(policy.grants("admin"))
        found = {
            "none": None, "local": None, "malformed": "not-a-token", "expired": expired, "revoked": revoked,
            "foreign": foreign(self), "viewer": gate.token(self, "viewer"), "operator": gate.token(self, "operator"),
            "admin": gate.token(self), "narrowed": gate.token(self, actions=sorted(NARROWED)),
        }
        if NEEDED[action] is not None and action not in policy.RESERVED:
            found["alone"] = gate.token(self, NEEDED[action], actions=[action])
            found["lacking"] = gate.token(self, actions=[one for one in every if one != action])
        else:  # no token names it: narrowed to something else, it still has it
            found["alone"] = found["lacking"] = gate.token(self, "viewer", actions=["whoami"])
        return found

    def principal(self, credential: str) -> str:
        return "local" if credential == "local" else self.presented[credential].split("_")[3]

    def unchanged_tables(self) -> dict[str, list]:
        """Every table of the schema, of which a refusal may change the audit log, the generation and,
        with its entry in the journal, the place the catalogue is at alone."""
        found = {}
        for (name,) in self.rows("SELECT name FROM sqlite_master WHERE type = 'table'"):
            columns = "*"
            where = ""
            if name == "audit_log":
                continue
            if name == "catalogue_meta":
                # the ledger's own connection takes no PRAGMA
                with contextlib.closing(sqlite3.connect(self.path)) as other:
                    info = other.execute("PRAGMA table_info(catalogue_meta)").fetchall()
                columns = ", ".join(column for _, column, *_ in info if column not in ("generation", "position", "digest"))
            if name == "sqlite_sequence":
                where = " WHERE name != 'audit_log'"
            found[name] = self.rows(f"SELECT {columns} FROM {name}{where}")
        return found

    def audit_count(self) -> int:
        return len(self.rows("SELECT number FROM audit_log"))

    def frames(self) -> list:
        """What was put on the worker's link."""
        return [*self.watched.opened, *self.link.unacked, *(["a frame"] if not self.link.outbox.empty() else [])]


# ---- one cell ---------------------------------------------------------------------------------------


def expected(action: str, credential: str, interface: str) -> tuple[str, int] | None:
    """The refusal of the cell, by credential or policy; ``None`` where it is accepted."""
    needed = NEEDED[action]
    if credential == "malformed":
        # B.3: on the API another scheme than Bearer; a socket's line has no scheme, only a token
        return ("bad_credential_shape", 400) if interface == "api" else ("invalid", 401)
    if credential in ("expired", "revoked"):
        return credential, 401
    if credential == "foreign":
        return "wrong_controller", 401
    if needed is None:
        return None
    if credential == "none":
        return "credential_required", 401
    if credential == "narrowed":
        allowed = action in NARROWED
    elif credential in SINGLE:
        allowed = credential == "alone"
    else:
        allowed = RANK.index("admin" if credential == "local" else credential) >= RANK.index(needed)
    return None if allowed else ("not_allowed", 403)


_serial = itertools.count(1)


async def by_socket(world: World, credential: str, verb: str, arguments: dict) -> tuple[int, Any]:
    arguments = {
        name: value.format(directory=world.directory) if name == "path" else value for name, value in arguments.items()
    }
    ident = f"cell-{next(_serial)}" if verb in wire.WRITE_VERBS else None
    reply = await world.admin.handle(
        wire.encode_line(verb, arguments, token=world.presented[credential], request_id=ident)
    )
    return (200, reply) if reply["ok"] else (reply["status"], reply)


async def by_api(world: World, port: int, credential: str, route: str, body: dict | None) -> tuple[int, Any]:
    method, template = route.split(" ", 1)
    identity = world.victim if "/tokens/" in template else "run-1"
    if template.endswith("/resume"):
        identity = "run-2"
    path = template.replace("{id}", identity).replace("{name:any}", "node-a" if "/nodes/" in template else "report.txt")
    headers: tuple[str, ...] = ()
    if method != "GET":
        headers = ("Content-Type: application/json", f"Idempotency-Key: cell-{next(_serial)}")
    presented = world.presented[credential]
    if credential == "malformed":
        headers, presented = (*headers, "Authorization: Basic dXNlcjpw"), None
    if template in ("/api/v1/events", "/api/v1/commands"):  # listings of one run
        path += "?run=run-1"
    data = codec.canonical_dumps(body) if body else b""
    if not template.endswith("/stream"):
        return await gate.ask(port, path, method=method, bearer=presented, headers=headers, body=data)
    # a stream that is accepted does not end: its status is all that is read
    lines = [f"GET {path} HTTP/1.1", "Host: 127.0.0.1", "Connection: close", *headers]
    lines += [] if presented is None else [f"Authorization: Bearer {presented}"]
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), wait_bound())
        status = int(head.split()[1])
        if status == 200:
            return status, None
        return status, codec.decode(await asyncio.wait_for(reader.read(), wait_bound()))
    finally:
        writer.close()


def refused_as(answer: tuple[int, Any]) -> tuple[str, int] | None:
    status, said = answer
    return None if said is None or said.get("ok") is not False else (said["reason"], status)


class Matrix:
    """The cells of one action. Refused cells and reads share one catalogue, which stays as it was; an
    accepted write has a new one."""

    def __init__(self, directory: Path, action: str) -> None:
        self.directory, self.action = directory, action
        self.row = row_of(action)
        self.made: list[World] = []

    def world(self) -> World:
        world = World(self.directory / str(len(self.made)), self.action)
        self.made.append(world)
        return world

    async def run(self) -> None:
        cells = [("socket", verb, arguments) for verb, arguments in self.row.lines]
        cells += [("api", route, body) for route, body in self.row.routes.items()]
        shared = self.world()
        for interface, asked, given in cells:
            for credential in CREDENTIALS:
                accepted = expected(self.action, credential, interface) is None
                written = accepted and self.row.effect is not None
                world = self.world() if written else shared
                await self.cell(world, interface, asked, given, credential)

    async def cell(
        self, world: World, interface: str, asked: str, given: dict | None, credential: str
    ) -> None:
        cell = f"{self.action}: {credential} by {interface} {asked}"
        refusal = expected(self.action, credential, interface)
        if interface == "socket" and credential == "malformed":
            assert tokens.named(world.presented[credential]) is None
        world.controller.auth = "none" if credential == "local" else "token"
        before, rows, frames = world.unchanged_tables(), world.audit_count(), world.frames()
        if interface == "socket":
            answer = await by_socket(world, credential, asked, given)
        else:
            async with gate.listening(world, max_body=4096) as port:
                answer = await by_api(world, port, credential, asked, given)
        world.controller.refusals.write_counts(world.ledger)

        if refusal is not None:
            assert refused_as(answer) == refusal, cell
            assert world.unchanged_tables() == before, cell
            assert world.frames() == frames, cell
            assert world.audit_count() > rows, cell
        elif self.row.effect is not None:
            self.performed(world, interface, credential, answer, rows, cell)
        else:
            status = refused_as(answer)
            if self.action in ("history", "logs"):
                # the worker is asked, and the watching link says `busy`; a log stream opens later
                assert status in (None, ("busy", 503)), cell
                assert world.watched.opened or asked.endswith("/stream"), cell
                world.watched.opened.clear()
            else:
                assert (status, answer[0]) == (None, 200), cell

    def performed(
        self, world: World, interface: str, credential: str, answer: tuple[int, Any], rows: int, cell: str
    ) -> None:
        """The write is done, and every audit row of it names the action the ledger performed."""
        status = 202 if interface == "api" and self.action in ("abort", *policy.KINDS) else 200
        assert (refused_as(answer), answer[0]) == (None, status), (cell, answer)
        query, answered = self.row.effect
        if self.action == "token_revoke":
            answered = [(world.victim,)]
        assert world.rows(query.format(victim=world.victim)) == answered, cell
        made = world.rows(
            f"SELECT principal, interface, action, outcome FROM audit_log WHERE number > {rows} ORDER BY number"
        )
        outcomes = ["started", "succeeded"] if self.action == "backup" else ["accepted"]
        who = world.principal(credential)
        assert made == [(who, interface, self.action, outcome) for outcome in outcomes], cell
        # the action the ledger bound the request id to is the one the rows name
        bound = world.rows("SELECT action FROM request_bindings WHERE request_id LIKE 'cell-%'")
        assert bound == [(self.action,)], cell
        if self.action in ("abort", *policy.KINDS):
            assert world.frames(), cell  # the watched link sees the frame of what is accepted

    def close(self) -> None:
        for world in self.made:
            world.conn.close()


@pytest.fixture
def unanswered(monkeypatch) -> None:
    """An accepted `abort` or command is answered at once: no worker is there to answer it."""

    async def none_yet(*_: object) -> None:
        return None

    monkeypatch.setattr(commands, "answered", none_yet)


# ---- the matrix -------------------------------------------------------------------------------------


@pytest.mark.parametrize("action", sorted(policy.ACTIONS))
async def test_every_credential_on_every_interface_that_offers_the_action(
    tmp_path, unanswered, action: str
) -> None:
    matrix = Matrix(tmp_path, action)
    try:
        await matrix.run()
    finally:
        matrix.close()


def test_the_rows_are_the_policy_table_s_actions_and_the_credentials_are_g4_s() -> None:
    assert set(ROWS) == set(policy.ACTIONS) == set(NEEDED)
    assert len(set(G4)) == 10
    for action in policy.ACTIONS:
        row_of(action)


async def test_an_action_without_a_row_fails_the_matrix(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(policy, "ACTIONS", {**policy.ACTIONS, "purge": "admin"})
    with pytest.raises(AssertionError, match="'purge' has no row"):
        await test_every_credential_on_every_interface_that_offers_the_action(tmp_path, None, "purge")


@pytest.mark.parametrize("plant", [
    lambda monkeypatch: monkeypatch.setitem(policy.VERB_ACTIONS, "list-runs", "runs"),
    lambda monkeypatch: monkeypatch.setattr(api, "dispatched", lambda real=api.dispatched: {
        **real(), "GET /api/v1/planted": "runs",
    }),
], ids=["a-verb", "a-route"])
def test_a_verb_or_route_that_a_row_does_not_ask_fails_the_matrix(monkeypatch, plant: Callable) -> None:
    plant(monkeypatch)
    with pytest.raises(AssertionError, match="of runs"):
        row_of("runs")


@pytest.mark.parametrize("action", sorted(action for action, role in NEEDED.items() if role is None))
def test_an_action_that_needs_no_role_is_in_no_token_s_list(tmp_path, action: str) -> None:
    """So no token is narrowed to it alone or lacks only it: what needs no role, everyone may do."""
    world = Served(tmp_path)
    try:
        with pytest.raises(admin.Refused, match="bad_request"):
            gate.token(world, "admin", actions=[action])
    finally:
        world.conn.close()
    assert policy.allowed(audit.Principal("t", "t", "viewer", frozenset()), action)
