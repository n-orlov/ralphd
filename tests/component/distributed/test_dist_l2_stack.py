"""The per-scenario L2 stack of the distributed scenarios (``DistStack``): every container, network
and volume it makes (the one-off helper included) carries the full label set and is recorded;
teardown by recorded id and then by label leaves nothing after success, failure and timeout, the
images' first starts and a failure while preparing them included, tries again what a daemon refused
for a moment, and says so when it cannot; with a registry it only pulls; and the next session reaps
what a killed one left. A fake daemon answers and a hand-set clock stands for time.

For the keys and TLS of a scenario (PRD H.3) the fake daemon runs what the stack asks of a helper or an
exec as a process here, each volume a directory, so the stack's own steps make a CA, close the
directories and enrol a worker that then runs a job over ``wss://``."""

from __future__ import annotations

import contextlib
import errno
import json
import os
import select
import signal
import socket
import ssl
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from ralphd.testing import l2
from ralphd.testing.distfake.l2daemon import EXEC_BUDGET, DistStackDaemon
from ralphd.testing.l2.docker import Docker, DockerTimeout, Result
from ralphd.testing.l2.images import ImageSet
from ralphd.testing.l2.placement import Placement
from ralphd.testing.l2.records import Records
from ralphd.testing.l2.stack import (
    ADMIN_SOCKET,
    CA_FILE,
    FIRST_ADMIN,
    LABEL,
    ROLE_LABEL,
    SCENARIO_DEADLINE_S,
    STATE_DIR,
    TLS_CERT,
    TLS_KEY,
)
from tests.component.distributed.test_dist_admin import short  # noqa: F401 - fixture
from tests.event_wait import scaled, wait_bound, wait_for_event
from tests.l2_fakes import FakeDaemon

REGISTRY = "registry.example:5000"
OWNERSHIP = ("ralphd.ci", "ralphd.ci.owner", "ralphd.ci.created")
NET = "l2-att-1-local"
NO_SUCH_PID = 2**31 - 1


class DistFakeDaemon(DistStackDaemon, FakeDaemon):
    """The shared fake daemon with what only the distributed stack asks of a daemon."""


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def pause(self, seconds: float) -> None:
        self.now += seconds


class Rig:
    def __init__(self, tmp_path, registry: str | None = None):
        self.daemon = DistFakeDaemon()
        self.clock = Clock()
        self.placement = Placement.local()
        self.placement.registry = registry
        wheel = tmp_path / "ralphd-0.0.0-py3-none-any.whl"
        wheel.write_bytes(b"w")
        self.images = ImageSet.plan(self.placement, wheel=wheel, work_dir=tmp_path / "ctx",
                                    roles=["dist-controller", "dist-worker"], platforms=set(),
                                    docker=self.daemon.docker_for(self.placement))

    def up(self, **kw):
        kw = {"attempt": "att-1", "docker": self.daemon.docker_for(self.placement), **kw}
        return l2.DistStack.up(self.placement, self.images, clock=self.clock,
                               pause=self.clock.pause, cpusets={}, **kw)

    def box(self, cid: str) -> dict:
        return self.daemon.state[""]["containers"][cid]


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def is_warm(args: list[str]) -> bool:
    """A command that makes the container of an image's first start."""
    return args[0] in ("create", "run") and f"{ROLE_LABEL}=warm" in args


def run_all(stack: l2.DistStack) -> None:
    for name in stack.roles:
        stack.run(name, "python", "-m", "ralphd.dist.worker", "/state/config.json")


def test_every_container_network_and_volume_has_the_full_label_set_and_is_recorded(
        rig, monkeypatch):
    monkeypatch.setenv("RALPHD_RUN_ID", "run-x")
    with rig.up() as stack:
        run_all(stack)
        stack.helper("controller", "python", "-c", "pass")
        helper = next(a for _, a in rig.daemon.commands("create") if not is_warm(a))
        assert "type=volume,src=l2-att-1-controller,dst=/state/." in helper, "not on the catalogue"
        recorded = {(e["kind"] + "s", e["id"]) for e in stack.records.events
                    if e["event"] == "stack.created"}
        held = {(kind, oid): labels for _, kind, oid, labels in rig.daemon.objects()}
        by_kind = {k: sum(kind == k for kind, _ in held) for k in ("containers", "networks",
                                                                  "volumes")}
        assert by_kind == {"containers": 6, "networks": 1, "volumes": 3}     # two warm-ups
        assert set(held) == recorded
        for labels in held.values():
            assert labels["ralphd.ci"] == "att-1"
            assert all(labels[key] for key in OWNERSHIP)
            assert (labels["ralphd.run"], labels["ralphd.role"]) == ("run-x", "sibling")
        # every container's network is the stack's own recorded one, under its own name
        for name, cid in stack.ids.items():
            assert rig.box(cid)["networks"] == {NET: {name}}
            assert "--init" in next(a for _, a in rig.daemon.commands("run")
                                    if stack.name(name) in a)
        assert helper[helper.index("--network") + 1] == NET
        assert ("networks", stack.network_id) in recorded
        assert "type=volume,src=l2-att-1-controller,dst=/state/." in rig.box(
            stack.ids["controller"])["flags"]["--mount"]
    assert rig.daemon.objects() == []


def test_a_volume_an_image_declares_is_mounted_from_a_labelled_volume(rig):
    rig.daemon.image_volumes["dist-worker"] = ["/data", "/state"]
    with rig.up() as stack:
        run_all(stack)
        mounts = rig.box(stack.ids["worker-a"])["flags"]["--mount"]
        assert mounts == ["type=volume,src=l2-att-1-worker-a,dst=/state/.",
                          "type=volume,src=l2-att-1-worker-a-1,dst=/data/."]
        volumes = rig.daemon.state[""]["volumes"]
        assert volumes["l2-att-1-worker-a-1"]["labels"]["ralphd.ci"] == "att-1"
    assert rig.daemon.objects() == []


def _assert_every_volume_is_ours(rig, stack) -> None:
    """Whatever volume the daemon holds carries this attempt's label and is recorded."""
    recorded = {e["id"] for e in stack.records.events
                if e["event"] == "stack.created" and e["kind"] == "volume"}
    volumes = rig.daemon.state[""]["volumes"]
    assert set(volumes) <= recorded, "a volume the daemon made by itself"
    assert all(one["labels"]["ralphd.ci"] == stack.attempt for one in volumes.values())


# Paths that --mount, given them bare, would alter (a CRLF) or refuse (whitespace at the end).
CRLF_PATHS = ["/a\r\nb", "/a\r\r\nb", "/a\r\n\r\nb"]
ENDING_IN_WHITESPACE = ["/sp ", "/tab\t", "/lf\n", "/cr\r", "/crlf\r\n", "/nbsp\u00a0",
                        "/vt\x0b", "/ff\x0c", "/nel\u0085", "/ls\u2028", "/wide\u3000"]


@pytest.mark.parametrize(("declared", "mounted"), [
    pytest.param({"dist-worker": ["/data"]}, {"dist-worker": ["/data"]}, id="one-path"),
    pytest.param({"dist-controller": ["/state", "/var/log"], "dist-worker": ["/data", "/data/in"]},
                 {"dist-controller": ["/state", "/var/log"], "dist-worker": ["/data", "/data/in"]},
                 id="both-roles-the-state-dir-and-a-nested-path"),
    pytest.param({"dist-worker": ["/a,b", '/say "so"', "/x//y/../z", "//srv"]},
                 {"dist-worker": ["/a,b", '/say "so"', "/srv", "/x/z"]},
                 id="paths-that-need-quoting-or-cleaning"),
    pytest.param({"dist-worker": ["/cache", "/cache/", "/state/"]},
                 {"dist-worker": ["/cache", "/state"]}, id="one-path-spelled-twice"),
    pytest.param({"dist-worker": ["\\x", "./\\y", "/z\\"]}, {"dist-worker": ["\\x", "\\y", "/z\\"]},
                 id="backslashes"),
    pytest.param({"dist-worker": CRLF_PATHS}, {"dist-worker": CRLF_PATHS}, id="a-crlf-in-a-path"),
    pytest.param({"dist-worker": ENDING_IN_WHITESPACE}, {"dist-worker": ENDING_IN_WHITESPACE},
                 id="paths-ending-in-whitespace"),
])
def test_a_warm_up_mounts_a_tmpfs_on_every_path_its_image_declares(rig, declared, mounted):
    rig.daemon.image_volumes.update(declared)
    with rig.up() as stack:
        warmed = {rig.daemon._labels(a)[ROLE_LABEL] + " " + box["ref"]: box
                  for _, a in rig.daemon.log if is_warm(a)
                  for box in rig.daemon.state[""]["containers"].values() if box["name"] in a}
        assert sorted(warmed) == [f"warm {rig.images.ref(role)}"
                                  for role in ("dist-controller", "dist-worker")]
        for role in ("dist-controller", "dist-worker"):
            mounts = warmed[f"warm {rig.images.ref(role)}"]["mounts"]
            assert sorted((m["Destination"], m["Type"]) for m in mounts) == sorted(
                (path, "tmpfs") for path in mounted.get(role, []))
        run_all(stack)                          # the scenario's own containers mount our volumes
        _assert_every_volume_is_ours(rig, stack)
    assert rig.daemon.objects() == []


