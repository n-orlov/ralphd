"""D.3, D.6, C.8: restarts over a1's command records beside this version's, and who judges a reused id.

The restarts run under `node_auth` ``key`` and use real controller, worker and launcher processes and the fake engine, which lives
through them: it takes the inbox entries of both versions, and its response barrier holds a command at
each state while the controller and the worker are killed. The catalogue's and the worker's records of
a1 are written as a1 wrote them, with no principal.

The judgement of a reused id is made in this process, on a catalogue migrated from a1's and then given
bindings of this version, by a controller that has started again over it.
"""

from __future__ import annotations

import contextlib
import hashlib
import socket
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist import admin
from ralphd.dist.controller import admin_server, audit, commands
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Ledger
from ralphd.dist.protocol import codec, engine_records, equality, seam
from ralphd.dist.protocol.durable import read_record, write_record
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import consistency
from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.engine import (
    barrier_reached,
    read_counter,
    read_oracle,
    release_barrier,
)
from tests.component.distributed.test_dist_commands_controller import Commanding, pending, refused
from tests.component.distributed.test_dist_loopback import HELD, NODE, RUN, Loopback, loopback
from tests.component.distributed.test_dist_version2 import (
    WHO,
    _launcher_started,
    _logged,
    _rows,
    _spy,
)
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

# ---- restarts over records of both versions ----------------------------------------------------------

# a1's answered bindings, by id: what the catalogue holds and the state its worker's log was left in
A1_BINDINGS = {
    "o-done": ({"answer": "ok", "result": 7, "source": "engine"}, "done"),
    "o-begun": ({"answer": "indeterminate", "result": None, "source": "log"}, "begin"),
    "o-unfinished": ({"answer": "indeterminate", "result": None, "source": "log"}, "unfinished"),
}


def _bindings(one: Loopback) -> dict[str, tuple]:
    """Command id -> its principal and its answer record."""
    found = _rows(one.directory / "catalogue.db", "SELECT command_id, principal, answer FROM command_bindings")
    return {command: (principal, answer) for command, principal, answer in found}


def _answer(answer: str, result: object = None) -> str:
    return equality.answer_record({"answer": answer, "result": result})


def _worker_states(one: Loopback, *ids: str) -> dict[str, str | None]:
    found = {command: read_record(_logged(one, command), None) for command in ids}
    return {command: None if log is None else log["state"] for command, log in found.items()}


def _applied(one: Loopback) -> Counter:
    return Counter(r["command"] for r in read_oracle(one.run_dir) if r["record"] == "command")


def _count_of(one: Loopback, command: str) -> int:
    """The count the engine gave the note `command`."""
    [line] = [r for r in read_oracle(one.run_dir) if r["record"] == "command" and r["command"] == command]
    return line["count"]


def _inbox(one: Loopback, command: str) -> Path:
    return Path(engine_records.inbox_dir(one.run_dir, 1)) / engine_records.command_name(command)


def _replied(one: Loopback, command: str) -> str | None:
    found = read_record(engine_records.reply_path(one.run_dir, 1, command), None)
    return None if found is None else found["answer"]


def _after(names: list[str]) -> str:
    """An id whose inbox entry the engine takes after those of `names`, which it takes in name order."""
    last = max(engine_records.command_name(name) for name in names)
    return next(
        f"o-engine-{n}" for n in range(10_000) if engine_records.command_name(f"o-engine-{n}") > last
    )


def _plant_a1_records(one: Loopback, assignment: str) -> None:
    """a1's answered commands of the live assignment, in the catalogue and in the worker's log."""
    with closing(sqlite3.connect(one.directory / "catalogue.db")) as conn, conn:
        for command, (reply, state) in A1_BINDINGS.items():
            conn.execute(
                "INSERT INTO command_bindings VALUES (?, ?, 1, ?, 'note', '{}', 1 + (SELECT issue_generation"
                " FROM assignments), ?, NULL, NULL, 1)",
                (command, RUN, assignment, equality.answer_record(reply)),
            )
            a1 = {"run": RUN, "epoch": 1, "assignment": assignment, "kind": "note", "arguments": "{}"}
            log = _logged(one, command)
            write_record(log.with_suffix(".key"), {"command": command, "run": RUN, "assignment": assignment})
            said = {**reply, "result": codec.canonical_dumps(reply["result"]).decode()}
            write_record(log, {
                "command": command, "state": state, "binding": a1, "reply": said if state == "done" else None,
            })


