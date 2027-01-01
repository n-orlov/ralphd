"""The admin socket and its verbs (Decision 9), and registration (P.4).

The socket, its mode and the command line are those of a real ``python -m ralphd.dist.controller``
child. The verbs' answers and refusals are asked of the same `Admin` object in this process, on a real
catalogue and ledger; rows that other parts of the controller will write are written here through the
ledger. ``test_registration_crash`` kills a controller process inside a registration's commit: this
module run as a script is that process.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import os
import select
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist import admin
from ralphd.dist.controller import admin_server, start
from ralphd.dist.controller.controller import Controller, NodeLink
from ralphd.dist.controller.ledger import Decision, Ledger, Write
from ralphd.dist.protocol import codec, seam
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import consistency
from ralphd.testing.distfake import children as fake
from ralphd.testing.distfake.clock import FakeClock
from tests.event_wait import wait_bound, wait_for_event
from tests.component.distributed import journalled

pytestmark = pytest.mark.component

REPOSITORY = Path(__file__).resolve().parents[3]
TRAP = [sys.executable, "-m", "tests.component.distributed.test_dist_admin"]
CONTROLLER = [sys.executable, "-m", "ralphd.dist.controller"]
CLIENT = [sys.executable, "-m", "ralphd.dist.admin"]

BEFORE_COMMIT = "before_commit"
AFTER_COMMIT = "after_commit"

PAYLOAD = b"{}"
SHA = hashlib.sha256(PAYLOAD).hexdigest()


@pytest.fixture
def short():
    """A directory whose socket paths fit in a Unix socket address."""
    with tempfile.TemporaryDirectory(prefix="d-") as directory:
        yield Path(directory)


def _die(detail: str) -> None:
    raise AssertionError(f"the ledger died: {detail}")


class Served:
    """One initialised catalogue, its ledger and the admin interface over them."""

    def __init__(self, directory: Path) -> None:
        self.path = str(directory / "catalogue.db")
        self.directory = directory
        self.id = journalled.init_catalogue(self.path)
        self.conn = start.open_catalogue(self.path)
        self.ledger = Ledger(self.conn, die=_die)
        self.controller = Controller(clock=FakeClock(), node_auth="none")
        self.admin = admin_server.Admin(self.controller, self.ledger, catalogue=self.path)

    def raw(self, line: bytes | str) -> dict:
        return asyncio.run(self.admin.handle(line))

    def ask(self, verb: str, **arguments) -> dict:
        reply = self.raw(socket_line.line({**arguments, "verb": verb}))
        codec.canonical_dumps(reply)  # every reply can be sent
        return reply

    def audited(self) -> list[tuple]:
        """The action, outcome and reason of every audit row, in their order."""
        return self.ledger.read(lambda view: view.rows("SELECT action, outcome, reason FROM audit_log ORDER BY number"))

    def write(self, *statements: tuple[str, tuple]) -> None:
        self.ledger.transition(lambda view: Decision([Write(sql, params) for sql, params in statements]))

    def rows(self, sql: str) -> list[tuple]:
        return self.ledger.read(lambda view: view.rows(sql))

    def generation(self) -> int:
        return self.ledger.read(lambda view: view.generation)

    def consistent(self) -> list:
        verdict = consistency.classify_with_consistency(self.path)
        return [] if verdict.reason is None else [verdict.reason, verdict.detail]

    def register(self, node: str = "node-a", identity: str = "inst-a") -> None:
        assert self.ask("register", node=node, identity=identity) == {"ok": True, "node": node}

    def assign(
        self, run: str = "run-1", node: str = "node-a", identity: str = "inst-a", delivery: str = "accepted"
    ) -> str:
        """Submit `run` and write the assignment a dispatch would: returns its id."""
        job = self.ask("submit", run=run, payload={}, node=node)["job"]
        assignment = f"a-{run}"

        def decide(view):
            generation = view.next_generation
            return Decision([
                Write("INSERT INTO runs (run_id, owner_job, node, installation, created_generation) VALUES (?, ?, ?, ?, ?)", (run, job, node, identity, generation)),
                Write("DELETE FROM queue WHERE job_id = ?", (job,)),
                Write(
                    "INSERT INTO assignments VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)",
                    (assignment, run, job, node, identity, self.id, generation, PAYLOAD, SHA, delivery),
                ),
            ])

        self.ledger.transition(decide)
        return assignment

    def hold(self, run: str, cause: str = "unknown_run") -> None:
        def decide(view):
            generation = view.next_generation
            return Decision([
                Write("INSERT OR IGNORE INTO runs (run_id, created_generation) VALUES (?, ?)", (run, generation)),
                Write(
                    "INSERT INTO holds (run_id, cause, installation, evidence, generation) VALUES (?, ?, NULL, ?, ?)",
                    (run, cause, '{"seen":1}', generation),
                ),
            ])

        self.ledger.transition(decide)

    def stop(self) -> None:
        self.ledger.transition(lambda view: Decision([
            Write(
                "INSERT INTO stop (id, cause, evidence, generation) VALUES (1, ?, ?, ?)",
                ("gen_ahead", '{"gen_ahead":{"seen":9}}', view.next_generation),
            )
        ]))


@pytest.fixture
def served(short):
    served = Served(short)
    yield served
    served.conn.close()


def refused(reason: str, status: int) -> dict:
    return {"ok": False, "status": status, "reason": reason}


# --- the socket and the command line ------------------------------------------------------------------


def _configure(directory: Path) -> Path:
    config = directory / "controller.json"
    config.write_bytes(
        codec.canonical_dumps(
            {
                "listen_host": "127.0.0.1",
                "listen_port": 0,
                "catalogue": str(directory / "catalogue.db"), **journalled.directories(str(directory / "catalogue.db")),
                "admin_socket": str(directory / "admin.sock"),
                "heartbeat_interval": 5,
                "heartbeat_deadline": 15,
                "auth": "none",
                "node_auth": "none",
            }
        )
    )
    return config


def _default_sigint() -> None:
    signal.signal(signal.SIGINT, signal.SIG_DFL)


class Child:
    """A controller process on `directory`'s catalogue, waited for until it listens."""

    def __init__(self, directory: Path, argv: list[str]) -> None:
        self.log = directory / "controller.log"
        with open(self.log, "ab") as log:
            self.process = subprocess.Popen(  # noqa: PLW1509
                argv, cwd=REPOSITORY, stdout=subprocess.PIPE, stderr=log, preexec_fn=_default_sigint
            )
        assert select.select([self.process.stdout], [], [], wait_bound())[0], "the controller said nothing"
        said = self.process.stdout.readline()
        assert said.startswith(b"controller: listening on "), (said, self.log.read_text())
        self.port = int(said.rsplit(b":", 1)[1])

    def kill(self) -> None:
        self.process.kill()
        self.process.wait(timeout=wait_bound())
        self.process.stdout.close()


