"""A distributed run through a TLS-terminating proxy, under two link faults (PRD H.3).

The path is worker -> ``tlsproxy`` -> a route of the fault proxy in the cli container -> controller.
The worker dials ``wss://tlsproxy:8443`` and verifies it against the proxy's own root certificate,
copied into the worker before it starts. The route holds an EOF or an error from either side while it
is faulted, so neither end learns of a fault but by its own heartbeat deadline.

Each scenario runs on its own stack. From a link that has carried events the route is faulted, the
engine is released to emit the rest of its events into the fault, both ends give the link up, and the
route passes again. Every time compared is read on the docker endpoint: the cli container's clock
around the control call, the daemon's stamp on the worker's log line and the controller's time in the
node's disconnect history.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator
from datetime import datetime

import pytest

from ralphd.dist.protocol import engine_records
from ralphd.testing import l2
from ralphd.testing.l2.images import ImageSet, build_wheel
from ralphd.testing.l2.stack import PROXY_CONTROL_PORT, ProxyControl
from tests.e2e.test_dist_l2_docker import (
    ADMIN,
    CATALOGUE,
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
)

pytestmark = [pytest.mark.docker, pytest.mark.ambient]

WORKER = "worker-a"
CLI = "cli"
TLSPROXY = "tlsproxy"
ROUTE = "controller"
URL = f"wss://{TLSPROXY}:8443"
ROOT_CERTIFICATE = "/data/caddy/pki/authorities/local/root.crt"
CA_FILE = "/state/proxy-root.crt"
HEARTBEAT = 2
DEADLINE = 6  # the heartbeat deadline and the handshake timeout, seconds
DETECTION = DEADLINE + HEARTBEAT  # a fault is found within this of its activation
EVENTS = 40  # more than the worker's window of unacknowledged frames

ROLES = {CONTROLLER: "dist-controller", WORKER: "dist-worker", CLI: "cli", TLSPROXY: "tlsproxy"}
CONTROLLER_CONFIG = {
    "listen_host": "0.0.0.0", "listen_port": PORT, "catalogue": CATALOGUE, "admin_socket": ADMIN,
    "heartbeat_interval": HEARTBEAT, "heartbeat_deadline": DEADLINE,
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
        self.register(name)
        self.stack.run(name, "sh", "-c", TRUSTING_NODE_LOOP)
        self.stack.exec(name, "sh", "-c", 'cat > "$1.part" && mv "$1.part" "$1"', "sh", CA_FILE,
                        input=certificate)
        self.linked(name)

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
    with l2.DistStack.up(placement, images, roles=ROLES) as stack:
        one = Proxied(stack)
        try:
            one.start_controller()
            one.start_proxies()
            one.join(WORKER)
            yield one
        except BaseException:
            for name in stack.ids:
                print(stack.log_tail(name, 60))
            raise


def fault_cycle(one: Proxied, mode: str) -> None:
    """A run streams, the route goes to `mode` and back, and the run completes on a new link."""
    link = one.linked(WORKER)
    one.look("submit", run="run-1", payload={**HELD, "events": EVENTS}, node=NODES[WORKER])
    engine = one.held(WORKER, "run-1")  # events committed over this link: it streams
    assert (one.node(WORKER)["link"], one.node(WORKER)["disconnects"]) == (link, [])
    before = one.view("run-1")
    assert (before["stop"], before["holds"], before["completion_pending"]) == (None, [], [])
    assert [(a["run"], a["epoch"]) for a in before["assignments"]] == [("run-1", 1)]

    activated, set_by = one.set_route(mode)
    one.release_offline(WORKER, "run-1", engine)  # the rest is emitted into the fault
    assert one.exited(WORKER, "run-1")["outcome"] == "succeeded"
    source = one.read(WORKER, engine_records.source_path(f"{RUNS}/run-1", 1))
    assert source.count("\n") == EVENTS
    one.assert_detected(link, activated)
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

    ended, _ = one.set_route("pass")
    assert ended - set_by > DETECTION
    again = one.linked(WORKER, other_than=link)
    assert again > link
    one.completed(WORKER, "run-1", final=EVENTS)  # every position once, in order, and one verdict
    assert one.view("run-1")["assignments"] == before["assignments"]
    assert [given_up["cause"] for given_up in one.disconnects(link)] == ["heartbeat_timeout"]
    assert one.starts(WORKER, "run-1") == [("start", 1), ("lock", 1)]
    assert json.loads(one.read(WORKER, "/state/worker.json"))["controller_url"] == URL
    print(*(f"{at - activated:8.3f}s {text}" for at, text in one.link_lines()), sep="\n")


def test_stall_cycle(built) -> None:
    with proxied(built) as one:
        fault_cycle(one, "stall")


def test_blackhole_cycle(built) -> None:
    with proxied(built) as one:
        fault_cycle(one, "blackhole")
