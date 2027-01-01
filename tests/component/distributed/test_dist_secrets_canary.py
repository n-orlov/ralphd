"""Secrets stay out (PRD G.5, B.5, B.7, C.1).

The controller, node-a's worker and launcher and a fake engine run as processes, under ``auth: token``
and ``node_auth: key``. Nodes enrol and are refused, the client makes tokens and writes, and requests
are refused with real tokens where no token belongs. Then every place a secret could have reached is
read: each process's output and arguments, the catalogue and its write-ahead log, a backup, the audit
rows, the API's answers and error bodies, and every other file of the deployment. A token is in its
creation answer and its file and nowhere else; a node's private key is in its key file alone.

The same reading then finds a canary planted in each of those places.
"""

from __future__ import annotations

import base64
import contextlib
import http.server
import os
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

from ralphd.dist.protocol import codec
from ralphd.dist.protocol import line as wire
from ralphd.dist.worker import keys
from tests.component.distributed import journalled, stores_agree
from tests.component.distributed.test_dist_stream_viewers import Processes
from tests.event_wait import wait_bound, wait_for_event

pytestmark = pytest.mark.component

REPOSITORY = Path(__file__).resolve().parents[3]
NODE, RUN = "node-a", "run-1"
KEY_FILES = (keys.CURRENT_FILE, keys.CANDIDATE_FILE)
# the places G.5 names, and the rest of the files of the deployment
PLACES = ("log", "arguments", "catalogue", "wal", "backup", "audit row", "answer", "error body")
FILE = "file"


# --- what is looked for --------------------------------------------------------------------------------


def parts(data: bytes) -> tuple[bytes, ...]:
    """Enough of either end of `data` that no chance text holds it, as it is."""
    return data[:16], data[-16:]


class Secret(NamedTuple):
    label: str
    forms: tuple[bytes, ...]

    def in_(self, data: bytes) -> bool:
        return any(form in data for form in self.forms)


def of_token(label: str, token: str) -> Secret:
    """A token by its secret part, which no id of it gives away, as text, as bytes and in base 64."""
    secret = token.rsplit("_", 1)[1]
    encoded = base64.b64encode(token.encode("ascii")).rstrip(b"=")
    return Secret(label, (*parts(secret.encode("ascii")), *parts(bytes.fromhex(secret)), *parts(encoded)))


def of_key(label: str, seed: bytes) -> Secret:
    """A private key as its bytes, as hex in either case and in base 64."""
    text = seed.hex()
    return Secret(label, (
        *parts(seed), *parts(text.encode("ascii")), *parts(text.upper().encode("ascii")),
        base64.b64encode(seed)[:20], base64.urlsafe_b64encode(seed)[:20],
    ))


def forged(catalogue: str, prefix: str = "rdc_t_") -> str:
    """A token of the right shape that no controller made."""
    return f"{prefix}{catalogue}_{secrets.token_hex(16)}_{secrets.token_hex(32)}"


class Held(NamedTuple):
    place: str
    name: str
    data: bytes
    allowed: frozenset[str] = frozenset()


def leaks(held: list[Held], looked_for: list[Secret]) -> set[tuple[str, str, str]]:
    """(place, name, secret) of every secret where it is not allowed to be."""
    return {
        (one.place, one.name, secret.label)
        for one in held for secret in looked_for
        if secret.label not in one.allowed and secret.in_(one.data)
    }


# --- the deployment ------------------------------------------------------------------------------------