def test_the_scenarios_own_volumes_are_mounted_where_the_image_declares_them(rig):
    declared = CRLF_PATHS + ENDING_IN_WHITESPACE + ["/c,d \r\n", '/say "so" ']
    rig.daemon.image_volumes["dist-worker"] = declared
    with rig.up() as stack:
        run_all(stack)
        stack.helper("worker-a", "true")
        workers = [box for box in rig.daemon.state[""]["containers"].values()
                   if box["ref"] == rig.images.ref("dist-worker")
                   and box["labels"][ROLE_LABEL] != "warm"]
        assert len(workers) == 3                                    # two workers and the helper
        for box in workers:
            assert sorted(m["Destination"] for m in box["mounts"]) == sorted(declared + ["/state"])
            assert {m["Type"] for m in box["mounts"]} == {"volume"}
        _assert_every_volume_is_ours(rig, stack)
    assert rig.daemon.objects() == []


@pytest.mark.parametrize(("path", "refusal"), [
    pytest.param("relative", "must be absolute", id="relative"),
    pytest.param("relative ", "must be absolute", id="relative-before-a-space"),
    pytest.param("/x/..", "can't be '/'", id="the-root"),
    pytest.param("/x\\..", "can't be '/'", id="the-root-by-a-backslash"),
    pytest.param("relative\0", "must be absolute", id="relative-in-a-request"),
])
def test_a_declared_path_no_mount_may_take_ends_the_warm_up_with_nothing_made(rig, path, refusal):
    rig.daemon.image_volumes["dist-worker"] = [path]
    with pytest.raises(l2.DockerError, match=refusal), rig.up():
        pytest.fail("never up")
    assert rig.daemon.objects() == []


# Paths the daemon accepts and no argument list holds.
NUL_PATHS = ["/a\0b", "/end\0", "/a\0\r\nb ", "/plain"]
SMALL_STACK_BUDGET = 128 * 1024     # what exec takes of a command under a 512 KiB stack limit
# Paths whose ``create`` is shorter than the 128 KiB one argument may have.
UNDER_ONE_ARGUMENT = [f"/{i}/" + "x" * 250 + "\r\n" for i in range(400)]


@pytest.mark.parametrize("declared", [
    pytest.param(NUL_PATHS, id="a-nul-in-a-path"),
    pytest.param(["/" + "/".join(["x" * 200] * 700), "/a\r\nb"], id="one-path-too-long"),
    pytest.param([f"/{i}/" + "x" * 250 + "\r\n" for i in range(600)], id="too-many-paths"),
])
def test_declared_paths_no_command_line_carries_reach_the_daemon_as_they_are(rig, declared):
    rig.daemon.image_volumes["dist-worker"] = declared
    rig.daemon.exec_budget = SMALL_STACK_BUDGET
    seen, started = [], []

    def refuse_the_last(host, args):
        made = rig.daemon.commands("create")
        if args[:2] == ["start", "-a"] and len(made) == 2:
            seen.extend(dict(box) for box in rig.daemon.state[""]["containers"].values())
            started.append(args[2])
            return Result(1, "", "planted: such a path cannot be mounted")

    rig.daemon.fail.append(refuse_the_last)
    with pytest.raises(l2.DockerError, match="planted"), rig.up():
        pytest.fail("never up")
    plain, asked = seen                             # the controller's warm-up and the worker's
    assert sorted((m["Destination"], m["Type"]) for m in asked["mounts"]) == sorted(
        (path, "tmpfs") for path in declared)
    assert asked["labels"] == plain["labels"] and asked["args"] == plain["args"]
    assert (asked["name"], asked["ref"]) == ("l2-att-1-warm-dist-worker",
                                             rig.images.ref("dist-worker"))
    assert {k: v for k, v in asked["flags"].items() if k not in ("--name", "--label")} == {
        k: v for k, v in plain["flags"].items() if k not in ("--name", "--label")}
    sent = [args for args, _ in rig.daemon.timeouts]
    assert sent.count(["system", "dial-stdio"]) == 1
    assert started[0] in rig.daemon.commands("rm")[0][1], "not removed by its recorded id"
    assert rig.daemon.objects() == []


@pytest.mark.parametrize(("answer", "error"), [
    pytest.param("", "was not answered with a container", id="none"),
    pytest.param('HTTP/1.1 201 Created\n\n{"Id": "00', "201 Created", id="cut-short"),
    pytest.param("HTTP/1.1 499 status code 499\nContent-Length: 0\n\n", "499", id="given-up"),
    pytest.param('HTTP/1.1 500 Internal Server Error\n\n{"message": "disk full"}\nHTTP/1.1 200 OK'
                 "\n\nOK", "500 Internal.*disk full", id="an-error"),
])
def test_a_request_not_answered_with_an_id_leaves_no_container(rig, monkeypatch, answer, error):
    """The daemon made the container all the same: only its label can find it."""
    rig.daemon.image_volumes["dist-worker"] = NUL_PATHS
    inner = rig.daemon.runner

    def runner(argv, stdin, timeout):
        res = inner(argv, stdin, timeout)
        if argv[1:] == ["system", "dial-stdio"]:
            assert len(rig.daemon.objects()) == 2
            return Result(0, answer)
        return res

    monkeypatch.setattr(rig.daemon, "runner", runner)
    began = rig.clock.now
    with pytest.raises(l2.DockerError, match=error), \
            rig.up(docker=rig.daemon.docker_for(rig.placement)):
        pytest.fail("never up")
    assert rig.daemon.objects() == []
    assert rig.clock.now >= began + 5, "no listing late enough to prove that nothing appears"


def _warm_ups_sent_as_requests(rig) -> int:
    return [args for args, _ in rig.daemon.timeouts].count(["system", "dial-stdio"])


@pytest.mark.parametrize(("declared", "budget", "requests"), [
    pytest.param({"dist-worker": UNDER_ONE_ARGUMENT}, 64 * 1024, 1,
                 id="one-role-past-what-this-host-takes"),
    pytest.param({"dist-controller": ["/var/log"], "dist-worker": ["/data", "/a\r\nb"]}, 700, 2,
                 id="short-paths-and-no-room-left"),
    pytest.param({}, 700, 2, id="no-paths-and-no-room-left"),
    pytest.param({"dist-worker": UNDER_ONE_ARGUMENT}, SMALL_STACK_BUDGET, 0,
                 id="under-what-this-host-takes"),
])
def test_a_warm_up_this_host_will_not_execute_is_sent_as_a_request(rig, declared, budget, requests):
    """Whether the command can be given to a process is the host's answer, not a length of ours."""
    rig.daemon.image_volumes.update(declared)
    rig.daemon.exec_budget = budget
    with rig.up() as stack:
        assert _warm_ups_sent_as_requests(rig) == requests
        boxes = rig.daemon.state[""]["containers"]
        warmed = {boxes[oid]["ref"]: boxes[oid] for _, kind, oid in stack.objects
                  if kind == "container"}
        for role in ("dist-controller", "dist-worker"):
            box = warmed.pop(rig.images.ref(role))
            assert sorted((m["Destination"], m["Type"]) for m in box["mounts"]) == sorted(
                (path, "tmpfs") for path in declared.get(role, []))
            assert box["labels"] == stack.labels(**{ROLE_LABEL: "warm"})
            assert box["state"] == "exited"
        assert warmed == {}
    assert rig.daemon.objects() == []


