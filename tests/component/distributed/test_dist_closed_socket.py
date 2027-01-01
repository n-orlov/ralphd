"""The closed admin socket (PRD D.1): under `auth` `token` every line carries its token.

The roles, the codec, the command family's answers and the command line's two places for a token are
asked of the interface in this process, on a real catalogue and ledger. The tests between two principals
run a real ``python -m ralphd.dist.controller`` child over its socket: this module run as a script is
that controller, which revokes the asking token between a line's authentication and its transition while
its marker file is there.
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist import admin
from ralphd.dist.controller import admin_server, audit, commands, first_admin, start, tokens, writes
from ralphd.dist.controller.controller import Controller, NodeLink
from ralphd.dist.controller.ledger import Ledger
from ralphd.dist.protocol import codec
from ralphd.dist.protocol import line as wire
from ralphd.dist.protocol.clock import SystemClock
from tests.component.distributed.test_dist_admin import (
    CONTROLLER,
    REPOSITORY,
    Served,
    children,  # noqa: F401 - fixtures
    refused,
    short,  # noqa: F401 - fixtures
)
from tests.component.distributed.test_dist_authority import ask, id_of, token, wrong_secret
from tests.event_wait import wait_bound
from tests.component.distributed import journalled

pytestmark = pytest.mark.component

TRAP = [sys.executable, "-m", "tests.component.distributed.test_dist_closed_socket"]
CLIENT = [sys.executable, "-m", "ralphd.dist.admin"]
BOUND = ("audit_log", "catalogue_meta", "stop", "holds")


@pytest.fixture
def served(short):  # noqa: F811
    served = Served(short)
    served.controller.auth = "token"
    yield served
    served.conn.close()


def rows_of(world, after: int = 0) -> list[tuple]:
    return world.rows(
        "SELECT principal, role, action, request_id, outcome, reason FROM audit_log"
        f" WHERE number > {after} ORDER BY number"
    )


def audited(world) -> int:
    return len(world.rows("SELECT number FROM audit_log"))


def state(world) -> dict[str, list]:
    """Every table a write of a command or of anything else could change."""
    tables = [name for (name,) in world.rows("SELECT name FROM sqlite_master WHERE type = 'table'")]
    return {name: world.rows(f"SELECT * FROM {name}") for name in tables if name not in BOUND}


# -- (1) every line carries its token -------------------------------------------------------------------

ARGUMENTS = {
    "register": {"node": "node-b", "identity": "inst-b"},
    "submit": {"run": "run-9", "payload": {}},
    "resume": {"run": "run-1"},
    "command": {"run": "run-1", "kind": "note", "arguments": {}},
    "abort": {"run": "run-1"},
    "runs": {}, "jobs": {}, "assignments": {}, "events": {"run": "run-1"}, "commands": {"run": "run-1"},
    "nodes": {}, "catalogue": {},
    "backup": {},
}


@pytest.mark.parametrize("verb", admin.ADMIN_VERBS)
def test_a_line_without_a_token_is_nobody_s(served, verb: str) -> None:
    before = state(served)
    args = {"path": str(served.directory / "copy.db")} if verb == "backup" else ARGUMENTS[verb]
    assert ask(served, None, verb, **args) == refused("credential_required", 401)
    assert state(served) == before and not (served.directory / "copy.db").exists()
    [row] = rows_of(served)
    assert row[:2] == (None, None) and row[4:] == ("refused", "credential_required")


@pytest.mark.parametrize("verb", ["submit", "runs"])
def test_a_duplicate_token_member_is_a_codec_refusal(served, verb: str) -> None:
    made = token(served)
    before, rows = state(served), audited(served)
    args = "{}" if verb == "runs" else '{"run":"run-1","payload":{}}'
    line = f'{{"token":"{made}","token":"{made}","id":"d-1","verb":"{verb}","args":{args}}}'
    assert served.raw(line) == refused("bad_request", 400)
    assert state(served) == before
    [row] = rows_of(served, rows)  # counted, for nobody
    assert row[:2] == (None, None) and row[4:] == ("refused", "bad_request")


ROLES = {
    "viewer": {"runs", "jobs", "assignments", "events", "commands", "nodes", "catalogue"},
    "operator": {"runs", "jobs", "assignments", "events", "commands", "nodes", "catalogue", "submit", "resume"},
    "admin": {"runs", "jobs", "assignments", "events", "commands", "nodes", "catalogue", "submit", "resume", "register", "backup"},
}


@pytest.mark.parametrize("verb", [verb for verb in ARGUMENTS if verb not in ("command", "abort")])
@pytest.mark.parametrize("role", list(ROLES))
def test_register_backup_and_the_reads_follow_their_roles(served, role: str, verb: str) -> None:
    made = token(served, role)
    rows = audited(served)
    args = {"path": str(served.directory / "copy.db")} if verb == "backup" else ARGUMENTS[verb]
    reply = ask(served, made, verb, "r-1" if verb in wire.WRITE_VERBS else None, **args)
    if verb in ROLES[role]:
        # `resume` gets as far as the run, which there is none of
        assert reply.get("reason") == ("run_not_found" if verb == "resume" else None), reply
    else:
        assert reply == refused("not_allowed", 403)
        assert rows_of(served, rows) == [
            (id_of(made), role, verb, "r-1" if verb in wire.WRITE_VERBS else None, "refused", "not_allowed")
        ]
    assert (served.directory / "copy.db").exists() == (verb == "backup" and role == "admin")


# -- (3) the command family under a token -----------------------------------------------------------------

FAMILY = {
    "note": ("command", {"run": "run-1", "kind": "note", "arguments": {"text": "x"}}),
    "release": ("command", {"run": "run-1", "kind": "release", "arguments": {}}),
    "abort": ("abort", {"run": "run-1"}),
}


def running(world) -> NodeLink:
    """`run-1` assigned to `node-a`, which has a welcomed link; returns the link."""
    world.controller.auth = "none"
    world.register()
    world.assign()
    world.controller.auth = "token"
    world.controller.links["inst-a"] = link = NodeLink(1, True, attempt=1, installation="inst-a", node="node-a")
    return link


def not_waiting(monkeypatch) -> None:
    """An accepted `abort` or `command` is answered at once: no worker is there to answer it."""

    async def none_yet(*_: object) -> None:
        return None

    monkeypatch.setattr(commands, "answered", none_yet)


def as_local(world, monkeypatch, verb: str, ident: str, args: dict) -> dict:
    """`local`'s own request on the same catalogue, not waiting for the answer."""
    not_waiting(monkeypatch)
    world.controller.auth = "none"
    reply = ask(world, None, verb, ident, **args)
    world.controller.auth = "token"
    return reply


