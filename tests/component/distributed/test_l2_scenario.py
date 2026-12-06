"""L2 Scenario, the scoped fault proxy and the concurrency bound (PRD D.1, D.4, D.5), against a fake
docker daemon and real loopback sockets. A scenario gets its own run id, label namespace, job repo
and deadline. A fault on one route of the proxy reaches that route's connections and no other's. The
number of scenarios open on a stack is bounded by RALPHD_L2_CONCURRENCY (default 8)."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from ralphd.testing import l2
from ralphd.testing.l2 import faultproxy
from ralphd.testing.l2.images import ImageSet
from ralphd.testing.l2.placement import Placement
from ralphd.testing.l2.scenario import SCENARIOS, scenario_text
from tests.l2_fakes import FakeDaemon

BASES = {"python:3.12-slim": "sha256:" + "a" * 64, "python:3.11-slim": "sha256:" + "c" * 64,
         "alpine:3.21": "sha256:" + "b" * 64}


def make_stack(tmp_path, **kw):
    daemon = FakeDaemon(bases=BASES)
    placement = Placement.local()
    wheel = tmp_path / "ralphd-0.0.0-py3-none-any.whl"
    wheel.write_bytes(b"w")
    images = ImageSet.plan(placement, wheel=wheel, work_dir=tmp_path / "ctx",
                           docker=daemon.docker_for(placement))
    stack = l2.Stack(placement, images, "att-1", docker=daemon.docker_for(placement), **kw)
    return daemon, stack


@pytest.fixture
def rig(tmp_path):
    return make_stack(tmp_path)


# ---- the proxy: real sockets ------------------------------------------------------------------
class Echo:
    """A loopback upstream that answers every line it reads with the same line, upper-cased."""

    def __init__(self):
        self.srv = socket.create_server(("127.0.0.1", 0))
        self.port = self.srv.getsockname()[1]
        self.stop = False
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self.stop:
            try:
                conn, _ = self.srv.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    @staticmethod
    def _serve(conn):
        with conn:
            while data := conn.recv(4096):
                conn.sendall(data.upper())

    def close(self):
        self.stop = True
        self.srv.close()


class Proxy:
    """The Router on its own event loop in a thread, driven the way the harness drives it: through
    the control protocol."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.router = faultproxy.Router()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

    def command(self, line: str) -> str:
        return asyncio.run_coroutine_threadsafe(self.router.command(line), self.loop).result(10)

    def route(self, name: str, upstream: int) -> int:
        out = self.command(f"route {name} 127.0.0.1:{upstream}")
        assert out.startswith("ok "), out
        return int(out.split()[1])

    def close(self):
        asyncio.run_coroutine_threadsafe(self.router.close(), self.loop).result(10)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(10)
        self.loop.close()


@pytest.fixture
def proxy():
    echo, p = Echo(), Proxy()
    p.echo = echo
    yield p
    p.close()
    echo.close()