def test_a_create_exec_refused_is_no_create_without_a_reply(rig):
    """Nothing was asked of the daemon: teardown waits for no object that could still appear."""
    rig.daemon.exec_budget = 700
    rig.daemon.fail.append(_start_fails(rig, Result(1, "", "planted")))
    began = rig.clock.now
    with pytest.raises(l2.DockerError, match="planted"), rig.up():
        pytest.fail("never up")
    assert _warm_ups_sent_as_requests(rig) == 1
    assert rig.daemon.objects() == []
    assert rig.clock.now == began


@pytest.mark.parametrize("error", [errno.ENOMEM, errno.EACCES])
def test_an_exec_refused_for_anything_but_size_ends_the_warm_up(rig, error):
    def refused(host, args):
        if is_warm(args):
            raise OSError(error, "planted", "docker")

    rig.daemon.fail.append(refused)
    with pytest.raises(OSError, match="planted"), rig.up():
        pytest.fail("never up")
    assert _warm_ups_sent_as_requests(rig) == 0
    assert rig.daemon.objects() == []


@pytest.mark.parametrize(("declared", "budget"), [
    pytest.param(["/data"], EXEC_BUDGET, id="plain"),
    pytest.param(NUL_PATHS, EXEC_BUDGET, id="nul"),
    pytest.param(["/data"], 700, id="refused-by-exec"),
])
@pytest.mark.parametrize("fault", [
    pytest.param(lambda rig: _reply_lost(rig, 1, DockerTimeout("planted")), id="reply-lost"),
    pytest.param(lambda rig: _start_fails(rig, DockerTimeout("planted")), id="start-times-out"),
    pytest.param(lambda rig: lambda h, a: Result(1, "", "planted") if a[:2] == [
        "image", "inspect"] and "Config.Volumes" in " ".join(a) and rig.daemon.commands("create")
        else None, id="the-second-image-will-not-be-inspected"),
])
def test_a_warm_up_that_fails_on_an_image_with_volumes_leaves_no_volume(
        rig, fault, declared, budget):
    rig.daemon.exec_budget = budget
    rig.daemon.image_volumes.update({"dist-controller": declared, "dist-worker": declared})
    rig.daemon.fail.append(fault(rig))
    with pytest.raises(l2.DockerError, match="planted"), rig.up():
        pytest.fail("never up")
    assert any(is_warm(a) for _, a in rig.daemon.log), "no warm-up container was ever asked for"
    assert rig.daemon.objects() == []               # a volume of the daemon's own would be held


def _ok(rig, stack):
    stack.helper("controller", "true")


def _fails(rig, stack):
    raise AssertionError("deliberate failure in the body")


def _command_times_out(rig, stack):
    def hang(host, args):
        if args[0] == "exec":
            raise DockerTimeout("took too long")

    rig.daemon.fail.append(hang)
    stack.exec("controller", "true")


def _deadline_passes(rig, stack):
    rig.clock.now += 71            # deadline 100, of which 30 reserved
    stack.exec("controller", "true")


def _helper_outlives_the_deadline(rig, stack):
    def slow(host, args):
        if args[0] == "start":
            rig.clock.now += 71
            raise DockerTimeout("took too long")

    rig.daemon.fail.append(slow)
    stack.helper("controller", "sleep", "600")


@pytest.mark.parametrize(("body", "error"), [
    pytest.param(_ok, None, id="success"),
    pytest.param(_fails, AssertionError, id="failure"),
    pytest.param(_command_times_out, l2.StackTimeout, id="a-command-timeout"),
    pytest.param(_deadline_passes, l2.StackTimeout, id="the-scenario-deadline"),
    pytest.param(_helper_outlives_the_deadline, DockerTimeout, id="a-hung-helper"),
])
def test_nothing_labelled_is_left_however_the_scenario_ends(rig, body, error):
    with pytest.raises(error) if error else contextlib.nullcontext(), rig.up() as stack:
        run_all(stack)
        body(rig, stack)
    assert rig.daemon.objects() == []


def test_a_bring_up_that_fails_half_way_leaves_nothing(rig):
    rig.daemon.fail.append(lambda h, a: Result(1, "", "no space") if a[:2] == [
        "volume", "create"] and a[-1].endswith("worker-b") else None)
    with pytest.raises(l2.DockerError, match="no space"), rig.up():
        pytest.fail("never up")
    assert rig.daemon.commands("volume", "create")
    assert rig.daemon.objects() == []


def test_teardown_removes_by_recorded_id_first_and_then_what_only_the_label_finds(rig):
    with rig.up() as stack:
        run_all(stack)
        warmed = [oid for oid, box in rig.daemon.state[""]["containers"].items()
                  if box["labels"][ROLE_LABEL] == "warm"]
        recorded = warmed + list(stack.ids.values())
        # made under this attempt's label but never recorded (a command cut off after it acted)
        rig.daemon.state[""]["containers"]["unrecorded"] = {
            "name": "unrecorded", "labels": stack.labels()}
        mark = len(rig.daemon.log)
    after = [a for _, a in rig.daemon.log[mark:]]
    listing = next(i for i, a in enumerate(after) if "--filter" in a)
    assert [a[3:] for a in after[:listing] if a[0] == "rm"] == [recorded]
    assert ["rm", "-f", "-v", "unrecorded"] in after[listing:]
    assert rig.daemon.objects() == []
    for args in after:
        assert "prune" not in args
        if "rm" in args[:2]:
            assert "--filter" not in args and not any("*" in x for x in args)


def test_one_removal_that_times_out_does_not_keep_the_rest(rig):
    with rig.up() as stack:
        run_all(stack)
        first = stack.ids["controller"]

        def hang_once(host, args):
            if args[0] == "rm" and first in args:
                rig.daemon.fail.remove(hang_once)
                raise DockerTimeout("took too long")

        rig.daemon.fail.append(hang_once)
    assert rig.daemon.objects() == []          # the label sweep took what the id pass could not


def _takes(rig, seconds: float):
    """From now on every docker command needs ``seconds``: one bounded below that is killed at its
    bound and does nothing."""
    def slow(host, args):
        bound = rig.daemon.timeouts[-1][1]
        rig.clock.now += min(seconds, bound)
        if seconds > bound:
            raise DockerTimeout(f"timed out after {bound:g}s")

    rig.daemon.fail.append(slow)


@pytest.mark.parametrize(("seconds", "clean"), [(4, True), (9.5, False), (600, False)],
                         ids=["slow", "too-slow", "hung"])
def test_the_whole_teardown_ends_by_the_scenario_deadline_however_slow_docker_is(
        rig, seconds, clean):
    began = rig.clock.now
    timeout = l2.StackTimeout("the body ran into its bound")
    with pytest.raises(l2.StackTimeout if clean else l2.CleanupError) as err, \
            rig.up(deadline=100, reserve=30) as stack:
        run_all(stack)
        rig.clock.now = began + 70              # all the body may use
        _takes(rig, seconds)
        raise timeout
    assert rig.clock.now <= began + 100
    if clean:
        assert err.value is timeout
        assert rig.daemon.objects() == []
    else:
        assert err.value.__cause__ is timeout
        assert "endpoint:local" in str(err.value), "what could not be listed is not named"


def test_a_hung_removal_leaves_the_rest_of_teardown_its_time(rig):
    """The hung command ran to its bound, and every later one still ran, inside the deadline."""
    began = rig.clock.now
    with rig.up(deadline=100, reserve=30) as stack:
        run_all(stack)
        rig.clock.now = began + 70

        def hang_once(host, args):
            if args[0] == "rm":
                rig.daemon.fail.remove(hang_once)
                rig.clock.now += rig.daemon.timeouts[-1][1]
                raise DockerTimeout("took too long")

        rig.daemon.fail.append(hang_once)
    assert began + 70 < rig.clock.now <= began + 100
    assert rig.daemon.objects() == []


def _spins(rig):
    while True:
        rig.clock.now += 1                      # python's own time: no docker command to cut
        if rig.clock.now >= 1000 + 70:
            signal.raise_signal(signal.SIGALRM)


def _waits(rig):
    rig.clock.now = 1000 + 70
    signal.setitimer(signal.ITIMER_REAL, 0.001, 0.5)      # the armed timer, its first delay over
    threading.Event().wait(60)


def _swallows_the_first(rig):
    with contextlib.suppress(Exception):
        _spins(rig)
    signal.raise_signal(signal.SIGALRM)


