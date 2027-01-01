"""The distributed controller's end-to-end suite in containers (PRD H.1, H.2), one a1 stack each.

The controller, the two nodes and the two clients run the tree's wheel, each in a container of its own,
on the stack's network. Both of the controller's listeners serve TLS by a throwaway CA of the stack,
``auth`` is ``token`` and ``node_auth`` is ``key``. A node is known by ``join`` with an enrolment token
that a client asks for, and its container runs the launcher, the paced fake engines and the worker in a
restart loop. A client's container has a volume of its own and nothing of the controller's or a node's:
it is given the CA's certificate, a token and a context, and does everything through
``python -m ralphd.dist.client``.

The four scenarios are `ralphd.testing.distfake.scenarios`, the same code that
``tests/component/distributed/test_dist_single_box.py`` runs on one machine; here is their setup. The
cases after them are the ones only the distributed setup has (H.2). Where a client or a worker is to
send nothing, the other end is a ``probe`` container that logs all it gets.

A controller restart is ``docker kill`` and ``docker start``; a node is taken offline by killing its
worker, which its loop starts again when it is brought back.
"""

from __future__ import annotations

import base64
import contextlib
import json
import subprocess
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any, TypeVar

import pytest

from ralphd.testing import l2
from ralphd.testing.distfake import scenarios
from ralphd.testing.l2.images import ImageSet, build_wheel
from ralphd.testing.l2.stack import (
    CA_FILE,
    FIRST_ADMIN,
    PROVISION,
    SCENARIO_DEADLINE_S,
    STATE_DIR,
    TLS_CERT,
    TLS_KEY,
    TRUST,
)
from tests.e2e.test_dist_l2_docker import _docker_up, timeline
from tests.event_wait import scaled, wait_for_event

pytestmark = [pytest.mark.docker, pytest.mark.ambient]

T = TypeVar("T")

CONTROLLER = "controller"
CLIENTS = ("client-1", "client-2")
PROBE = "probe"
NODES = scenarios.NODES  # a node's container is named by it
ROLES = {
    CONTROLLER: "dist-controller",
    **dict.fromkeys(NODES, "dist-worker"),
    **dict.fromkeys(CLIENTS, "dist-controller"),
    PROBE: "dist-controller",
}

LISTEN = 8765
API = 8443
WORKER_URL = f"wss://{CONTROLLER}:{LISTEN}"
API_URL = f"https://{CONTROLLER}:{API}"
HEARTBEAT = 1
DEADLINE = int(scaled(6))  # the heartbeat deadline, seconds
LOG_TIME = 8  # seconds of a scenario kept for printing logs on a failure
ENROL_TOKEN = f"{STATE_DIR}/enrol-token"
OFFLINE = f"{STATE_DIR}/offline"
RUNS = f"{STATE_DIR}/runs"
CONTEXT = "lab"

DENIED = 3  # the client's exit code of a refused credential or action

