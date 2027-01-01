"""The witnesses of the guards of a client's write and of the start: the real admin interface and the
real start, with only its serving replaced."""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from contextlib import closing

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist import admin
from ralphd.dist.controller import admin_server, audit, delivery, first_admin, links, policy, start, tokens
from ralphd.dist.controller.controller import NodeLink
from ralphd.dist.controller.ledger import Decision, Write
from ralphd.dist.protocol import codec
from ralphd.dist.protocol import line as wire
from ralphd.dist.store import catalogue as store
from ralphd.testing.distfake import manifests, nominated
from tests.component.distributed.test_dist_admin import Served, refused, short  # noqa: F401 - fixtures
from tests.component.distributed.test_dist_authority import between, token
from tests.component.distributed.test_dist_manifest_admission import Connection
from tests.component.distributed.test_dist_upgrade_check import STATES, _catalogue
from tests.component.distributed import journalled

pytestmark = pytest.mark.component


@pytest.fixture
def served(short):
    return Served(short)


@pytest.mark.parametrize("failure", ["a_row_that_cannot_be_written"])
def test_guard_audit_with_write(failure, served):
    with closing(sqlite3.connect(served.path, isolation_level=None)) as other:
        other.execute("CREATE TRIGGER no_row BEFORE INSERT ON audit_log BEGIN SELECT RAISE(ABORT, 'no row'); END")
        with nominated.transition(), contextlib.suppress(AssertionError):  # the failed commit ends the ledger
            served.ask("register", node="node-a", identity="inst-a")
        kept = other.execute("SELECT name FROM nodes").fetchall()
    assert kept == [], "audit: a write whose audit row could not be written took effect"


@pytest.mark.parametrize("reuse", ["another_run"])
def test_guard_request_bound_once(reuse, served):
    assert served.ask("submit", id="r-1", run="run-1", payload={})["ok"]
    with nominated.transition():
        reply = served.ask("submit", id="r-1", run="run-2", payload={})
    assert reply == refused("command_id_reused", 409), (
        "refusal: a bound id used for another request was not refused command_id_reused"
    )


@pytest.mark.parametrize("reuse", ["another_principal"])
def test_guard_retry_same_principal(reuse, served):
    assert served.ask("submit", id="r-1", run="run-1", payload={})["ok"]
    given = {"node": None, "payload": {}}
    # the same request, by another principal than the one that made it: the socket knows `local` alone
    request = audit.Request(
        audit.Principal("bootstrap", "bootstrap", "admin"), "socket", "submit", "run-1",
        codec.canonical_dumps(given), "r-1", given=given,
    )
    reason = None
    with nominated.transition():
        try:
            asyncio.run(served.admin._effects["submit"](request))
        except admin.Refused as refusal:
            reason = refusal.reason
    assert reason == "command_id_reused", (
        "refusal: another principal's reuse of a bound id was not refused command_id_reused"
    )


@pytest.mark.parametrize("state", ["a_restart_after_the_mark"])
def test_guard_no_token_per_restart(state, served):
    path = served.directory / "first-admin"
    first_admin.start_step(served.controller, served.ledger, str(path))
    path.unlink()  # its operator took it away, the ordinary end of the file
    with nominated.transition():
        first_admin.start_step(served.controller, served.ledger, str(path))
    assert (path.exists(), len(served.rows("SELECT token_id FROM api_tokens"))) == (False, 1), (
        "mint: a start after the first-admin mark made another token"
    )


@pytest.mark.parametrize("credential", ["an_invalid_token"])
def test_guard_one_credential(credential, served):
    served.controller.auth = "token"
    unknown = f"rdc_t_{served.id}_{'0' * 32}_{'1' * 64}"
    line = wire.encode_line("submit", {"run": "run-1", "payload": {}}, token=unknown, request_id="r-1")
    with nominated.transition():
        reply = served.raw(line)
    assert (reply, served.rows("SELECT job_id FROM jobs")) == (refused("invalid", 401), []), (
        "refusal: an invalid credential was not refused invalid"
    )


@pytest.mark.parametrize("line", ["a_line_without_a_token"])
def test_guard_socket_needs_principal(line, served):
    served.controller.auth = "token"
    sent = wire.encode_line("submit", {"run": "run-1", "payload": {}}, request_id="r-1")
    with nominated.transition():
        reply = served.raw(sent)
    assert (reply, served.rows("SELECT job_id FROM jobs")) == (refused("credential_required", 401), []), (
        "refusal: a line without a token was not refused credential_required"
    )


@pytest.mark.parametrize("moment", ["a_revocation_before_the_write"])
def test_guard_authority_at_commit(moment, served, monkeypatch):
    served.controller.auth = "token"
    made = token(served)
    line = wire.encode_line("submit", {"run": "run-1", "payload": {}}, token=made, request_id="r-1")
    between(served, monkeypatch, made, "revoked")
    with nominated.transition():
        reply = served.raw(line)
    assert (reply, served.rows("SELECT job_id FROM jobs")) == (refused("revoked", 401), []), (
        "refusal: a write whose token was revoked after it authenticated was not refused revoked"
    )


@pytest.mark.parametrize("creator", ["a_narrowed_creator"])
def test_guard_no_wider_delegation(creator, served):
    # an admin narrowed to the creation of tokens asks for one that may do all an admin does
    narrowed = audit.Principal("bootstrap", "bootstrap", "admin", frozenset({"token_create"}))
    given = tokens.shape({"name": "wider", "role": "admin"})
    request = audit.Request(
        narrowed, "api", "token_create", "wider", codec.canonical_dumps(given), "t-1", given=given,
    )
    reason = None
    with nominated.transition():
        try:
            tokens.create(served.controller, served.ledger, request)
        except admin.Refused as refusal:
            reason = refusal.reason
    assert (reason, served.rows("SELECT name FROM api_tokens")) == ("not_allowed", []), (
        "refusal: a creator granting actions it lacks was not refused not_allowed"
    )


