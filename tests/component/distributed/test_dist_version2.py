"""The switch to version 2 (PRD A.4, B.7, C.6, D.3): the migration on the start path, what each socket
write by `local` commits, and the principal and history of what follows from it."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import socket
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import admin_server, start
from ralphd.dist.protocol import codec, command_records, engine_records, equality, frames
from ralphd.dist.protocol.durable import read_record, write_record
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import consistency
from ralphd.dist.worker.records import WorkerRecords
from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.engine import read_oracle
from tests.component.distributed.test_dist_admin import Served, refused, short  # noqa: F401 - fixtures
from tests.component.distributed.test_dist_loopback import HELD, NODE, RUN, Loopback, loopback
from tests.component.distributed.test_dist_upgrade_check import SETTLED, _catalogue
from tests.event_wait import wait_for_event_async
from tests.component.distributed import journalled

pytestmark = pytest.mark.component

WHO = {"id": "local", "name": "local"}


class ProcessEnded(Exception):
    """Stands for the process ending where it is raised: nothing handles it."""


def _config(directory: Path, catalogue: Path) -> str:
    path = directory / "controller.json"
    path.write_bytes(codec.canonical_dumps({
        "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": str(catalogue), **journalled.directories(str(catalogue)),
        "admin_socket": str(directory / "admin.sock"), "heartbeat_interval": 5, "heartbeat_deadline": 15,
        "auth": "none", "node_auth": "none",
    }))
    return str(path)


def _rows(path: str | Path, sql: str) -> list[tuple]:
    with closing(sqlite3.connect(f"{Path(path).as_uri()}?mode=ro", uri=True)) as conn:
        return conn.execute(sql).fetchall()


# ---- the migration ----------------------------------------------------------------------------------


def _b1s(directory) -> object:
    """A drained catalogue of a1's as b1 left it, which is what this build upgrades."""
    path = _catalogue(directory)
    with contextlib.closing(store.open_connection(path)) as conn:
        store.migrate(conn, store.MIGRATIONS[:2])
    return path


def test_a_drained_b1_catalogue_is_upgraded_by_the_start_with_every_row_kept(short):
    path = _b1s(short)
    tables = {table: _rows(path, f"SELECT * FROM {table}") for table in store.V1_TABLES}
    served: list[str] = []

    async def serve(controller, config, ledger) -> None:
        served.append("controller")

    for _ in range(2):  # the second start finds version 3
        assert start.main([_config(short, path)], serve=serve) == 0
    assert served == ["controller", "controller"]
    assert frames.PROTOCOL_VERSION == 3 and frames.SUPPORTED_VERSIONS == (3,)
    for table, rows in tables.items():
        if table == "catalogue_meta":
            continue
        width = len(rows[0]) if rows else 0
        assert [row[:width] for row in _rows(path, f"SELECT * FROM {table}")] == rows, table
    assert _rows(path, "SELECT schema_version, generation FROM catalogue_meta") == [(3, 20)]
    assert _rows(path, "SELECT command_id, principal, principal_name, legacy FROM command_bindings") == [
        ("c-1", None, None, 1)
    ]
    assert SETTLED  # the fixture: one settled run with an answered command


def test_the_migrated_result_is_checked_before_the_ledger_exists(short, monkeypatch):
    path = _b1s(short)
    order: list[object] = []
    check, ledger = consistency.check_consistency, start.Ledger

    def checked(conn):
        order.append(conn.execute("SELECT schema_version FROM catalogue_meta").fetchone()[0])
        return check(conn)

    def made(conn, **given):
        order.append("ledger")
        return ledger(conn, **given)

    async def serve(controller, config, ledger) -> None:
        order.append("serve")

    monkeypatch.setattr(consistency, "check_consistency", checked)
    monkeypatch.setattr(start, "Ledger", made)
    for _ in range(2):  # the second start migrates nothing
        assert start.main([_config(short, path)], serve=serve) == 0
    # b1's catalogue is checked, then what the upgrade made of it, then what the start opens
    assert order == [2, 3, 3, "ledger", "serve", 3, 3, "ledger", "serve"]