CONTROLLER_CONFIG = {
    "listen_host": "0.0.0.0", "listen_port": LISTEN, "tls_cert_file": TLS_CERT, "tls_key_file": TLS_KEY,
    "api_host": "0.0.0.0", "api_port": API, "api_host_names": [CONTROLLER],
    "api_tls_cert_file": TLS_CERT, "api_tls_key_file": TLS_KEY,
    "catalogue": f"{STATE_DIR}/db/catalogue.db", "admin_socket": f"{STATE_DIR}/admin.sock",
    "journal_dir": f"{STATE_DIR}/journal", "marks_dir": f"{STATE_DIR}/marks",
    "auth": "token", "node_auth": "key", "first_admin_file": FIRST_ADMIN,
    "heartbeat_interval": HEARTBEAT, "heartbeat_deadline": DEADLINE, "request_timeout": int(scaled(30)),
}
LAUNCHER_CONFIG = {
    "socket": f"{STATE_DIR}/launcher.sock", "run_root": RUNS,
    "engine_command": ["python", "-m", "ralphd.testing.distfake.paced", "1"], "launch_timeout": 600,
}
# once the node has joined: the launcher, then the worker, started again each time it ends unless the
# node is to be offline; its pid is in /state/worker.pid
NODE_LOOP = f"""
until [ -e {STATE_DIR}/joined ]; do sleep 0.1; done
python -m ralphd.dist.launcher {STATE_DIR}/launcher.json &
until [ -S {STATE_DIR}/launcher.sock ]; do sleep 0.1; done
while true; do
  if [ ! -e {OFFLINE} ]; then
    python -m ralphd.dist.worker {STATE_DIR}/worker.json &
    echo $! > {STATE_DIR}/worker.pid
    wait $!
  fi
  sleep 0.5
done
"""
# every process of a client that goes on says, to standard error, each answer it got and to what: under
# TLS nothing outside the client can see that its stream was answered
ANSWERS_SAID = """
import runpy, sys
from http.client import HTTPConnection
send, receive = HTTPConnection.request, HTTPConnection.getresponse
def request(self, method, url, *args, **kwargs):
    self.asked = url
    return send(self, method, url, *args, **kwargs)
def getresponse(self):
    answer = receive(self)
    print(f"test: answered {answer.status} {self.asked}", file=sys.stderr, flush=True)
    return answer
HTTPConnection.request, HTTPConnection.getresponse = request, getresponse
runpy.run_module("ralphd.dist.client", run_name="__main__", alter_sys=True)
"""
# the files under a directory, by name, as JSON
TREE = """
import base64, json, pathlib, sys
root = pathlib.Path(sys.argv[1])
json.dump({p.relative_to(root).as_posix(): base64.b64encode(p.read_bytes()).decode()
           for p in root.rglob("*") if p.is_file()}, sys.stdout)
"""
# The other end of a client or a worker that is to send nothing more. It logs, by port, everything it
# gets. 9000, TLS: it answers `meta` as a controller does and every other request with a redirect to
# 9001. 9001 and 9100, no TLS, and 9002, TLS: they only listen.
PROBE_SERVER = f"""
import socket, ssl, threading
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain("{TLS_CERT}", "{TLS_KEY}")
said = threading.Lock()

def say(*words):
    with said:
        print(*words, flush=True)

def requests(held, port):
    data = b""
    while True:
        while b"\\r\\n\\r\\n" not in data:
            more = held.recv(65536)
            if not more:
                return data
            data += more
        head, _, data = data.partition(b"\\r\\n\\r\\n")
        lines = head.decode("latin-1").split("\\r\\n")
        fields = {{name.lower(): value.strip() for name, _, value in (one.partition(":") for one in lines[1:])}}
        length = int(fields.get("content-length", 0))
        while len(data) < length:
            data += held.recv(65536)
        data = data[length:]
        method, path = lines[0].split()[:2]
        say("request", port, method, path, "credential" if "authorization" in fields else "bare")
        if path == "/api/v1/meta":
            body = b'{{"controller_id": "{'0' * 32}"}}'
            held.sendall(b"HTTP/1.1 200 OK\\r\\nContent-Length: %d\\r\\n\\r\\n%s" % (len(body), body))
        else:
            held.sendall(b"HTTP/1.1 307 Temporary Redirect\\r\\nLocation: https://{PROBE}:9001/elsewhere"
                         b"\\r\\nContent-Length: 0\\r\\n\\r\\n")

def serve(port, secured, answering):
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("0.0.0.0", port))
    listener.listen(16)
    say("listening", port)
    while True:
        held = listener.accept()[0]
        held.settimeout(20)
        say("connected", port)
        got = b""
        try:
            if secured:
                held = context.wrap_socket(held, server_side=True)
            if answering:
                got = requests(held, port)
            else:
                while more := held.recv(65536):
                    got += more
        except OSError as error:
            say("broke", port, type(error).__name__)
        if got:
            say("got", port, len(got), got[:64])
        say("closed", port)
        held.close()

for port, secured, answering in ((9000, True, True), (9001, False, False), (9002, True, False), (9100, False, False)):
    threading.Thread(target=serve, args=(port, secured, answering)).start()
"""
# a connection of the test's own, after which the port has logged whatever came before it
MARK = """
import socket, sys
held = socket.create_connection((sys.argv[1], int(sys.argv[2])))
held.sendall(b"mark")
held.close()
"""