@pytest.fixture
def children():
    started: list[Child] = []

    def make(directory: Path, argv: list[str] | None = None) -> Child:
        started.append(Child(directory, argv or [*CONTROLLER, str(directory / "controller.json")]))
        return started[-1]

    yield make
    for child in started:
        if child.process.poll() is None:
            child.kill()


def _client(*argv: str) -> subprocess.CompletedProcess:
    return subprocess.run([*CLIENT, *argv], cwd=REPOSITORY, capture_output=True, text=True, timeout=wait_bound(), check=False)


def _connect(path: Path) -> socket.socket:
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(wait_bound())
    client.connect(str(path))
    return client


def test_the_admin_socket_is_private_and_takes_one_json_request_and_reply_per_line(short, children):
    _configure(short)
    journalled.init_catalogue(str(short / "catalogue.db"))
    path = short / "admin.sock"
    children(short)

    mode = os.stat(path).st_mode
    assert stat.S_ISSOCK(mode) and stat.S_IMODE(mode) == 0o600

    with _connect(path) as client:
        with client.makefile("rb") as replies:
            # three requests in one write are three replies, in order, on one connection
            registering = socket_line.line({"verb": "register", "node": "node-a", "identity": "inst-a"})
            client.sendall(registering + b'\nnot json\n' + socket_line.line({"verb": "nodes"}) + b'\n')
            answers = [json.loads(replies.readline()) for _ in range(3)]
            # a request with no end of line is none: nothing comes back
            client.sendall(socket_line.line({"verb": "register", "node": "node-b", "identity": "inst-b"}))
            client.shutdown(socket.SHUT_WR)
            assert replies.readline() == b""
    assert answers[:2] == [{"ok": True, "node": "node-a"}, refused("bad_request", 400)]
    assert [(n["node"], n["identity"]) for n in answers[2]["items"]] == [("node-a", "inst-a")]

    done = _client(str(path), "nodes")
    assert (done.returncode, done.stderr) == (0, "")
    assert [n["node"] for n in json.loads(done.stdout)["items"]] == ["node-a"]
    done = _client(str(path), "submit", '{"run":"run-1","payload":{"events":1}}')
    assert done.returncode == 0 and json.loads(done.stdout)["run"] == "run-1", done.stderr
    done = _client(str(path), "register", '{"node":"node-a","identity":"inst-z"}')
    assert (done.returncode, json.loads(done.stdout)) == (1, refused("node_registered", 409))
    assert done.stdout.count("\n") == 1


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["only-a-socket"],
        ["sock", "nodes", "{}", "extra"],
        ["sock", "nodes", "not json"],
        ["sock", "nodes", "[1]"],
        ["sock", "nodes", '{"verb":"register"}'],
        ["sock", "nodes"],  # nothing listens there
    ],
    ids=["none", "no-verb", "too-many", "not-json", "not-an-object", "a-verb-inside", "no-socket"],
)
def test_the_client_exits_2_when_it_cannot_ask(argv, short, monkeypatch, capsys):
    monkeypatch.chdir(short)
    assert admin.main(argv) == admin.EXIT_NO_ANSWER
    out, err = capsys.readouterr()
    assert out == "" and err