async def _at_barrier(one: Loopback, command: str) -> None:
    await wait_for_event_async(lambda: barrier_reached(one.run_dir, 1, command), what=f"{command} at the barrier")


async def _send(one: Loopback, command: str) -> socket.socket:
    """A `note` sent on the admin socket whose answer nobody waits for; the open connection."""
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(wait_bound())
    client.connect(one.admin)
    client.sendall(socket_line.line(
        {"verb": "command", "id": command, "run": RUN, "kind": "note", "arguments": {}}
    ) + b"\n")
    await wait_for_event_async(lambda: command in _bindings(one) or None, what=f"{command} bound")
    return client


async def _restart(one: Loopback) -> list[dict]:
    """Kill the worker, the controller and the launcher and start them again over the same files; the
    frames that pass from then on."""
    for role in ("worker", "controller", "launcher"):
        if one.processes[role].poll() is None:
            one.kill(role)
    await one.start_controller()
    one.relay.proxy.set_mode("pass")  # nothing is dropped from here on
    passed = _spy(one)
    await _launcher_started(one)
    one.spawn("worker")
    await one.linked()
    return passed


def _sound(one: Loopback, engine: dict) -> None:
    found = one.look("catalogue")
    assert (found["stop"], found["holds"]) == (None, [])
    one.assert_live_engine(engine)  # the same engine: it is never started again