@pytest.fixture(scope="module")
def built(tmp_path_factory) -> tuple[l2.Placement, ImageSet]:
    if not _docker_up():
        pytest.skip("no docker daemon")
    placement = l2.Placement.load()
    wheel = build_wheel(tmp_path_factory.mktemp("dist-wheel"))
    images = ImageSet.plan(placement, wheel=wheel, work_dir=tmp_path_factory.mktemp("dist-ctx"),
                           roles=sorted(set(ROLES.values())))
    return placement, images


class Followed:
    """A client that goes on, its two streams kept in files of the test's."""

    def __init__(self, process: subprocess.Popen, out: Path, err: Path) -> None:
        self.process = process
        self.out = out
        self.err = err

    def output(self) -> bytes:
        return self.out.read_bytes()

    def said(self) -> str:
        return self.err.read_text(errors="replace")

    def code(self) -> int | None:
        return self.process.poll()

    def answered(self) -> bool:
        return any(
            line.startswith("test: answered 200 ") and "/stream" in line for line in self.said().splitlines()
        )


class Client:
    """The client of one container. Its home, and all it writes, is on that container's volume."""

    scratch = STATE_DIR

    def __init__(self, suite: Suite, name: str) -> None:
        self.suite = suite
        self.name = name
        self.followed = 0

    def argv(self, *command: str, stdin: bool = False) -> list[str]:
        stack = self.suite.stack
        flags = ["-i"] if stdin else []
        return stack.dr(self.name).argv("exec", *flags, "-e", f"HOME={STATE_DIR}", stack.ids[self.name], *command)

    def run(self, *argv: str, stdin: bytes = b"") -> scenarios.Answer:
        done = subprocess.run(
            self.argv("python", "-m", "ralphd.dist.client", *argv, stdin=True), input=stdin,
            capture_output=True, timeout=scaled(60),
        )
        return scenarios.Answer(done.returncode, done.stdout, done.stderr.decode(errors="replace"))

    @contextlib.contextmanager
    def follow(self, *argv: str) -> Iterator[Followed]:
        self.followed += 1
        out, err = (self.suite.directory / f"{self.name}-{stream}-{self.followed}" for stream in ("out", "err"))
        with open(out, "wb") as to_out, open(err, "wb") as to_err:
            process = subprocess.Popen(
                self.argv("python", "-c", ANSWERS_SAID, *argv), stdin=subprocess.DEVNULL,
                stdout=to_out, stderr=to_err,
            )
            try:
                yield Followed(process, out, err)
            finally:
                process.kill()
                process.wait(scaled(60))

    def tree(self, directory: str) -> dict[str, bytes]:
        found = self.suite.stack.exec(self.name, "python", "-c", TREE, directory).stdout
        return {name: base64.b64decode(data) for name, data in json.loads(found).items()}