def test_the_client_exits_2_when_the_connection_closes_without_a_reply(short, capsys):
    async def scenario():
        async def hang_up(reader, writer):
            await reader.readline()
            writer.write(b'{"ok":tr')  # cut off inside the reply
            writer.close()

        async with await asyncio.start_unix_server(hang_up, path=str(short / "s")):
            return await asyncio.to_thread(admin.main, [str(short / "s"), "nodes"])

    assert asyncio.run(scenario()) == admin.EXIT_NO_ANSWER
    assert "without a reply" in capsys.readouterr().err


def test_a_request_too_long_to_store_is_refused_and_the_connection_ends(served, monkeypatch):
    # the bound is SQLite's own on one row, too long a line to send in a test
    assert served.conn.getlimit(sqlite3.SQLITE_LIMIT_LENGTH) - admin_server.MAX_REQUEST_BYTES == 1 << 20
    monkeypatch.setattr(admin_server, "MAX_REQUEST_BYTES", 4096)

    async def scenario():
        path = str(served.directory / "s")
        async with await admin_server.serve(served.admin, path):
            reader, writer = await asyncio.open_unix_connection(path)
            writer.write(b"x" * (admin_server.MAX_REQUEST_BYTES + 2))
            replies = [await reader.readline(), await reader.read()]
            writer.close()
            return replies

    reply, rest = asyncio.run(scenario())
    assert (json.loads(reply), rest) == (refused("bad_request", 400), b"")


# --- the verbs ----------------------------------------------------------------------------------------


def test_the_verbs_are_exactly_those_of_this_interface(served):
    assert set(admin.ADMIN_VERBS) == {
        "register", "submit", "resume", "command", "abort", "runs", "jobs", "assignments", "events", "commands", "nodes",
        "catalogue", "backup",
    }
    assert set(served.admin._verbs) == set(admin.ADMIN_VERBS)


def test_register_commits_the_identity_in_one_transition(served):
    before = served.generation()
    served.register()
    assert served.generation() == before + 1
    assert served.rows("SELECT name, installation, registered_generation FROM nodes") == [
        ("node-a", "inst-a", before + 1)
    ]
    assert served.consistent() == []


@pytest.mark.parametrize(
    ("node", "identity", "reason"),
    [
        ("node-a", "inst-a", "node_registered"),
        ("node-a", "inst-b", "node_registered"),
        ("node-b", "inst-a", "identity_registered"),
    ],
    ids=["again", "another-identity", "another-name"],
)
def test_register_refuses_a_second_registration(served, node, identity, reason):
    served.register()
    generation, nodes = served.generation(), served.rows("SELECT * FROM nodes")
    assert served.ask("register", node=node, identity=identity) == refused(reason, 409)
    assert (served.generation(), served.rows("SELECT * FROM nodes")) == (generation + 1, nodes)
    assert served.audited()[1:] == [("register", "refused", reason)]