def test_a_migration_whose_result_is_inconsistent_is_refused_and_leaves_b1s_version(short, capsys):
    path = _b1s(short)
    state = "SELECT type, name, sql FROM sqlite_master ORDER BY name"
    tables = [state, *(f"SELECT * FROM {table}" for table in store.V1_TABLES)]
    before = [_rows(path, sql) for sql in tables]
    served: list[str] = []

    async def serve(controller, config, ledger) -> None:
        served.append("controller")

    first, second, third = store.MIGRATIONS
    # the schema takes the row; only the check of the new version sees that the numbers do not start at 1
    gap = (
        "INSERT INTO audit_log (number, at, interface, outcome, count)"
        " VALUES (2, '2026-01-01T00:00:00+00:00', 'socket', 'refused', 1)"
    )
    broken = store.Migration(third.version, (*third.statements, gap), rebuilds=third.rebuilds)
    assert start.main([_config(short, path)], serve=serve, migrations=(first, second, broken)) == start.EXIT_REFUSED
    assert capsys.readouterr().err.startswith(
        "controller: upgrade_unfinished: the upgrade failed, and the next start continues it: audit_numbers: "
    )
    assert served == [] and not (short / "admin.sock").exists()
    assert [_rows(path, sql) for sql in tables] == before

    assert start.main([_config(short, path)], serve=serve) == 0
    assert served == ["controller"]


# ---- what a write commits ---------------------------------------------------------------------------


def _bindings(served: Served) -> list[tuple]:
    return served.rows(
        "SELECT request_id, principal, action, target, state, outcome FROM request_bindings ORDER BY rowid"
    )


def _log(served: Served) -> list[tuple]:
    return served.rows("SELECT principal, interface, action, target, request_id, outcome, reason FROM audit_log ORDER BY number")


@pytest.mark.parametrize("verb", ["register", "submit"])
def test_a_write_commits_its_effect_binding_and_row_once_and_a_retry_answers_it(short, verb):
    served = Served(short)
    arguments, target = {
        "register": ({"node": "node-a", "identity": "inst-a"}, "node-a"),
        "submit": ({"run": "run-1", "payload": {"events": 1}}, "run-1"),
    }[verb]
    before = served.generation()
    first = served.ask(verb, id="r-1", **arguments)
    assert first["ok"] and served.generation() == before + 1
    outcome = codec.canonical_dumps({name: value for name, value in first.items() if name != "ok"}).decode()
    assert _bindings(served) == [("r-1", "local", verb, target, "final", outcome)]
    assert _log(served) == [("local", "socket", verb, target, "r-1", "accepted", None)]
    effects = served.rows("SELECT * FROM nodes"), served.rows("SELECT * FROM jobs")

    assert served.ask(verb, id="r-1", **arguments) == first
    assert served.generation() == before + 2
    assert (served.rows("SELECT * FROM nodes"), served.rows("SELECT * FROM jobs")) == effects
    assert _log(served)[1:] == [("local", "socket", verb, target, "r-1", "replayed", None)]
    assert len(_bindings(served)) == 1


def test_a_retry_is_answered_under_the_stop_and_a_refused_write_binds_nothing(short):
    served = Served(short)
    first = served.ask("submit", id="r-1", run="run-1", payload={})
    served.write(("INSERT INTO stop VALUES (1, 'gen_ahead', '{}', 9)", ()))
    before = served.generation()
    assert served.ask("submit", id="r-1", run="run-1", payload={}) == first
    assert served.ask("submit", id="r-2", run="run-2", payload={}) == refused("stopped", 503)
    assert served.ask("submit", id="r-1", run="run-2", payload={}) == refused("command_id_reused", 409)
    assert served.generation() == before + 3
    assert [row[0] for row in _bindings(served)] == ["r-1"]
    assert [row[4:] for row in _log(served)[1:]] == [
        ("r-1", "replayed", None), ("r-2", "refused", "stopped"), ("r-1", "refused", "command_id_reused"),
    ]