@pytest.mark.parametrize("body", [_spins, _waits, _swallows_the_first])
def test_a_body_that_runs_no_docker_command_is_interrupted_when_the_reserve_begins(rig, body):
    before = signal.getsignal(signal.SIGALRM)
    with pytest.raises(l2.StackTimeout, match="deadline"), \
            rig.up(deadline=100, reserve=30) as stack:
        run_all(stack)
        first, again = signal.getitimer(signal.ITIMER_REAL)
        assert 0 < first <= 70, "the body is not interrupted before the reserve"
        assert again > 0, "a body that catches the interrupt runs on"
        _takes(rig, 4)
        body(rig)
        pytest.fail("the body outlived its bound")
    assert rig.clock.now <= 1000 + 100
    assert rig.daemon.objects() == []
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)
    assert signal.getsignal(signal.SIGALRM) is before


@pytest.mark.parametrize("code", [
    pytest.param(contextlib._GeneratorContextManager.__exit__.__code__, id="contextlib"),
    pytest.param(l2.DistStack.up.__wrapped__.__code__, id="up"),
])
def test_an_interrupt_between_the_body_and_teardown_does_not_skip_teardown(rig, code):
    hit = []

    def on_call(frame, event, arg):
        if event == "call" and frame.f_code is code and not hit:
            hit.append(frame)
            signal.getsignal(signal.SIGALRM)(signal.SIGALRM, frame)

    try:
        with rig.up() as stack:
            run_all(stack)
            sys.setprofile(on_call)
    finally:
        sys.setprofile(None)
    assert hit
    assert rig.daemon.objects() == []


def test_teardown_never_starts_a_command_past_the_deadline(rig):
    """The whole process was stalled, so no interrupt could come: what is left is said, not
    silently left, and the next session's reap has it."""
    with pytest.raises(l2.CleanupError, match="endpoint:local"), rig.up(deadline=100) as stack:
        run_all(stack)
        rig.clock.now += 100
        mark = len(rig.daemon.log)
    assert rig.daemon.log[mark:] == []
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)


def test_the_stack_refuses_where_its_deadline_could_not_interrupt_the_body(rig):
    raised = []

    def elsewhere():
        try:
            with rig.up():
                pass
        except RuntimeError as exc:
            raised.append(str(exc))

    thread = threading.Thread(target=elsewhere)
    thread.start()
    thread.join()
    assert len(raised) == 1 and "main thread" in raised[0]
    with rig.up(), pytest.raises(RuntimeError, match="already in use"), rig.up(attempt="att-2"):
        pytest.fail("never up")
    assert rig.daemon.objects() == []


@pytest.mark.parametrize("fails", [False, True], ids=["after-success", "beside-a-failure"])
def test_a_leftover_raises_cleanup_error_and_keeps_the_earlier_failure(rig, fails):
    earlier = AssertionError("deliberate failure in the body")
    with pytest.raises(l2.CleanupError, match="att-1") as err, rig.up() as stack:
        run_all(stack)
        rig.daemon.refuse_rm = True
        if fails:
            raise earlier
    assert err.value.__cause__ is (earlier if fails else None)
    assert rig.daemon.objects()


def test_an_endpoint_that_will_not_list_is_not_taken_for_clean(rig):
    with pytest.raises(l2.CleanupError, match="endpoint:local"), rig.up():
        rig.daemon.fail.append(lambda h, a: Result(1, "", "daemon gone")
                               if a[0] == "ps" else None)


def test_the_body_is_cut_to_the_deadline_and_teardown_keeps_its_reserve(rig):
    with rig.up(deadline=100, reserve=30) as stack:
        rig.clock.now += 50
        assert stack.remaining() == 20
        stack.run("controller", "true")
        assert rig.daemon.timeouts[-1][1] == 20
        rig.clock.now += 25                     # inside the reserve
        assert stack.remaining() == 0
        with pytest.raises(l2.StackTimeout, match="deadline"):
            stack.run("worker-a", "true")
        assert "unavailable" in stack.log_tail("controller")
        mark = len(rig.daemon.timeouts)
    bounds = [t for _, t in rig.daemon.timeouts[mark:]]
    assert bounds and set(bounds) == {12.5}     # half of what is left of the reserve
    assert rig.daemon.objects() == []
    with pytest.raises(ValueError), rig.up(deadline=30, reserve=30):
        pass


def pushes(daemon: FakeDaemon) -> list:
    return [a for _, a in daemon.log if a[0] == "push" or "--push" in a
            or a[:3] == ["buildx", "imagetools", "create"]]


def test_a_registry_miss_fails_without_a_build_or_a_push(tmp_path, monkeypatch):
    monkeypatch.delenv("RALPHD_L2_NO_BUILD", raising=False)
    rig = Rig(tmp_path, registry=REGISTRY)
    with pytest.raises(RuntimeError, match="RALPHD_L2_NO_BUILD"), rig.up():
        pytest.fail("never up")
    assert rig.daemon.commands("pull"), "the registry was never asked"
    assert not rig.daemon.commands("build") and not rig.daemon.commands("buildx", "build")
    assert pushes(rig.daemon) == []
    assert rig.daemon.objects() == []


def test_with_a_registry_each_role_pulls_its_base_and_builds_only_its_top(tmp_path):
    rig = Rig(tmp_path, registry=REGISTRY)
    bases = [rig.images.ref(r) for r in ("base-controller", "base-worker")]
    for ref in bases:
        rig.daemon.registry[ref] = {"linux/amd64"}
    with rig.up():
        pass
    assert [a[-1] for _, a in rig.daemon.commands("pull")] == bases
    assert [a[a.index("-t") + 1] for _, a in rig.daemon.commands("build")] == [
        rig.images.ref(r) for r in ("dist-controller", "dist-worker")]
    assert pushes(rig.daemon) == []


@pytest.mark.parametrize("registry", [None, REGISTRY], ids=["built-here", "pulled"])
def test_the_scenario_deadline_starts_once_the_images_are_there(tmp_path, monkeypatch, registry):
    monkeypatch.delenv("RALPHD_L2_NO_BUILD", raising=False)
    rig = Rig(tmp_path, registry=registry)
    if registry:
        for role in ("dist-controller", "dist-worker"):
            base = rig.images.plan_role(role).base.rpartition("/")[2]
            rig.daemon.registry[f"{registry}/l2/{base}"] = {"linux/amd64"}

    def slow(host, args):
        if args[0] in ("pull", "build", "start") or is_warm(args):
            rig.clock.now += 150                # each one alone outlasts the whole deadline of 100

    rig.daemon.fail.append(slow)
    with rig.up(deadline=100, reserve=30) as stack:
        assert stack.remaining() == 70          # all of the body's time
        run_all(stack)                          # and the roles' images are there to run
        owned = stack.labels(**{ROLE_LABEL: "warm"})
    fetched = [a for _, a in rig.daemon.log if a[0] in ("pull", "build")]
    assert [a[0] for a in fetched].count("pull") == (2 if registry else 0)
    assert len(fetched) == 4    # a base and a top for each role, each once: start found them locally
    # each role's image was started once, before any of the stack's own objects
    warmed = [a for _, a in rig.daemon.log if is_warm(a)]
    assert [rig.daemon._labels(a) for a in warmed] == [owned, owned]     # for the reaper
    assert [a[a.index("--entrypoint") + 2] for a in warmed] == [
        rig.images.ref(r) for r in ("dist-controller", "dist-worker")]
    verbs = [a[0] if a[0] == "run" else " ".join(a[:2]) for _, a in rig.daemon.log]
    started = [i for i, (_, a) in enumerate(rig.daemon.log) if a[:2] == ["start", "-a"]]
    assert len(started) == 2 and verbs.index("network create") > max(started)
    assert rig.daemon.objects() == []


def _make_container(rig, host, args) -> None:
    """The daemon carries out a warm-up's ``create``, whatever becomes of the reply."""
    rig.daemon.create(rig.daemon.state[host], args)


def _reply_lost(rig, nth: int, error: BaseException):
    seen = []

    def lost(host, args):
        if is_warm(args):
            seen.append(args)
            if len(seen) == nth:
                _make_container(rig, host, args)
                raise error

    return lost


def _start_fails(rig, answer):
    def failed(host, args):
        if args[:2] == ["start", "-a"]:
            if isinstance(answer, BaseException):
                raise answer
            return answer

    return failed


def _reap_fails(rig, _):
    def failed(host, args):
        if args[0] == "ps" and f"label={LABEL}" in args:       # the reap lists every attempt's
            return Result(1, "", "daemon busy")

    return failed


