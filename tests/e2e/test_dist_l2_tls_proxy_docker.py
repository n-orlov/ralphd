"""A distributed run through a TLS-terminating proxy, under two link faults (PRD H.3).

The path is worker -> ``tlsproxy`` -> a route of the fault proxy in the cli container -> controller.
The worker dials ``wss://tlsproxy:8443`` and verifies it against the proxy's own root certificate,
copied into the worker before it starts. The controller serves the route in the clear
(``plaintext_behind_tls_proxy``), the worker proves its registered key, and every admin line carries the
first admin's token. The route holds an EOF or an error from either side while it
is faulted, so neither end learns of a fault but by its own heartbeat deadline.

Each scenario runs on its own stack. From a link that has carried events the route is faulted, the
engine is released to emit the rest of its events into the fault, both ends give the link up, and the
route passes again. Every time compared is read on the docker endpoint: the cli container's clock
around the control call, the daemon's stamp on the worker's log line and the controller's time in the
node's disconnect history.

Each cycle also loses a command's reply. A ``note`` is sent while the route passes, and the engine stops
at its response barrier with the note applied. The route is faulted, then the barrier released, so the
reply goes into the fault. The admin client gives up by its own timeout, and after the reconnect the same
id is asked again.

On a slow or loaded agent one end can stand still for seconds. Were that longer than the heartbeat
deadline before the route is faulted, the link the note was sent on would be given up by no doing of
the fault's. So the deadline, and the scenario's own with it, follows the wait scale.
"""

from __future__ import annotations

import contextlib
import json
import math
from collections.abc import Iterator
from datetime import datetime

import pytest

from ralphd.dist.protocol import engine_records
from ralphd.testing import l2
from ralphd.testing.l2.images import ImageSet, build_wheel
from ralphd.testing.l2.stack import PROXY_CONTROL_PORT, SCENARIO_DEADLINE_S, ProxyControl
from tests.e2e.test_dist_l2_docker import (
    ADMIN,
    AUTHENTICATED,
    CATALOGUE,
    STORES,
    CONTROLLER,
    HELD,
    LAUNCHER_CONFIG,
    NODE_LOOP,
    NODES,
    PORT,
    RUNS,
    STATE,
    Dist,
    _docker_up,
    timeline,
)
from tests.event_wait import scaled

pytestmark = [pytest.mark.docker, pytest.mark.ambient]

WORKER = "worker-a"
CLI = "cli"
TLSPROXY = "tlsproxy"
ROUTE = "controller"
URL = f"wss://{TLSPROXY}:8443"
ROOT_CERTIFICATE = "/data/caddy/pki/authorities/local/root.crt"
CA_FILE = "/state/proxy-root.crt"
HEARTBEAT = 2
# the heartbeat deadline and the handshake timeout, whole seconds: 6 on a fast agent
DEADLINE = math.ceil(scaled(6))
DETECTION = DEADLINE + HEARTBEAT  # a fault is found within this of its activation
EVENTS = 40  # more than the worker's window of unacknowledged frames
NOTE = "lost-reply"  # the command whose reply each fault swallows
# seconds the first request's client waits: long enough to apply the note and fault the route, and
# at every scale shorter than the controller's request timeout (30), so that the client is what ends
# the request
CLIENT_TIMEOUT = min(math.ceil(scaled(15)), 25)
# the stack's bound on the whole scenario, whose waits for detection and handshake grow with the scale
SCENARIO_DEADLINE = scaled(SCENARIO_DEADLINE_S)