async def test_a1s_command_records_beside_new_ones_survive_restarts_in_every_state() -> None:
    # every link, after each restart too, is one whose opening proved the node's key
    async with loopback(node_auth="key") as one:
        await one.join()
        await one.linked()
        await one.ask("submit", id="s-1", run=RUN, payload={**HELD, "note_barrier": True}, node=NODE)
        engine = await one.held()
        clients = []
        try:
            # new, answered
            clients.append(await _send(one, "n-answered"))
            await _at_barrier(one, "n-answered")
            release_barrier(one.run_dir, 1, "n-answered")
            assert (await one.command("n-answered", "note"))["result"] == 1
            # new, begun: the engine has applied it and not replied
            clients.append(await _send(one, "n-begun"))
            await _at_barrier(one, "n-begun")
            # new, unanswered: in the inbox of an engine that takes nothing at its barrier
            clients.append(await _send(one, "n-waiting"))
            await wait_for_event_async(lambda: _inbox(one, "n-waiting").is_file() or None, what="n-waiting's entry")
            # new, unanswered: bound, and its frame never reaches the worker
            one.relay.proxy.set_mode(
                "drop", match=lambda data: codec.decode(data).get("command") == "n-lost"
            )
            clients.append(await _send(one, "n-lost"))
            assert _worker_states(one, "n-answered", "n-begun", "n-waiting", "n-lost") == {
                "n-answered": "done", "n-begun": "begin", "n-waiting": "begin", "n-lost": None,
            }
            assert {command: answer for command, (_, answer) in _bindings(one).items()} == {
                "n-answered": _answer("ok", 1), "n-begun": None, "n-waiting": None, "n-lost": None,
            }
            assert _applied(one) == {"n-answered": 1, "n-begun": 1}
            for role in ("worker", "controller"):
                one.kill(role)
        finally:
            for client in clients:
                client.close()

        # a1's records, in each state of each: the catalogue's answered, as a drained one holds them,
        # the worker's done, begun and unfinished, and an inbox entry the engine has not taken
        _plant_a1_records(one, engine["assignment"])
        a1_entry = _after(["n-waiting", "n-lost"])
        write_record(_inbox(one, a1_entry), {
            "command": a1_entry, "assignment": engine["assignment"], "epoch": 1, "kind": "note", "arguments": "{}",
        })
        a1_answers = {command: (None, equality.answer_record(reply)) for command, (reply, _) in A1_BINDINGS.items()}

        passed = await _restart(one)
        [hello] = [sent for sent in passed if sent["type"] == "hello"]
        [entry] = [e for e in hello["entries"] if e["entry"] == "assignment"]
        assert {c["command"]: (c["state"], c["binding"]["principal"]) for c in entry["commands"]} == {
            "o-done": ("done", None), "o-begun": ("unfinished", None), "o-unfinished": ("unfinished", None),
            "n-answered": ("done", WHO), "n-begun": ("unfinished", WHO), "n-waiting": ("unfinished", WHO),
        }

        # what was begun is indeterminate for good; what never reached the worker is carried out
        def redelivered() -> bool | None:
            begun = _bindings(one)["n-begun"][1], _bindings(one)["n-waiting"][1]
            return (None not in begun and _inbox(one, "n-lost").is_file()) or None

        await wait_for_event_async(redelivered, what="the unanswered bindings to be delivered again")
        assert _bindings(one) == {
            **a1_answers,
            "n-answered": ("local", _answer("ok", 1)),
            "n-begun": ("local", _answer("indeterminate")),
            "n-waiting": ("local", _answer("indeterminate")),
            "n-lost": ("local", None),
        }
        _sound(one, engine)
        assert _applied(one) == {"n-answered": 1, "n-begun": 1}

        # the engine takes the waiting entries in their order, a1's last, and stops at each
        release_barrier(one.run_dir, 1, "n-begun")
        for command in sorted(["n-waiting", "n-lost"], key=engine_records.command_name):
            await _at_barrier(one, command)
            release_barrier(one.run_dir, 1, command)
        await _at_barrier(one, a1_entry)  # a1's entry, begun at the engine
        await wait_for_event_async(lambda: _bindings(one)["n-lost"][1], what="n-lost's answer")
        settled = _bindings(one)
        assert settled["n-lost"] == ("local", _answer("ok", _count_of(one, "n-lost")))
        assert settled["n-waiting"] == ("local", _answer("indeterminate"))  # its late reply changes nothing
        assert _applied(one) == {"n-answered": 1, "n-begun": 1, "n-waiting": 1, "n-lost": 1, a1_entry: 1}
        assert _replied(one, a1_entry) is None

        await _restart(one)
        _sound(one, engine)
        assert _bindings(one) == settled and _replied(one, a1_entry) is None

        release_barrier(one.run_dir, 1, a1_entry)  # a1's entry, answered at the engine
        await wait_for_event_async(lambda: _replied(one, a1_entry), what="the reply to a1's entry")
        assert _replied(one, a1_entry) == "ok"
        [a1_line] = [r for r in read_oracle(one.run_dir) if r.get("command") == a1_entry]
        assert "principal" not in a1_line and "arguments" not in a1_line
        assert read_counter(one.run_dir) == 5

        await _restart(one)
        _sound(one, engine)
        assert _bindings(one) == settled
        assert _worker_states(one, *A1_BINDINGS, "n-begun", "n-waiting", "n-lost") == {
            "o-done": "done", "o-begun": "unfinished", "o-unfinished": "unfinished",
            "n-begun": "unfinished", "n-waiting": "unfinished", "n-lost": "done",
        }
        for command in A1_BINDINGS:
            assert await one.ask("command", id=command, run=RUN, kind="note", arguments={}) == {
                "ok": False, "status": 409, "reason": "command_id_reused",
            }
        for command, answered, result in (
            ("n-answered", "ok", 1), ("n-begun", "indeterminate", None), ("n-waiting", "indeterminate", None),
        ):
            assert await one.command(command, "note") == {
                "ok": True, "id": command, "state": "answered", "answer": answered, "result": result,
            }
        assert read_counter(one.run_dir) == 5
        await one.command("release", "release")
        await one.completed(final=HELD["events"])


# ---- who judges a reused id (D.3) --------------------------------------------------------------------