def forbid_binding(monkeypatch) -> None:
    def looked_up(*_: object, **__: object) -> None:
        raise AssertionError("an id of a command was looked up or bound")

    monkeypatch.setattr(commands, "bind", looked_up)
    monkeypatch.setattr(writes, "earlier", looked_up)


CASES = [
    "new", "repeated", "conflicting_command", "conflicting_write", "malformed", "no_id", "absent_run", "stopped", "held",
]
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


@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("name", list(FAMILY))
def test_an_operator_s_abort_and_command_are_answered(served, monkeypatch, name: str, case: str) -> None:
    link = running(served)
    not_waiting(monkeypatch)
    verb, args = FAMILY[name]
    action = "abort" if verb == "abort" else args["kind"]
    ident: str | None = "c-1"
    made = token(served, "operator")
    if case == "conflicting_command":
        assert ask(served, made, "command", ident, **FAMILY["note"][1] | {"arguments": {"text": "y"}})["ok"]
    elif case == "conflicting_write":
        assert ask(served, made, "submit", ident, run="run-2", payload={})["ok"]
    elif case == "malformed":
        args = args | {"extra": 1} if verb == "abort" else args | {"arguments": "text", "run": 7}
    elif case == "absent_run":
        args = args | {"run": "run-7"}
    elif case == "stopped":
        served.stop()
    elif case == "held":
        served.hold("run-1")
    while not link.outbox.empty():
        link.outbox.get_nowait()
    before, rows = state(served), audited(served)

    times = 2 if case == "repeated" else 1
    for _ in range(times):
        if case == "no_id":
            reply = served.raw(wire.encode_line(verb, args, token=made))
            ident = None
        else:
            reply = ask(served, made, verb, ident, **args)
        if case in REFUSALS:
            assert reply == refused(*REFUSALS[case])
        else:
            assert reply == {"ok": True, "id": "c-1", "state": "pending"}

    who = (id_of(made), "operator", action, ident)
    if case in REFUSALS:
        assert rows_of(served, rows) == [(*who, "refused", REFUSALS[case][0])]
        assert state(served) == before and link.outbox.empty()
    else:
        assert rows_of(served, rows) == [(*who, "accepted", None), (*who, "replayed", None)][:times]
        assert served.rows("SELECT command_id, principal FROM command_bindings") == [("c-1", id_of(made))]
        assert not link.outbox.empty()