ROLES = {CONTROLLER: "dist-controller", WORKER: "dist-worker", CLI: "cli", TLSPROXY: "tlsproxy"}
CONTROLLER_CONFIG = {
    "listen_host": "0.0.0.0", "listen_port": PORT, "catalogue": CATALOGUE, **STORES, "admin_socket": ADMIN,
    "heartbeat_interval": HEARTBEAT, "heartbeat_deadline": DEADLINE,
    "plaintext_behind_tls_proxy": True, **AUTHENTICATED,
}
WORKER_CONFIG = {
    "node": NODES[WORKER], "controller_url": URL, "ca_file": CA_FILE, "state_dir": STATE,
    "run_root": RUNS, "launcher_socket": "/state/launcher.sock", "heartbeat_interval": HEARTBEAT,
    "heartbeat_deadline": DEADLINE, "backoff_base": 1, "backoff_ceiling": 2, "retransmit_interval": 2,
}
# neither the worker nor its launcher starts before the proxy's certificate is in place
TRUSTING_NODE_LOOP = f"until [ -s {CA_FILE} ]; do sleep 0.1; done\n{NODE_LOOP}"
# the cli container's clock, the control call, its clock again
TIMED_MODE = 'date +%s.%N; python /app/faultproxy.py ctl "$1" mode "$2" "$3"; date +%s.%N'
# one `command` request by a client that gives up: its reply, its complaint and then its exit status
FIRST_ASK = ('timeout "$1" python -m ralphd.dist.admin --token-file "$4" "$2" command "$3" '
             '>/state/first.out 2>/state/first.err; '
             'echo $? >/state/first.part; mv /state/first.part /state/first.code')
NOTE_REACHED = ("import json, sys; from ralphd.testing.distfake import engine; "
                "print(json.dumps(engine.barrier_reached(sys.argv[1], 1, sys.argv[2])))")
NOTE_RELEASE = ("import sys; from ralphd.testing.distfake import engine; "
                "engine.release_barrier(sys.argv[1], 1, sys.argv[2])")


@pytest.fixture(scope="module")
def built(tmp_path_factory) -> tuple[l2.Placement, ImageSet]:
    if not _docker_up():
        pytest.skip("no docker daemon")
    placement = l2.Placement.load()
    wheel = build_wheel(tmp_path_factory.mktemp("dist-wheel"))
    images = ImageSet.plan(placement, wheel=wheel, work_dir=tmp_path_factory.mktemp("dist-ctx"),
                           roles=list(ROLES.values()))
    return placement, images


