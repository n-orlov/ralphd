"""L2 Stack (PRD D.1, D.2): every container, network and volume it asks for carries the attempt
label, teardown removes by the recorded ids and then by label on success, failure and timeout,
the session-start reap removes what a dead session left (never a live one's), and a guard over
the harness source fails on a filtered prune and on a wildcard remove. A fake daemon answers."""

from __future__ import annotations

import ast
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from ralphd.testing import l2
from ralphd.testing.l2.docker import DockerTimeout, Result
from ralphd.testing.l2.images import ImageSet
from ralphd.testing.l2.placement import Placement
from tests.l2_fakes import FakeDaemon, old_object

BASES = {"python:3.12-slim": "sha256:" + "a" * 64, "alpine:3.21": "sha256:" + "b" * 64}
ROLES = ("controller", "cli", "git", "worker-1", "worker-2")


def images_for(tmp_path, daemon, placement):
    w = tmp_path / "ralphd-0.0.0-py3-none-any.whl"
    w.write_bytes(b"w")
    return ImageSet.plan(placement, wheel=w, work_dir=tmp_path / "ctx",
                         docker=daemon.docker_for(placement))


@pytest.fixture
def rig(tmp_path):
    daemon = FakeDaemon(bases=BASES)
    placement = Placement.local()
    return daemon, placement, images_for(tmp_path, daemon, placement)


def up(rig, **kw):
    daemon, placement, images = rig
    return l2.Stack.up(placement, images, attempt=kw.pop("attempt", "att-1"),
                       docker=daemon.docker_for(placement), **kw)


def label_flags(args: list[str]) -> list[str]:
    return [args[i + 1] for i, x in enumerate(args) if x == "--label"]


def test_the_attempt_label_is_on_every_container_network_and_volume_asked_for(rig):
    daemon = rig[0]
    with up(rig, attempt="att-1"):
        asked = (daemon.commands("run") + daemon.commands("network", "create")
                 + daemon.commands("volume", "create"))
        assert len(daemon.commands("run")) == 5
        assert len(daemon.commands("network", "create")) == 1
        assert len(daemon.commands("volume", "create")) == 4
        for _, args in asked:
            assert "ralphd.ci=att-1" in label_flags(args), args
        held = daemon.objects()
        assert {kind for _, kind, _, _ in held} == {"containers", "networks", "volumes"}
        assert all(lbl["ralphd.ci"] == "att-1" for *_, lbl in held)
        # one labelled query finds them all
        assert len(held) == 10


def test_nothing_labelled_is_left_after_a_successful_session_and_teardown_is_by_exact_id(rig):
    daemon = rig[0]
    with up(rig) as s:
        recorded = {(kind, oid) for _, kind, oid in s.objects}
        assert len(recorded) == 10
    assert daemon.objects() == []
    removed = {a[-1] for _, a in daemon.commands("rm")} | {i for _, a in daemon.commands(
        "rm") for i in a}
    ids = {oid for kind, oid in recorded if kind == "container"}
    assert ids <= removed
    rm = daemon.commands("rm")
    assert rm and ids <= {i for _, a in rm for i in a}
    for _, args in rm + daemon.commands("network", "rm") + daemon.commands("volume", "rm"):
        assert "--filter" not in args
        assert not any("*" in x for x in args)


def _timeout_in_the_body(daemon, stack):
    daemon.fail.append(lambda h, a: (_ for _ in ()).throw(DockerTimeout("took too long"))
                       if a[0] == "exec" and "sleep" in a else None)
    stack.exec("cli", "sleep", "600", timeout=1)


def _failing_body(daemon, stack):
    assert daemon.objects()
    raise AssertionError("deliberate failure in the test body")


@pytest.mark.parametrize(("body", "expected"), [
    pytest.param(_failing_body, AssertionError, id="a-failing-test-body"),
    pytest.param(_timeout_in_the_body, l2.StackTimeout, id="a-timeout-in-the-session"),
])
def test_nothing_labelled_is_left_after_a_session_that_ends_badly(rig, body, expected):
    daemon = rig[0]
    with pytest.raises(expected), up(rig) as s:
        body(daemon, s)
    assert daemon.objects() == []


def test_a_failed_bring_up_still_tears_down_what_it_made(rig):
    daemon = rig[0]
    daemon.workers_online = 0
    daemon.fail.append(lambda h, a: Result(1, "", "boom") if a[0] == "exec" else None)
    with pytest.raises(l2.DockerError), up(rig):
        pass
    assert daemon.objects() == []