def test_a_legacy_commands_id_is_taken_for_every_write(short):
    path = _b1s(short)
    served: list = []

    async def serve(controller, config, ledger) -> None:
        interface = admin_server.Admin(controller, ledger, catalogue=config["catalogue"])
        for request in (
            {"verb": "submit", "id": "c-1", "run": "run-9", "payload": {}},
            {"verb": "command", "id": "c-1", "run": "run-1", "kind": "note", "arguments": {}},
        ):
            served.append(await interface.handle(socket_line.line(request)))

    assert start.main([_config(short, path)], serve=serve) == 0
    assert served == [refused("command_id_reused", 409)] * 2


@pytest.mark.parametrize(
    ("kind", "reason"),
    [("made-up", "unknown_command_kind"), ("", "bad_request"), ("abort", "bad_request")],
    ids=["no-kind", "empty", "abort"],
)
def test_a_kind_is_judged_before_the_id_is_looked_up(short, kind, reason):
    served = Served(short)
    served.ask("submit", id="r-1", run="run-1", payload={})  # the id is bound to another request
    reply = served.ask("command", id="r-1", run="run-1", kind=kind, arguments={})
    assert reply == refused(reason, 400)
    assert served.audited()[1:] == [(None, "refused", reason)]


@pytest.mark.parametrize(("line", "row"), [
    (b'{"verb":"submit","id":"r-9","args":[]}', ("submit", None, "r-9")),
    (b'{"verb":"submit","id":"r-9","args":{"run":"run-1","payload":{"n":1.5}}}', ("submit", "run-1", "r-9")),
    (b'{"verb":"register","id":"r-9","node":"node-b","identity":"inst-b"}', ("register", None, "r-9")),
    (b'{"verb":"resume","id":7,"args":{"run":"run-1"}}', ("resume", "run-1", None)),
    (b'{"verb":"command","id":"r-9","args":{"run":"run-1","kind":"note","arguments":{}},"x":1}',
     ("note", "run-1", "r-9")),
    (b'{"verb":"command","id":"r-9","args":{"run":"run-1","kind":"free text","arguments":{}},"x":1}',
     (None, "run-1", "r-9")),
    (b'{"verb":"abort","id":"r-9","args":{"run":"run-1"}', ("abort", "run-1", "r-9")),
    (b'{"verb":"backup","id":"r-9","args":{"path":1.5}}', ("backup", None, "r-9")),
    (b'{"verb":"abort","verb":"submit","id":"r-9","args":{"run":"run-1"}}', (None, "run-1", "r-9")),
], ids=["args-no-object", "payload-refused", "flat", "id-no-string", "extra-member", "a-kind-not-listed", "cut-short",
        "backup", "two-verbs"])
def test_a_write_whose_line_is_refused_commits_its_row_and_binds_nothing(short, line, row):
    served = Served(short)
    before = served.generation()
    assert _over_the_socket(served, line) == refused("bad_request", 400)
    assert served.generation() == before + 1
    assert _log(served) == [("local", "socket", *row, "refused", "bad_request")]
    assert _bindings(served) == [] and served.rows("SELECT * FROM jobs") == []
    assert served.consistent() == []


def _over_the_socket(served: Served, line: bytes) -> dict:
    """The reply to one line written to the real admin socket."""

    async def scenario() -> dict:
        path = str(served.directory / "s")
        async with await admin_server.serve(served.admin, path):
            reader, writer = await asyncio.open_unix_connection(path)
            writer.write(line + b"\n")
            reply = await reader.readline()
            writer.close()
            return json.loads(reply)

    return asyncio.run(scenario())


def test_a_line_with_a_token_is_refused_under_auth_none(short):
    served = Served(short)
    line = socket_line.wire.encode_line("nodes", {}, token="t")
    assert served.raw(line) == refused("bad_credential_shape", 400)