@pytest.mark.parametrize("name", list(FAMILY))
def test_a_bad_credential_and_a_weak_role_are_refused_an_abort_and_a_command(served, name: str) -> None:
    link = running(served)
    verb, args = FAMILY[name]
    action = "abort" if verb == "abort" else args["kind"]
    viewer, wrong = token(served, "viewer"), wrong_secret(token(served))
    while not link.outbox.empty():
        link.outbox.get_nowait()
    before = state(served)

    assert ask(served, None, verb, **args) == refused("credential_required", 401)
    assert ask(served, wrong, verb, **args) == refused("invalid", 401)
    rows = audited(served)
    assert ask(served, viewer, verb, "c-1", **args) == refused("not_allowed", 403)

    assert rows_of(served, rows) == [(id_of(viewer), "viewer", action, "c-1", "refused", "not_allowed")]
    assert served.rows("SELECT * FROM command_bindings") == [] and link.outbox.empty()
    assert state(served) == before


def test_a_kind_that_is_none_is_refused_by_the_policy(served) -> None:
    made = token(served)
    for kind, reason in (("shout", "unknown_command_kind"), ("abort", "bad_request"), ("", "bad_request")):
        reply = ask(served, made, "command", run="run-1", kind=kind, arguments={})
        assert reply == refused(reason, 400), kind


# -- the command line's token -----------------------------------------------------------------------------


@pytest.fixture
def sent(monkeypatch):
    """The lines the command line would send."""
    lines: list[bytes] = []

    def answer(path: str, line: bytes) -> bytes:
        lines.append(line)
        return b'{"ok":true}'

    monkeypatch.setattr(admin, "_ask", answer)
    return lines


def test_the_token_is_the_file_s_else_the_environment_s_else_none(sent, short, monkeypatch) -> None:  # noqa: F811
    held = short / "token"
    held.write_text("from-the-file\n")
    monkeypatch.delenv(admin.TOKEN_ENV, raising=False)
    assert admin.main(["sock", "runs"]) == 0
    monkeypatch.setenv(admin.TOKEN_ENV, "from-the-environment")
    assert admin.main(["sock", "runs"]) == 0
    assert admin.main(["--token-file", str(held), "sock", "runs"]) == 0
    assert admin.main(["sock", "runs", "--token-file", str(held)]) == 0
    assert [wire.decode_envelope(line).token for line in sent] == [
        None, "from-the-environment", "from-the-file", "from-the-file",
    ]


@pytest.mark.parametrize("argv", [
    ["--token", "s3cret", "sock", "runs"],
    ["sock", "runs", "--token=s3cret"],
    ["--token-file=s3cret", "sock", "runs"],
    ["sock", "runs", "--token-file"],
], ids=["a_token", "a_token_joined", "a_joined_file", "a_file_of_no_name"])
def test_no_argument_takes_a_token(sent, argv: list[str], capsys) -> None:
    assert admin.main(argv) == admin.EXIT_NO_ANSWER
    out, err = capsys.readouterr()
    assert (sent, out) == ([], "") and "s3cret" not in err and err.startswith("usage: ")