def test_submit_queues_a_job_and_the_listing_shows_it(served):
    reply = served.ask("submit", run="run-1", payload={"events": 2, "b": [1]})
    assert reply == {"ok": True, "job": reply["job"], "run": "run-1"}
    pinned = served.ask("submit", run="run-2", payload={}, node="node-b")  # an absent node's job waits
    data = b'{"b":[1],"events":2}'
    assert served.rows("SELECT job_id, payload, payload_sha256, node FROM jobs ORDER BY submitted_generation") == [
        (reply["job"], data, hashlib.sha256(data).hexdigest(), None),
        (pinned["job"], PAYLOAD, SHA, "node-b"),
    ]
    assert served.rows("SELECT job_id, node FROM queue ORDER BY position") == [
        (reply["job"], None), (pinned["job"], "node-b")
    ]
    assert served.rows("SELECT * FROM runs") == []  # a run begins with its first assignment
    jobs = served.ask("jobs")
    assert [(j["job_id"], j["run_id"], j["node"]) for j in jobs["items"]] == [
        (reply["job"], "run-1", None), (pinned["job"], "run-2", "node-b")
    ]
    assert jobs["cursor"] is None
    assert [j["run_id"] for j in served.ask("jobs", run="run-2")["items"]] == ["run-2"]
    assert served.consistent() == []


@pytest.mark.parametrize(
    ("arguments", "reason", "status"),
    [
        ({"run": "", "payload": {}}, "bad_run", 400),
        ({"run": ".launcher", "payload": {}}, "bad_run", 400),
        ({"run": "a/b", "payload": {}}, "bad_run", 400),
        ({"run": "r" * 256, "payload": {}}, "bad_run", 400),
        ({"run": "run-9", "payload": "{}"}, "bad_request", 400),
        ({"run": "run-9", "payload": {}, "node": ""}, "bad_request", 400),
        ({"run": "run-9", "payload": {}, "node": 3}, "bad_request", 400),
        ({"run": "run-9"}, "bad_request", 400),
        ({"run": "run-9", "payload": {}, "job": "j"}, "bad_request", 400),
    ],
)
def test_submit_refuses_what_it_cannot_take(served, arguments, reason, status):
    before = served.generation()
    assert served.ask("submit", **arguments) == refused(reason, status)
    assert (served.generation(), served.rows("SELECT * FROM jobs")) == (before + 1, [])
    assert served.audited() == [("submit", "refused", reason)]


@pytest.mark.parametrize("size", [48 << 10, 128 << 10, 5 << 20], ids=["48K", "128K", "5M"])
def test_submit_takes_a_payload_of_any_size(served, size):
    """No size is refused here, over the socket or in the verb: the job is queued and stored whole."""
    payload = {"events": 1, "x": '"' * size}
    request = socket_line.line({"verb": "submit", "run": "run-1", "payload": payload})

    async def scenario():
        path = str(served.directory / "s")
        async with await admin_server.serve(served.admin, path):
            return await asyncio.to_thread(admin._ask, path, request)

    reply = codec.decode(asyncio.run(scenario()))
    assert reply == {"ok": True, "job": reply["job"], "run": "run-1"}
    data = codec.canonical_dumps(payload)
    (stored,) = served.rows("SELECT job_id, payload, payload_sha256 FROM jobs")
    assert stored == (reply["job"], data, hashlib.sha256(data).hexdigest())
    assert served.rows("SELECT job_id FROM queue") == [(reply["job"],)]
    assert served.consistent() == []


def test_a_second_job_for_a_run_is_refused(served):
    served.register()
    served.assign("run-1")
    assert served.ask("submit", run="run-2", payload={})["ok"]
    for run in ("run-1", "run-2"):  # assigned, and only queued
        before = served.generation()
        assert served.ask("submit", run=run, payload={}) == refused("run_owned", 409)
        assert served.generation() == before + 1
        assert served.audited()[-1] == ("submit", "refused", "run_owned")
    seam.reset_hits()
    with seam.disabled("owner_check"):
        assert served.ask("submit", run="run-2", payload={})["ok"]
    assert seam.bypassed() == {"owner_check": 1}


def test_a_held_run_takes_no_submission_and_others_do(served):
    served.hold("run-7")  # a run the catalogue knows by its hold alone
    before = served.generation()
    assert served.ask("submit", run="run-7", payload={}) == refused("held", 409)
    assert served.generation() == before + 1
    assert served.audited() == [("submit", "refused", "held")]
    assert served.ask("submit", run="run-8", payload={})["ok"]
    assert served.consistent() == []