class Suite:
    """One stack as the scenarios' setup: what a scenario does not do through a client."""

    def __init__(self, stack: l2.DistStack, directory: Path) -> None:
        self.stack = stack
        self.directory = directory
        self.clients: tuple[Client, ...] = ()
        self.admin = ""  # the first admin's token
        self.ca = ""  # the certificate of the CA that signed the controller's
        self.controller_starts = 0

    def logs(self, name: str) -> str:
        found = self.stack.d(self.stack.endpoint).run("logs", self.stack.ids[name])
        return found.stdout + found.stderr

    def until(self, check: Callable[[], T | None], what: str) -> T:
        # it gives up early enough for the containers' logs still to be read
        return wait_for_event(check, what=what, bound=max(self.stack.remaining() - LOG_TIME, 1), interval=0.1)

    def put(self, name: str, path: str, text: str) -> None:
        """Write `text` to a file of `name`'s volume, closed to others."""
        self.stack.exec(name, "sh", "-c", 'umask 077; cat > "$1"', "sh", path, input=text)

    def provision(self, name: str, configs: Mapping[str, object], module: str, config: str) -> None:
        self.stack.exec(name, "python", "-c", PROVISION, STATE_DIR, module, config, input=json.dumps(configs))

    # ---- the controller ----------------------------------------------------------------------------

    def bring_up_controller(self) -> None:
        self.ca = self.stack.make_ca(CONTROLLER)
        self.stack.provision(CONTROLLER, {"controller": CONTROLLER_CONFIG}, "ralphd.dist.controller",
                             "controller")
        self.stack.run(CONTROLLER, "python", "-m", "ralphd.dist.controller", f"{STATE_DIR}/controller.json")
        self.listening()
        self.admin = self.stack.exec(CONTROLLER, "cat", FIRST_ADMIN).stdout.strip()

    def listening(self) -> None:
        """Wait until the latest start listens for workers and for clients."""
        self.controller_starts += 1

        def both():
            said = self.logs(CONTROLLER)
            return said.count("listening on ") >= 2 * self.controller_starts or None

        self.until(both, "the controller to listen")

    def stop_controller(self) -> None:
        self.stack.d(self.stack.endpoint).run("kill", self.stack.ids[CONTROLLER])

    def start_controller(self) -> None:
        self.stack.resume(CONTROLLER)
        self.listening()

    # ---- the clients -------------------------------------------------------------------------------

    def bring_up_client(self, name: str, token: str) -> Client:
        """A client's container with the stack's CA, `token` and a context of both."""
        self.stack.run(name, "sleep", "600")
        client = Client(self, name)
        self.stack.exec(name, "python", "-c", TRUST, STATE_DIR, input=self.ca)
        self.put(name, f"{STATE_DIR}/token", token + "\n")
        add = ("context", "add", CONTEXT, "--url", API_URL, "--ca-file", CA_FILE, "--token-file",
               f"{STATE_DIR}/token")
        scenarios.said(client, *add)
        scenarios.said(client, "context", "use", CONTEXT)
        return client

    def bring_up_clients(self) -> None:
        """Both clients, the second with an admin token that the first one made."""
        first = self.bring_up_client(CLIENTS[0], self.admin)
        made = scenarios.document(first, "token", "create", "second", "--role", "admin")
        self.clients = (first, self.bring_up_client(CLIENTS[1], made["token"]))
        self.assert_clients_hold_nothing_of_the_others()

    def assert_clients_hold_nothing_of_the_others(self) -> None:
        def mounted(name: str) -> set[str]:
            found = self.stack.d(self.stack.endpoint).out(
                "inspect", "--format", "{{json .Mounts}}", self.stack.ids[name])
            return {mount.get("Name") or mount["Source"] for mount in json.loads(found)}

        clients = [mounted(name) for name in CLIENTS if name in self.stack.ids]
        others = set().union(*(mounted(name) for name in self.stack.ids if name not in CLIENTS))
        assert all(volumes and not volumes & others for volumes in clients), (clients, others)

    # ---- the nodes ---------------------------------------------------------------------------------

    def join(self, node: str) -> None:
        """Make `node`'s installation, enrol it with a token a client asks for, and start it."""
        worker = {
            "node": node, "controller_url": WORKER_URL, "ca_file": CA_FILE,
            "state_dir": f"{STATE_DIR}/worker", "run_root": RUNS, "launcher_socket": f"{STATE_DIR}/launcher.sock",
            "heartbeat_interval": HEARTBEAT, "heartbeat_deadline": DEADLINE,
            "backoff_base": 1, "backoff_ceiling": 2, "retransmit_interval": 2,
        }
        self.stack.run(node, "sh", "-c", NODE_LOOP)
        self.stack.exec(node, "python", "-c", TRUST, STATE_DIR, input=self.ca)
        self.provision(node, {"worker": worker, "launcher": LAUNCHER_CONFIG}, "ralphd.dist.worker", "worker")
        made = scenarios.document(self.clients[0], "node", "token", node)
        self.put(node, ENROL_TOKEN, made["token"] + "\n")
        self.stack.exec(node, "python", "-m", "ralphd.dist.worker", "join", f"{STATE_DIR}/worker.json",
                        "--token-file", ENROL_TOKEN)
        self.stack.exec(node, "touch", f"{STATE_DIR}/joined")

    def take_offline(self, node: str) -> None:
        self.stack.exec(node, "sh", "-c", f'touch {OFFLINE} && kill -9 "$(cat {STATE_DIR}/worker.pid)"')

    def bring_back(self, node: str) -> None:
        self.stack.exec(node, "rm", OFFLINE)

    def allow(self, node: str, run: str, count: int) -> None:
        # as `paced.allow` writes it, without the start of an interpreter
        self.stack.exec(node, "sh", "-c", 'printf %s "$1" > "$2.new" && mv "$2.new" "$2"', "sh", str(count),
                        f"{RUNS}/{run}/allowed")

    # ---- the probe ---------------------------------------------------------------------------------

    def bring_up_probe(self) -> str:
        """The probe with a CA of its own, listening; that CA's certificate."""
        ca = self.stack.make_ca(PROBE)
        self.stack.run(PROBE, "python", "-c", PROBE_SERVER)
        self.until(lambda: self.logs(PROBE).count("listening ") == 4 or None, "the probe to listen")
        return ca

    def probed(self, port: int) -> list[str]:
        """What the probe's `port` logged, but that it listens."""
        said = [line.split() for line in self.logs(PROBE).splitlines()]
        return [" ".join([words[0], *words[2:]]) for words in said
                if len(words) > 1 and words[0] != "listening" and words[1] == str(port)]

    def assert_probe_got_nothing(self, port: int, sender: str) -> None:
        """All `port` ever got is the mark that `sender` now sends it."""
        self.stack.exec(sender, "python", "-c", MARK, PROBE, str(port))
        self.until(lambda: "closed" in self.probed(port) or None, "the probe to log the mark")
        assert self.probed(port) == ["connected", "got 4 b'mark'", "closed"], self.probed(port)