class World:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.processes = Processes(directory)
        self.said: list[Held] = []  # what was answered and what a command was given and said
        self.tokens: dict[str, str] = {}  # label -> token
        self.files: dict[str, str] = {}  # file, from the directory -> the label it may hold
        self.keys: dict[bytes, str] = {}  # seed -> label
        self.asked = 0
        self.api = self.worker_port = 0
        self.environment = {
            name: value for name, value in os.environ.items() if not name.startswith("RALPHD_")
        } | {"HOME": str(directory / "home")}

    def looked_for(self) -> list[Secret]:
        return [
            *(of_token(label, token) for label, token in self.tokens.items()),
            *(of_key(label, seed) for seed, label in self.keys.items()),
        ]

    def configure(self, name: str, **config: Any) -> str:
        path = self.directory / f"{name}.json"
        path.write_bytes(codec.canonical_dumps(config))
        return str(path)

    def keep(self, label: str, token: str, file: str | None = None) -> str:
        """Know `token` as `label`, and write it to its file."""
        file = file or f"{label}.token"
        self.tokens[label] = token
        self.files[file] = label
        path = self.directory / file
        if not path.exists():
            path.touch(mode=0o600)
            path.write_text(token + "\n", encoding="ascii")
        return str(path)

    def note_keys(self) -> None:
        for name in KEY_FILES:
            path = self.directory / "state" / name
            if path.exists():
                seed = bytes.fromhex(codec.decode(path.read_bytes())["private_key"])
                self.keys.setdefault(seed, f"key {len(self.keys) + 1}")

    def command(
        self, module: str, *arguments: str, code: int = 0, creates: str | None = None,
        environment: dict[str, str] | None = None,
    ) -> str:
        """Run ``python -m ralphd.dist.<module>`` to its end. Its standard output is returned, and may
        hold the token `creates`, which the command makes."""
        argv = [sys.executable, "-m", f"ralphd.dist.{module}", *arguments]
        self.asked += 1
        name = f"{self.asked} {module}"
        self.said.append(Held("arguments", name, "\0".join(argv).encode()))
        done = subprocess.run(
            argv, cwd=REPOSITORY, stdin=subprocess.DEVNULL, capture_output=True,
            timeout=wait_bound(), env=self.environment | (environment or {}), check=False,
        )
        assert done.returncode == code, (arguments, done.returncode, done.stdout, done.stderr)
        self.said.append(Held("answer", name, done.stdout, frozenset({creates} if creates else ())))
        self.said.append(Held("log", name, done.stderr))
        return done.stdout.decode()

    def client(self, label: str, *arguments: str, **expected: Any) -> str:
        return self.command(
            "client", "--controller", f"http://127.0.0.1:{self.api}",
            "--token-file", str(self.directory / self.file_of(label)), *arguments, **expected,
        )

    def created(self, label: str, *arguments: str) -> str:
        """A token made by the client, whose answer is the one place that may tell it."""
        document = codec.decode(self.client("admin", *arguments, "--json", creates=label).encode())
        self.keep(label, document["token"])
        return document["id"]

    def file_of(self, label: str) -> str:
        return next(file for file, held in self.files.items() if held == label)

    def raw(self, request: bytes, *, port: int | None = None) -> int:
        """Send `request` as it is, and keep the whole answer. Its status, 0 when there was none."""
        self.asked += 1
        answer = b""
        with socket.create_connection(("127.0.0.1", port or self.api), timeout=wait_bound()) as asking:
            asking.sendall(request)
            with contextlib.suppress(ConnectionResetError):
                while more := asking.recv(65536):
                    answer += more
        status = int(answer.split(b" ", 2)[1]) if answer.startswith(b"HTTP/") else 0
        place = "answer" if 200 <= status < 300 else "error body"
        self.said.append(Held(place, f"{self.asked} {request.split(b' ', 1)[0]!r} {status}", answer))
        return status

    def ask(
        self, method: str, target: str, *headers: str, body: dict | None = None, port: int | None = None
    ) -> int:
        sent = b"" if body is None else codec.canonical_dumps(body)
        lines = [f"{method} {target} HTTP/1.1", "Host: 127.0.0.1", "Connection: close", *headers]
        if body is not None:
            lines += ["Content-Type: application/json", f"Content-Length: {len(sent)}"]
        return self.raw(("\r\n".join(lines) + "\r\n\r\n").encode() + sent, port=port)

    def line(self, data: bytes) -> dict:
        """One line of the admin socket, and its reply."""
        with socket.socket(socket.AF_UNIX) as asking:
            asking.settimeout(wait_bound())
            asking.connect(str(self.directory / "admin.sock"))
            asking.sendall(data + b"\n")
            with asking.makefile("rb") as replies:
                reply = replies.readline()
        found = codec.decode(reply)
        self.asked += 1
        self.said.append(Held("answer" if found["ok"] else "error body", f"{self.asked} socket", reply))
        return found

    def running(self) -> dict[int, bytes]:
        """The arguments of every process whose arguments name a path of this deployment."""
        mine, found = str(self.directory).encode(), {}
        for entry in os.listdir("/proc"):
            if entry.isdigit():
                with contextlib.suppress(OSError):
                    arguments = Path("/proc", entry, "cmdline").read_bytes()
                    if mine in arguments:
                        found[int(entry)] = arguments
        return found

    def note_arguments(self) -> None:
        self.said += [Held("arguments", f"process {pid}", data) for pid, data in self.running().items()]

    def read(self) -> list[Held]:
        """Every place as it stands now, what was said and noted so far included."""
        self.note_arguments()
        held = list(self.said)
        catalogue = self.directory / "catalogue.db"
        with contextlib.closing(sqlite3.connect(f"file:{catalogue}?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            rows = db.execute("SELECT * FROM audit_log ORDER BY number").fetchall()
        held += [Held("audit row", f"row {row[0]}", repr(row).encode("utf-8", "surrogatepass")) for row in rows]
        key_labels = frozenset(self.keys.values())
        for path in sorted(self.directory.rglob("*")):
            if not path.is_file():
                continue
            name = str(path.relative_to(self.directory))
            if name == catalogue.name:
                place, allowed = "catalogue", frozenset()
            elif name == f"{catalogue.name}-wal":
                place, allowed = "wal", frozenset()
            elif name.startswith("copy"):
                place, allowed = "backup", frozenset()
            elif name.endswith(".log"):
                place, allowed = "log", frozenset()
            elif path.parent.name == "state" and path.name in KEY_FILES:
                place, allowed = FILE, key_labels
            else:
                place, allowed = FILE, frozenset({self.files[name]} if name in self.files else ())
            with contextlib.suppress(FileNotFoundError):  # a temporary file that was renamed meanwhile
                held.append(Held(place, name, path.read_bytes(), allowed))
        return held


@pytest.fixture
def world():
    with tempfile.TemporaryDirectory(prefix="sc-") as short:  # a socket path is short
        one = World(Path(short))
        try:
            yield one
        finally:
            one.processes.close()


# --- what is done --------------------------------------------------------------------------------------


def start_controller(world: World) -> None:
    directory = world.directory
    config = world.configure(
        "controller", listen_host="127.0.0.1", listen_port=0, catalogue=str(directory / "catalogue.db"),
        **journalled.directories(directory / "catalogue.db"),
        admin_socket=str(directory / "admin.sock"), heartbeat_interval=1, heartbeat_deadline=30,
        auth="token", node_auth="key", api_host="127.0.0.1", api_port=0,
        first_admin_file=str(directory / "first-admin"),
    )
    world.command("controller", "--init", config)
    controller = world.processes.spawn("controller", sys.executable, "-m", "ralphd.dist.controller", config)

    def listening() -> list[int] | None:
        assert controller.poll() is None, world.processes.log("controller")
        ports = [
            int(line.rsplit(":", 1)[1]) for line in world.processes.log("controller").splitlines(keepends=True)
            if line.endswith("\n") and "listening on " in line
        ]
        return ports if len(ports) == 2 else None

    world.worker_port, world.api = wait_for_event(listening, what="the controller to listen")
    world.keep("admin", (directory / "first-admin").read_text(encoding="ascii").strip(), "first-admin")


def enrol(world: World, catalogue: str) -> str:
    """Node-a's enrolments, each refused one with a token that must not be told, and the worker's
    configuration."""
    directory = world.directory
    config = world.configure(
        "worker", node=NODE, controller_url=f"ws://127.0.0.1:{world.worker_port}",
        state_dir=str(directory / "state"), run_root=str(directory / "runs"),
        launcher_socket=str(directory / "l"), heartbeat_interval=1, heartbeat_deadline=30,
        backoff_base=1, backoff_ceiling=2, retransmit_interval=2,
    )
    world.command("worker", "--init", config)

    def join(label: str, *options: str, code: int = 0, file: str | None = None) -> None:
        world.command("worker", "join", *options, config, "--token-file",
                      str(directory / (file or world.file_of(label))), code=code)
        world.note_keys()

    world.created("enrol closed", "node", "token", NODE)
    world.created("enrol", "node", "token", NODE)  # which closes the one before
    world.keep("enrol forged", forged(catalogue, "rdc_n_"))
    world.keep("enrol elsewhere", forged(secrets.token_hex(16), "rdc_n_"))
    for label in ("enrol forged", "enrol closed", "enrol elsewhere"):
        join(label, code=1)
    join("admin", code=2)  # an API token is no enrolment token
    (directory / "junk.token").write_text(world.tokens["enrol"] + " trailing\n", encoding="ascii")
    world.files["junk.token"] = "enrol"
    join("enrol", code=2, file="junk.token")
    join("enrol")
    join("enrol", "--rotate", code=1)  # it has been used
    world.created("enrol again", "node", "token", NODE)
    join("enrol again", "--rotate")
    for reason in ("enrolment_token_invalid", "enrolment_token_revoked", "enrolment_token_used"):
        assert f"an opening is refused: {reason}" in world.processes.log("controller")
    assert len(world.keys) >= 2  # one key enrolled, and another by the rotation
    return config


def run_the_node(world: World, config: str) -> None:
    directory = world.directory
    launcher = world.configure(
        "launcher", socket=str(directory / "l"), run_root=str(directory / "runs"),
        engine_command=[sys.executable, "-m", "ralphd.testing.distfake.engine"], launch_timeout=600,
    )
    world.processes.spawn("launcher", sys.executable, "-m", "ralphd.dist.launcher", launcher)
    wait_for_event(lambda: (directory / "l").exists() or None, what="the launcher's socket")
    world.processes.spawn("worker", sys.executable, "-m", "ralphd.dist.worker", config)

    def welcomed() -> bool | None:
        reply = world.line(wire.encode_line("nodes", {}, token=world.tokens["admin"]))
        return any(node["node"] == NODE and node["eligible"] for node in reply["items"]) or None

    wait_for_event(welcomed, what="node-a to be welcomed")


def writes(world: World) -> None:
    """Accepted writes by the client and by the socket, with tokens in the two ways either takes one."""
    admin = world.tokens["admin"]
    world.created("viewer", "token", "create", "viewer", "--role", "viewer")
    world.created("operator", "token", "create", "operator", "--role", "operator")
    revoked = world.created("revoked", "token", "create", "gone", "--role", "operator")
    world.client("admin", "token", "revoke", revoked)

    payload = world.directory / "payload.json"
    payload.write_text('{"events": 3, "hold_at": 3, "hold_timeout": 600}', encoding="ascii")
    world.client("operator", "start", "--run-id", RUN, "--node", NODE, "--payload", str(payload))

    def live() -> bool | None:
        found = (world.directory / "state" / "assignments").glob("[!.]*")
        return any(codec.decode(path.read_bytes()).get("state") == "live" for path in found) or None

    wait_for_event(live, what="the worker to have the run live")
    world.note_arguments()  # the engine's among them
    world.client("operator", "steer", RUN, "look again")
    reply = world.line(wire.encode_line(
        "command", {"run": RUN, "kind": "note", "arguments": {}}, token=world.tokens["operator"], request_id="note-1"
    ))
    assert reply["ok"], reply
    # the client by its environment
    world.command("client", "--controller", f"http://127.0.0.1:{world.api}", "whoami",
                  environment={"RALPHD_TOKEN": admin})
    world.command("admin", "--token-file", str(world.directory / "first-admin"),
                  str(world.directory / "admin.sock"), "runs")
    world.command("admin", str(world.directory / "admin.sock"), "nodes", environment={"RALPHD_TOKEN": admin})
    world.client("operator", "abort", RUN)


def refused_on_the_api(world: World, catalogue: str) -> None:
    world.keep("forged", forged(catalogue))
    world.keep("elsewhere", forged(secrets.token_hex(16)))
    held = world.tokens
    admin, viewer, operator = held["admin"], held["viewer"], held["operator"]
    bearer = "Authorization: Bearer "
    runs, tokens = "/api/v1/runs", "/api/v1/tokens"
    body = {"name": "n", "role": "admin"}

    def refused(status: int, method: str, target: str, *headers: str, **more: Any) -> None:
        assert world.ask(method, target, *headers, **more) == status, (method, len(headers), status)

    # in a query string
    refused(401, "GET", f"{runs}?token={admin}")
    refused(401, "GET", f"{runs}?access_token={viewer}")
    refused(400, "GET", f"{runs}?token={operator}", bearer + admin)
    refused(401, "POST", f"{tokens}?token={admin}", "Idempotency-Key: q-1", body=body)
    refused(400, "POST", f"{tokens}?token={admin}", bearer + admin, "Idempotency-Key: q-2", body=body)
    # a malformed header
    refused(401, "GET", runs, bearer + admin + " junk")
    refused(401, "GET", runs, bearer + viewer + ",")
    refused(400, "GET", runs, "Authorization: " + admin)
    refused(400, "GET", runs, "Authorization: Bearer" + operator)
    refused(400, "GET", runs, bearer + admin, bearer + viewer)
    refused(400, "GET", runs, f"Authorization : Bearer {admin}")  # no header at all to the server
    refused(400, "GET", runs, f"Bad {admin}: x")
    refused(400, "GET", runs, bearer + "x", " " + operator + "\x00")
    refused(401, "GET", runs, f"Cookie: token={admin}", f"X-Api-Key: {operator}")
    assert world.raw(f"GET {runs} HTTP/9\r\nAuthorization: Bearer {admin}\r\n\r\n".encode()) == 400
    # a wrong scheme
    for scheme, token in (("Basic", admin), ("Token", viewer), ("Digest", operator)):
        refused(400, "GET", runs, f"Authorization: {scheme} {token}")
    refused(400, "GET", runs, "Authorization: Basic " + base64.b64encode(admin.encode()).decode())
    # a wrong member
    refused(400, "POST", tokens, bearer + admin, "Idempotency-Key: m-1", body={**body, "token": viewer})
    refused(400, "POST", runs, bearer + admin, "Idempotency-Key: m-2",
            body={"run": "r", "payload": {}, "secret": operator})
    refused(400, "POST", tokens, bearer + admin, "Idempotency-Key: m-3", body={**body, "role": operator})
    refused(400, "POST", tokens, bearer + admin, "Idempotency-Key: m-4", body={**body, "name": viewer})
    refused(400, "POST", "/api/v1/nodes/enrolment-tokens", bearer + admin, "Idempotency-Key: m-5",
            body={"node": held["enrol again"]})
    # a token as a write's request id, which would be kept and sent to the worker
    refused(400, "POST", tokens, bearer + admin, f"Idempotency-Key: {viewer}", body=body)
    refused(400, "POST", f"{runs}/{RUN}/commands/note", bearer + operator, f"Idempotency-Key: {operator}",
            body={"arguments": {}})
    # who may not, and who is nobody
    refused(403, "POST", tokens, bearer + viewer, f"Idempotency-Key: {viewer}", body=body)
    refused(403, "GET", "/api/v1/audit", bearer + viewer)
    for label in ("revoked", "forged", "elsewhere"):
        refused(401, "GET", runs, bearer + held[label])
    # what the client is refused
    world.client("viewer", "steer", RUN, "no", code=3)
    world.client("revoked", "runs", code=3)
    world.client("forged", "runs", code=3)


def refused_on_the_socket(world: World) -> None:
    held = world.tokens
    admin, viewer = held["admin"], held["viewer"]

    def refused(line: dict | bytes) -> None:
        reply = world.line(line if isinstance(line, bytes) else codec.canonical_dumps(line))
        assert not reply["ok"], reply

    refused({"verb": "runs", "args": {"token": viewer}, "token": admin})
    refused({"verb": "runs", "args": {}, "tokens": admin})
    refused({"verb": viewer, "args": {}, "token": admin})
    refused({"verb": "runs", "args": {}, "token": "Bearer " + admin})
    refused({"verb": "runs", "args": {}, "token": [admin]})
    refused({"verb": "runs", "token": admin})
    refused(f'{{"verb":"runs","args":{{}},"token":"{admin}"'.encode())  # not an object
    refused(admin.encode())
    refused({"verb": "abort", "args": {"run": RUN}, "token": viewer, "id": viewer})
    refused({"verb": "abort", "args": {"run": RUN}, "token": admin, "id": admin})
    refused({"verb": "runs", "args": {}, "token": held["revoked"]})


def refused_by_the_worker_listener(world: World) -> None:
    admin, enrolment = world.tokens["admin"], world.tokens["enrol again"]
    port = world.worker_port
    world.ask("GET", f"/?token={enrolment}", f"Authorization: Bearer {admin}", port=port)
    world.raw(f"GET / HTTP/1.1\r\nAuthorization : {enrolment}\r\n\r\n".encode(), port=port)
    world.raw(f"{admin}\r\n\r\n".encode(), port=port)
    frames = (
        enrolment,
        codec.canonical_dumps({"type": "join", "token": enrolment}).decode(),
        codec.canonical_dumps({"type": "connect", "bogus": admin}).decode(),
    )
    for frame in frames:
        with connect(f"ws://127.0.0.1:{port}/?token={enrolment}", proxy=None, open_timeout=wait_bound(),
                     additional_headers={"Authorization": f"Bearer {admin}"}) as dialled:
            dialled.send(frame)
            with contextlib.suppress(ConnectionClosed):
                while True:
                    dialled.recv(timeout=wait_bound())


# --- the canaries --------------------------------------------------------------------------------------

PRINTS = (
    "import sys; print(sys.stdin.readline(), file=sys.stderr, flush=True); "
    "print('printed', file=sys.stderr, flush=True); sys.stdin.read()"
)


class Echo(http.server.BaseHTTPRequestHandler):
    """A server that answers a refusal holding what the test gave it."""

    said = b""

    def do_GET(self) -> None:
        self.send_response(401)
        self.send_header("Content-Length", str(len(self.said)))
        self.end_headers()
        self.wfile.write(self.said)

    def log_message(self, *args: Any) -> None:
        pass


def planted(world: World, catalogue: str) -> None:
    """A canary of its own in each place G.5 names, then the same reading as before."""
    stores_agree.CURRENT.damaged(world.directory / "catalogue.db")  # an audit row that no change made
    canaries = {place: forged(catalogue) for place in PLACES}
    seeds = {name: secrets.token_bytes(32) for name in ("key bytes", "key base64")}
    looked_for = [
        *(of_token(place, token) for place, token in canaries.items()),
        *(of_key(name, seed) for name, seed in seeds.items()),
    ]
    part = {place: token.rsplit("_", 1)[1] for place, token in canaries.items()}

    # an answer of the API, and an error body of a server that says too much
    world.client("admin", "token", "create", part["answer"], "--role", "viewer", "--json", creates="canary")
    assert world.ask("GET", "/api/v1/tokens", "Authorization: Bearer " + world.tokens["admin"]) == 200
    Echo.said = canaries["error body"].encode()
    with http.server.HTTPServer(("127.0.0.1", 0), Echo) as server:
        threading.Thread(target=server.handle_request, daemon=True).start()
        assert world.ask("GET", "/", port=server.server_address[1]) == 401

    # the catalogue, what a backup copies, the write-ahead log and an audit row
    with contextlib.closing(sqlite3.connect(world.directory / "catalogue.db", timeout=wait_bound())) as db:
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("CREATE TABLE canary (held TEXT)")

        def insert(text: str) -> None:
            with db:
                db.execute("INSERT INTO canary VALUES (?)", (text,))

        insert(canaries["catalogue"])
        insert(canaries["backup"])
        wait_for_event(
            lambda: db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0 or None,
            what="the write-ahead log to be checkpointed",
        )
        reply = world.line(wire.encode_line(
            "backup", {"path": str(world.directory / "copy-2.db")}, token=world.tokens["admin"],
            request_id="backup-2",
        ))
        assert reply["ok"], reply
        insert(canaries["wal"])
        with db:
            db.execute(
                "INSERT INTO audit_log (number, at, interface, outcome, target, count) "
                "SELECT max(number) + 1000, '2000-01-01', 'api', 'refused', ?, 1 FROM audit_log",
                (canaries["audit row"],),
            )

        # a process that is given one canary as an argument and prints another, and two private keys
        log = world.directory / "canary.log"
        with open(log, "ab") as output:
            process = subprocess.Popen(
                [sys.executable, "-c", PRINTS, str(world.directory), canaries["arguments"]],
                stdin=subprocess.PIPE, stdout=output, stderr=output,
            )
        try:
            process.stdin.write(canaries["log"].encode() + b"\n")
            process.stdin.flush()
            wait_for_event(lambda: b"printed" in log.read_bytes() or None, what="the canary to be printed")
            with open(log, "ab") as output:
                output.write(seeds["key bytes"] + b"\n" + base64.b64encode(seeds["key base64"]) + b"\n")
            found = {(place, label) for place, _, label in leaks(world.read(), looked_for)}
        finally:
            process.stdin.close()
            process.wait(wait_bound())

    assert {(place, place) for place in PLACES} <= found, sorted(found)
    assert {("log", "key bytes"), ("log", "key base64")} <= found


def test_a_secret_is_in_its_own_places_alone_and_the_search_finds_a_planted_one(world) -> None:
    start_controller(world)
    catalogue = world.tokens["admin"].split("_")[2]
    config = enrol(world, catalogue)
    run_the_node(world, config)
    writes(world)
    refused_on_the_api(world, catalogue)
    refused_on_the_socket(world)
    refused_by_the_worker_listener(world)
    reply = world.line(wire.encode_line(
        "backup", {"path": str(world.directory / "copy-1.db")}, token=world.tokens["admin"], request_id="backup-1"
    ))
    assert reply["ok"], reply
    assert world.ask("GET", "/api/v1/audit?order=newest", "Authorization: Bearer " + world.tokens["admin"]) == 200
    world.note_keys()
    looked_for = world.looked_for()
    held = world.read()

    assert leaks(held, looked_for) == set()

    # every place was there to be read
    sizes = {place: sum(len(one.data) for one in held if one.place == place) for place in PLACES}
    assert all(sizes.values()), sizes
    running = b"\n".join(one.data for one in held if one.place == "arguments")
    for module in (b"ralphd.dist.controller", b"ralphd.dist.worker", b"ralphd.dist.launcher", b"distfake.engine"):
        assert module in running, module
    # and each secret is where it belongs, as the search sees it
    by_label = {secret.label: secret for secret in looked_for}
    for file, label in world.files.items():
        assert by_label[label].in_((world.directory / file).read_bytes()), file
    creations = {label for one in held if one.place == "answer" for label in one.allowed
                 if by_label[label].in_(one.data)}
    assert creations == {"enrol closed", "enrol", "enrol again", "viewer", "operator", "revoked"}
    key_files = [(world.directory / "state" / name) for name in KEY_FILES]
    current = [path.read_bytes() for path in key_files if path.exists()]
    assert any(by_label[label].in_(data) for label in world.keys.values() for data in current)

    planted(world, catalogue)