# each case under the id it had as a flat a1 line. A write refused for its shape has its row, and a
# read its counted one; a line that names no verb has none
_MALFORMED = {
    "[]": (b"[]", 0),
    "{}": (b"{}", 0),
    '{"verb":1}': (b'{"verb":1,"args":{}}', 0),
    "": (b"", 0),
    '{"verb":"nodes","verb":"nodes"}': (b'{"verb":"nodes","verb":"nodes","args":{}}', 1),
    '{"verb":"nodes","extra":1}': (b'{"verb":"nodes","args":{},"extra":1}', 1),
    '{"verb":"register","node":"","identity":"i"}': (
        socket_line.line({"verb": "register", "node": "", "identity": "i"}), 1
    ),
    '{"verb":"register","node":"n","identity":""}': (
        socket_line.line({"verb": "register", "node": "n", "identity": ""}), 1
    ),
}


@pytest.mark.parametrize(("line", "rows"), list(_MALFORMED.values()), ids=list(_MALFORMED))
def test_a_malformed_request_is_bad_request(served, line, rows):
    before = served.generation()
    assert served.raw(line) == refused("bad_request", 400)
    assert served.generation() == before + rows
    action = "nodes" if b'"nodes"' in line else "register"
    assert served.audited() == [(action, "refused", "bad_request")] * rows


@pytest.mark.parametrize("verb", ["clear", "unhold", "init"])
def test_a_verb_the_interface_does_not_have_is_refused(served, verb):
    assert served.ask(verb) == refused("unknown_verb", 400)


def _events(served: Served, run: str, count: int) -> None:
    served.ledger.transition(lambda view: Decision([
        *[
            Write("INSERT INTO events VALUES (?, 1, ?, ?)", (run, seq, codec.canonical_dumps({"n": seq}).decode()))
            for seq in range(1, count + 1)
        ],
        Write("INSERT INTO event_cursors VALUES (?, 1, ?)", (run, count)),
    ]))


def test_runs_assignments_and_events_answer_in_pages(served):
    served.register()
    ids = [served.assign(f"run-{n}") for n in (1, 2, 3)]
    _events(served, "run-1", 5)
    first = served.ask("runs", limit=2)
    second = served.ask("runs", limit=2, cursor=first["cursor"])
    assert [r["run_id"] for r in first["items"] + second["items"]] == ["run-1", "run-2", "run-3"]
    assert (len(first["items"]), second["cursor"]) == (2, None)
    assert first["items"][0]["node"] == "node-a" and first["items"][0]["installation"] == "inst-a"
    assert [a["assignment_id"] for a in served.ask("assignments")["items"]] == ids
    assert [a["delivery"] for a in served.ask("assignments", run="run-2")["items"]] == ["accepted"]
    seen: list = []
    cursor = None
    while True:
        page = served.ask("events", run="run-1", limit=2, **({} if cursor is None else {"cursor": cursor}))
        seen += [(e["epoch"], e["seq"], e["content"]) for e in page["items"]]
        cursor = page["cursor"]
        if cursor is None:
            break
    assert seen == [(1, n, f'{{"n":{n}}}') for n in range(1, 6)]
    assert served.ask("events", run="unknown") == {"ok": True, "items": [], "cursor": None}


@pytest.mark.parametrize(
    ("verb", "arguments", "reason"),
    [
        ("events", {}, "run_required"),
        ("runs", {"limit": 0}, "bad_limit"),
        ("runs", {"limit": 101}, "bad_limit"),
        ("jobs", {"limit": "2"}, "bad_limit"),
        ("assignments", {"cursor": "nonsense"}, "bad_cursor"),
        ("runs", {"run": "run-1"}, "bad_request"),
    ],
)
def test_a_listing_that_names_no_page_is_refused(served, verb, arguments, reason):
    assert served.ask(verb, **arguments) == refused(reason, 400)