@pytest.mark.parametrize(("fault", "error"), [
    pytest.param(lambda rig: _reply_lost(rig, 1, DockerTimeout("no reply")), DockerTimeout,
                 id="first-create-reply-lost"),
    pytest.param(lambda rig: _reply_lost(rig, 2, DockerTimeout("no reply")), DockerTimeout,
                 id="second-create-reply-lost"),
    pytest.param(lambda rig: _reply_lost(rig, 1, KeyboardInterrupt()), KeyboardInterrupt,
                 id="interrupted-inside-create"),
    pytest.param(lambda rig: _start_fails(rig, DockerTimeout("hung")), DockerTimeout,
                 id="start-times-out"),
    pytest.param(lambda rig: _start_fails(rig, Result(1, "", "exec format error")), l2.DockerError,
                 id="first-start-fails"),
    pytest.param(lambda rig: _reap_fails(rig, None), l2.DockerError, id="the-reap-after-it-fails"),
])
@pytest.mark.parametrize("took", [0, 500], ids=["at-once", "past-the-deadline"])
def test_a_preparation_that_fails_leaves_no_warm_up_container(rig, fault, error, took):
    planted = fault(rig)

    def slow(host, args):
        if is_warm(args):
            rig.clock.now += took                # preparing outlasts the whole scenario deadline

    rig.daemon.fail += [slow, planted]
    with pytest.raises(error), rig.up(deadline=100, reserve=30):
        pytest.fail("never up")
    assert any(is_warm(a) for _, a in rig.daemon.log), "no warm-up container was ever asked for"
    assert rig.daemon.objects() == []


@pytest.mark.parametrize("end", ["success", "failure", "timeout"])
def test_every_warm_up_container_is_labelled_recorded_and_removed(rig, end):
    made = []
    error = {"success": None, "failure": AssertionError, "timeout": l2.StackTimeout}[end]
    with pytest.raises(error) if error else contextlib.nullcontext(), rig.up() as stack:
        made += [(oid, box["labels"]) for oid, box in rig.daemon.state[""]["containers"].items()]
        assert [labels for _, labels in made] == [stack.labels(**{ROLE_LABEL: "warm"})] * 2
        recorded = {e["id"] for e in stack.records.events
                    if e["event"] == "stack.created" and e["kind"] == "container"}
        assert recorded == {oid for oid, _ in made}
        if end == "failure":
            raise AssertionError("deliberate failure in the body")
        if end == "timeout":
            rig.clock.now += 71
            stack.run("controller", "true")
    assert len(made) == 2
    removed = [a for _, a in rig.daemon.commands("rm")]
    assert removed == [["rm", "-f", "-v", *[oid for oid, _ in made]]], "not by the recorded ids"
    assert rig.daemon.objects() == []


@pytest.mark.parametrize("fault", [
    pytest.param(lambda rig: _reply_lost(rig, 1, DockerTimeout("no reply")), id="reply-lost"),
    pytest.param(lambda rig: _start_fails(rig, DockerTimeout("no reply")), id="start-times-out"),
])
@pytest.mark.parametrize("daemon", ["keeps", "will-not-list"])
def test_a_cleanup_that_fails_after_a_warm_up_is_reported_beside_its_failure(rig, fault, daemon):
    planted = fault(rig)

    def gone(host, args):
        if daemon == "will-not-list" and args[0] == "ps" and rig.daemon.commands("create"):
            return Result(1, "", "daemon gone")

    rig.daemon.refuse_rm = True
    rig.daemon.fail += [planted, gone]
    with pytest.raises(l2.CleanupError, match="att-1") as err, rig.up():
        pytest.fail("never up")
    assert isinstance(err.value.__cause__, DockerTimeout)
    assert "no reply" in str(err.value.__cause__)
    assert "endpoint:local" in str(err.value)
    assert rig.daemon.objects()


LISTINGS = {"containers": ["ps"], "networks": ["network", "ls"], "volumes": ["volume", "ls"]}


class Refusing:
    """A daemon that fails its next ``times`` commands with one of these prefixes, from the first
    warm-up on; the reap's listing, which names no attempt, is spared."""

    def __init__(self, rig: Rig, times: int, *prefixes: list[str], by: str = "answer"):
        self.rig, self.times, self.prefixes, self.by = rig, times, prefixes, by
        rig.daemon.fail.append(self)

    def __call__(self, host, args):
        if (self.times <= 0 or not self.rig.daemon.commands("create") or f"label={LABEL}" in args
                or not any(args[:len(p)] == p for p in self.prefixes)):
            return None
        self.times -= 1
        if self.by == "timeout":
            raise DockerTimeout("took too long")
        return Result(1, "", "daemon busy")


ENDS = {
    "reply-lost": (lambda rig: _reply_lost(rig, 1, DockerTimeout("no reply")), DockerTimeout),
    "start-fails": (lambda rig: _start_fails(rig, Result(1, "", "exec format error")),
                    l2.DockerError),
    "success": (lambda rig: lambda host, args: None, None),
}


@pytest.mark.parametrize("end", ENDS)
@pytest.mark.parametrize("times", [1, 5])
@pytest.mark.parametrize(("refused", "by"), [
    *[pytest.param([prefix], "answer", id=f"{kind}-listing") for kind, prefix in LISTINGS.items()],
    pytest.param([["volume", "ls"]], "timeout", id="volumes-listing-times-out"),
    pytest.param([["rm"]], "answer", id="removal"),
    pytest.param([["rm"]], "timeout", id="removal-times-out"),
    pytest.param([["ps"], ["rm"]], "answer", id="listing-and-removal"),
    pytest.param([*LISTINGS.values(), ["rm"], ["network", "rm"], ["volume", "rm"]], "answer",
                 id="everything"),
])
def test_a_daemon_that_refuses_for_a_moment_keeps_no_warm_up_container(
        rig, end, times, refused, by):
    """What teardown cannot list or remove at first it tries again: the scenario ends as it would
    have, and nothing is left."""
    planted, error = ENDS[end]
    refusing = Refusing(rig, 0, *refused, by=by)
    rig.daemon.fail.append(planted(rig))
    began = []

    def torn_down(host, args):
        if not began and (args[0] == "rm" or "--filter" in args and f"label={LABEL}" not in args):
            began.append(rig.clock.now)
            refusing.times = times

    rig.daemon.fail.insert(0, torn_down)
    with pytest.raises(error) if error else contextlib.nullcontext(), \
            rig.up(deadline=100, reserve=30):
        assert end == "success", "never up"
    assert refusing.times == 0, "the daemon never refused"
    assert rig.daemon.objects() == []
    assert rig.clock.now <= began[0] + 30


@pytest.mark.parametrize("kind", ["networks", "volumes"])
def test_a_kind_that_is_never_listed_keeps_no_container_and_is_reported(rig, kind):
    Refusing(rig, sys.maxsize, LISTINGS[kind])
    rig.daemon.fail.append(_reply_lost(rig, 1, DockerTimeout("no reply")))
    began = rig.clock.now
    with pytest.raises(l2.CleanupError, match="endpoint:local.*daemon busy") as err, \
            rig.up(deadline=100, reserve=30):
        pytest.fail("never up")
    assert "no reply" in str(err.value.__cause__)
    assert rig.daemon.objects() == []
    assert rig.clock.now <= began + 30


def test_a_recorded_container_is_removed_by_its_id_when_no_listing_ever_answers(rig):
    """The first removal fails too: the recorded id is all there is to try again with."""
    refusing = Refusing(rig, 1, ["rm"])
    Refusing(rig, sys.maxsize, *LISTINGS.values())
    with pytest.raises(l2.CleanupError, match="endpoint:local") as err, rig.up():
        warmed = list(rig.daemon.state[""]["containers"])
    assert refusing.times == 0 and len(warmed) == 2
    assert rig.daemon.objects() == []
    assert err.value.__cause__ is None


@pytest.mark.parametrize("after", [1, 2, 4])
@pytest.mark.parametrize("answer", [DockerTimeout("no reply"), KeyboardInterrupt(),
                                    Result(1, "", "error during connect: EOF")],
                         ids=["timeout", "interrupt", "connection-lost"])
def test_a_container_the_daemon_makes_after_its_create_was_given_up_is_removed(rig, answer, after):
    """No reply came and the first listings of teardown are empty: the daemon was still at it."""
    late, listed = [], []

    def busy(host, args):
        if is_warm(args) and not late:
            late.append(args)
            if isinstance(answer, BaseException):
                raise answer
            return answer
        if late and args[0] == "ps":
            listed.append(args)
            if len(listed) == after + 1:
                _make_container(rig, host, late[0])

    rig.daemon.fail.append(busy)
    with pytest.raises(type(answer) if isinstance(answer, BaseException) else l2.DockerError), \
            rig.up():
        pytest.fail("never up")
    assert len(listed) > after, "teardown stopped looking before the container was there"
    assert rig.daemon.commands("rm")
    assert rig.daemon.objects() == []