class Proxied(Dist):
    """The controller and one worker, which reaches it through the TLS proxy and the fault proxy."""

    def __init__(self, stack: l2.DistStack) -> None:
        super().__init__(stack)
        self.proxy = ProxyControl(stack)

    # ---- bring-up ---------------------------------------------------------------------------------

    def start_controller(self) -> None:
        self.provision(CONTROLLER, {"controller": CONTROLLER_CONFIG}, "ralphd.dist.controller",
                       "controller")
        self.stack.run(CONTROLLER, "python", "-m", "ralphd.dist.controller", "/state/controller.json")
        self.listening(1)

    def start_proxies(self) -> None:
        self.stack.run(CLI)
        self.proxy.start(route_listen="0.0.0.0")  # the TLS proxy is in another container
        port = self.proxy.route(ROUTE, target=f"{CONTROLLER}:{PORT}", hold_ends=True)["port"]
        self.stack.run(TLSPROXY, env={"TLSPROXY_UPSTREAM": f"{CLI}:{port}"})

    def root_certificate(self) -> str:
        def made():
            found = self.stack.exec(TLSPROXY, "cat", ROOT_CERTIFICATE, check=False)
            complete = "-----END CERTIFICATE-----" in found.stdout
            return found.stdout if found.returncode == 0 and complete else None

        return self.wait(made, "the proxy's root certificate")

    def join(self, name: str) -> None:
        certificate = self.root_certificate()
        self.identities[name] = self.provision(
            name, {"worker": WORKER_CONFIG, "launcher": LAUNCHER_CONFIG}, "ralphd.dist.worker", "worker")
        self.read_enrolment(name)
        self.register(name)
        self.stack.run(name, "sh", "-c", TRUSTING_NODE_LOOP)
        self.stack.exec(name, "sh", "-c", 'cat > "$1.part" && mv "$1.part" "$1"', "sh", CA_FILE,
                        input=certificate)
        self.linked(name)

    # ---- the command whose reply is lost ----------------------------------------------------------

    def first_ask(self, run: str) -> None:
        """Send the note by a client of its own, left running in the controller's container."""
        request = json.dumps({"id": NOTE, "run": run, "kind": "note", "arguments": {}})
        self.stack.d(self.stack.endpoint).run("exec", "-d", self.stack.ids[CONTROLLER], "sh", "-c", FIRST_ASK,
                                              "sh", str(CLIENT_TIMEOUT), ADMIN, request, self.token_file)

    def first_answer(self) -> tuple[int, str, str] | None:
        """The first client's exit status, reply and complaint, once it ended."""
        code = self.stack.exec(CONTROLLER, "cat", "/state/first.code", check=False)
        if code.returncode:
            return None
        return int(code.stdout), self.read(CONTROLLER, "/state/first.out"), self.read(CONTROLLER, "/state/first.err")

    def applied_at_barrier(self, run: str) -> int:
        """Wait until the engine applied the note and holds its reply; the count it replies with."""
        def reached():
            marker = json.loads(self.sh(WORKER, "python", "-c", NOTE_REACHED, f"{RUNS}/{run}", NOTE))
            return marker and (marker, self.notes(WORKER, run))

        marker, counted = self.wait(reached, "the engine to reach the response barrier")
        assert (marker["command"], marker["count"], counted) == (NOTE, 1, 1)
        return counted

    def release_note(self, run: str) -> None:
        self.sh(WORKER, "python", "-c", NOTE_RELEASE, f"{RUNS}/{run}", NOTE)

    def said_of_note(self, name: str, prefix: str) -> list[str]:
        """The log lines of `name` that `prefix` starts and the note's id follows."""
        start = f"{prefix} {NOTE!r} "
        return [line[len(start):] for line in self.logs(name).splitlines() if line.startswith(start)]

    # ---- the fault and what each end says of it ---------------------------------------------------

    def clock(self) -> float:
        """The docker endpoint's clock, read in the cli container."""
        return float(self.sh(CLI, "date", "+%s.%N"))

    def set_route(self, mode: str) -> tuple[float, float]:
        """Set the route's mode; the cli container's clock just before and just after."""
        before, answer, after = self.sh(CLI, "sh", "-c", TIMED_MODE, "sh", str(PROXY_CONTROL_PORT),
                                        ROUTE, mode).split("\n")[:3]
        assert answer == f"ok {mode}"
        print(f"route {mode}: cli clock {before} .. {after}")
        return float(before), float(after)

    def link_lines(self) -> list[tuple[float, str]]:
        """What the worker logged of its links, each with the daemon's time of the line."""
        found = self.stack.d(self.stack.endpoint).run("logs", "--timestamps", self.stack.ids[WORKER])
        lines = []
        for line in (found.stdout + found.stderr).splitlines():
            stamp, _, text = line.partition(" ")
            if text.startswith("worker: link"):
                lines.append((datetime.fromisoformat(stamp).timestamp(), text))
        return sorted(lines)

    def disconnects(self, link: int) -> list[dict]:
        return [one for one in self.node(WORKER)["disconnects"] if one["link"] == link]

    def assert_detected(self, link: int, activated: float) -> None:
        """Both ends give `link` up as ``heartbeat_timeout``, soon enough after `activated`."""
        said = f"worker: link {link} ended: heartbeat_timeout"

        def both():
            stamps = [at for at, text in self.link_lines() if text == said]
            history = self.disconnects(link)
            return (stamps, history) if stamps and history else None

        stamps, history = self.wait(both, f"both ends to give link {link} up")
        assert [one["cause"] for one in history] == ["heartbeat_timeout"]
        assert len(stamps) == 1
        # nothing closed or reset the worker's hop before its own deadline
        assert next(text for at, text in self.link_lines() if at > activated) == said
        for side, at in (("worker", stamps[0]),
                         ("controller", datetime.fromisoformat(history[0]["at"]).timestamp())):
            print(f"{side}: link {link} given up {at - activated:.3f}s after the activation")
            assert 0 < at - activated <= DETECTION, side

    def lasted(self, since: float) -> None:
        """Wait, on the endpoint's clock, for a fault set at `since` to outlast the detection time."""
        self.wait(lambda: self.clock() - since > DETECTION or None, "the fault to have lasted")


@contextlib.contextmanager
def proxied(built: tuple[l2.Placement, ImageSet]) -> Iterator[Proxied]:
    """The stack with its worker linked through both proxies."""
    placement, images = built
    with l2.DistStack.up(placement, images, roles=ROLES, deadline=SCENARIO_DEADLINE) as stack:
        one = Proxied(stack)
        try:
            one.start_controller()
            one.start_proxies()
            one.join(WORKER)
            yield one
        except BaseException:
            print(timeline(stack))
            for name in stack.ids:
                print(stack.log_tail(name, 60))
            raise