def test_a_backup_is_journalled_and_its_retry_makes_no_file(short):
    served = Served(short)
    target = served.directory / "copy.db"
    before = served.generation()
    assert served.ask("backup", id="b-1", path=str(target)) == {"ok": True, "path": str(target)}
    assert served.generation() == before + 2
    assert [row[5:] for row in _log(served)] == [("started", None), ("succeeded", None)]
    target.unlink()
    assert served.ask("backup", id="b-1", path=str(target)) == {"ok": True, "path": str(target)}
    assert not target.exists() and served.generation() == before + 3

    target.write_bytes(b"there")  # a file already there is the bound outcome
    for _ in range(2):
        assert served.ask("backup", id="b-2", path=str(target)) == refused("backup_target", 400)
    assert _bindings(served)[1][4:] == ("final", '{"outcome":"failed","reason":"backup_target"}')
    # what the path alone rules out binds nothing
    assert served.ask("backup", id="b-3", path="relative.db") == refused("backup_target", 400)
    assert [row[0] for row in _bindings(served)] == ["b-1", "b-2"]
    assert served.consistent() == []


def test_a_retry_of_a_running_backup_is_pending_and_a_start_records_it_indeterminate(short, monkeypatch):
    served = Served(short)
    target = str(served.directory / "copy.db")
    seen: list = []

    async def scenario() -> None:
        loop = asyncio.get_running_loop()

        def copy(catalogue, path):
            retry = socket_line.line({"verb": "backup", "id": "b-1", "path": path})
            seen.append(asyncio.run_coroutine_threadsafe(served.admin.handle(retry), loop).result())
            raise ProcessEnded  # inside the copy

        monkeypatch.setattr(admin_server.backup, "backup", copy)
        with pytest.raises(ProcessEnded):
            await served.admin.handle(socket_line.line({"verb": "backup", "id": "b-1", "path": target}))

    asyncio.run(scenario())
    assert seen == [{"ok": True, "state": "pending"}]
    served.conn.close()
    start.recover_backups(served.controller, _reopened(served))
    assert served.ask("backup", id="b-1", path=target) == {"ok": True, "state": "indeterminate"}
    assert not Path(target).exists() and served.consistent() == []


def _reopened(served: Served):
    served.conn = start.open_catalogue(served.path)
    served.ledger = type(served.ledger)(served.conn)
    served.admin = admin_server.Admin(served.controller, served.ledger, catalogue=served.path)
    return served.ledger


# ---- from the socket to the engine, over real processes ---------------------------------------------


def _request_rows(one: Loopback) -> list[tuple]:
    return _rows(
        one.directory / "catalogue.db",
        "SELECT request_id, principal, action, target, state FROM request_bindings ORDER BY rowid",
    )


def _record(one: Loopback, *parts: str) -> dict:
    found = read_record(one.directory.joinpath(*parts), None)
    assert found is not None
    return found


def _logged(one: Loopback, command: str) -> Path:
    return one.directory / "state" / "commands" / f"{hashlib.sha256(command.encode()).hexdigest()}.json"


def _spy(one: Loopback) -> list[dict]:
    """Every frame that passes the relay from here on."""
    passed: list[dict] = []

    def look(data) -> bool:
        passed.append(codec.decode(data))
        return False

    one.relay.proxy.set_mode("drop", match=look)
    return passed


async def _launcher_started(one: Loopback) -> None:
    """Start the launcher and return once it takes connections: a worker that scans before then says a
    failed scan's hello and dials again. A killed launcher leaves its socket file, so that the file is
    there says nothing."""
    one.spawn("launcher")

    def taking() -> bool | None:
        assert one.processes["launcher"].poll() is None, one.logs()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            try:
                probe.connect(str(one.directory / "launcher.sock"))
            except (FileNotFoundError, ConnectionRefusedError):
                return None
        return True

    await wait_for_event_async(taking, what="the launcher to take connections")


async def _restarted_controller(one: Loopback) -> None:
    one.kill("controller")
    await one.start_controller()
    await one.linked()