def _lost_create_made_later(rig, lost, listing: str, seconds: float, nth: int = 1):
    """The first command ``lost`` names gets no reply. The daemon makes its object only after it
    has read what teardown's ``nth`` listing of kind ``listing`` asks for, and that reply arrives
    ``seconds`` later: an empty one, whatever the daemon holds by then."""
    asked, listed = [], []

    def late(host, args):
        if not asked and lost(args):
            asked.append(args)
            raise DockerTimeout("no reply")
        if (asked and args[:len(LISTINGS[listing])] == LISTINGS[listing]
                and f"label={LABEL}=att-1" in args):
            listed.append(rig.clock.now)
            if len(listed) == nth:
                rig.daemon.runner(["docker", *asked[0]], None, 1.0)
                rig.clock.now += seconds
                return Result(0, "")

    rig.daemon.fail.append(late)


def _is_create(kind: str):
    return lambda args: args[:2] == [kind, "create"]


@pytest.mark.parametrize(("lost", "listing", "seconds", "nth"), [
    pytest.param(is_warm, "networks", 6, 1, id="slow-networks-listing"),
    pytest.param(is_warm, "volumes", 6, 1, id="slow-volumes-listing"),
    pytest.param(is_warm, "containers", 6, 1, id="containers-reply-from-before-the-boundary"),
    pytest.param(is_warm, "containers", 2, 6, id="the-last-containers-reply-from-before-it"),
    pytest.param(is_warm, "networks", 12, 3, id="slow-networks-listing-in-a-later-try"),
    pytest.param(_is_create("network"), "volumes", 6, 1, id="late-network-slow-volumes-listing"),
    pytest.param(_is_create("network"), "networks", 6, 1, id="late-network-delayed-reply"),
    pytest.param(_is_create("volume"), "volumes", 6, 1, id="late-volume-delayed-reply"),
])
def test_an_empty_listing_begun_before_the_late_create_boundary_proves_nothing(
        rig, lost, listing, seconds, nth):
    _lost_create_made_later(rig, lost, listing, seconds, nth)
    began = rig.clock.now
    with pytest.raises(DockerTimeout, match="no reply"), rig.up(deadline=100, reserve=30):
        pytest.fail("never up")
    assert rig.daemon.objects() == []
    assert rig.clock.now <= began + 30


@pytest.mark.parametrize(("reserve", "clean"), [(4, False), (5, False), (6, True), (30, True)])
def test_a_lost_reply_is_clean_only_with_a_listing_begun_at_the_late_create_boundary(
        rig, reserve, clean):
    """An idle daemon: what decides is whether the reserve lets a listing begin late enough."""
    rig.daemon.fail.append(_reply_lost(rig, 1, DockerTimeout("no reply")))
    listed = []

    def noted(host, args):
        if args[0] == "ps" and f"label={LABEL}=att-1" in args:
            listed.append(rig.clock.now)

    rig.daemon.fail.insert(0, noted)
    began = rig.clock.now
    with pytest.raises(DockerTimeout if clean else l2.CleanupError) as err, \
            rig.up(deadline=100, reserve=reserve):
        pytest.fail("never up")
    assert rig.daemon.objects() == []
    assert (listed[-1] >= began + 5) is clean
    if not clean:
        assert "could not verify: ['endpoint:local']" in str(err.value)
        assert "no reply" in str(err.value.__cause__)


@pytest.mark.parametrize("by", ["answer", "timeout"])
def test_a_reply_from_before_the_boundary_and_no_later_one_is_reported(rig, by):
    _lost_create_made_later(rig, is_warm, "containers", 6)
    listed = []

    def gone(host, args):
        if args[0] == "ps" and f"label={LABEL}=att-1" in args:
            listed.append(args)
            if len(listed) > 1:
                if by == "timeout":
                    raise DockerTimeout("daemon gone")
                return Result(1, "", "daemon gone")

    rig.daemon.fail.insert(0, gone)
    began = rig.clock.now
    with pytest.raises(l2.CleanupError, match="could not verify.*endpoint:local") as err, \
            rig.up(deadline=100, reserve=30):
        pytest.fail("never up")
    assert "no reply" in str(err.value.__cause__)
    assert rig.daemon.objects(), "the late container is what could not be verified"
    assert rig.clock.now <= began + 30


def test_a_teardown_that_meets_no_fault_lists_each_kind_once_and_never_waits(rig):
    began = rig.clock.now
    with rig.up() as stack:
        run_all(stack)
        mark = len(rig.daemon.log)
    after = [a for _, a in rig.daemon.log[mark:]]
    assert [a for a in after if "--filter" in a] == [
        a for prefix in LISTINGS.values() for a in after if a[:len(prefix)] == prefix]
    assert sum("--filter" in a for a in after) == 3
    assert rig.clock.now == began


def _preparing_outlasts_the_deadline(rig) -> None:
    """The first starts of the two images took longer than the whole scenario may."""
    def slow(host, args):
        if args[:2] == ["start", "-a"]:
            rig.clock.now += 55

    rig.daemon.fail.append(slow)


PREPARING = {f.__code__: f.__name__ for f in (
    l2.DistStack.prepare, l2.DistStack.warm_images, l2.DistStack._make, l2.DistStack._record)}


@pytest.mark.parametrize("declared", [[], NUL_PATHS], ids=["plain", "nul"])
@pytest.mark.parametrize("failure", [OSError, KeyboardInterrupt])
def test_teardown_has_its_whole_reserve_wherever_preparing_ends(tmp_path, failure, declared):
    """A failure planted at each call ``prepare`` makes from the first warm-up container on, before
    the call and after it, one run each: none of them leaves the container behind."""
    points = []

    def run(nth: int) -> bool:
        """One bring-up that fails at the nth point; False when there are fewer."""
        (tmp_path / f"{nth}").mkdir()
        rig = Rig(tmp_path / f"{nth}")
        rig.daemon.image_volumes["dist-worker"] = declared
        _preparing_outlasts_the_deadline(rig)
        planted, seen = failure("planted"), []

        def fail_at(frame, event, arg):
            caller = frame.f_back if event in ("call", "return") else frame
            if PREPARING.keys().isdisjoint((frame.f_code, caller.f_code)) or \
                    not rig.daemon.objects():
                return
            called = arg.__name__ if event.startswith("c_") else frame.f_code.co_name
            seen.append(f"{event} {called}")
            if len(seen) == nth:
                points.append(seen[-1])
                raise planted

        before = sys.getprofile()
        sys.setprofile(fail_at)
        try:
            with rig.up(deadline=100, reserve=30):
                sys.setprofile(before)
        except failure as exc:
            assert exc is planted
        finally:
            sys.setprofile(before)
        assert rig.daemon.objects() == [], f"left behind by a failure at {points[-1]}"
        if len(seen) < nth:
            return False
        first = next(t for a, t in rig.daemon.timeouts if a[0] == "rm" or "--filter" in a)
        assert first >= 15, f"half of the reserve, not {first}, after {points[-1]}"
        return True

    nth = 1
    while run(nth):
        nth += 1
    assert {"c_call print", "c_return print", "call _record", "return emit", "return warm_images",
            "return prepare"} <= set(points), "a step of preparing was never failed at"


@pytest.mark.parametrize("keeps", [False, True], ids=["removed", "kept"])
def test_the_images_ready_line_that_cannot_be_printed_costs_no_teardown(rig, monkeypatch, keeps):
    class Gone:
        def write(self, text):
            raise BrokenPipeError("the reader of the output is gone")

        def flush(self):
            pass

    _preparing_outlasts_the_deadline(rig)
    rig.daemon.refuse_rm = keeps
    with pytest.raises(l2.CleanupError if keeps else BrokenPipeError) as err, \
            monkeypatch.context() as patch:
        patch.setattr(sys, "stdout", Gone())
        with rig.up(deadline=100, reserve=30):
            pytest.fail("never up")
    assert len(rig.daemon.commands("start", "-a")) == 2
    removals = [t for a, t in rig.daemon.timeouts if a[0] == "rm"]
    assert removals[0] == 15
    assert bool(rig.daemon.objects()) is keeps
    if keeps:
        assert isinstance(err.value.__cause__, BrokenPipeError)