@contextlib.contextmanager
def stack_of(built: tuple[l2.Placement, ImageSet], directory: Path, *names: str) -> Iterator[Suite]:
    """A stack that may run the containers `names`, none started yet."""
    placement, images = built
    roles = {name: ROLES[name] for name in names}
    with l2.DistStack.up(placement, images, roles=roles, deadline=scaled(SCENARIO_DEADLINE_S)) as stack:
        one = Suite(stack, directory)
        try:
            yield one
        except BaseException:
            print(timeline(stack))
            for name in stack.ids:
                print(stack.log_tail(name, 60))
            raise


@contextlib.contextmanager
def controlled(built, directory: Path, *nodes: str, probe: bool = False) -> Iterator[Suite]:
    """The controller, both clients and `nodes` joined."""
    names = (CONTROLLER, *CLIENTS, *nodes, *([PROBE] if probe else []))
    with stack_of(built, directory, *names) as one:
        one.bring_up_controller()
        one.bring_up_clients()
        for node in nodes:
            one.join(node)
        yield one


# --- H.1: the four scenarios ---------------------------------------------------------------------------


@pytest.mark.parametrize("scenario", [
    scenarios.two_nodes, scenarios.aborted_and_resumed, scenarios.a_worker_offline, scenarios.a_controller_restart,
], ids=lambda scenario: scenario.__name__)
def test_a_scenario_in_containers(built, tmp_path, scenario: Callable[[scenarios.Setup], None]) -> None:
    with controlled(built, tmp_path, *NODES) as one:
        scenario(one)


# --- H.2: the distributed setup only -------------------------------------------------------------------


def _with_a_token_of(one: Suite, role: str) -> Client:
    """The second client, given a token of `role` in place of its own."""
    first, second = one.clients
    made = scenarios.document(first, "token", "create", role, "--role", role)
    one.put(second.name, f"{STATE_DIR}/token", made["token"] + "\n")
    assert scenarios.document(second, "whoami")["role"] == role
    return second


def _tokens(client: Client) -> list[dict[str, Any]]:
    return scenarios.document(client, "token", "ls")["items"]


def _admins_only(token_id: str) -> list[tuple[str, ...]]:
    """What only an admin does, as the client's verbs ask for it."""
    return [
        ("token", "create", "another", "--role", "viewer"), ("token", "ls"), ("token", "revoke", token_id),
        ("node", "token", "node-a"), ("node", "revoke", "node-a"), ("audit",),
    ]


def _writes_of_a_run() -> list[tuple[str, ...]]:
    return [
        ("start", "--run-id", "mine", "--node", "node-a"), ("resume", "mine"), ("abort", "mine"),
        ("steer", "mine", "go left"), ("budget", "mine", "+1"), ("answer", "mine", "--accept", "F1"),
        ("rule", "mine", "--file", f"{STATE_DIR}/token"), ("amend", "mine", "task", "text"),
    ]