async def test_a_command_carries_its_principal_from_the_socket_to_the_engine() -> None:
    async with loopback() as one:
        await one.join()
        await one.linked()
        passed = _spy(one)
        await one.ask("submit", id="s-1", run=RUN, payload=HELD, node=NODE)
        engine = await one.held()
        assert (await one.command("c-1", "note"))["result"] == 1

        catalogue = one.directory / "catalogue.db"
        assert _rows(catalogue, "SELECT principal, principal_name, legacy FROM command_bindings") == [
            ("local", "local", 0)
        ]
        [frame] = [sent for sent in passed if sent["type"] == "command"]
        assert frame["principal"] == WHO
        logged = read_record(_logged(one, "c-1"), None)
        assert logged["binding"]["principal"] == WHO
        inbox = Path(engine_records.inbox_dir(one.run_dir, 1)) / engine_records.command_name("c-1")
        assert command_records.read_inbox(inbox)["principal"] == WHO
        [applied] = [r for r in read_oracle(one.run_dir) if r["record"] == "command"]
        assert (applied["command"], applied["principal"]) == ("c-1", WHO)

        # the worker's manifest carries it too, and the controller finds the binding equal to its own
        one.kill("worker")
        await one.unlinked()
        passed.clear()
        one.spawn("worker")
        await one.linked()
        [hello] = [sent for sent in passed if sent["type"] == "hello"]
        [entry] = [e for e in hello["entries"] if e["entry"] == "assignment"]
        assert [c["binding"]["principal"] for c in entry["commands"]] == [WHO]
        catalogue_now = one.look("catalogue")
        assert (catalogue_now["stop"], catalogue_now["holds"]) == (None, [])

        # the assignment's record says its engine records history, and it does
        [assignment] = (one.directory / "state" / "assignments").glob("*.json")
        assert read_record(assignment, None)["history"] is True
        await one.command("release", "release")
        await one.completed(final=HELD["events"])
        assert (one.run_dir / "iterations" / "0001" / "output.jsonl").is_file()
        assert json.loads((one.run_dir / "status.json").read_bytes())["state"] == "succeeded"
        assert engine["assignment"] == _record(one, "state", "assignments", assignment.name)["assignment"]


async def test_every_socket_write_leaves_a_catalogue_that_starts_again() -> None:
    async with loopback() as one:
        await one.join()  # register
        await _restarted_controller(one)
        await one.ask("submit", id="s-1", run=RUN, payload=HELD, node=NODE)
        await _restarted_controller(one)
        await one.held()
        await one.command("c-1", "note")
        await _restarted_controller(one)
        assert (await one.ask("backup", id="b-1", path=str(one.directory / "copy.db")))["ok"]
        await _restarted_controller(one)
        assert (await one.ask("abort", id="a-1", run=RUN))["ok"]
        await wait_for_event_async(
            lambda: one.look("catalogue")["completion_pending"] or None, what="the abort to settle"
        )
        await _restarted_controller(one)
        resumed = await one.ask("resume", id="m-1", run=RUN)
        assert resumed["ok"] and resumed["epoch"] == 2
        await _restarted_controller(one)
        assert await one.ask("resume", id="m-1", run=RUN) == resumed
        assert await one.ask("submit", id="s-2", run=RUN, payload={}) == refused("run_owned", 409)
        await _restarted_controller(one)
        assert [row[:3] for row in _request_rows(one)][1:] == [
            ("s-1", "local", "submit"), ("c-1", "local", "note"), ("b-1", "local", "backup"),
            ("a-1", "local", "abort"), ("m-1", "local", "resume"),
        ]
        assert one.look("catalogue")["stop"] is None