class Unwritable(Records):
    """Records on a disk that is full from the event ``since`` on."""

    def __init__(self, since: str):
        super().__init__(path="")
        self.since, self.full = since, False

    def emit(self, event, **fields):
        self.full = self.full or event == self.since
        if self.full:
            raise OSError(28, "No space left on device")
        return super().emit(event, **fields)

    def docker_for(self, rig: Rig):
        """Docker commands are recorded too, as without a fake daemon."""
        return lambda endpoint, key: Docker(endpoint, key=key, runner=rig.daemon.runner,
                                            emit=self.emit)


@pytest.mark.parametrize("since", ["stack.created", "stack.up", "stack.down"])
@pytest.mark.parametrize("keeps", [False, True], ids=["removed", "kept"])
def test_records_that_cannot_be_written_keep_no_removal_from_running(rig, since, keeps):
    records = Unwritable(since)
    rig.daemon.refuse_rm = keeps
    with pytest.raises(l2.CleanupError if keeps else OSError, match="att-1" if keeps else "space") \
            as err, rig.up(records=records, docker=records.docker_for(rig)):
        assert since == "stack.down", "never up"
    assert bool(rig.daemon.objects()) is keeps
    if keeps and since != "stack.down":
        assert isinstance(err.value.__cause__, OSError)


def test_docker_that_can_no_longer_be_run_is_reported_beside_the_failure_of_preparing(rig):
    def missing(host, args):
        if rig.daemon.commands("start", "-a"):
            raise FileNotFoundError(2, "No such file or directory", "docker")

    rig.daemon.fail.append(missing)
    with pytest.raises(l2.CleanupError, match="endpoint:local.*No such file") as err, rig.up():
        pytest.fail("never up")
    assert isinstance(err.value.__cause__, FileNotFoundError)
    assert rig.daemon.commands("rm") and len(rig.daemon.commands("ps")) > 1


def test_restart_stop_start_and_the_network_cut_act_on_the_recorded_id(rig):
    with rig.up() as stack:
        run_all(stack)
        cid = stack.ids["worker-a"]
        mark = len(rig.daemon.log)              # past the images' first starts
        stack.stop("worker-a")
        assert rig.box(cid)["state"] == "exited"
        stack.resume("worker-a")
        stack.restart("worker-a")
        assert (rig.box(cid)["state"], rig.box(cid)["starts"]) == ("running", 3)
        stack.disconnect("worker-a")
        assert rig.box(cid)["networks"] == {}
        stack.connect("worker-a")
        assert rig.box(cid)["networks"] == {NET: {"worker-a"}}, "the name it was reached by"
        acted = [a for _, a in rig.daemon.log[mark:]
                 if a[0] in ("stop", "start", "restart") or a[1:2] in (["connect"],
                                                                       ["disconnect"])]
        assert [a[-1] for a in acted] == [cid] * 5
    assert rig.daemon.objects() == []


def test_the_shared_fake_alone_restarts_stops_starts_and_cuts_a_container_it_ran():
    """The shared fake's lifecycle and network verbs need nothing the distributed support records."""
    daemon = FakeDaemon()
    d = daemon.factory("local", "key")
    net = d.out("network", "create", "net").strip()
    cid = d.out("run", "-d", "--name", "box", "--network", "net", "--network-alias", "a", "image").strip()
    box = daemon.state[""]["containers"][cid]
    d.run("stop", cid)
    assert box["state"] == "exited"
    d.run("start", cid)
    d.run("restart", cid)
    assert (box["state"], box["starts"]) == ("running", 3)
    assert d.run("network", "connect", net, cid, check=False).returncode == 1, "it is on it already"
    d.run("network", "disconnect", net, cid)
    assert box["networks"] == {}
    assert d.run("network", "disconnect", net, cid, check=False).returncode == 1
    d.run("network", "connect", "--alias", "b", net, cid)
    assert box["networks"] == {"net": {"b"}}


def test_only_the_distributed_support_answers_what_the_distributed_stack_alone_asks():
    """``create``, the start of what it made and an image's declared volumes are no part of the
    shared fake."""
    create = ["create", "--name", "box", "--entrypoint", "sh", "ralphd-l2-dist-worker:t", "-c", "x"]
    inspect = ["image", "inspect", "--format", "{{json .Config.Volumes}}", "ralphd-l2-dist-worker:t"]
    shared, dist = FakeDaemon(), DistFakeDaemon()
    for daemon in (shared, dist):
        d = daemon.factory("local", "key")
        d.run("pull", inspect[-1])
    d = shared.factory("local", "key")
    assert "unsupported" in d.run(*create, check=False).stderr and shared.objects() == []
    assert d.run(*inspect, check=False).stdout != "null\n"
    dist.image_volumes["dist-worker"] = ["/data"]
    d = dist.factory("local", "key")
    assert d.out(*inspect).strip() == '{"/data": {}}'
    cid = d.out(*create).strip()
    box = dist.state[""]["containers"][cid]
    assert (box["ref"], box["args"], box["flags"]["--entrypoint"]) == (inspect[-1], ["-c", "x"], ["sh"])
    assert (box["state"], box["starts"]) == ("created", 0)
    d.run("start", "-a", cid)
    assert (box["state"], box["starts"]) == ("exited", 1)


def test_the_next_session_reaps_the_stack_a_killed_one_left(rig):
    """The planted death is a real stack that never reached its teardown, owned by no process."""
    killed = l2.DistStack(rig.placement, rig.images, "dead-1", clock=rig.clock,
                          docker=rig.daemon.docker_for(rig.placement))
    killed.owner = f"{socket.gethostname()}:{NO_SUCH_PID}"
    killed.start()
    run_all(killed)
    assert len(rig.daemon.objects()) == 7
    with rig.up() as stack:
        assert stack.reaped["endpoint:local"] == {"containers": 3, "networks": 1, "volumes": 3}
        assert {labels["ralphd.ci"] for *_, labels in rig.daemon.objects()} == {"att-1"}
    assert rig.daemon.objects() == []


def test_the_distributed_support_takes_no_argument_a_process_cannot_be_given():
    d = DistFakeDaemon().factory("local", "key")
    with pytest.raises(ValueError, match="null byte"):
        d.run("create", "--name", "a\0b", "image")
    with pytest.raises(OSError, match="Argument list too long"):
        d.run("create", "--name", "x" * 128 * 1024, "image")


@pytest.mark.parametrize(("more", "status"), [(0, "499"), (4096, "499"), (4097, "201")])
def test_the_distributed_support_gives_up_a_request_whose_input_ends_with_it(more, status):
    """As the daemon does, which reads on while it answers."""
    daemon = DistFakeDaemon()
    body = ('{"Image": "ralphd-l2-dist-worker:t", "Entrypoint": ["sh"], "Cmd": [], "Labels": {}, '
            '"HostConfig": {"NetworkMode": "none", "Mounts": []}}')
    answer = daemon.factory("local", "key").out(
        "system", "dial-stdio", input="POST /containers/create?name=box HTTP/1.1\r\n"
        f"Content-Length: {len(body)}\r\n\r\n{body}" + "x" * more)
    assert answer.split()[1] == status
    assert len(daemon.objects()) == (status == "201")


# ---- a scenario's CA, closed directories and enrolment (PRD H.3) -------------------------------------


class Hosted(DistFakeDaemon):
    """A fake daemon whose helpers and execs run here: each state volume is a directory under `root`,
    and `python` is this interpreter."""

    def __init__(self, root: Path) -> None:
        super().__init__()
        self.root = root
        self.ran: list[tuple[str, list[str]]] = []  # (container, command) of each process run
        self._stdin: str | None = None

    def volume(self, box: dict) -> Path:
        [name] = [fields["src"] for fields in (
            dict(part.partition("=")[::2] for part in mount.split(",")) for mount in box["flags"]["--mount"]
        ) if fields["dst"] == f"{STATE_DIR}/."]
        made = self.root / name
        made.mkdir(exist_ok=True)  # as open as a new volume
        return made

    def argv(self, box: dict, command: list[str]) -> list[str]:
        state = str(self.volume(box))
        program, *rest = command
        assert program == "python"
        return [sys.executable, *(word.replace(STATE_DIR, state) for word in rest)]

    def _process(self, box: dict, command: list[str], stdin: str | None) -> Result:
        self.ran.append((box["name"], list(command)))
        given = "" if stdin is None else stdin.replace(f'"{STATE_DIR}', f'"{self.volume(box)}')
        done = subprocess.run(self.argv(box, command), input=given, capture_output=True, text=True,
                              timeout=wait_bound(), check=False)
        return Result(done.returncode, done.stdout, done.stderr)

    def runner(self, argv: list[str], stdin: str | None, timeout: float) -> Result:
        self._stdin = stdin
        return super().runner(argv, stdin, timeout)

    def _dispatch(self, host: str, st: dict, a: list[str]) -> Result:
        if a[0] == "exec":
            at = 2 if a[1] == "-i" else 1
            [box] = [one for one in st["containers"].values() if one["name"] == a[at]]
            return self._process(box, a[at + 1:], self._stdin)
        res = super()._dispatch(host, st, a)
        if a[:2] == ["start", "-a"] and res.returncode == 0:
            box = st["containers"][a[-1]]
            if box["labels"][ROLE_LABEL] == "helper":
                return self._process(box, box["args"], self._stdin)
        return res