@pytest.mark.parametrize("state", ["queued_run"])
def test_guard_upgrade_needs_drain(state, short):
    path = _catalogue(short, *STATES[state][0])
    with contextlib.closing(store.open_connection(path)) as conn:
        store.migrate(conn, store.MIGRATIONS[:2])  # b1's catalogue, which is the one this build upgrades
    config = short / "controller.json"
    config.write_bytes(codec.canonical_dumps({
        "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": str(path), **journalled.directories(str(path)),
        "admin_socket": str(short / "admin.sock"), "heartbeat_interval": 5, "heartbeat_deadline": 15,
        "auth": "none", "node_auth": "none",
    }))
    served: list[str] = []

    async def serve(controller, config, ledger) -> None:
        served.append("controller")

    with nominated.transition():
        code = start.main([str(config)], serve=serve)
    assert (code, served) == (start.EXIT_REFUSED, []), (
        "refusal: b1's undrained catalogue was not refused upgrade_needs_drain"
    )


def _config(short, path) -> str:
    config = short / "controller.json"
    config.write_bytes(codec.canonical_dumps({
        "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": str(path), **journalled.directories(str(path)),
        "admin_socket": str(short / "admin.sock"), "heartbeat_interval": 5, "heartbeat_deadline": 15,
        "auth": "none", "node_auth": "none",
    }))
    return str(config)


@pytest.mark.parametrize("planted", ["a_verb_without_an_action"])
def test_guard_unlisted_route_refused(planted, short, monkeypatch):
    journalled.init_catalogue(str(short / "catalogue.db"))
    made = admin_server.Admin.__init__

    def with_one_more(self, *given, **named):
        made(self, *given, **named)
        self._verbs["purge"] = self._write

    # in the table that dispatches, and in no other
    monkeypatch.setattr(admin_server.Admin, "__init__", with_one_more)
    served: list[str] = []

    async def serve(controller, config, ledger) -> None:
        served.append("controller")

    with nominated.transition():
        code = start.main([_config(short, short / "catalogue.db")], serve=serve)
    assert (code, served) == (start.EXIT_REFUSED, []), (
        "refusal: a start with a verb that names no action was not refused unlisted_route"
    )


@pytest.mark.parametrize("kind", ["shout", "abort"])
def test_a_command_kind_without_an_action_stops_the_start(kind, short, monkeypatch, capsys):
    monkeypatch.setattr(policy, "KINDS", (*policy.KINDS, kind))
    # not even the lock file is made
    assert start.main([_config(short, short / "catalogue.db")]) == start.EXIT_REFUSED
    assert f"unlisted_route: no action of the policy: {kind}" in capsys.readouterr().err
    assert [entry.name for entry in short.iterdir()] == ["controller.json"]


@pytest.mark.parametrize("plant", ["a_verb_of_another_action"])
def test_guard_authorized_is_performed(plant, served, monkeypatch):
    served.register()
    assignment = served.assign()
    served.write((
        "INSERT INTO verdicts (run_id, epoch, assignment_id, outcome, tuple_json, final_position, committed_generation)"
        " VALUES ('run-1', 1, ?, 'failed', '{}', 0, 1)",
        (assignment,),
    ))
    served.controller.links["inst-a"] = NodeLink(1, True, attempt=1, installation="inst-a", node="node-a")
    # the policy now judges a `resume` line as a `submit`
    monkeypatch.setitem(policy.VERB_ACTIONS, "resume", "submit")
    with nominated.transition():
        served.ask("resume", run="run-1", payload={})
    assert served.rows("SELECT epoch FROM assignments") == [(1,)], (
        "audit: a write performed another action than the one it was authorized for and is audited as"
    )


@pytest.mark.parametrize("change", ["a_stop_before_the_write"])
def test_guard_judged_in_one_step(change, served, monkeypatch):
    transition = served.ledger.transition
    at_the_stop: list[list[tuple]] = []

    def stop(view):
        return Decision([Write(
            "INSERT INTO stop (id, cause, evidence, generation) VALUES (1, 'unknown_binding', '{}', ?)",
            (view.next_generation,),
        )])

    def then_stop(decide):
        """A stop commits as soon as the write's first transition has returned."""
        monkeypatch.setattr(served.ledger, "transition", transition)
        done = transition(decide)
        at_the_stop.append(served.rows("SELECT run_id FROM jobs"))
        transition(stop)
        return done

    monkeypatch.setattr(served.ledger, "transition", then_stop)
    with nominated.transition():
        served.ask("submit", run="run-1", payload={})
    assert [served.rows("SELECT run_id FROM jobs")] == at_the_stop, (
        "J7: a job was submitted under a stop that committed before its write"
    )


@pytest.mark.parametrize("dials", ["a_name_again_and_one_name_too_many"])
def test_guard_refused_dials_are_bounded(dials, served):
    def dial(name: str) -> None:
        hello = manifests.hello(name=name, identity="inst-z", catalogue=None, generation=None)
        links.accept_hello(served.controller, served.ledger, hello, Connection())

    names = [f"name-{number}" for number in range(delivery.MAX_UNREGISTERED_NAMES)]
    for name in names:
        dial(name)
    with nominated.transition():
        dial("name-0")
        dial("one-more")
    assert [name for (name,) in served.rows("SELECT node FROM node_disconnects ORDER BY id")] == names, (
        "refusal: a node_unknown dial wrote a disconnect row past the bounds of the history"
    )