def ask(port: int, text: bytes = b"ping", wait: float = 5.0) -> bytes | None:
    """One round trip through a route. b'' when the route cut the connection, None when nothing
    came back within ``wait`` (a connection that was held open)."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=wait) as s:
            s.sendall(text)
            return s.recv(4096)
    except TimeoutError:
        return None
    except (ConnectionError, OSError):
        return b""


def test_a_fault_on_route_a_cuts_a_and_leaves_route_b_forwarding(proxy):
    a = proxy.route("a", proxy.echo.port)
    b = proxy.route("b", proxy.echo.port)
    assert ask(a) == b"PING" and ask(b) == b"PING"
    assert proxy.command("mode a drop") == "ok drop"
    assert ask(a) == b""
    assert ask(b) == b"PING"
    assert proxy.command("mode a pass") == "ok pass"
    assert ask(a) == b"PING"


@pytest.mark.parametrize("mode", ["stall", "blackhole"])
def test_a_held_open_fault_on_route_a_swallows_a_and_not_b(proxy, mode):
    a = proxy.route("a", proxy.echo.port)
    b = proxy.route("b", proxy.echo.port)
    proxy.command(f"mode a {mode}")
    assert ask(a, wait=0.3) is None, "nothing comes back through the faulted route"
    assert ask(b) == b"PING"
    listing = json.loads(proxy.command("routes"))
    assert (listing["a"]["mode"], listing["b"]["mode"]) == (mode, "pass")


def test_the_control_protocol_refuses_what_it_does_not_know(proxy):
    proxy.route("a", proxy.echo.port)
    assert proxy.command("mode a gremlins").startswith("error")
    assert proxy.command("mode nope drop").startswith("error")
    assert proxy.command("route a 127.0.0.1:1").startswith("error")
    assert proxy.command("frobnicate").startswith("error")


# ---- a scenario's own id, namespace, repo and deadline -----------------------------------------
def test_a_scenario_has_its_own_run_id_label_repo_and_deadline(rig):
    daemon, stack = rig
    with stack.scenario(deadline=30) as a, stack.scenario(deadline=45) as b:
        assert a.id != b.id and a.id.startswith("s-att-1-") and b.id.startswith("s-att-1-")
        assert a.run_id == a.id and a.ns == f"ns={a.id}" and b.ns == f"ns={b.id}"
        assert a.repo == f"{a.id}.git" != b.repo
        assert (a.deadline, b.deadline) == (30, 45)
        assert a.worker != b.worker, "round-robin over the stack's workers"
        # its repo is created in the git container, once, before any job reads it
        made = [c for c in daemon.calls if c["kind"] == "exec" and c["name"].endswith("-git")]
        assert [a.repo in " ".join(c["cmd"]) for c in made] == [True, False]
        assert daemon.worker_labels[a.worker] == {a.ns}
        assert daemon.worker_labels[b.worker] == {b.ns}
        runs = [s.submit("happy") for s in (a, b)]
        assert [r.outcome for r in runs] == ["succeeded", "succeeded"]
        assert [r.expected for r in runs] == ["succeeded", "succeeded"]
    assert daemon.worker_labels[a.worker] == set() and daemon.worker_labels[b.worker] == set()


def test_the_scenario_submits_a_job_that_requires_its_own_label_and_repo(rig, monkeypatch):
    daemon, stack = rig
    seen = []
    real = stack.exec

    def spy(role, *args, input=None, **kw):
        if input and "submit" in args:
            seen.append((json.loads(input), args))
        return real(role, *args, input=input, **kw)

    monkeypatch.setattr(stack, "exec", spy)
    with stack.scenario(deadline=33) as sc:
        sc.submit("happy")
        sc.submit("agent-fail", deadline=7)
    first, second = seen
    spec, args = first
    assert spec["job_id"] == spec["run_id"] == sc.id and spec["labels"] == [sc.ns]
    assert spec["engine"]["repo"].endswith(f"/{sc.id}.git")
    assert spec["engine"]["scenario"] == scenario_text("happy")
    assert args[args.index("--deadline") + 1] == "33"
    assert second[1][second[1].index("--deadline") + 1] == "7"


def test_the_label_is_added_before_the_submit_and_removed_after(rig):
    daemon, stack = rig
    with stack.scenario() as sc:
        sc.submit("happy")
    order = [(c["sub"][0], c["sub"][2] if c["sub"][0] == "labels" else "")
             for c in daemon.calls if c["kind"] == "l2client"
             and c["sub"][0] in ("labels", "submit")]
    assert order == [("labels", "--add"), ("submit", ""), ("labels", "--remove")]


def test_the_shipped_scenario_files_name_their_expected_state():
    import yaml
    want = {"happy": "succeeded", "agent-fail": "failed", "agent-hang": "timeout"}
    for name, state in want.items():
        doc = yaml.safe_load((SCENARIOS / f"{name}.yaml").read_text())
        assert doc["expect"]["state"] == state
        from ralphd.testing.mockagent import dsl
        assert dsl.load(str(SCENARIOS / f"{name}.yaml")).name == name


# ---- one packaged scenario namespace (PRD B.1, DoD 2) ------------------------------------------
SHIPPED_L2_NAMES = ("happy", "agent-fail", "agent-hang")


def _l1_text(name):
    """What L1 mockagent reads for ``MOCKAGENT_SCENARIO=<name>``."""
    from ralphd.testing.mockagent import dsl
    return dsl.resolve(name).read_text()


def test_one_packaged_name_resolves_to_the_same_definition_through_both_entry_points():
    from ralphd.testing.mockagent import dsl
    for name in SHIPPED_L2_NAMES:
        assert scenario_text(name) == _l1_text(name)
        assert dsl.resolve(name) == SCENARIOS / f"{name}.yaml"
        assert name in dsl.list_scenarios()
        assert dsl.load(name).name == name


def test_the_l2_adapter_reads_the_directory_mockagent_lists_and_no_other():
    import subprocess
    import sys
    from ralphd.testing.mockagent import dsl
    from ralphd.testing.l2 import scenario as l2_scenario
    assert SCENARIOS == dsl.SCENARIO_DIR
    assert l2_scenario.SCENARIOS is dsl.SCENARIO_DIR
    assert not list(l2_scenario.Path(l2_scenario.__file__).parent.rglob("*.yaml"))
    listed = subprocess.run([sys.executable, "-m", "ralphd.testing.mockagent", "list"],
                            capture_output=True, text=True, timeout=60, check=True).stdout.split()
    assert set(SHIPPED_L2_NAMES) <= set(listed)


def test_an_l1_hat_scenario_resolves_through_the_l2_adapter_and_a_yaml_suffix_works_in_both():
    for name in ("hat-worker", "hat-review"):
        assert scenario_text(name) == _l1_text(name)
    assert scenario_text("happy.yaml") == scenario_text("happy") == _l1_text("happy.yaml")


def test_a_path_is_read_the_same_way_by_both_entry_points_and_an_unknown_name_fails_in_both(tmp_path):
    from ralphd.testing.mockagent import dsl
    mine = tmp_path / "mine.yaml"
    mine.write_text("name: mine\nexpect: {state: succeeded}\nphases: {}\n")
    assert scenario_text(mine) == _l1_text(str(mine)) == mine.read_text()
    with pytest.raises(dsl.ScenarioError):
        dsl.resolve("no-such-scenario")
    with pytest.raises(dsl.ScenarioError):
        scenario_text("no-such-scenario")


# ---- a scenario's route and its faults ---------------------------------------------------------
def test_a_scenario_without_a_fault_goes_straight_to_the_controller(rig):
    daemon, stack = rig
    with stack.scenario() as sc:
        sc.get("/health")
    assert not [c for c in daemon.calls if c["kind"] == "faultproxy"]
    gets = [c for c in daemon.calls if c["kind"] == "l2client" and c["sub"][0] == "get"]
    assert all("L2_CONTROLLER" not in c["env"] for c in gets)


def test_a_fault_is_put_on_the_scenarios_own_route_only(rig):
    daemon, stack = rig
    with stack.scenario() as a, stack.scenario() as b:
        a.fault("drop")
        b.route()
        assert daemon.routes[a.id]["mode"] == "drop" and daemon.routes[b.id]["mode"] == "pass"
        with pytest.raises(l2.RouteFault):
            a.get("/health")
        assert b.get("/health")["status"] == 200
        a.clear_fault()
        assert a.get("/health")["status"] == 200
    assert {r["mode"] for r in daemon.routes.values()} == {"pass"}, "a route is released on exit"


def test_each_scenario_has_its_own_route_port(rig):
    daemon, stack = rig
    with stack.scenario() as a, stack.scenario() as b:
        assert a.route()["port"] != b.route()["port"]
        assert a.route() is a.route()


def test_an_unknown_fault_mode_is_refused(rig):
    with rig[1].scenario() as sc, pytest.raises(ValueError):
        sc.fault("gremlins")


# ---- concurrency -------------------------------------------------------------------------------
def test_the_bound_is_read_from_the_environment_and_defaults_to_eight():
    assert l2.concurrency_from_env({}) == 8
    assert l2.concurrency_from_env({"RALPHD_L2_CONCURRENCY": "3"}) == 3
    for bad in ("0", "-1", "many"):
        with pytest.raises(ValueError):
            l2.concurrency_from_env({"RALPHD_L2_CONCURRENCY": bad})


def test_a_stack_reads_its_bound_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("RALPHD_L2_CONCURRENCY", "5")
    assert make_stack(tmp_path)[1].concurrency == 5
    monkeypatch.delenv("RALPHD_L2_CONCURRENCY")
    assert make_stack(tmp_path)[1].concurrency == 8


@pytest.mark.parametrize("bound", [1, 2, 3, 8])
def test_a_scenario_over_the_bound_waits_for_a_free_slot(tmp_path, bound):
    daemon, stack = make_stack(tmp_path, concurrency=bound)
    held = threading.Semaphore(0)
    release = threading.Event()
    extra_in = threading.Event()

    def holder():
        with stack.scenario():
            held.release()
            assert release.wait(30)

    def extra():
        with stack.scenario():
            extra_in.set()

    threads = [threading.Thread(target=holder) for _ in range(bound)]
    for t in threads:
        t.start()
    for _ in range(bound):
        assert held.acquire(timeout=30)
    waiting = threading.Thread(target=extra)
    waiting.start()
    waiting.join(0.2)          # a short look: with every slot taken it must still be waiting
    assert waiting.is_alive() and not extra_in.is_set()
    assert stack.peak == bound
    release.set()
    for t in (*threads, waiting):
        t.join(30)
    assert extra_in.is_set()
    assert stack.peak == bound and stack._open == 0


# ---- no cross-talk -----------------------------------------------------------------------------
def plant(daemon: FakeDaemon, sc, *, event_ids=None, repo_ids=None, worker=None):
    daemon.controller[f"/jobs/{sc.id}"] = {"worker_id": worker or sc.worker, "state": "succeeded"}
    daemon.controller[f"/runs/{sc.id}/events"] = [{"data": {"run_id": i}} for i in (
        event_ids or [sc.id])]
    daemon.git_logs[sc.repo] = "".join(f"{i}: task 001\n" for i in (repo_ids or [sc.id]))


def test_two_scenarios_that_kept_to_themselves_show_no_crosstalk(rig):
    daemon, stack = rig
    with stack.scenario() as a, stack.scenario() as b:
        plant(daemon, a)
        plant(daemon, b)
        assert stack.crosstalk([a, b]) == []


def test_crosstalk_names_a_foreign_run_id_in_events_or_the_repo_and_a_wrong_worker(rig):
    daemon, stack = rig
    with stack.scenario() as a, stack.scenario() as b:
        plant(daemon, a, event_ids=[a.id, b.id])
        plant(daemon, b, repo_ids=[b.id, a.id], worker=a.worker)
        problems = "\n".join(stack.crosstalk([a, b]))
        assert f"{a.id}: events name" in problems and b.id in problems
        assert f"{b.id}: repo names" in problems
        assert f"{b.id}: ran on {a.worker}" in problems


def test_crosstalk_names_a_label_a_worker_holds_for_a_scenario_not_placed_on_it(rig):
    daemon, stack = rig
    with stack.scenario() as a, stack.scenario() as b:
        plant(daemon, a)
        plant(daemon, b)
        daemon.worker_labels[a.worker].add(b.ns)
        problems = stack.crosstalk([a, b])
        assert any(f"{a.id}: {a.worker} holds" in p for p in problems), problems


# ---- install-variant workers -------------------------------------------------------------------
def test_a_variant_worker_is_labelled_built_from_its_own_image_and_removed_by_id(tmp_path):
    daemon, stack = make_stack(tmp_path)
    stack.start()
    stack_ids = {oid for _, kind, oid in stack.objects if kind == "container"}
    with stack.variant_worker("pipx") as worker:
        assert worker == "worker-pipx"
        runs = [a for _, a in daemon.commands("run") if "l2-att-1-worker-pipx" in a]
        assert len(runs) == 1
        args = runs[0]
        assert "ralphd.ci=att-1" in [args[i + 1] for i, x in enumerate(args) if x == "--label"]
        assert any(x.startswith("ralphd-l2-worker-pipx:") for x in args)
        assert "worker-pipx" in args[args.index("--worker-id") + 1]
        assert "variant=pipx" in args[args.index("--labels") + 1]
        mine = {oid for _, kind, oid in stack.objects if kind == "container"} - stack_ids
        assert len(mine) == 1
        with stack.scenario(worker=worker) as sc:
            assert sc.worker == "worker-pipx"
            assert stack.repo_url(sc.id, worker).startswith("git://git:9418/")
    left = {oid for _, kind, oid, _ in daemon.objects() if kind == "containers"}
    assert left == stack_ids, "the variant worker is gone and the stack's own containers remain"
    assert stack.down()["left"]["endpoint:local"] == {"containers": [], "networks": [],
                                                      "volumes": []}


def test_a_variant_worker_is_removed_when_its_test_fails(tmp_path):
    daemon, stack = make_stack(tmp_path)
    stack.start()
    before = len(daemon.objects())
    with pytest.raises(RuntimeError), stack.variant_worker("pipuser"):
        raise RuntimeError("the test failed")
    assert len(daemon.objects()) == before
    stack.down()


def test_an_unknown_variant_is_refused(tmp_path):
    daemon, stack = make_stack(tmp_path)
    with pytest.raises(ValueError), stack.variant_worker("conda"):
        pass


def test_the_variants_are_built_from_the_wheel_and_not_planned_with_the_stack(tmp_path):
    daemon, stack = make_stack(tmp_path)
    assert set(stack.images.planned) == {"controller", "worker", "cli", "git",
                                         "base-controller", "base-worker", "base-cli"}
    stack.images.plan_role("worker-pipx")
    stack.images.plan_role("worker-pipuser")
    for role in ("worker-pipx", "worker-pipuser"):
        ctx = stack.images.planned[role].ctx
        assert list((ctx / "wheels").glob("ralphd-*.whl")), role
        assert (ctx / "Dockerfile").read_text().count("/tmp/wheels/ralphd-") >= 1
    base = {r: stack.images.planned[f"base-{r}"].base for r in ("worker-pipx", "worker-pipuser")}
    assert base["worker-pipx"].startswith("python:3.12-slim@")
    assert base["worker-pipuser"].startswith("python:3.11-slim@"), "the Python floor"


def test_each_of_the_six_variants_has_an_image_from_the_wheel_and_one_e2e_node(tmp_path):
    import re
    from pathlib import Path

    from ralphd.testing.l2 import stack as stack_mod
    from ralphd.testing.l2.images import ROLE_IMAGE, ROLES, VARIANT_BASES, VARIANTS

    assert set(VARIANTS) == {"pipx", "pipuser", "uvtool", "venv", "jobimage", "selfdev"}
    daemon, stack = make_stack(tmp_path)
    for i, base in enumerate(sorted(set(VARIANT_BASES.values()) - set(daemon.bases))):
        daemon.bases[base] = "sha256:" + f"{i + 1:x}" * 64
    e2e = Path(__file__).resolve().parents[2] / "e2e"
    nodes = "".join(p.read_text() for p in e2e.glob("test_l2_install_variants*_docker.py"))
    pythons = set()
    for variant in VARIANTS:
        role = f"worker-{variant}"
        assert ROLE_IMAGE[role] == role and ROLES[role]["base"] == VARIANT_BASES[variant]
        assert role in stack_mod.MEM and role in stack_mod.VOLUMES
        planned = stack.images.plan_role(role)
        assert list((planned.ctx / "wheels").glob("ralphd-*.whl")), variant
        text = (planned.ctx / "Dockerfile").read_text()
        assert "/tmp/wheels/ralphd-" in text and f"L2_VARIANT={variant}" in text, variant
        assert len(re.findall(rf'variant_worker\("{variant}"\)', nodes)) == 1, variant
        m = re.match(r"python:(\d+\.\d+)", VARIANT_BASES[variant])
        pythons.add(m.group(1) if m else "distribution")
    # the floor and the newest supported Python, and the self-dev host's own interpreter
    assert {"3.11", "3.14"} <= pythons and "distribution" in pythons, pythons


# ---- overlapping scenarios on one stack (PRD D.5, DoD 4) ---------------------------------------
def barrier_on_submit(stack, monkeypatch, parties: int) -> threading.Barrier:
    """Make every `submit` wait until `parties` submits are waiting. A run that serialized the
    scenarios would never reach the barrier, and the wait would time out."""
    gate = threading.Barrier(parties, timeout=20)
    real = stack.exec

    def spy(role, *args, input=None, **kw):
        if input and "submit" in args:
            gate.wait()
        return real(role, *args, input=input, **kw)

    monkeypatch.setattr(stack, "exec", spy)
    return gate


@pytest.mark.parametrize("names", [["happy", "agent-fail", "happy"], ["happy", "happy"],
                                   ["agent-fail", "happy", "happy", "agent-fail"]])
def test_overlapping_scenarios_are_all_in_flight_at_once_on_the_one_stack(
        tmp_path, monkeypatch, names):
    daemon, stack = make_stack(tmp_path)
    barrier_on_submit(stack, monkeypatch, len(names))
    before = daemon.commands("run"), daemon.commands("network"), daemon.commands("volume")
    with stack.overlapping(names) as at_once:
        assert at_once.in_flight_peak == len(names) and stack.peak == len(names)
        assert [r.scenario for r in at_once.runs] == at_once.scenarios
        want = {"happy": "succeeded", "agent-fail": "failed"}
        assert [r.expected for r in at_once.runs] == [want[n] for n in names]
        assert len({sc.id for sc in at_once.scenarios}) == len(names)
        for sc in at_once.scenarios:        # still open: its label is on the worker it was given
            assert sc.ns in daemon.worker_labels[sc.worker]
    assert (daemon.commands("run"), daemon.commands("network"),
            daemon.commands("volume")) == before, "no second stack, no container of its own"
    assert all(not v for v in daemon.worker_labels.values()) and stack._open == 0


def test_overlapping_scenarios_on_one_worker_each_hold_their_own_label(tmp_path, monkeypatch):
    daemon, stack = make_stack(tmp_path)
    barrier_on_submit(stack, monkeypatch, 3)
    with stack.overlapping(["happy"] * 3, workers=["worker-1"] * 3) as at_once:
        assert daemon.worker_labels["worker-1"] == {sc.ns for sc in at_once.scenarios}
        assert len(daemon.worker_labels["worker-1"]) == 3
    assert daemon.worker_labels["worker-1"] == set()


@pytest.mark.parametrize("bound", [1, 2, 5])
def test_overlap_keeps_to_the_bound_and_refuses_more_names_than_slots(tmp_path, monkeypatch, bound):
    daemon, stack = make_stack(tmp_path, concurrency=bound)
    with pytest.raises(ValueError, match="RALPHD_L2_CONCURRENCY"):
        with stack.overlapping(["happy"] * (bound + 1)):
            raise AssertionError("opened more scenarios than the bound")
    assert stack.peak == 0 and not daemon.worker_labels.get("worker-1")
    barrier_on_submit(stack, monkeypatch, bound)
    with stack.overlapping(["happy"] * bound) as at_once:
        assert at_once.in_flight_peak == bound == stack.peak
    with pytest.raises(ValueError):
        with stack.overlapping([]):
            raise AssertionError("an empty overlap is no overlap")
    with pytest.raises(ValueError):
        with stack.overlapping(["happy"], workers=["worker-1", "worker-2"]):
            raise AssertionError("one worker per name")


def test_overlap_releases_every_scenario_when_one_submit_fails(tmp_path, monkeypatch):
    daemon, stack = make_stack(tmp_path)
    real = stack.exec
    seen = []

    def spy(role, *args, input=None, **kw):
        if input and "submit" in args:
            seen.append(json.loads(input)["job_id"])
            if len(seen) == 2:
                raise RuntimeError("the controller dropped this submit")
        return real(role, *args, input=input, **kw)

    monkeypatch.setattr(stack, "exec", spy)
    with pytest.raises(RuntimeError, match="dropped"):
        with stack.overlapping(["happy", "happy", "agent-fail"]):
            raise AssertionError("a failed submit must not hand back an overlap")
    assert len(seen) == 3 and stack._open == 0
    assert all(not v for v in daemon.worker_labels.values())


def test_the_gate_selects_a_node_that_overlaps_scenarios_on_the_session_stack():
    import ast
    import json as _json
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    plan = _json.loads((root / "ci/shard-plan.json").read_text())["selections"]["e2e-gate"]
    modules = [m for shard in plan["shards"] for m in shard["modules"]]
    assert "tests/e2e/test_l2_scenarios_docker.py" in modules
    tree = ast.parse((root / "tests/e2e/test_l2_scenarios_docker.py").read_text())
    nodes = {n.name: n for n in tree.body
             if isinstance(n, ast.FunctionDef) and n.name.startswith("test_")}
    # the three first scenarios are kept under their own names
    assert {"test_happy_path_reaches_succeeded_read_back_through_the_controller",
            "test_an_agent_failure_ends_failed",
            "test_an_agent_hang_ends_at_the_deadline_with_an_abort"} <= set(nodes)
    overlapping = [n for name, n in nodes.items() if "at_once" in name]
    assert len(overlapping) >= 2
    for node in overlapping:
        assert [a.arg for a in node.args.args] == ["l2_stack"], "the session's one stack"
        calls = {c.func.attr for c in ast.walk(node)
                 if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)}
        assert "overlapping" in calls and "crosstalk" in calls, node.name
        assert not {"up", "Stack"} & calls and not any(
            isinstance(c, ast.Name) and c.id == "Stack" for c in ast.walk(node)), (
            f"{node.name}: a stack of its own does not show use of the shared one")
    marks = [ast.unparse(n.value) for n in tree.body if isinstance(n, ast.Assign)
             and any(getattr(t, "id", "") == "pytestmark" for t in n.targets)]
    assert "pytest.mark.gate" in marks[0] and "pytest.mark.docker" in marks[0]


def _l2client_module():
    import importlib.util
    path = Path(l2.__file__).parent / "images" / "l2client.py"
    spec = importlib.util.spec_from_file_location("l2client_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("first_bodies", [
    [b""], [b"", b"<html>starting</html>"], [b"Service Unavailable"]])
def test_wait_workers_treats_a_body_that_is_not_json_as_a_controller_not_up_yet(
        monkeypatch, capsys, first_bodies):
    """The controller container is started and probed at once: until it serves, a reply can be an
    empty or non-JSON body. wait-workers keeps waiting through those and prints the online list."""
    import types

    import httpx
    mod = _l2client_module()
    bodies = list(first_bodies)

    def handler(request):
        if bodies:
            return httpx.Response(200, content=bodies.pop(0))
        return httpx.Response(200, json={"online": ["worker-a", "worker-b"]})

    monkeypatch.setattr(mod, "client", lambda: httpx.Client(
        base_url="http://controller:8000", transport=httpx.MockTransport(handler)))
    now = [0.0]

    def sleep(seconds):
        now[0] += seconds

    monkeypatch.setattr(mod, "time", types.SimpleNamespace(
        monotonic=lambda: now[0], sleep=sleep))
    assert mod.wait_workers(2, timeout=5.0) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["online"] == ["worker-a", "worker-b"]
    assert not bodies


def test_wait_workers_reports_a_timeout_when_the_body_never_becomes_json(monkeypatch, capsys):
    import types

    import httpx
    mod = _l2client_module()
    monkeypatch.setattr(mod, "client", lambda: httpx.Client(
        base_url="http://controller:8000",
        transport=httpx.MockTransport(lambda request: httpx.Response(200, content=b""))))
    now = [0.0]

    def sleep(seconds):
        now[0] += seconds

    monkeypatch.setattr(mod, "time", types.SimpleNamespace(
        monotonic=lambda: now[0], sleep=sleep))
    assert mod.wait_workers(2, timeout=1.0) == 1
    captured = capsys.readouterr()
    for stream in (captured.out, captured.err):   # the exec failure shows stderr, a log shows stdout
        line = json.loads(stream.strip().splitlines()[-1])
        assert "fewer than 2 workers online" in line["error"]
        assert "HTTP 200, 0 bytes" in line["last_seen"], "what the controller last answered"