def _refused_and_unchanged(one: Suite, client: Client, refused: list[tuple[str, ...]]) -> None:
    admin = one.clients[0]
    before = _tokens(admin)
    for argv in refused:
        scenarios.refusal(client, *argv, code=DENIED, reason="not_allowed")
    assert _tokens(admin) == before
    assert scenarios.rows(admin) == {}
    rows = scenarios.document(admin, "audit")["items"]
    reads = {("token", "ls"), ("audit",)}
    writes = [argv for argv in refused if argv[:2] not in reads and argv not in reads]
    assert sum(row["outcome"] == "refused" and row.get("reason") == "not_allowed" for row in rows) >= len(writes)


def test_a_viewer_s_actions_beyond_reading_are_refused(built, tmp_path) -> None:
    with controlled(built, tmp_path) as one:
        viewer = _with_a_token_of(one, "viewer")
        token_id = _tokens(one.clients[0])[0]["id"]
        _refused_and_unchanged(one, viewer, [*_writes_of_a_run(), *_admins_only(token_id)])
        for verb in ("runs", "nodes"):
            scenarios.said(viewer, verb)


def test_an_operator_s_admin_actions_are_refused(built, tmp_path) -> None:
    with controlled(built, tmp_path) as one:
        operator = _with_a_token_of(one, "operator")
        token_id = _tokens(one.clients[0])[0]["id"]
        _refused_and_unchanged(one, operator, _admins_only(token_id))
        scenarios.start(operator, "mine", "node-a")  # what an operator may do
        assert list(scenarios.rows(one.clients[0])) == []  # queued: no node has joined
        audited = scenarios.document(one.clients[0], "audit", "--target", "mine")["items"]
        assert [(row["action"], row["outcome"]) for row in audited] == [("submit", "accepted")], audited


def test_a_revoked_token_cuts_its_follower(built, tmp_path) -> None:
    node, run = NODES[0], "watched"
    with controlled(built, tmp_path, node) as one:
        admin = one.clients[0]
        one.until(lambda: scenarios.nodes(admin).get(node) or None, "the node to connect")
        watcher = _with_a_token_of(one, "viewer")
        [made] = [item for item in _tokens(admin) if item["name"] == "viewer"]
        scenarios.start(admin, run, node)
        scenarios.arrived(one, admin, run, 1)
        one.allow(node, run, 8)
        with watcher.follow("logs", run, "--follow") as follower:
            one.until(lambda: follower.output() or None, "the follower to have some of the log")
            assert follower.code() is None
            scenarios.said(admin, "token", "revoke", made["id"])
            one.until(lambda: None if follower.code() is None else True, "the follower to be cut")
            assert follower.code() == DENIED and "the stream ended: revoked" in follower.said(), follower.said()
            cut = follower.output()
        one.allow(node, run, scenarios.EVENTS)  # the run goes on to its end without it
        scenarios.verdict(admin, run, 1, "succeeded")
        assert scenarios.log(admin, run).startswith(cut) and len(cut) < len(scenarios.whole_log())
        scenarios.refusal(watcher, "runs", code=DENIED, reason="revoked")


def test_a_revoked_node_loses_its_link_and_is_refused(built, tmp_path) -> None:
    node = NODES[0]
    with controlled(built, tmp_path, node) as one:
        admin = one.clients[0]
        one.until(lambda: scenarios.nodes(admin).get(node) or None, "the node to connect")
        scenarios.said(admin, "node", "revoke", node)
        one.until(lambda: scenarios.nodes(admin) == {node: False} or None, "the node's link to end")
        refused = "worker: link refused: node_revoked"
        one.until(lambda: one.logs(node).count(refused) >= 2 or None, "the node to be refused again and again")
        assert scenarios.nodes(admin) == {node: False}


def test_a_client_with_the_wrong_ca_sends_nothing(built, tmp_path) -> None:
    with controlled(built, tmp_path, probe=True) as one:
        admin, other = one.clients
        other_ca = one.bring_up_probe()
        one.put(other.name, f"{STATE_DIR}/other-ca.pem", other_ca)
        # the controller, trusted by another CA; and a listener of another CA, trusted by the controller's
        for name, url, ca in (("wrong", API_URL, f"{STATE_DIR}/other-ca.pem"),
                              ("probed", f"https://{PROBE}:9002", CA_FILE)):
            scenarios.said(other, "context", "add", name, "--url", url, "--ca-file", ca, "--token-file",
                           f"{STATE_DIR}/token")
            answer = other.run("--controller", name, "start", "--run-id", "never", "--node", "node-a")
            assert answer.code == scenarios.UNREACHABLE, answer
            assert "CERTIFICATE_VERIFY_FAILED" in answer.said, answer
        assert scenarios.rows(admin) == {}
        assert scenarios.document(admin, "audit", "--target", "never")["items"] == []
        one.until(lambda: "closed" in one.probed(9002) or None, "the probe to log the client")
        # it connected, the handshake broke, and not one byte of a request came
        connected, broke, closed = one.probed(9002)
        assert (connected, closed) == ("connected", "closed") and broke.startswith("broke "), one.probed(9002)