def test_a_bring_up_the_controller_fails_says_what_the_controller_logged(rig):
    """A controller answering 500 keeps its traceback in its own log: the bring-up failure carries
    that log's tail, so the next such failure explains itself."""
    daemon = rig[0]
    daemon.fail.append(lambda h, a: Result(1, "", '{"last_seen": "HTTP 500"}')
                       if a[0] == "exec" and "wait-workers" in a else None)
    daemon.fail.append(lambda h, a: Result(0, "", "TypeError: get_logger() takes 1 positional\n")
                       if a[0] == "logs" else None)
    with pytest.raises(l2.DockerError) as err, up(rig, attempt="att-1"):
        pass
    msg = str(err.value)
    assert "HTTP 500" in msg and "controller logs" in msg and "get_logger()" in msg
    logs = daemon.commands("logs")
    assert logs and logs[0][1][-1] == "l2-att-1-controller"
    assert daemon.objects() == []


def test_teardown_that_leaves_an_object_behind_is_an_error_not_a_pass(rig):
    daemon = rig[0]
    daemon.refuse_rm = True
    with pytest.raises(l2.CleanupError, match="att-1"), up(rig):
        pass
    assert daemon.objects()


def test_each_endpoint_gets_its_own_cpuset_and_its_own_network(tmp_path):
    placement = Placement.from_doc({
        "endpoints": {"a": "", "b": "ssh://b.invalid"},
        "roles": {"controller": "a", "cli": "a", "git": "a", "worker-1": "b", "worker-2": "b"},
        "reach": {"controller": {"publish": "192.0.2.10:0"}, "git": {"publish": "192.0.2.10:0"}}})
    daemon = FakeDaemon(bases=BASES)
    rig = (daemon, placement, images_for(tmp_path, daemon, placement))
    with up(rig, cpusets={"a": "0-3"}):
        by_host = {}
        for host, args in daemon.commands("run"):
            by_host.setdefault(host, []).append(args)
        assert set(by_host) == {"", "ssh://b.invalid"}
        for args in by_host[""]:
            assert args[args.index("--cpuset-cpus") + 1] == "0-3"
        for args in by_host["ssh://b.invalid"]:
            assert "--cpuset-cpus" not in args
        nets = {h: a[-1] for h, a in daemon.commands("network", "create")}
        assert nets == {"": "l2-att-1-a", "ssh://b.invalid": "l2-att-1-b"}
        # a worker on b dials the controller by its published address, the port read back
        worker_b = next(a for a in by_host["ssh://b.invalid"] if "worker-1" in a)
        assert "ws://192.0.2.10:49153/ws/worker" in worker_b
    assert daemon.objects() == []


def test_cpusets_come_from_the_environment():
    assert l2.cpusets_from_env({"RALPHD_L2_CPUSET": "a=0-3, b=4-7"}) == {"a": "0-3", "b": "4-7"}
    assert l2.cpusets_from_env({}) == {}


# ---- the session-start reap -----------------------------------------------------------------
def dead_pid() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def test_session_start_reap_removes_what_a_dead_session_left_and_spares_a_live_one(tmp_path):
    daemon, placement = FakeDaemon(), Placement.local()
    me = socket.gethostname()
    old_object(daemon, "", "containers", "dead-c", "dead-1", f"{me}:{dead_pid()}", 60)
    old_object(daemon, "", "networks", "dead-n", "dead-1", f"{me}:{dead_pid()}", 60)
    old_object(daemon, "", "volumes", "dead-v", "dead-1", f"{me}:{dead_pid()}", 60)
    old_object(daemon, "", "containers", "live-c", "live-1", f"{me}:{os.getpid()}", 60)
    old_object(daemon, "", "containers", "elsewhere-new", "far-1", "other-host:7", 60)
    old_object(daemon, "", "containers", "elsewhere-old", "far-2", "other-host:7", 10 * 3600)
    out = l2.reap_stale(placement, docker=daemon.docker_for(placement))
    assert out["endpoint:local"] == {"containers": 2, "networks": 1, "volumes": 1}
    left = {oid for _, _, oid, _ in daemon.objects()}
    assert left == {"live-c", "elsewhere-new"}


def test_reap_by_attempt_takes_only_that_attempt_and_by_exact_id(tmp_path):
    daemon, placement = FakeDaemon(), Placement.local()
    me = f"{socket.gethostname()}:{os.getpid()}"
    old_object(daemon, "", "containers", "a-1", "att-a", me, 5)
    old_object(daemon, "", "containers", "b-1", "att-b", me, 5)
    l2.reap(placement, "att-a", docker=daemon.docker_for(placement))
    assert {oid for _, _, oid, _ in daemon.objects()} == {"b-1"}
    assert ("", ["rm", "-f", "-v", "a-1"]) in daemon.commands("rm")
    with pytest.raises(ValueError):
        l2.reap(placement, docker=daemon.docker_for(placement))