def test_nodes_shows_identity_link_eligibility_and_the_last_64_disconnects(served):
    served.register("node-a", "inst-a")
    served.register("node-b", "inst-b")
    causes = ("heartbeat_timeout", "closed", "error", "handshake_timeout")
    served.ledger.transition(lambda view: Decision([
        Write(
            "INSERT INTO node_disconnects (node, link, cause, at) VALUES (?, ?, ?, ?)",
            (node, link, causes[link % 4], f"t{link}"),
        )
        for node, links in (("node-a", range(1, 71)), ("node-x", range(71, 72)))
        for link in links
    ]))
    served.controller.links["inst-a"] = NodeLink(link=72, eligible=True, installation="inst-a", node="node-a")
    a, b, x = served.ask("nodes")["items"]
    assert (a["node"], a["identity"], a["eligible"], a["link"]) == ("node-a", "inst-a", True, 72)
    assert [d["link"] for d in a["disconnects"]] == list(range(7, 71))
    assert a["disconnects"][-1] == {"link": 70, "cause": causes[70 % 4], "at": "t70"}
    assert b == {
        "node": "node-b", "identity": "inst-b", "revoked": False, "eligible": False, "link": None, "disconnects": [],
        "manifest_bytes": None, "manifest_limit": 1024 * 1024, "manifest_warning": False, "refused": None,
    }
    # an unregistered name is known by its history alone
    assert (x["node"], x["identity"], [d["link"] for d in x["disconnects"]]) == ("node-x", None, [71])
    served.controller.links["inst-b"] = NodeLink(link=73, eligible=False, installation="inst-b", node="node-b")
    assert served.ask("nodes")["items"][1]["eligible"] is False


def test_catalogue_shows_the_stop_holds_assignments_and_pending_tuples(served):
    empty = served.ask("catalogue")
    assert empty == {
        "ok": True, "id": served.id, "generation": served.generation(), "stop": None,
        "holds": [], "assignments": [], "completion_pending": [],
    }
    served.register()
    assignment = served.assign()
    tuple_ = {"assignment": assignment, "epoch": 1, "outcome": "succeeded", "evidence": "child", "final": 0}
    served.write(
        ("INSERT INTO completion_pending VALUES (?, 'run-1', 1, 'succeeded', 'child', 0, ?)",
         (assignment, codec.canonical_dumps(tuple_).decode())),
    )
    served.hold("run-1", "history_conflict")
    held_at = served.generation()
    served.stop()
    reply = served.ask("catalogue")
    assert reply["generation"] == served.generation()
    assert reply["stop"] == {
        "causes": ["gen_ahead"], "evidence": {"gen_ahead": {"seen": 9}}, "generation": served.generation()
    }
    assert reply["holds"] == [
        {"run": "run-1", "cause": "history_conflict", "installation": None, "evidence": {"seen": 1},
         "generation": held_at}
    ]
    assert reply["assignments"] == [
        {"assignment": assignment, "run": "run-1", "epoch": 1, "node": "node-a", "delivery": "accepted"}
    ]
    assert reply["completion_pending"] == [
        {"assignment": assignment, "run": "run-1", "epoch": 1, "tuple": tuple_}
    ]


def test_backup_writes_a_copy_and_refuses_a_bad_target(served):
    served.register()
    target = str(served.directory / "copy.db")
    assert served.ask("backup", path=target) == {"ok": True, "path": target}
    with sqlite3.connect(target) as copy:
        assert store.catalogue_id(copy) == served.id
        assert copy.execute("SELECT name FROM nodes").fetchall() == [("node-a",)]
    for bad in (target, served.path, f"{served.path}-wal", "relative.db"):
        assert served.ask("backup", path=bad) == refused("backup_target", 400)


def test_a_backup_that_fails_is_answered(served, monkeypatch):
    def fail(catalogue, target):
        raise OSError("no space left")

    monkeypatch.setattr(admin_server.backup, "backup", fail)
    assert served.ask("backup", path=str(served.directory / "copy.db")) == refused("backup_failed", 500)


# --- the stop, and what no verb does ------------------------------------------------------------------

_EVERY_VERB = {
    "register": {"node": "node-z", "identity": "inst-z"},
    "submit": {"run": "run-new", "payload": {}},
    "command": {"id": "c-1", "run": "run-1", "kind": "note", "arguments": {}},
    "abort": {"id": "c-2", "run": "run-1"},
    "resume": {"run": "run-1"},
    "runs": {},
    "jobs": {},
    "assignments": {},
    "events": {"run": "run-1"},
    "commands": {"run": "run-1"},
    "nodes": {},
    "catalogue": {},
}