@pytest.mark.parametrize("content", [None, b"", b"two words\n", b"\xff\xfe\n", b"x" * 5000], ids=[
    "absent", "empty", "two_words", "not_text", "too_long",
])
def test_a_token_file_that_holds_none_sends_nothing(sent, short, capsys, content) -> None:  # noqa: F811
    held = short / "token"
    if content is not None:
        held.write_bytes(content)
    assert admin.main(["--token-file", str(held), "sock", "runs"]) == admin.EXIT_NO_ANSWER
    out, err = capsys.readouterr()
    assert (sent, out) == ([], "") and err.startswith("admin: no token: ") and "two words" not in err


def test_an_environment_value_that_is_no_token_is_not_repeated(sent, monkeypatch, capsys) -> None:
    # blank and empty ones too: a variable that is set is a credential, and never the lack of one
    for value in ("two words", "", " ", " \t\n", "x" * 5000, "t\u00f6ken"):
        monkeypatch.setenv(admin.TOKEN_ENV, value)
        for verb in ("runs", "register"):
            assert admin.main(["sock", verb]) == admin.EXIT_NO_ANSWER, (value, verb)
            out, err = capsys.readouterr()
            assert (sent, out, err) == ([], "", f"admin: no token: {admin.TOKEN_ENV} holds no token\n"), value


# -- (2) two principals over a real controller's socket -----------------------------------------------------


def configure(directory: Path) -> Path:
    (directory / "secrets").mkdir(mode=0o700)
    config = directory / "controller.json"
    config.write_bytes(codec.canonical_dumps({
        "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": str(directory / "catalogue.db"), **journalled.directories(str(directory / "catalogue.db")),
        "admin_socket": str(directory / "admin.sock"), "heartbeat_interval": 5, "heartbeat_deadline": 15,
        "auth": "token", "node_auth": "none", first_admin.KEY: str(directory / "secrets" / "first-admin"),
    }))
    return config


def recover(config: Path, token_file: Path) -> str:
    """The offline recovery, a child of its own; the token it published."""
    done = subprocess.run(
        [*CONTROLLER, "--new-admin-token", str(config), "--token-file", str(token_file)],
        cwd=REPOSITORY, capture_output=True, text=True, timeout=wait_bound(), check=False,
    )
    assert done.returncode == 0, done.stderr
    return token_file.read_text().strip()


def mint_viewer(directory: Path) -> str:
    """A viewer's token, by the ledger's own write, while no controller runs."""
    given = tokens.shape({"name": "eve", "role": "viewer", "expires_days": 1})
    with closing(start.open_catalogue(str(directory / "catalogue.db"))) as conn:
        request = audit.Request(
            audit.LOCAL, "api", "token_create", "eve", codec.canonical_dumps(given), "mint-eve", given=given
        )
        return tokens.create(Controller(clock=SystemClock()), Ledger(conn), request)["token"]


def over_socket(directory: Path, presented: str | None, verb: str, ident: str | None = None, **args) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(wait_bound())
        client.connect(str(directory / "admin.sock"))
        client.sendall(wire.encode_line(verb, args, token=presented, request_id=ident) + b"\n")
        with client.makefile("rb") as replies:
            return json.loads(replies.readline())


def client(directory: Path, *argv: str, env: dict[str, str] | None = None) -> tuple[int, dict]:
    done = subprocess.run(
        [*CLIENT, *argv], cwd=REPOSITORY, capture_output=True, text=True, timeout=wait_bound(), check=False,
        env={**os.environ, **(env or {})},
    )
    return done.returncode, json.loads(done.stdout)


def catalogue_rows(directory: Path, sql: str) -> list[tuple]:
    with closing(sqlite3.connect(f"file:{directory / 'catalogue.db'}?mode=ro", uri=True)) as conn:
        return conn.execute(sql).fetchall()