def test_a_session_up_after_a_kill_reaps_the_dead_attempt_first(rig):
    """Stack.up itself reaps: no explicit reap_stale call, and the dead attempt's objects are
    removed before the new session creates anything."""
    daemon = rig[0]
    dead = f"{socket.gethostname()}:{dead_pid()}"
    old_object(daemon, "", "containers", "ghost", "ghost-1", dead, 5)
    old_object(daemon, "", "networks", "ghost-n", "ghost-1", dead, 5)
    old_object(daemon, "", "volumes", "ghost-v", "ghost-1", dead, 5)
    old_object(daemon, "", "containers", "sibling", "live-1",
               f"{socket.gethostname()}:{os.getpid()}", 5)
    with up(rig) as stack:
        held = {oid for _, _, oid, _ in daemon.objects()}
        assert not {"ghost", "ghost-n", "ghost-v"} & held
        assert "sibling" in held, "a live sibling session's objects are not reaped"
        assert stack.reaped["endpoint:local"] == {"containers": 1, "networks": 1, "volumes": 1}
    log = [a for _, a in daemon.log]
    first_create = min(i for i, a in enumerate(log)
                       if a[:1] == ["run"] or a[:2] in (["network", "create"],
                                                        ["volume", "create"]))
    assert log.index(["rm", "-f", "-v", "ghost"]) < first_create
    assert log.index(["network", "rm", "ghost-n"]) < first_create
    assert log.index(["volume", "rm", "-f", "ghost-v"]) < first_create


# ---- the guard over the harness source ------------------------------------------------------
HARNESS = Path(l2.__file__).parent
REMOVERS = {"rm", "rmi", "kill", "stop"}


def violations(source: str, origin: str = "<src>") -> list[str]:
    """A function that names `prune`, or that names a remove verb together with `--filter`, a
    glob `*`, a command substitution or `xargs`, runs a filtered prune or a wildcard remove."""
    found = []
    tree = ast.parse(source)
    scopes = [tree, *[n for n in ast.walk(tree)
                      if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]]
    for scope in scopes:
        consts = own_constants(scope)
        where = f"{origin}:{getattr(scope, 'name', '<module>')}"
        if any("prune" in c for c in consts):
            found.append(f"{where}: prune")
        if REMOVERS & set(consts) and any(
                c == "--filter" or "*" in c or "$(" in c or "xargs" in c for c in consts):
            found.append(f"{where}: filtered or wildcard remove")
    return sorted(set(found))


def own_constants(scope: ast.AST) -> list[str]:
    """The string constants of one scope: not those of the functions nested in it, and not
    its docstring."""
    out, todo = [], list(ast.iter_child_nodes(scope))
    while todo:
        n = todo.pop()
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant):
            continue                    # a docstring or a bare string is prose, not a command
        if isinstance(n, ast.Constant) and isinstance(n.value, str):
            out.append(n.value)
        todo.extend(ast.iter_child_nodes(n))
    return out


def harness_modules() -> list[Path]:
    return sorted(p for p in HARNESS.glob("*.py"))


def test_the_harness_runs_no_filtered_prune_and_no_wildcard_remove():
    assert harness_modules()
    found = [v for p in harness_modules() for v in violations(p.read_text(), p.name)]
    assert found == []


PLANTED = [
    pytest.param('def sweep(d):\n    d.run("container", "prune", "-f", "--filter", '
                 '"label=ralphd.ci")\n', ["<src>:sweep: prune"], id="a-filtered-prune"),
    pytest.param('def go(d):\n    d.run("system", "prune", "-af")\n', ["<src>:go: prune"],
                 id="an-unfiltered-prune"),
    *[pytest.param(f'def sweep(d):\n    d.run("rm", "-f", {arg})\n',
                   ["<src>:sweep: filtered or wildcard remove"], id=name)
      for name, arg in (("a-glob-remove", '"l2-*"'), ("an-f-string-glob-remove", 'f"l2-{x}-*"'),
                        ("a-command-substitution-remove", '"$(docker ps -aq)"'),
                        ("a-filtered-remove", '"--filter", "label=ralphd.ci"'))],
    pytest.param('def listing(d):\n    return d.out("ps", "-aq", "--filter", "label=ralphd.ci")\n'
                 'def drop(d, ids):\n    d.run("rm", "-f", "-v", *ids)\n', [],
                 id="a-remove-by-exact-id-and-a-filtered-list-pass"),
]


@pytest.mark.parametrize(("planted", "expected"), PLANTED)
def test_the_guard_flags_exactly_what_it_should_in_a_planted_source(planted, expected):
    assert violations(planted) == expected


def test_the_stack_module_imports_nothing_that_could_reach_docker_but_the_cli_wrapper():
    banned = {"docker", "subprocess"}
    for name in ("stack.py", "placement.py", "records.py"):
        tree = ast.parse((HARNESS / name).read_text())
        mods = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import)
                for a in n.names}
        assert not banned & mods, name