async def test_an_a1_record_beside_a_new_one_survives_a_restart_of_every_part() -> None:
    async with loopback() as one:
        await one.join()
        await one.linked()
        await one.ask("submit", id="s-1", run=RUN, payload=HELD, node=NODE)
        engine = await one.held()
        assert (await one.command("new", "note"))["result"] == 1
        for role in ("worker", "controller"):
            one.kill(role)

        # "old": an answered command as a1 recorded it, in the catalogue, migrated, and in the worker's log
        reply = {"answer": "ok", "result": 7, "source": "engine"}
        catalogue = one.directory / "catalogue.db"
        journalled.plant(catalogue, (
            "INSERT INTO command_bindings VALUES ('old', ?, 1, ?, 'note', '{}', 1 + (SELECT issue_generation"
            " FROM assignments), ?, NULL, NULL, 1)",
            (RUN, engine["assignment"], equality.answer_record(reply)),
        ))
        a1 = {"run": RUN, "epoch": 1, "assignment": engine["assignment"], "kind": "note", "arguments": "{}"}
        log = _logged(one, "old")
        write_record(log.with_suffix(".key"), {"command": "old", "run": RUN, "assignment": engine["assignment"]})
        write_record(log, {"command": "old", "state": "done", "binding": a1, "reply": {**reply, "result": "7"}})

        await one.start_controller()
        passed = _spy(one)
        one.kill("launcher")
        await _launcher_started(one)
        one.spawn("worker")
        await one.linked()
        [hello] = [sent for sent in passed if sent["type"] == "hello"]
        [entry] = [e for e in hello["entries"] if e["entry"] == "assignment"]
        assert {c["command"]: c["binding"]["principal"] for c in entry["commands"]} == {"old": None, "new": WHO}
        found = one.look("catalogue")
        assert (found["stop"], found["holds"]) == (None, [])
        assert _rows(catalogue, "SELECT command_id, principal, legacy FROM command_bindings ORDER BY rowid") == [
            ("new", "local", 0), ("old", None, 1)
        ]
        assert await one.ask("command", id="old", run=RUN, kind="note", arguments={}) == refused(
            "command_id_reused", 409
        )
        assert (await one.command("new", "note"))["result"] == 1
        assert (await one.command("after", "note"))["result"] == 2
        await one.command("release", "release")
        await one.completed(final=HELD["events"])


async def test_a_pending_assignment_started_after_a_restart_records_its_history() -> None:
    async with loopback() as one:
        await one.join()
        await one.linked()
        one.kill("launcher")
        await one.ask("submit", id="s-1", run=RUN, payload=HELD, node=NODE)
        records = one.directory / "state" / "assignments"

        def pending() -> str | None:
            found = [read_record(path, None) for path in records.glob("*.json")]
            return found[0]["state"] if found else None

        assert await wait_for_event_async(pending, what="the worker to record the assignment") == "pending"
        one.kill("worker")
        await one.unlinked()
        one.spawn("launcher")
        one.spawn("worker")
        await one.linked()
        await one.held()
        assert (one.run_dir / "iterations" / "0001" / "output.jsonl").is_file()
        await one.command("release", "release")
        await one.completed(final=HELD["events"])


async def test_an_a1_assignment_record_keeps_saying_it_records_no_history(tmp_path) -> None:
    records = WorkerRecords(tmp_path)
    frame = manifests.assignment_frame(1)
    frame = {**frame, "payload": "{}", "sha256": manifests.SHA}
    del frame["stop_timeout_seconds"]  # the frame's, which no record takes
    (tmp_path / "assignments").mkdir()
    path = tmp_path / "assignments" / f"{hashlib.sha256(frame['assignment'].encode()).hexdigest()}.json"
    a1 = {**frame, "state": "pending", "completion": None, "reason": None}
    write_record(path, a1)
    assert records.assignment(frame["assignment"])["history"] is False
    assert read_record(path, None) == a1


async def test_a1s_refusal_evidence_is_carried_as_of_nobody(tmp_path) -> None:
    records = WorkerRecords(tmp_path)
    (tmp_path / "evidence").mkdir()
    binding = {"run": "run-1", "epoch": 1, "assignment": "a-1", "kind": "note", "arguments": "{}"}
    body = {"command": "c-1", "logged": binding, "received": {**binding, "kind": "release"}}
    write_record(tmp_path / "evidence" / "1.json", {
        "id": 1, "kind": "binding_refusal", "body": codec.canonical_dumps(body).decode(), "acked": False,
    })
    [entry] = records.evidence()
    assert [entry["body"][one]["principal"] for one in ("logged", "received")] == [None, None]