def test_under_the_stop_mutating_verbs_are_refused_and_reads_answer(served):
    served.register()
    served.assign()
    served.stop()
    before, rows = served.generation(), len(served.audited())
    assert set(_EVERY_VERB) | {"backup"} == set(admin.ADMIN_VERBS)
    for verb, arguments in _EVERY_VERB.items():
        reply = served.ask(verb, **arguments)
        if verb in ("register", "submit", "resume", "command", "abort"):
            assert reply == refused("stopped", 503), verb
        else:
            assert reply["ok"], verb
    assert served.ask("backup", path=str(served.directory / "copy.db"))["ok"]
    # the stop is told before anything else about the request
    assert served.ask("register", node="node-a", identity="inst-a") == refused("stopped", 503)
    # a row for each refused write, and two for the backup, which the stop lets through
    assert served.audited()[rows:] == [
        ("register", "refused", "stopped"), ("submit", "refused", "stopped"), ("note", "refused", "stopped"),
        ("abort", "refused", "stopped"), ("resume", "refused", "stopped"), ("backup", "started", None),
        ("backup", "succeeded", None), ("register", "refused", "stopped"),
    ]
    assert served.generation() == before + 8
    seam.reset_hits()
    with seam.disabled("stop_admission"):
        assert served.ask("submit", run="run-new", payload={})["ok"]
    assert seam.bypassed() == {"stop_admission": 1}


@pytest.mark.parametrize("stopped", [False, True], ids=["held", "held-and-stopped"])
def test_no_verb_clears_a_stop_or_a_hold(served, stopped):
    served.register()
    served.assign()
    served.hold("run-1", "history_conflict")
    served.hold("run-new")
    if stopped:
        served.stop()
    standing = (served.rows("SELECT * FROM stop"), served.rows("SELECT * FROM holds"))
    for verb, arguments in _EVERY_VERB.items():
        served.ask(verb, **arguments)
    served.ask("backup", path=str(served.directory / "copy.db"))
    assert (served.rows("SELECT * FROM stop"), served.rows("SELECT * FROM holds")) == standing


# --- a registration cut short -------------------------------------------------------------------------


@pytest.mark.parametrize("barrier", [BEFORE_COMMIT, AFTER_COMMIT])
def test_registration_crash(barrier, short, children):
    """The controller is killed inside a registration, on either side of its commit."""
    config = _configure(short)
    path = short / "admin.sock"
    journalled.init_catalogue(str(short / "catalogue.db"))
    os.mkfifo(short / fake.RELEASE_FIFO)
    trapped = children(short, [*TRAP, str(short), barrier, str(config)])
    with _connect(path) as client:
        client.sendall(socket_line.line({"verb": "register", "node": "node-a", "identity": "inst-a"}) + b"\n")
        wait_for_event(lambda: (short / fake.REACHED_FILE).exists() or None, what=f"the {barrier} barrier")
        trapped.kill()
        assert client.recv(1) == b""  # no reply: the operator cannot know what became of it

    children(short)  # an ordinary start accepts what the crash left

    def ask(verb: str, **arguments) -> dict:
        with _connect(path) as client, client.makefile("rb") as replies:
            client.sendall(socket_line.line({**arguments, "verb": verb}) + b"\n")
            return json.loads(replies.readline())

    registered = [(n["node"], n["identity"]) for n in ask("nodes")["items"]]
    if barrier == BEFORE_COMMIT:
        assert registered == []
        assert ask("register", node="node-a", identity="inst-a") == {"ok": True, "node": "node-a"}
    else:
        assert registered == [("node-a", "inst-a")]
        assert ask("register", node="node-a", identity="inst-a") == refused("node_registered", 409)
    # a wrong identity does not replace the registered one, and that one serves no other name
    assert ask("register", node="node-a", identity="inst-wrong") == refused("node_registered", 409)
    assert ask("register", node="node-b", identity="inst-a") == refused("identity_registered", 409)
    assert [(n["node"], n["identity"]) for n in ask("nodes")["items"]] == [("node-a", "inst-a")]


def _trapped_controller(directory: str, barrier_name: str, config: str) -> int:
    """A controller that stops for good at `barrier_name` of its first commit."""
    barrier = fake.Barrier(directory, barrier_name)

    class Trapped(sqlite3.Connection):
        def execute(self, sql, *parameters):
            if journalled.at_decision(self, sql):
                barrier.reach(BEFORE_COMMIT)
            if sql != "COMMIT":
                return super().execute(sql, *parameters)
            done = super().execute(sql, *parameters)
            barrier.reach(AFTER_COMMIT)
            return done

    journalled.say_decisions()
    return start.main([config], connect=functools.partial(sqlite3.connect, factory=Trapped, check_same_thread=False))


if __name__ == "__main__":
    sys.exit(_trapped_controller(*sys.argv[1:]))