def fault_cycle(one: Proxied, mode: str) -> None:
    """A run streams, the route goes to `mode` and back, and the run completes on a new link."""
    link = one.linked(WORKER)
    one.look("submit", run="run-1", payload={**HELD, "events": EVENTS, "note_barrier": True},
             node=NODES[WORKER])
    engine = one.held(WORKER, "run-1")  # events committed over this link: it streams
    assert (one.node(WORKER)["link"], one.node(WORKER)["disconnects"]) == (link, [])
    before = one.view("run-1")
    assert (before["stop"], before["holds"], before["completion_pending"]) == (None, [], [])
    assert [(a["run"], a["epoch"]) for a in before["assignments"]] == [("run-1", 1)]

    one.first_ask("run-1")
    count = one.applied_at_barrier("run-1")
    activated, set_by = one.set_route(mode)
    assert one.first_answer() is None  # still waiting: nothing has answered it yet
    one.release_note("run-1")  # the reply goes into the fault
    one.release_offline(WORKER, "run-1", engine)  # and the rest of the events after it
    assert one.exited(WORKER, "run-1")["outcome"] == "succeeded"
    source = one.read(WORKER, engine_records.source_path(f"{RUNS}/run-1", 1))
    assert source.count("\n") == EVENTS
    one.assert_detected(link, activated)
    status, reply, complaint = one.wait(one.first_answer, "the first client to give up")
    assert (status, reply, complaint) == (124, "", "")  # its own timeout, with no reply of any kind
    one.lasted(set_by)

    if mode == "blackhole":
        # the next dial's handshake is swallowed too, and the fault stands until its timeout passed
        def attempts():
            said = [text for _, text in one.link_lines()]
            after = said[said.index(f"worker: link {link} ended: heartbeat_timeout") + 1:]
            return after or None

        after = one.wait(attempts, "the first reconnect attempt to end")
        assert after[0] == "worker: link ended: handshake_timeout", after
    assert one.view("run-1") == before  # no event, verdict, epoch or hold change
    node = one.node(WORKER)
    assert (node["eligible"], node["link"]) == (False, None)
    # sent once, on the link the fault is on, and never acknowledged
    [sent] = one.said_of_note(WORKER, "worker: result of command")
    assert sent.startswith(f"sent on link {link} as frame "), sent

    ended, _ = one.set_route("pass")
    assert ended - set_by > DETECTION
    again = one.linked(WORKER, other_than=link)
    assert again > link

    def settled():
        # asked again with the id while the reply is `pending`; any other reply is judged as it is
        reply = one.look("command", id=NOTE, run="run-1", kind="note", arguments={})
        return None if reply["state"] == "pending" else reply

    retried = one.wait(settled, "the answer to the retry")
    assert retried == {"id": NOTE, "state": "answered", "answer": "ok", "result": count}
    said = one.said_of_note(CONTROLLER, "controller: command")
    assert f"is sent as command on link {link} of {NODES[WORKER]}" in said, said
    from_catalogue = "is answered from the catalogue" in said
    forwarded = [line for line in said if f" on link {again} of " in line]
    assert from_catalogue or forwarded, f"neither way shows: {said}"
    print(f"retry answered {'from the catalogue' if from_catalogue else 'by a forward'}: {said}")
    one.completed(WORKER, "run-1", final=EVENTS)  # every position once, in order, and one verdict
    assert one.view("run-1")["assignments"] == before["assignments"]
    assert [given_up["cause"] for given_up in one.disconnects(link)] == ["heartbeat_timeout"]
    assert one.starts(WORKER, "run-1") == [("start", 1), ("lock", 1)]
    assert one.notes(WORKER, "run-1") == count  # applied once, over the whole run
    on_first = (f"sent on link {link} ", f"acknowledged on link {link}:")
    said = one.said_of_note(WORKER, "worker: result of command")
    assert [line for line in said if line.startswith(on_first)] == [sent]  # never acknowledged there
    assert json.loads(one.read(WORKER, "/state/worker.json"))["controller_url"] == URL
    print(*(f"{at - activated:8.3f}s {text}" for at, text in one.link_lines()), sep="\n")


def test_stall_cycle(built) -> None:
    with proxied(built) as one:
        fault_cycle(one, "stall")


def test_blackhole_cycle(built) -> None:
    with proxied(built) as one:
        fault_cycle(one, "blackhole")