@contextlib.contextmanager
def serving(daemon: Hosted, stack: l2.DistStack, name: str, *command: str, log: Path):
    """`command` as the long-running process of the stack's container `name`."""
    stack.run(name, *command)
    with log.open("ab") as errors:
        child = subprocess.Popen(
            daemon.argv(daemon.state[""]["containers"][stack.ids[name]], list(command)),
            stdout=subprocess.PIPE, stderr=errors,
            preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
        )
    try:
        yield child
    finally:
        child.kill()
        child.wait()
        child.stdout.close()


def first_line(child: subprocess.Popen, log: Path) -> str:
    said = b""
    while b"\n" not in said:
        ready, _, _ = select.select([child.stdout], [], [], wait_bound())
        assert ready, "nothing printed"
        read = os.read(child.stdout.fileno(), 4096)
        assert read, log.read_text()
        said += read
    return said.decode().splitlines()[0]


def closed(directory: Path) -> bool:
    return stat.S_IMODE(directory.stat().st_mode) == 0o700


def test_the_stack_makes_a_ca_closes_the_directories_and_enrols_a_worker_that_runs_a_job(
        rig, short):  # noqa: F811
    rig.daemon = daemon = Hosted(short)
    interval, deadline = int(scaled(5)), int(scaled(15))
    heartbeat = {"heartbeat_interval": interval, "heartbeat_deadline": deadline}
    controller = {
        "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": f"{STATE_DIR}/db/catalogue.db",
        "journal_dir": f"{STATE_DIR}/journal", "marks_dir": f"{STATE_DIR}/marks",
        "admin_socket": ADMIN_SOCKET, "tls_cert_file": TLS_CERT, "tls_key_file": TLS_KEY,
        "auth": "token", "first_admin_file": FIRST_ADMIN, "node_auth": "key", **heartbeat,
    }
    launcher = {
        "socket": f"{STATE_DIR}/launcher.sock", "run_root": f"{STATE_DIR}/runs", "launch_timeout": 600,
        "engine_command": [sys.executable, "-m", "ralphd.testing.distfake.engine"],
    }
    log = short / "processes.log"
    with rig.up(deadline=scaled(SCENARIO_DEADLINE_S)) as stack:
        held_by = daemon.state[""]["volumes"]
        ca = stack.make_ca("controller", "127.0.0.1", "controller")
        stack.provision("controller", {"controller": controller}, "ralphd.dist.controller", "controller")
        volume = daemon.root / "l2-att-1-controller"

        with serving(daemon, stack, "controller", "python", "-m", "ralphd.dist.controller",
                     f"{STATE_DIR}/controller.json", log=log) as served:
            line = first_line(served, log)
            assert line.startswith("controller: listening on 127.0.0.1:"), line
            port = int(line.rsplit(":", 1)[1])
            worker = {
                "node": "node-a", "controller_url": f"wss://127.0.0.1:{port}", "ca_file": CA_FILE,
                "state_dir": f"{STATE_DIR}/worker", "run_root": f"{STATE_DIR}/runs",
                "launcher_socket": f"{STATE_DIR}/launcher.sock", "backoff_base": 1, "backoff_ceiling": 2,
                "retransmit_interval": 2, **heartbeat,
            }
            stack.trust("worker-a", ca)
            stack.provision("worker-a", {"worker": worker, "launcher": launcher}, "ralphd.dist.worker",
                            "worker")
            node = daemon.root / "l2-att-1-worker-a"

            # without the admin's token the enrolment is refused, and says so
            with pytest.raises(l2.DockerError, match="register worker-a: .*credential_required"):
                stack.register("worker-a")
            stack.register("worker-a", token_file=FIRST_ADMIN)

            # the closed directories, the server's key on its volume alone, and only the CA's
            # certificate on the worker's
            for directory in (volume, volume / "tls", node, node / "worker", node / "runs"):
                assert closed(directory), directory
            keys = {path.relative_to(short).as_posix() for path in short.rglob("*")
                    if path.is_file() and b"PRIVATE KEY" in path.read_bytes()}
            assert keys == {"l2-att-1-controller/tls/server.key"}
            assert stat.S_IMODE((volume / "tls" / "server.key").stat().st_mode) == 0o600
            assert (node / "ca.pem").read_text() == ca and ca.count("BEGIN CERTIFICATE") == 1
            assert set(held_by) == {"l2-att-1-controller", "l2-att-1-worker-a", "l2-att-1-worker-b"}
            assert all(one["labels"][LABEL] == stack.attempt for one in held_by.values())

            def ask(verb: str, **arguments) -> dict:
                done = stack.exec("controller", "python", "-m", "ralphd.dist.admin", "--token-file",
                                  FIRST_ADMIN, ADMIN_SOCKET, verb, json.dumps(arguments))
                return json.loads(done.stdout)

            def completed():
                found = ask("catalogue")["completion_pending"]
                return [one for one in found if one["run"] == "run-1"] or None

            stack.run("worker-a", "python", "-m", "ralphd.dist.worker", f"{STATE_DIR}/worker.json")
            box = daemon.state[""]["containers"][stack.ids["worker-a"]]
            children = []
            try:
                for module, config in (("launcher", "launcher"), ("worker", "worker")):
                    command = ["python", "-m", f"ralphd.dist.{module}", f"{STATE_DIR}/{config}.json"]
                    with log.open("ab") as errors:
                        children.append(subprocess.Popen(
                            daemon.argv(box, command), stdout=errors, stderr=errors,
                            preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL)))
                    if module == "launcher":
                        wait_for_event(lambda: (node / "launcher.sock").exists() or None,
                                       what="the launcher's socket")
                ask("submit", run="run-1", node="node-a", payload={"events": 3})
                [verdict] = wait_for_event(completed, what="run-1 to complete")
            finally:
                for child in reversed(children):
                    child.kill()
                    child.wait()
        assert (verdict["tuple"]["outcome"], verdict["tuple"]["final"]) == ("succeeded", 3)
    assert daemon.objects() == []  # the volumes too, and with them the keys


def test_each_scenario_has_a_ca_of_its_own_that_signs_the_server_s_certificate(rig, short):  # noqa: F811
    rig.daemon = daemon = Hosted(short)
    made = []
    for attempt in ("att-1", "att-2"):
        with rig.up(attempt=attempt, deadline=scaled(SCENARIO_DEADLINE_S)) as stack:
            made.append(stack.make_ca("controller"))  # for the name the workers reach it by
        tls = short / f"l2-{attempt}-controller" / "tls"
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(tls / "server.pem", tls / "server.key")
        handshake(context, ssl.create_default_context(cadata=made[-1]), "controller")
    assert made[0] != made[1]
    with pytest.raises(ssl.SSLCertVerificationError):
        handshake(context, ssl.create_default_context(cadata=made[0]), "controller")
    assert daemon.objects() == []


def handshake(server: ssl.SSLContext, client: ssl.SSLContext, name: str) -> None:
    """A TLS handshake between the two, in memory."""
    to_server, to_client = ssl.MemoryBIO(), ssl.MemoryBIO()
    ends = [client.wrap_bio(to_client, to_server, server_hostname=name),
            server.wrap_bio(to_server, to_client, server_side=True)]
    done: set[int] = set()
    for _ in range(8):
        for number, end in enumerate(ends):
            with contextlib.suppress(ssl.SSLWantReadError):
                end.do_handshake()
                done.add(number)
    assert done == {0, 1}