class Restarted(Commanding):
    """A catalogue of a1, migrated, with a1's binding ``old`` of run-1 beside this version's
    ``new-done`` (run-1, answered), ``new-open`` (run-2, unanswered) and ``new-abort`` (an abort of
    run-3, unanswered); `start` is a new controller over it, node-a linked."""

    def __init__(self, directory: Path) -> None:
        self.path = directory / "catalogue.db"
        self.path.touch()
        store.create_catalogue(self.path, manifests.CATALOGUE, store.MIGRATIONS[:1]).close()
        with closing(sqlite3.connect(self.path, isolation_level=None)) as conn:
            manifests.seed_catalogue(conn, bindings=("old",))
            conn.execute("UPDATE command_bindings SET answer = ?", (_answer("ok", 7),))
        with closing(store.open_connection(self.path)) as conn:
            store.migrate(conn)
        self.attempt = 0
        self.numbered = {}
        self.conn: sqlite3.Connection | None = None

    async def start(self) -> None:
        if self.conn is not None:
            self.conn.close()
        self.conn = store.open_connection(self.path)
        self.ledger = Ledger(self.conn, die=pytest.fail)
        self.controller = Controller(clock=FakeClock(), node_auth="none")
        self.admin = admin_server.Admin(self.controller, self.ledger, catalogue=str(self.path))
        await self.connect()

    async def aborting(self, command: str, run: str) -> dict:
        return await self._finished(await self._asked({"verb": "abort", "id": command, "run": run}))

    def both(self, command: str) -> tuple:
        """The command binding and the request binding of an id."""
        return (
            self.rows(f"SELECT * FROM command_bindings WHERE command_id = '{command}'"),
            self.rows(f"SELECT * FROM request_bindings WHERE request_id = '{command}'"),
        )

    def log(self) -> list:
        return self.rows("SELECT * FROM audit_log ORDER BY number")


@contextlib.asynccontextmanager
async def _restarted(directory: Path):
    one = Restarted(directory)
    try:
        await one.start()
        assert await one.ask("new-open", run="run-2", arguments={"n": 1}) == pending("new-open")
        assert await one.aborting("new-abort", "run-3") == pending("new-abort")
        # answered last: once a link has been heard, a passing of its clock would end it
        answered = await one.asking("new-done", arguments={"n": 1})
        assert one.result("new-done")
        assert (await answered)["state"] == "answered"
        await one.start()
        one.sent()
        yield one
    finally:
        one.conn.close()


GUARD = pytest.mark.parametrize("guard", [True, False], ids=["guard-on", "guard-off"])


def _guard(on: bool) -> contextlib.AbstractContextManager:
    return contextlib.nullcontext() if on else seam.disabled("id_bound_once")


# a difference between two requests of the command family: the id, the new run, kind and arguments
FAMILY = {
    "another-kind-answered": ("new-done", "run-1", "release", {"n": 1}),
    "another-kind-unanswered": ("new-open", "run-2", "release", {"n": 1}),
    "other-arguments-answered": ("new-done", "run-1", "note", {"n": 2}),
    "other-arguments-unanswered": ("new-open", "run-2", "note", {"n": 2}),
    "another-run-answered": ("new-done", "run-2", "note", {"n": 1}),
    "an-abort-of-a-commands-id-answered": ("new-done", "run-1", "abort", {}),
    "an-abort-of-a-commands-id-unanswered": ("new-open", "run-2", "abort", {}),
    "a-command-of-an-aborts-id": ("new-abort", "run-3", "note", {}),
}


async def _again(one: Restarted, command: str, run: str, kind: str, arguments: dict) -> dict:
    if kind == "abort":
        return await one.aborting(command, run)
    return await one.ask(command, run=run, kind=kind, arguments=arguments)


@GUARD
@pytest.mark.parametrize("difference", FAMILY)
async def test_the_binding_alone_judges_a_difference_within_the_command_family(
    tmp_path, agreeing_stores, difference, guard
) -> None:
    command, run, kind, arguments = FAMILY[difference]
    async with _restarted(tmp_path) as one:
        if not guard and command == "new-done":  # the new binding takes the answered one's place
            agreeing_stores.damaged(one.path)
        bound, log, before = one.both(command), one.log(), one.generation()

        with _guard(guard):
            reply = await _again(one, command, run, kind, arguments)

        assert one.log()[:-1] == log  # every earlier row stays
        if guard:
            assert reply == refused("command_id_reused", 409)
            assert (one.both(command), one.generation()) == (bound, before + 1)
            assert one.audited()[-1] == (kind, "refused", "command_id_reused")
            assert one.sent() == []
            assert consistency.classify_with_consistency(one.path).ok
            return
        # ordinary admission: both bindings are the new request's, pending and without an answer
        assert reply == pending(command)
        data = codec.canonical_arguments(arguments).decode()
        assert one.rows(
            "SELECT run_id, kind, arguments, answer, principal, legacy FROM command_bindings"
            f" WHERE command_id = '{command}'"
        ) == [(run, kind, data, None, "local", 0)]
        assert one.rows(
            "SELECT principal, action, target, digest, state, outcome FROM request_bindings"
            f" WHERE request_id = '{command}'"
        ) == [("local", kind, run, hashlib.sha256(data.encode()).hexdigest(), "pending", None)]
        assert one.audited()[-1] == (kind, "accepted", None)
        # the new binding is what is sent, beside the retransmissions of the others
        frames = [(frame.type, frame["command"], frame["kind"], frame["arguments"]) for frame in one.taken()]
        assert ("command", command, kind, data) in frames


