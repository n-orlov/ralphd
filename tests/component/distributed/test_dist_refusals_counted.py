"""Counted refusals (PRD B.7): refused reads and failures to authenticate, on either listener.

The counting and its minute are asked of one controller on a fake clock, whose minute ends 40 seconds
after it starts; then the admin socket and a real worker listener are driven, and what was planted in
their requests is searched for in the rows and the logs.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import logging
from datetime import datetime

import pytest

from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import needs

needs.require_websockets()

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from ralphd.dist.controller import audit, commands, links, policy, refusals, start
from ralphd.dist.controller.controller import Controller
from ralphd.dist.protocol import codec, transport
from ralphd.testing.distfake import manifests, opening
from ralphd.testing.distfake.clock import FakeClock
from tests.component.distributed.test_dist_admin import refused, served, short  # noqa: F401 - fixtures
from tests.event_wait import wait_bound, wait_for_event_async
from tests.component.distributed import journalled

pytestmark = pytest.mark.component

LEFT = 40  # seconds of the fake clock's first minute
ROWS = "SELECT number, principal, peer, action, reason, count FROM audit_log ORDER BY number"
FIELDS = (
    "number", "at", "principal", "name", "role", "interface", "peer", "action", "target", "request_id", "outcome",
    "reason", "state", "kind", "arguments_sha256", "arguments_length", "count",
)
TOKEN = audit.Principal("a" * 32, "ops", "operator")

QUERY = "PLANTED-query-string"
HEADER = "PLANTED-header-value"
FREE = "PLANTED free text"
SECRET = f"rdc_t_{'0' * 32}_{'1' * 8}_{'PLANTED'.encode().hex() * 4}"
PLANTED = (QUERY, HEADER, FREE, SECRET, "PLANTED")


def _refuse(served, peer=None, *, action="runs", reason="invalid", principal=None, **request):
    asked = audit.Request(principal, "api", action, peer=peer, **request)
    served.controller.refusals.tally(served.ledger, asked, reason)


def _everything(served) -> str:
    """Every audit row and disconnect row."""
    return repr(served.rows("SELECT * FROM audit_log")) + repr(served.rows("SELECT * FROM node_disconnects"))


# --- the minute and its keys --------------------------------------------------------------------------


@pytest.mark.parametrize("keys", [1, 2, 1000, 1001])
def test_a_key_is_written_at_once_and_the_rest_of_its_minute_as_one_row(served, keys):
    # the rows are the subject, not their durability: a thousand commits need no flush to disk
    served.conn.set_authorizer(None)
    served.conn.execute("PRAGMA synchronous=OFF")
    for _ in range(3):
        for i in range(keys):
            _refuse(served, f"peer-{i}")
    kept = min(keys, refusals.MAX_KEYS)
    first = [(i + 1, None, f"peer-{i}", "runs", "invalid", 1) for i in range(kept)]
    assert served.rows(ROWS) == first
    served.controller.clock.advance(LEFT - 0.5)
    assert served.rows(ROWS) == first

    served.controller.clock.advance(0.5)
    rest = [(kept + i + 1, None, f"peer-{i}", "runs", "invalid", 2) for i in range(kept)]
    if keys > kept:  # one row for all that is past the bound
        rest.append((2 * kept + 1, None, None, None, refusals.REMAINDER, 3 * (keys - kept)))
    assert served.rows(ROWS) == first + rest
    assert served.controller.clock.next_deadline() is None

    _refuse(served, f"peer-{keys - 1}")  # the next minute's first, past the bound no longer
    last = (len(first) + len(rest) + 1, None, f"peer-{keys - 1}", "runs", "invalid", 1)
    assert served.rows(ROWS) == [*first, *rest, last]
    assert served.consistent() == []


def test_a_key_is_the_principal_or_the_peer_with_the_action_and_the_reason(served):
    _refuse(served, "peer-1", principal=TOKEN)
    _refuse(served, "peer-2", principal=TOKEN)  # the same principal from elsewhere
    _refuse(served, "peer-1", principal=audit.LOCAL)
    _refuse(served, "peer-1")
    _refuse(served, "peer-2")  # no principal, another peer
    _refuse(served, "peer-1", action="events")
    _refuse(served, "peer-1", reason="revoked")
    served.controller.clock.advance(LEFT)
    assert served.rows(ROWS) == [
        (1, TOKEN.id, "peer-1", "runs", "invalid", 1),
        (2, "local", "peer-1", "runs", "invalid", 1),
        (3, None, "peer-1", "runs", "invalid", 1),
        (4, None, "peer-2", "runs", "invalid", 1),
        (5, None, "peer-1", "events", "invalid", 1),
        (6, None, "peer-1", "runs", "revoked", 1),
        (7, TOKEN.id, "peer-1", "runs", "invalid", 1),
    ]


def test_the_row_of_the_rest_has_no_target(served):
    for run in ("run-1", "run-2"):
        _refuse(served, principal=audit.LOCAL, target=run)
    served.controller.clock.advance(LEFT)
    assert served.rows("SELECT target, count FROM audit_log ORDER BY number") == [("run-1", 1), (None, 1)]


class Skewed(FakeClock):
    """A clock whose wall time can leave its timers behind or ahead."""

    skew = 0.0

    def time(self) -> float:
        return super().time() + self.skew


def test_what_a_minute_counted_is_written_although_its_timer_has_not_run(served):
    served.controller = Controller(clock=Skewed(), node_auth="none")
    _refuse(served, "peer-1")
    _refuse(served, "peer-1")
    served.controller.clock.skew = 60
    _refuse(served, "peer-1")
    assert [row[-1] for row in served.rows(ROWS)] == [1, 1, 1]


def test_a_timer_that_runs_before_the_minute_ends_waits_on(served):
    served.controller = Controller(clock=Skewed(), node_auth="none")
    _refuse(served, "peer-1")
    _refuse(served, "peer-1")
    served.controller.clock.skew = -1
    served.controller.clock.advance(LEFT)
    assert [row[-1] for row in served.rows(ROWS)] == [1]
    served.controller.clock.advance(1)
    assert [row[-1] for row in served.rows(ROWS)] == [1, 1]


def test_a_restart_within_a_minute_writes_a_first_row_again_and_may_lose_a_count(served):
    for _ in range(4):
        _refuse(served, "peer-1")
    served.controller = Controller(clock=FakeClock(), node_auth="none")  # as after a crash: the counts were in memory
    _refuse(served, "peer-1")
    _refuse(served, "peer-1")
    served.controller.clock.advance(LEFT)
    assert [row[-1] for row in served.rows(ROWS)] == [1, 1, 1]
    assert served.consistent() == []


def test_a_controller_that_is_stopped_writes_what_it_counted(short):
    catalogue = str(short / "catalogue.db")
    journalled.init_catalogue(catalogue)
    config = short / "controller.json"
    config.write_bytes(codec.canonical_dumps({
        "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": catalogue, **journalled.directories(catalogue),
        "admin_socket": str(short / "admin.sock"), "heartbeat_interval": 5, "heartbeat_deadline": 15,
        "auth": "none", "node_auth": "none",
    }))
    counted: list[tuple] = []

    async def serve(controller, configured, ledger) -> None:
        for _ in range(3):
            controller.refusals.tally(ledger, audit.Request(None, "api", "runs", peer="peer-1"), "invalid")
        counted.extend(ledger.read(lambda view: view.rows("SELECT count FROM audit_log")))
        raise KeyboardInterrupt

    with contextlib.suppress(KeyboardInterrupt):
        start.main([str(config)], serve=serve)
    conn = start.open_catalogue(catalogue)
    try:
        assert counted == [(1,)]
        assert conn.execute("SELECT count FROM audit_log ORDER BY number").fetchall() == [(1,), (2,)]
    finally:
        conn.close()


# --- the admin socket ---------------------------------------------------------------------------------


def test_refused_reads_are_counted(served):
    for _ in range(3):
        assert served.ask("events") == refused("run_required", 400)
    assert served.ask("runs", limit=0) == refused("bad_limit", 400)
    assert served.ask("nodes", run="run-1") == refused("bad_request", 400)
    assert served.raw(b'{"verb":"runs","args":{},"more":1}') == refused("bad_request", 400)
    assert served.raw(b'{"verb":"runs","verb":"jobs","args":{}}') == refused("bad_request", 400)
    # neither a read nor a write, and by `local`: nothing to record
    assert served.ask("frobnicate") == refused("unknown_verb", 400)
    assert served.raw(b"[]") == refused("bad_request", 400)
    served.controller.clock.advance(LEFT)
    assert served.rows(
        "SELECT principal, interface, peer, action, target, outcome, reason, count FROM audit_log ORDER BY number"
    ) == [
        ("local", "socket", None, "events", None, "refused", "run_required", 1),
        ("local", "socket", None, "runs", None, "refused", "bad_limit", 1),
        ("local", "socket", None, "nodes", "run-1", "refused", "bad_request", 1),
        ("local", "socket", None, "runs", None, "refused", "bad_request", 1),
        ("local", "socket", None, None, None, "refused", "bad_request", 1),
        ("local", "socket", None, "events", None, "refused", "run_required", 2),
    ]
    assert served.consistent() == []


def test_a_line_with_a_credential_leaves_no_principal_and_nothing_it_claimed(served, capfd, caplog):
    caplog.set_level(logging.DEBUG)
    lines = [
        {"token": SECRET, "id": FREE, "verb": "submit", "args": {"run": FREE, "payload": {"text": FREE}}},
        {"token": SECRET, "id": FREE, "verb": "command", "args": {"run": FREE, "kind": "note", "arguments": {}}},
        {"token": SECRET, "verb": "events", "args": {"run": FREE}},
        {"token": SECRET, "verb": FREE, "args": {QUERY: HEADER}},
    ]
    for line in lines:
        assert served.raw(codec.canonical_dumps(line)) == refused("bad_credential_shape", 400)
    # refused whole, as a line: its token is still a credential presented
    for verb in ("submit", "runs"):
        line = {"token": SECRET, "id": FREE, "verb": verb, "args": {"run": FREE}, FREE: HEADER}
        assert served.raw(codec.canonical_dumps(line)) == refused("bad_request", 400)
    served.controller.clock.advance(LEFT)
    assert served.rows(
        "SELECT principal, name, role, target, request_id, kind, action, reason FROM audit_log ORDER BY number"
    ) == [
        (None, None, None, None, None, None, action, reason)
        for action, reason in (
            ("submit", "bad_credential_shape"), ("note", "bad_credential_shape"),
            ("events", "bad_credential_shape"), (None, "bad_credential_shape"), (None, "bad_request"),
            (None, "bad_request"),  # the minute's rest of the two lines refused whole
        )
    ]
    assert served.rows("SELECT SUM(count) FROM audit_log") == [(6,)]
    written = "".join((_everything(served), *capfd.readouterr(), caplog.text))
    assert [value for value in PLANTED if value in written] == []
    assert served.consistent() == []


def test_a_token_shaped_id_or_run_is_held_as_its_digest(served):
    assert served.ask("resume", run=SECRET, id=SECRET) == refused("bad_request", 400)  # no id is a token
    assert served.ask("resume", run=SECRET, id="r-1") == refused("run_not_found", 404)
    held = f"sha256:{hashlib.sha256(SECRET.encode()).hexdigest()}"
    assert served.rows("SELECT target, request_id FROM audit_log ORDER BY number") == [(held, held), (held, "r-1")]


def test_every_row_has_the_typed_capped_fields_and_numbers_without_gaps(served):
    served.register()
    served.assign()
    long = "r" * 300
    served.ask("command", run="run-1", kind="note", arguments={"text": FREE}, id="c-1")
    assert served.ask("resume", run=long, id=long) == refused("bad_run", 400)
    assert served.ask("events") == refused("run_required", 400)
    served.ask("backup", path=str(served.directory / "copy.db"), id="b-1")
    rows = [dict(zip(FIELDS, row, strict=True)) for row in served.rows(f"SELECT {', '.join(FIELDS)} FROM audit_log")]
    assert [row["number"] for row in rows] == list(range(1, len(rows) + 1))
    assert [(row["action"], row["outcome"]) for row in rows] == [
        ("register", "accepted"), ("submit", "accepted"), ("note", "refused"), ("resume", "refused"),
        ("events", "refused"), ("backup", "started"), ("backup", "succeeded"),
    ]
    for row in rows:
        assert datetime.fromisoformat(row["at"]).utcoffset() is not None
        assert (row["principal"], row["name"], row["role"], row["interface"]) == ("local", "local", "admin", "socket")
        assert row["peer"] is None and row["count"] == 1  # a Unix socket has no peer address
        assert all(len(value) <= 255 for value in row.values() if isinstance(value, str))
        assert FREE not in repr(row)
    command = rows[2]
    arguments = codec.canonical_arguments({"text": FREE})
    assert (command["kind"], command["arguments_sha256"], command["arguments_length"]) == (
        "note", hashlib.sha256(arguments).hexdigest(), len(arguments),
    )
    assert (command["target"], command["request_id"]) == ("run-1", "c-1")
    assert command["reason"] == "node_unreachable"  # no worker is connected
    assert rows[3]["request_id"].startswith("sha256:") and rows[3]["reason"] == "bad_run"
    assert [row["kind"] for row in rows if row is not command] == [None] * (len(rows) - 1)
    assert served.consistent() == []


NOTE = {"text": FREE, "a": [1, {"b": None}]}
LONG = {"text": "x" * commands.MAX_COMMAND_BYTES}


@pytest.mark.parametrize(("line", "reason", "arguments"), [
    ({"args": {"run": "run-1", "kind": "note", "arguments": NOTE}}, "request_id_required", NOTE),
    ({"id": "", "args": {"run": "run-1", "kind": "note", "arguments": NOTE}}, "bad_request", NOTE),
    ({"id": "c-1", "args": {"run": "../x", "kind": "note", "arguments": NOTE}}, "bad_run", NOTE),
    ({"id": "c-1", "args": {"run": 1, "kind": "note", "arguments": NOTE}}, "bad_request", NOTE),
    ({"id": "c-1", "args": {"run": "run-1", "kind": "note", "arguments": NOTE, "more": 1}}, "bad_request", NOTE),
    ({"id": "c-1", "args": {"run": "run-1", "kind": "note", "arguments": LONG}}, "bad_request", LONG),
    ({"id": "c-1", "args": {"run": "run-1", "kind": "note", "arguments": [FREE]}}, "bad_request", [FREE]),
    ({"id": "c-1", "args": {"run": "run-1", "kind": "note", "arguments": NOTE}, "more": 1}, "bad_request", NOTE),
    ({"id": "c-1", "args": {"run": "run-2", "kind": "note", "arguments": NOTE}}, "run_not_found", NOTE),
])
def test_a_refused_command_has_the_digest_and_length_of_what_it_gave(served, line, reason, arguments):
    status = 404 if reason == "run_not_found" else 400
    assert served.raw(codec.canonical_dumps({"verb": "command", **line})) == refused(reason, status)
    data = codec.canonical_dumps(arguments)
    assert served.rows("SELECT outcome, reason, kind, arguments_sha256, arguments_length FROM audit_log") == [
        ("refused", reason, "note", hashlib.sha256(data).hexdigest(), len(data))
    ]
    assert "PLANTED" not in _everything(served)
    assert served.consistent() == []


def test_a_command_refused_by_the_policy_has_the_digest_of_what_it_gave(served, monkeypatch):
    monkeypatch.setattr(policy, "allowed", lambda *asked: False)
    assert served.ask("command", id="c-1", run="run-1", kind="note", arguments=NOTE) == refused("not_allowed", 403)
    data = codec.canonical_arguments(NOTE)
    assert served.rows("SELECT reason, kind, arguments_sha256, arguments_length FROM audit_log") == [
        ("not_allowed", "note", hashlib.sha256(data).hexdigest(), len(data))
    ]


@pytest.mark.parametrize(("line", "held"), [
    # arguments the codec does not take are held by the bytes they were given in
    (b'{"verb":"command","id":"c-1","args":{"run":"run-1","kind":"note","arguments": {"n" : 1.5} }}', b'{"n" : 1.5}'),
    (b'{"verb":"command","id":"c-1","args":{"run":"run-1","kind":"note"}}', None),  # it gave none
    (b'{"verb":"command","args":{"run":"run-1","kind":"note"},"more":1}', None),
])
def test_a_refused_command_whose_arguments_are_not_canonical_json(served, line, held):
    assert served.raw(line) == refused("bad_request", 400)
    assert served.rows("SELECT kind, arguments_sha256, arguments_length FROM audit_log") == [
        ("note", None, None) if held is None else ("note", hashlib.sha256(held).hexdigest(), len(held))
    ]
    assert served.consistent() == []


def test_a_refused_abort_has_the_digest_of_the_empty_arguments_it_always_has(served):
    assert served.ask("abort", run="../x", id="a-1") == refused("bad_run", 400)
    assert served.rows("SELECT kind, arguments_sha256, arguments_length FROM audit_log") == [
        ("abort", hashlib.sha256(b"{}").hexdigest(), 2)
    ]


# --- the worker listener ------------------------------------------------------------------------------


@contextlib.asynccontextmanager
async def _listening(served):
    handler = functools.partial(links.serve_link, served.controller, served.ledger, wait_bound())
    async with transport.listen(handler, "127.0.0.1", 0) as listener:
        yield next(iter(listener.sockets)).getsockname()[1]


async def _opening(port: int, message: str | bytes, *, announced: bool = True) -> None:
    """One connection that says `message`, after the opening it calls for unless not `announced`, with a query string and a header, to its end."""
    url = f"ws://127.0.0.1:{port}/?token={QUERY}&key={SECRET}"
    async with connect(url, additional_headers={"Authorization": f"Bearer {HEADER}"}, proxy=None) as worker:
        await (opening.say_hello(worker, message) if announced else worker.send(message))
        with pytest.raises(ConnectionClosed):
            await asyncio.wait_for(worker.recv(), wait_bound())


def test_refused_openings_are_counted_and_nothing_planted_in_them_is_kept(served, capfd, caplog):
    served.register()
    caplog.set_level(logging.DEBUG)
    openings = [
        manifests.hello(name="node-z", identity=FREE),
        manifests.hello(name="node-z", identity=FREE),
        manifests.hello(name=SECRET, identity=FREE),
        manifests.hello(identity=FREE),
        codec.canonical_dumps({"type": "hello", "version": 99, FREE: HEADER}).decode(),
        f"{FREE} {SECRET}",
        SECRET.encode(),
        FREE * (transport.MAX_FRAME_BYTES // len(FREE) + 1),
    ]

    tallies: list[str] = []
    tally = served.controller.refusals.tally

    def counting(ledger, request, reason):
        tally(ledger, request, reason)
        tallies.append(reason)

    served.controller.refusals.tally = counting

    async def drive() -> None:
        async with _listening(served) as port:
            for total, message in enumerate(openings, start=1):
                with contextlib.suppress(ConnectionClosed):  # a long one is cut while it is sent
                    await _opening(port, message)
                # a message too long is refused by the library, and may be counted after its sender knows
                await wait_for_event_async(
                    lambda total=total: len(tallies) >= total or None, what=f"refusal {total} to be counted"
                )
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(f"GET /?token={QUERY} HTTP/1.0\r\nX-Key: {HEADER} {SECRET}\r\n\r\n".encode())
            await asyncio.wait_for(reader.read(), wait_bound())
            writer.close()
            served.controller.clock.advance(LEFT)

    asyncio.run(drive())
    rows = served.rows(
        "SELECT principal, name, role, interface, peer, action, target, reason, count FROM audit_log"
        " WHERE number > 1 ORDER BY number"
    )
    assert {row[:6] for row in rows} == {(None, None, None, "worker", "127.0.0.1", "connect")}
    assert [(target, reason, count) for *_, target, reason, count in rows] == [
        ("node-z", "node_unknown", 1),
        ("node-a", "identity_mismatch", 1),
        (None, "unsupported_version", 1),
        (None, "unreadable", 1),
        (None, "node_unknown", 2),
        (None, "unreadable", 2),
    ]
    # the disconnect history names no name that is shaped like a token, and one name once a minute
    assert served.rows("SELECT node FROM node_disconnects") == [("node-z",)]
    assert any(record.name == "ralphd.dist.listener" for record in caplog.records)
    logged = [record.getMessage() + str(record.exc_info) for record in caplog.records
              if record.name != "websockets.client"]  # the test's own end says what it sends
    written = "".join((_everything(served), *capfd.readouterr(), *logged))
    assert [value for value in PLANTED if value in written] == []
    assert served.consistent() == []


def test_a_connection_that_never_says_hello_is_counted(served):
    async def drive() -> None:
        async with _listening(served) as port:
            async with connect(f"ws://127.0.0.1:{port}", proxy=None) as worker:
                await wait_for_event_async(served.controller.clock.next_deadline, what="the handshake deadline")
                served.controller.clock.advance(wait_bound())
                with pytest.raises(ConnectionClosed):
                    await asyncio.wait_for(worker.recv(), wait_bound())
                await wait_for_event_async(
                    lambda: served.rows("SELECT 1 FROM audit_log") or None, what="the refusal to be counted"
                )
            async with connect(f"ws://127.0.0.1:{port}", proxy=None):
                pass  # one that leaves of itself was refused nothing

    asyncio.run(drive())
    assert served.rows("SELECT interface, peer, action, reason, count FROM audit_log") == [
        ("worker", "127.0.0.1", "connect", transport.HANDSHAKE_TIMEOUT, 1)
    ]
    assert served.consistent() == []