def test_a_client_given_http_off_loopback_sends_nothing(built, tmp_path) -> None:
    with stack_of(built, tmp_path, CLIENTS[0], PROBE) as one:
        one.bring_up_probe()
        one.stack.run(CLIENTS[0], "sleep", "600")
        client = Client(one, CLIENTS[0])
        one.put(CLIENTS[0], f"{STATE_DIR}/token", "unsent-test-token\n")
        for verb in (("runs",), ("abort", "never")):
            answer = client.run("--controller", f"http://{PROBE}:9100", "--token-file", f"{STATE_DIR}/token", *verb)
            assert answer.code == scenarios.REFUSED and "plaintext_off_loopback" in answer.said, answer
        one.assert_probe_got_nothing(9100, CLIENTS[0])


def test_an_api_client_given_a_redirect_sends_nothing_further(built, tmp_path) -> None:
    with stack_of(built, tmp_path, CLIENTS[0], PROBE) as one:
        one.ca = one.bring_up_probe()  # the probe stands for the controller
        one.stack.run(CLIENTS[0], "sleep", "600")
        client = Client(one, CLIENTS[0])
        one.stack.exec(CLIENTS[0], "python", "-c", TRUST, STATE_DIR, input=one.ca)
        one.put(CLIENTS[0], f"{STATE_DIR}/token", "test-token\n")
        scenarios.said(client, "context", "add", CONTEXT, "--url", f"https://{PROBE}:9000", "--ca-file", CA_FILE,
                       "--token-file", f"{STATE_DIR}/token")
        answer = client.run("--controller", CONTEXT, "abort", "never")
        assert answer.code == scenarios.UNREACHABLE and "redirect" in answer.said, answer
        one.assert_probe_got_nothing(9001, CLIENTS[0])
        one.until(lambda: "closed" in one.probed(9000) or None, "the probe to log the client")
        assert one.probed(9000) == [
            "connected", "request GET /api/v1/meta bare", "request POST /api/v1/runs/never/abort credential",
            "closed",
        ], one.probed(9000)


def test_a_worker_given_a_redirect_sends_nothing_further(built, tmp_path) -> None:
    node = NODES[0]
    with stack_of(built, tmp_path, node, PROBE) as one:
        one.ca = one.bring_up_probe()
        one.stack.run(node, "sh", "-c", NODE_LOOP)
        one.stack.exec(node, "python", "-c", TRUST, STATE_DIR, input=one.ca)
        worker = {
            "node": node, "controller_url": f"wss://{PROBE}:9000", "ca_file": CA_FILE,
            "state_dir": f"{STATE_DIR}/worker", "run_root": RUNS, "launcher_socket": f"{STATE_DIR}/launcher.sock",
            "heartbeat_interval": HEARTBEAT, "heartbeat_deadline": DEADLINE,
            "backoff_base": 1, "backoff_ceiling": 2, "retransmit_interval": 2,
        }
        one.provision(node, {"worker": worker, "launcher": LAUNCHER_CONFIG}, "ralphd.dist.worker", "worker")
        one.stack.exec(node, "touch", f"{STATE_DIR}/joined")
        one.until(lambda: one.probed(9000).count("closed") >= 2 or None, "the worker to dial twice")
        one.take_offline(node)
        one.assert_probe_got_nothing(9001, node)
        # each dial is the upgrade alone: nothing follows it, and no websocket frame
        dials = [line for line in one.probed(9000) if line != "closed"]
        assert set(dials) == {"connected", "request GET / bare"}, one.probed(9000)
        said = one.logs(node)
        assert "worker: link failed: " in said and "HTTP 307" in said, said