def test_two_principals_over_a_real_controller_s_socket(short, children) -> None:  # noqa: F811
    config = configure(short)
    journalled.init_catalogue(str(short / "catalogue.db"))
    first_file = short / "secrets" / "first-admin"
    children(short).kill()  # the first start mints the first admin's token
    alice = first_file.read_text().strip()
    bob = recover(config, short / "secrets" / "bob")
    eve = mint_viewer(short)
    marker = short / "revoke-now"
    before = len(catalogue_rows(short, "SELECT number FROM audit_log"))
    child = children(short, [*TRAP, str(config), str(marker)])

    socket_path = str(short / "admin.sock")
    assert client(short, socket_path, "runs") == (1, refused("credential_required", 401))
    assert client(short, "--token-file", str(first_file), socket_path, "runs")[0] == 0
    assert client(short, socket_path, "nodes", env={admin.TOKEN_ENV: bob})[0] == 0

    run_1 = {"run": "run-1", "payload": {}}
    first = over_socket(short, alice, "submit", "s-1", **run_1)
    assert first["ok"]
    assert over_socket(short, alice, "submit", "s-1", **run_1) == first
    assert over_socket(short, bob, "submit", "s-1", **run_1) == refused("command_id_reused", 409)
    assert over_socket(short, alice, "submit", "s-1", run="run-2", payload={}) == refused("command_id_reused", 409)
    assert over_socket(short, eve, "submit", "s-2", **run_1) == refused("not_allowed", 403)
    assert over_socket(short, eve, "jobs")["ok"]

    marker.touch()  # revoked between the retry's authentication and its transition
    assert over_socket(short, alice, "submit", "s-1", **run_1) == refused("revoked", 401)
    assert not marker.exists()
    assert over_socket(short, alice, "submit", "s-1", **run_1) == refused("revoked", 401)  # before the retry
    assert over_socket(short, bob, "submit", "s-3", run="run-3", payload={})["ok"]
    child.kill()

    a, b, e = id_of(alice), id_of(bob), id_of(eve)
    assert catalogue_rows(short, (
        "SELECT principal, role, action, request_id, outcome, reason FROM audit_log"
        f" WHERE number > {before} ORDER BY number"
    )) == [
        (None, None, "runs", None, "refused", "credential_required"),
        (a, "admin", "submit", "s-1", "accepted", None),
        (a, "admin", "submit", "s-1", "replayed", None),
        (b, "admin", "submit", "s-1", "refused", "command_id_reused"),
        (a, "admin", "submit", "s-1", "refused", "command_id_reused"),
        (e, "viewer", "submit", "s-2", "refused", "not_allowed"),
        ("local", "admin", "token_revoke", "revoke-during", "accepted", None),
        (a, "admin", "submit", "s-1", "refused", "revoked"),
        (None, None, "submit", None, "refused", "revoked"),
        (b, "admin", "submit", "s-3", "accepted", None),
    ]
    assert catalogue_rows(short, "SELECT run_id FROM jobs ORDER BY rowid") == [("run-1",), ("run-3",)]


def test_a_start_after_a_recovery_that_set_the_mark_mints_nothing(short, children) -> None:  # noqa: F811
    config = configure(short)
    journalled.init_catalogue(str(short / "catalogue.db"))
    made = recover(config, short / "secrets" / "recovered")
    children(short)
    assert over_socket(short, made, "runs") == {"ok": True, "items": [], "cursor": None}
    assert not (short / "secrets" / "first-admin").exists()
    assert catalogue_rows(short, "SELECT token_id FROM api_tokens") == [(id_of(made),)]
    assert catalogue_rows(short, "SELECT principal, action FROM audit_log") == [("offline", "new_admin_token")]


def revoking_controller(config: str, marker: str) -> int:
    """A controller that, while `marker` is there, revokes a line's token once it has authenticated."""
    real = admin_server.Admin._authenticate

    def authenticate(interface, asked):
        principal = real(interface, asked)
        if os.path.exists(marker):
            os.unlink(marker)
            request = audit.Request(audit.LOCAL, "api", "token_revoke", principal.id, request_id="revoke-during")
            tokens.revoke(interface.controller, interface.ledger, request)
        return principal

    admin_server.Admin._authenticate = authenticate
    return start.main([config])


if __name__ == "__main__":
    sys.exit(revoking_controller(*sys.argv[1:]))