@GUARD
async def test_a_difference_the_guard_lets_on_still_meets_ordinary_admission(tmp_path, guard) -> None:
    async with _restarted(tmp_path) as one:
        one.disconnect()
        bound = one.both("new-done")

        with _guard(guard):
            reply = await one.ask("new-done", kind="release", arguments={"n": 1})

        assert reply == (refused("command_id_reused", 409) if guard else refused("node_unreachable", 503))
        assert one.both("new-done") == bound


@GUARD
@pytest.mark.parametrize("command", ["new-done", "new-open", "new-abort"])
async def test_the_same_request_is_a_retry_with_the_guard_on_and_off(tmp_path, command, guard) -> None:
    async with _restarted(tmp_path) as one:
        bound = one.both(command)

        with _guard(guard):
            if command == "new-abort":
                reply = await one.aborting(command, "run-3")
            else:
                run = "run-1" if command == "new-done" else "run-2"
                reply = await one.ask(command, run=run, arguments={"n": 1})

        answered = {"ok": True, "id": command, "state": "answered", "answer": "ok", "result": 1}
        assert reply == (answered if command == "new-done" else pending(command))
        assert one.both(command) == bound
        assert one.audited()[-1][1:] == ("replayed", None)


@GUARD
@pytest.mark.parametrize("command", ["new-done", "new-open", "new-abort"])
@pytest.mark.parametrize("changed", [False, True], ids=["same-content", "changed-arguments"])
async def test_another_principal_is_refused_before_its_other_fields_are_compared(
    tmp_path, command, changed, guard
) -> None:
    async with _restarted(tmp_path) as one:
        bound, log = one.both(command), one.log()
        [(run, kind, arguments)] = one.rows(
            f"SELECT run_id, kind, arguments FROM command_bindings WHERE command_id = '{command}'"
        )
        if changed:
            kind, arguments = "release", '{"n":2}'
        other = audit.Principal("bootstrap", "bootstrap", "admin")

        with _guard(guard), pytest.raises(admin.Refused) as refusal:
            commands.request(one.controller, one.ledger, command, run, kind, arguments, principal=other)

        assert refusal.value.reason == "command_id_reused"
        assert "another principal" in str(refusal.value)  # not for any other field it differs in
        assert (one.both(command), one.sent()) == (bound, [])
        assert one.log()[:-1] == log


@GUARD
@pytest.mark.parametrize(
    "request_", [("note", "run-1", {}), ("release", "run-1", {"n": 2}), ("abort", "run-1", {})],
    ids=["its-own-content", "other-content", "as-an-abort"],
)
async def test_a_legacy_id_is_always_refused(tmp_path, request_, guard) -> None:
    kind, run, arguments = request_
    async with _restarted(tmp_path) as one:
        bound, log = one.both("old"), one.log()

        with _guard(guard):
            reply = await _again(one, "old", run, kind, arguments)

        assert reply == refused("command_id_reused", 409)
        assert (one.both("old"), one.sent()) == (bound, [])
        assert bound[1] == [] and one.log()[:-1] == log


@GUARD
@pytest.mark.parametrize("command", ["new-done", "new-open", "new-abort"])
async def test_a_command_id_used_for_another_sort_of_write_is_judged_by_the_request_binding(
    tmp_path, command, guard
) -> None:
    async with _restarted(tmp_path) as one:
        bound, log = one.both(command), one.log()

        with _guard(guard):
            reply = await one.admin.handle(socket_line.line(
                {"verb": "submit", "id": command, "run": "run-9", "payload": {}}
            ))

        assert reply == refused("command_id_reused", 409)
        assert one.both(command) == bound and one.log()[:-1] == log
        assert one.rows("SELECT run_id FROM jobs WHERE run_id = 'run-9'") == []
