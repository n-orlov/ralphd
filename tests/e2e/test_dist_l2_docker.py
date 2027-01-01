"""The distributed L2 scenarios (PRD H.2), one stack each.

The controller and two workers run the tree's wheel, each in a container of its own; a worker's
container runs the launcher, the fake engine it starts, and the worker in a restart loop. The tests
read the system through ``python -m ralphd.dist.admin`` in the controller's container and through
``docker exec`` probes of a worker's: the engine's records, ``kill -0`` and ``/proc/<pid>/stat``, the
run's lock owner, the oracle's lines and the containers' own logs.

Each stack makes its own setup: a throwaway CA, over which the workers dial ``wss://``; a key of each
worker's, registered with its node; and the first admin's token, which every admin line carries.

A controller restart is a container restart, a worker restart a plain ``kill`` of the pid the loop
wrote, and a cut is ``docker network disconnect``.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import math
import os
import resource
import subprocess
import time
from collections.abc import Iterator
from types import SimpleNamespace

import pytest

from ralphd.dist.protocol import engine_records
from ralphd.testing import l2
from ralphd.testing.l2.docker import ROLE_LABEL, label_args
from ralphd.testing.l2.images import ImageSet, build_wheel
from ralphd.testing.l2.stack import CA_FILE, FIRST_ADMIN, SCENARIO_DEADLINE_S, TLS_CERT, TLS_KEY
from tests.event_wait import scaled, wait_for_event, wait_scale

pytestmark = [pytest.mark.docker, pytest.mark.ambient]

NODES = {"worker-a": "node-a", "worker-b": "node-b"}
CONTROLLER = "controller"
ADMIN = "/state/admin.sock"
CATALOGUE = "/state/db/catalogue.db"
STORES = {"journal_dir": "/state/journal", "marks_dir": "/state/marks"}
STATE = "/state/worker"
RUNS = "/state/runs"
PORT = 8765
# the one whole multiplier of the limits a scenario compares: the wait scale rounded up, at least 1
SCALE = max(1, math.ceil(wait_scale()))
HEARTBEAT = 1 * SCALE
DEADLINE = 3 * SCALE  # the heartbeat deadline, seconds
CUT_DEADLINES = 4
LOG_TIME = 8  # seconds of the scenario kept for printing logs on a failure
HOLD_AT = 2
# the engine releases itself after `hold_timeout`, so one a failed test left behind ends
HELD = {"events": 8, "hold_at": HOLD_AT, "hold_timeout": 600 * SCALE}
CUT_EVENTS = 40  # more than the worker's window of unacknowledged frames

# a token for every admin line and a key for every node
AUTHENTICATED = {"auth": "token", "node_auth": "key", "first_admin_file": FIRST_ADMIN}
CONTROLLER_CONFIG = {
    "listen_host": "0.0.0.0", "listen_port": PORT, "catalogue": CATALOGUE, **STORES, "admin_socket": ADMIN,
    "heartbeat_interval": HEARTBEAT, "heartbeat_deadline": DEADLINE,
    "tls_cert_file": TLS_CERT, "tls_key_file": TLS_KEY, **AUTHENTICATED,
}
LAUNCHER_CONFIG = {
    "socket": "/state/launcher.sock", "run_root": RUNS,
    "engine_command": ["python", "-m", "ralphd.testing.distfake.engine"], "launch_timeout": 600 * SCALE,
}

# closes the volume to others, writes the configurations it reads from stdin, then runs
# `python -m <module> --init <config>`
PROVISION = """
import json, os, subprocess, sys
os.chmod("/state", 0o700)
for name, config in json.load(sys.stdin).items():
    with open("/state/" + name + ".json", "w") as out:
        json.dump(config, out)
    if "catalogue" in config:  # its directory lies beside the journal's and the mark's
        os.makedirs(os.path.dirname(config["catalogue"]), mode=0o700, exist_ok=True)
sys.exit(subprocess.call([sys.executable, "-m", sys.argv[1], "--init", sys.argv[2]]))
"""
# the launcher, then the worker, started again each time it ends; its pid is in /state/worker.pid
NODE_LOOP = """
python -m ralphd.dist.launcher /state/launcher.json &
until [ -S /state/launcher.sock ]; do sleep 0.1; done
while true; do
  python -m ralphd.dist.worker /state/worker.json &
  echo $! > /state/worker.pid
  wait $!
  sleep 1
done
"""
LOCK_OWNER = ("import sys; from ralphd.dist.lock import process_holds_lock as holds; "
              "print(holds(int(sys.argv[1]), sys.argv[2]))")
RELEASE = ("import sys; from ralphd.dist.protocol import engine_records as records; "
           "records.send_command(sys.argv[1], inbox=1, command='offline', assignment=sys.argv[2], "
           "epoch=1, kind='release')")


def _docker_up() -> bool:
    try:
        return subprocess.run(["docker", "version"], capture_output=True,
                              timeout=scaled(60)).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@pytest.fixture(scope="module")
def built(tmp_path_factory) -> tuple[l2.Placement, ImageSet]:
    if not _docker_up():
        pytest.skip("no docker daemon")
    placement = l2.Placement.load()
    wheel = build_wheel(tmp_path_factory.mktemp("dist-wheel"))
    images = ImageSet.plan(placement, wheel=wheel, work_dir=tmp_path_factory.mktemp("dist-ctx"),
                           roles=["dist-controller", "dist-worker"])
    return placement, images


def timeline(stack: l2.DistStack) -> str:
    """The stack's timings, then each docker command of the scenario with the seconds since its
    stack was up: where a failed scenario's time went."""
    events = stack.records.events
    up = max((i for i, one in enumerate(events) if one["event"] == "stack.up"), default=0)
    said = [f"stack: {stack.timings}"]
    said += [f"{one['t'] - events[up]['t']:7.2f} {' '.join(word[:40] for word in one['argv'][:6])}"
             for one in events[up:] if one["event"] == "docker"]
    return "\n".join(said)


class Dist:
    """The controller and the two workers of one stack."""

    def __init__(self, stack: l2.DistStack) -> None:
        self.stack = stack
        self.identities: dict[str, str] = {}  # by container: the installation `--init` made
        self.enrolments: dict[str, dict] = {}  # by container: what `register` takes of it, its key too
        self.token_file = FIRST_ADMIN  # in the controller's container: what every admin line carries
        self.ca = ""  # the certificate of the CA that signed the controller's

    # ---- containers -------------------------------------------------------------------------------

    def logs(self, name: str) -> str:
        found = self.stack.d(self.stack.endpoint).run("logs", self.stack.ids[name])
        return found.stdout + found.stderr

    def lines(self, name: str, part: str) -> int:
        return sum(part in line for line in self.logs(name).splitlines())

    def state(self, name: str) -> tuple[str, int]:
        found = self.stack.d(self.stack.endpoint).out(
            "inspect", "--format", "{{.State.Status}} {{.State.ExitCode}}", self.stack.ids[name])
        status, code = found.split()
        return status, int(code)

    def sh(self, name: str, *command: str) -> str:
        return self.stack.exec(name, *command).stdout

    def read(self, name: str, path: str) -> str:
        return self.sh(name, "cat", path)

    def wait(self, check, what: str):
        # it gives up early enough for the containers' logs still to be read
        return wait_for_event(check, what=what, bound=max(self.stack.remaining() - LOG_TIME, 1),
                              interval=0.2)

    def listening(self, count: int) -> None:
        def found():
            assert self.state(CONTROLLER)[0] == "running", self.logs(CONTROLLER)
            return self.lines(CONTROLLER, "controller: listening on ") >= count or None

        self.wait(found, "the controller to listen")

    # ---- bring-up ---------------------------------------------------------------------------------

    def provision(self, name: str, configs: dict, module: str, config: str) -> str:
        """Write `name`'s configurations on its volume and run ``--init``; what it printed."""
        done = self.stack.helper(name, "python", "-c", PROVISION, module, f"/state/{config}.json",
                                 input=json.dumps(configs))
        return done.stdout.strip()

    def start_controller(self) -> None:
        self.ca = self.stack.make_ca(CONTROLLER)
        self.provision(CONTROLLER, {"controller": CONTROLLER_CONFIG}, "ralphd.dist.controller",
                       "controller")
        self.stack.run(CONTROLLER, "python", "-m", "ralphd.dist.controller", "/state/controller.json")
        self.listening(1)

    def join(self, name: str) -> None:
        """Provision and register `name`'s node, then start its launcher and worker."""
        worker = {
            "node": NODES[name], "controller_url": f"wss://{CONTROLLER}:{PORT}", "ca_file": CA_FILE,
            "state_dir": STATE,
            "run_root": RUNS, "launcher_socket": "/state/launcher.sock",
            "heartbeat_interval": HEARTBEAT, "heartbeat_deadline": DEADLINE,
            "backoff_base": 1, "backoff_ceiling": 2, "retransmit_interval": 2,
        }
        self.stack.trust(name, self.ca)
        self.identities[name] = self.provision(
            name, {"worker": worker, "launcher": LAUNCHER_CONFIG}, "ralphd.dist.worker", "worker")
        self.read_enrolment(name)
        self.register(name)
        self.stack.run(name, "sh", "-c", NODE_LOOP)
        self.linked(name)

    # ---- the admin interface ----------------------------------------------------------------------

    def ask(self, verb: str, **arguments) -> dict:
        """One verb through ``python -m ralphd.dist.admin``; the answer, a refusal included."""
        done = self.stack.exec(CONTROLLER, "python", "-m", "ralphd.dist.admin", "--token-file",
                               self.token_file, ADMIN, verb, json.dumps(arguments), check=False)
        assert done.returncode in (0, 1), done.stdout + done.stderr
        return json.loads(done.stdout)

    def look(self, verb: str, **arguments) -> dict:
        reply = self.ask(verb, **arguments)
        assert reply.pop("ok"), reply
        return reply

    def items(self, verb: str, **arguments) -> list[dict]:
        reply = self.look(verb, **arguments)
        assert reply["cursor"] is None
        return reply["items"]

    def read_enrolment(self, name: str) -> None:
        """Keep the node, identity and public key of `name`'s installation. Read before its worker
        starts: ``identity`` takes the worker's lock."""
        printed = self.stack.helper(name, "python", "-m", "ralphd.dist.worker", "identity",
                                    "/state/worker.json").stdout
        self.enrolments[name] = json.loads(printed)

    def register(self, name: str) -> None:
        self.look("register", **self.enrolments[name])

    def node(self, name: str) -> dict:
        return next((one for one in self.look("nodes")["items"] if one["node"] == NODES[name]),
                    {"eligible": False, "link": None, "identity": None, "revoked": False, "disconnects": []})

    def linked(self, name: str, *, other_than: int | None = None) -> int:
        """Wait for the node's welcomed link (not `other_than`); its id."""
        def found():
            one = self.node(name)
            return one["link"] if one["eligible"] and one["link"] != other_than else None

        return self.wait(found, f"{NODES[name]} to be welcomed")

    def command(self, run: str, command: str, kind: str) -> dict:
        def answered():
            reply = self.look("command", id=command, run=run, kind=kind, arguments={})
            return reply if reply["state"] == "answered" else None

        return self.wait(answered, f"the answer to {command}")

    def committed(self, run: str, count: int) -> list[dict]:
        def found():
            events = self.items("events", run=run)
            return events if len(events) >= count else None

        return self.wait(found, f"{count} committed events of {run}")

    def view(self, run: str) -> dict:
        """What the catalogue says of its identity, stop, holds, assignments, verdicts and history."""
        catalogue = self.look("catalogue")
        return {
            **{key: catalogue[key] for key in ("id", "stop", "holds", "assignments",
                                              "completion_pending")},
            "resume": self.ask("resume", run=run),
            "events": self.items("events", run=run),
        }

    def completed(self, name: str, run: str, *, final: int) -> None:
        """Wait for the run's verdict and hold its history to the engine's source."""
        def settled():
            catalogue = self.look("catalogue")
            found = [one for one in catalogue["completion_pending"] if one["run"] == run]
            return (catalogue, found) if found and len(self.items("events", run=run)) >= final else None

        catalogue, [pending] = self.wait(settled, f"{run} to complete")
        [assignment] = [one for one in catalogue["assignments"] if one["run"] == run]
        verdict = pending["tuple"]
        assert (verdict["assignment"], verdict["epoch"]) == (assignment["assignment"], 1)
        assert (verdict["outcome"], verdict["final"]) == ("succeeded", final)
        assert (catalogue["stop"], catalogue["holds"]) == (None, [])
        assert self.ask("resume", run=run) == {"ok": False, "status": 409, "reason": "succeeded"}
        self.assert_history(name, run, final)

    def assert_history(self, name: str, run: str, count: int) -> None:
        """``events`` holds exactly the first `count` lines of the engine's ``events/1.jsonl``."""
        events = self.items("events", run=run)
        source = self.read(name, engine_records.source_path(f"{RUNS}/{run}", 1))
        assert "".join(event["content"] + "\n" for event in events) == "".join(
            source.splitlines(keepends=True)[:count])
        assert [(one["epoch"], one["seq"]) for one in events] == [(1, n) for n in range(1, count + 1)]

    # ---- probes of a node -------------------------------------------------------------------------

    def identity(self, name: str, run: str) -> dict:
        return json.loads(self.read(name, engine_records.identity_path(f"{RUNS}/{run}")))

    def oracle(self, name: str, run: str) -> list[dict]:
        return [json.loads(line) for line in self.read(name, f"{RUNS}/{run}/oracle.jsonl").splitlines()]

    def starts(self, name: str, run: str) -> list[tuple[str, int]]:
        return [(one["record"], one["epoch"]) for one in self.oracle(name, run)
                if one["record"] in ("start", "lock")]

    def notes(self, name: str, run: str) -> int:
        return sum(one["record"] == "command" and one["kind"] == "note"
                   for one in self.oracle(name, run))

    def assert_live_engine(self, name: str, run: str, engine: dict) -> None:
        """The one engine `engine` names still runs, unexited, and holds the run's lock."""
        assert self.identity(name, run) == engine
        assert engine["exit"] is None
        stat = self.sh(name, "sh", "-c", 'kill -0 "$1" && cat "/proc/$1/stat"', "sh",
                       str(engine["pid"]))
        fields = stat.rpartition(")")[2].split()
        assert (fields[0] not in ("Z", "X"), int(fields[19])) == (True, engine["start_time"])
        assert self.sh(name, "python", "-c", LOCK_OWNER, str(engine["pid"]),
                       f"{RUNS}/{run}").strip() == "True"
        assert self.starts(name, run) == [("start", 1), ("lock", 1)]

    def held(self, name: str, run: str) -> dict:
        """Wait until the engine is at its hold point with what it emitted committed; its identity."""
        self.committed(run, HOLD_AT)
        self.assert_history(name, run, HOLD_AT)
        engine = self.identity(name, run)
        self.assert_live_engine(name, run, engine)
        return engine

    def release_offline(self, name: str, run: str, engine: dict) -> None:
        """Release the hold by the engine's inbox, needing no link."""
        self.sh(name, "python", "-c", RELEASE, f"{RUNS}/{run}", engine["assignment"])

    def exited(self, name: str, run: str) -> dict:
        return self.wait(lambda: self.identity(name, run)["exit"], "the engine to exit")


@contextlib.contextmanager
def distributed(built: tuple[l2.Placement, ImageSet]) -> Iterator[Dist]:
    """An initialised catalogue with its controller up. No node has joined."""
    placement, images = built
    with l2.DistStack.up(placement, images, deadline=scaled(SCENARIO_DEADLINE_S)) as stack:
        one = Dist(stack)
        try:
            one.start_controller()
            yield one
        except BaseException:
            print(timeline(stack))
            for name in stack.ids:
                print(stack.log_tail(name, 60))
            raise


# Declared paths that are already as the daemon cleans them. Bare, --mount's parser would drop the CR
# of a CRLF and refuse a value that ends in whitespace; the rest it, or a simpler flag, could cut.
AS_DECLARED = [
    "/a\r\nb", "/a\r\r\nb", "/a\r\n\r\nb",
    "/sp ", "/tab\t", "/lf\n", "/cr\r", "/crlf\r\n", "/nbsp\u00a0", "/vt\x0b", "/ff\x0c", "/nel\u0085",
    "/ls\u2028", "/wide\u3000",
    "/c,d", '/say"so', "/it's", "/l\nf", "/c\rr", "/e=f", "/g:h", "/g:ro", "/bs\\x", "/bs\\", "\\bs",
    "/in space",
    "/\u00e9", "/fx-data", "/fx-data/in",
]
SPELLED_OTHERWISE = {"/fx-data/": "/fx-data", "/x/.": "/x", "//y//z/": "/y/z"}  # -> cleaned
# Left out, the daemon refusing a mount there at create however the request puts it: a relative
# path ("invalid mount path: ... mount path must be absolute") and "/" ("destination can't be '/'"),
# also where it is one only with its backslashes read as slashes ("/\\", "/a\\..").

# Paths no command line can carry. The daemon makes a container with a mount on a path that holds a
# NUL; only the runtime refuses it, at the start ("mount field contains null byte").
WITH_A_NUL = ["/nul\0x", "/nul\0", "/nul\0,\r\n:y", "/a\r\nb", "/sp ", "/c,d"]
# Paths whose ``create`` is shorter than the 128 KiB one argument may have, and longer than what a
# host with a small stack limit and a large environment can execute (``a_small_exec_limit``).
TOO_MANY = [f"/m{i}{'y' * 200}/{'z' * 240}\r\n:w" for i in range(230)]
ONE_ARGUMENT = 128 * 1024
SMALL_STACK = 512 * 1024        # exec takes a quarter of it, arguments and environment together
ENVIRONMENT = 40 * 1024


@contextlib.contextmanager
def a_small_exec_limit(d, room: int | None = None
                       ) -> Iterator[list[tuple[list[str], int, int | None]]]:
    """This process, and so every command it runs, on a host whose exec takes ``SMALL_STACK / 4``
    bytes of arguments and environment together. The environment uses up ``ENVIRONMENT`` of them
    more, or, with ``room``, all but about ``room``. Hands over what ``d`` ran: each command, the
    bytes of its arguments, and the error number exec refused it with."""
    ran: list[tuple[list[str], int, int | None]] = []
    inner = d._runner

    def noted(argv, stdin, timeout):
        size = sum(len(os.fsencode(x)) + 1 for x in argv)
        try:
            result = inner(argv, stdin, timeout)
        except OSError as exc:
            ran.append((argv[1:], size, exc.errno))
            raise
        ran.append((argv[1:], size, None))
        return result

    soft, hard = resource.getrlimit(resource.RLIMIT_STACK)
    with pytest.MonkeyPatch.context() as patch:
        pad = ENVIRONMENT
        if room is not None:        # each entry costs its bytes, "=", a NUL and a pointer
            used = sum(len(os.fsencode(k)) + len(os.fsencode(v)) + 10 for k, v in os.environ.items())
            pad = SMALL_STACK // 4 - used - room
        patch.setenv("L2_TEST_ENVIRONMENT", "x" * pad)
        resource.setrlimit(resource.RLIMIT_STACK, (SMALL_STACK, hard))
        d._runner = noted
        try:
            yield ran
        finally:
            d._runner = inner
            resource.setrlimit(resource.RLIMIT_STACK, (soft, hard))


@contextlib.contextmanager
def declaring(built, declared: list[str]) -> Iterator[tuple]:
    """A stack, not up, whose one role's image declares ``declared``; docker, its deadline not begun,
    as `prepare` has it; and `docker inspect`. Then everything of the stack is gone, the volumes the
    daemon made for the image's own making included."""
    placement, images = built
    # -v keeps a path as it is but reads a colon as a bind and takes no path that begins otherwise
    # than with a slash; VOLUME trims the whitespace around it and takes a backslash as an escape
    by_change = [path for path in declared if set(path) & set(":\0") or path[0] != "/"]
    by_flag = [path for path in declared if path not in by_change]
    escaped = [path.replace("\\", "\\\\") for path in by_change]
    changes = [f"VOLUME {json.dumps(escaped[i:i + 100])}" for i in range(0, len(escaped), 100)]
    stack = l2.DistStack(placement, images, l2.attempt_id(), roles={"probe": "dist-worker"},
                         records=images.records, deadline=scaled(SCENARIO_DEADLINE_S))
    d = l2.Stack.d(stack, stack.endpoint)
    stack.ensure_images(d)
    tag = f"ralphd-l2-fixture-volumes:{stack.attempt}"

    def inspect(what: str, oid: str, *kind: str):
        return json.loads(d.out(*kind, "inspect", "--format", f"{{{{json {what}}}}}", oid))

    seeded = []
    try:
        seed = d.out("create", *label_args("--label", stack.labels()),
                     *[x for path in by_flag for x in ("-v", path)], images.ref("dist-worker"))
        seeded += [m["Name"] for m in inspect(".Mounts", seed)]
        d.run("commit", *[x for change in changes for x in ("--change", change)], seed, tag)
        assert set(inspect(".Config.Volumes", tag, "image")) == set(declared)
        stack.images = SimpleNamespace(ref=lambda _role: tag, plan_role=lambda _role: None,
                                       ensure_role=lambda *_args, **_kw: None)
        yield stack, d, inspect
    finally:
        down = stack.down()  # the seed too, by its label, and with it the volumes `-v` made
        d.run("rmi", tag, check=False)
    assert down["unverified"] == []
    assert not any(ids for kinds in down["left"].values() for ids in kinds.values())
    assert [v for v in seeded if d.run("volume", "inspect", v, check=False).returncode == 0] == []


def assert_warm_up_mounts(stack: l2.DistStack, inspect, expected: set[str]) -> list[str]:
    """The one object recorded is a warm-up container with our labels, a tmpfs at each expected
    destination and nothing else mounted; its destinations."""
    [(_, kind, warm)] = stack.objects
    assert kind == "container"
    mounts = inspect(".Mounts", warm)
    destinations = sorted(m["Destination"] for m in mounts)
    assert set(destinations) == expected
    assert (len(mounts), {m["Type"] for m in mounts}) == (len(expected), {"tmpfs"})
    assert stack.labels(**{ROLE_LABEL: "warm"}).items() <= inspect(".Config.Labels", warm).items()
    return destinations


def test_a_warm_up_of_an_image_with_volumes_makes_no_volume(built) -> None:
    """The real daemon, on an image that declares volumes under names a parser can alter: the warm-up
    container holds a tmpfs at each declared path and no volume, a scenario's container a labelled and
    recorded volume at each, and all of them are removed."""
    declared = [*AS_DECLARED, *SPELLED_OTHERWISE]
    cleaned = {SPELLED_OTHERWISE.get(path, path) for path in declared}
    with declaring(built, declared) as (stack, d, inspect):
        stack.warm_images(d)
        print("warm-up:", ascii(assert_warm_up_mounts(stack, inspect, cleaned)))

        stack.start()
        mounts = inspect(".Mounts", stack.run("probe", "true"))
        assert {m["Destination"] for m in mounts} == cleaned | {"/state"}
        assert {m["Type"] for m in mounts} == {"volume"}
        recorded = {oid for _, kind, oid in stack.objects if kind == "volume"}
        assert len(mounts) == len(cleaned) + 1 and {m["Name"] for m in mounts} == recorded
        for name in recorded:
            assert stack.labels().keys() <= inspect(".Labels", name, "volume").keys()
            assert inspect(".Labels", name, "volume")["ralphd.ci"] == stack.attempt


def test_a_warm_up_mounts_a_tmpfs_on_declared_paths_no_command_line_carries(built) -> None:
    """A NUL in a path: the real daemon takes the create as a request, mounts each path as it is
    declared and the container is recorded, though the runtime then refuses to start it."""
    with declaring(built, WITH_A_NUL) as (stack, d, inspect):
        with pytest.raises(l2.DockerError, match="docker start"):
            stack.warm_images(d)
        destinations = assert_warm_up_mounts(stack, inspect, set(WITH_A_NUL))
        print("warm-up:", ascii(destinations))


@pytest.mark.parametrize(("declared", "room"), [
    pytest.param(TOO_MANY, None, id="too-many-paths"),
    pytest.param(["/data", "/a\r\nb", "/g:h", "/sp "], 600, id="few-paths-and-no-room-for-them"),
])
def test_a_warm_up_this_host_cannot_execute_mounts_every_declared_path(
        built, declared, room) -> None:
    """The host's own limit, under the length one argument may have: exec refuses the ``create``, the
    daemon gets it as a request, and the warm-up starts with a tmpfs on every declared path."""
    with declaring(built, declared) as (stack, d, inspect):
        with a_small_exec_limit(d, room) as ran:
            stack.warm_images(d)
        [(_, size, refused)] = [x for x in ran if x[0][0] == "create"]
        assert (refused, size < ONE_ARGUMENT) == (errno.E2BIG, True), size
        assert [x[0] for x in ran].count(["system", "dial-stdio"]) == 1
        destinations = assert_warm_up_mounts(stack, inspect, set(declared))
        print(f"warm-up: create of {size} bytes refused by exec; {len(destinations)} tmpfs mounts")


def test_restarts_during_a_live_run_keep_the_engine_and_a_queued_job_waits(built) -> None:
    """Case 14."""
    with distributed(built) as one:
        one.join("worker-a")
        one.look("submit", run="run-2", payload={"events": 3}, node=NODES["worker-b"])
        one.look("submit", run="run-1", payload=HELD, node=NODES["worker-a"])
        engine = one.held("worker-a", "run-1")
        assert one.command("run-1", "before", "note")["result"] == 1

        def queued() -> list[dict]:
            jobs = one.items("jobs", run="run-2")
            assert [(job["run_id"], job["node"]) for job in jobs] == [("run-2", NODES["worker-b"])]
            assert one.items("assignments", run="run-2") == []
            return jobs

        waiting = queued()
        before = one.view("run-1")
        assert before["resume"] == {"ok": False, "status": 409, "reason": "not_settled"}
        assert [(a["run"], a["epoch"]) for a in before["assignments"]] == [("run-1", 1)]

        one.stack.restart(CONTROLLER)
        one.listening(2)
        link = one.linked("worker-a")
        one.assert_live_engine("worker-a", "run-1", engine)
        assert one.view("run-1") == before
        assert queued() == waiting

        pid = one.read("worker-a", "/state/worker.pid").strip()
        one.sh("worker-a", "sh", "-c", 'kill "$1"', "sh", pid)
        one.linked("worker-a", other_than=link)
        assert one.read("worker-a", "/state/worker.pid").strip() != pid
        one.assert_live_engine("worker-a", "run-1", engine)
        assert one.view("run-1") == before
        assert one.command("run-1", "after", "note")["result"] == 2  # it still reaches that engine
        assert one.notes("worker-a", "run-1") == 2

        one.join("worker-b")  # the absent node joins, and its job starts
        one.completed("worker-b", "run-2", final=3)
        assert one.starts("worker-b", "run-2") == [("start", 1), ("lock", 1)]

        one.command("run-1", "release", "release")
        one.completed("worker-a", "run-1", final=HELD["events"])
        ended = one.identity("worker-a", "run-1")
        assert {**ended, "exit": None} == engine
        assert ended["exit"]["outcome"] == "succeeded"
        assert one.starts("worker-a", "run-1") == [("start", 1), ("lock", 1)]


def test_a_worker_disconnected_while_its_engine_emits_delivers_every_event_once(built) -> None:
    with distributed(built) as one:
        one.join("worker-a")
        one.join("worker-b")
        one.look("submit", run="run-1", payload={**HELD, "events": CUT_EVENTS},
                 node=NODES["worker-a"])
        engine = one.held("worker-a", "run-1")
        before = one.view("run-1")
        assert before["resume"] == {"ok": False, "status": 409, "reason": "not_settled"}
        assert (before["stop"], before["holds"], before["completion_pending"]) == (None, [], [])
        link, other = one.linked("worker-a"), one.linked("worker-b")

        one.stack.disconnect("worker-a")
        cut = time.monotonic()
        one.release_offline("worker-a", "run-1", engine)
        assert one.exited("worker-a", "run-1")["outcome"] == "succeeded"
        source = one.read("worker-a", engine_records.source_path(f"{RUNS}/run-1", 1))
        assert source.count("\n") == CUT_EVENTS

        def lasted():
            assert one.view("run-1") == before  # no event, verdict, epoch or hold change
            return time.monotonic() - cut >= CUT_DEADLINES * DEADLINE or None

        one.wait(lasted, f"the cut to last {CUT_DEADLINES} heartbeat deadlines")
        node = one.node("worker-a")
        assert (node["eligible"], node["link"]) == (False, None)
        assert {d["cause"] for d in node["disconnects"] if d["link"] == link} == {"heartbeat_timeout"}
        assert f"worker: link {link} ended: heartbeat_timeout" in one.logs("worker-a")
        assert one.node("worker-b")["link"] == other  # the other node's link stood

        one.stack.connect("worker-a")
        one.linked("worker-a", other_than=link)
        one.completed("worker-a", "run-1", final=CUT_EVENTS)
        assert {**one.identity("worker-a", "run-1"), "exit": None} == engine
        assert one.starts("worker-a", "run-1") == [("start", 1), ("lock", 1)]


def test_a_missing_catalogue_is_refused_and_a_fresh_one_stops_on_the_old_binding(built) -> None:
    with distributed(built) as one:
        one.join("worker-a")
        one.join("worker-b")
        one.look("submit", run="run-1", payload=HELD, node=NODES["worker-a"])
        engine = one.held("worker-a", "run-1")
        old = one.look("catalogue")["id"]

        def files() -> list[str]:
            listed = one.stack.helper(CONTROLLER, "ls", "/state/db").stdout.split()
            return [name for name in listed if name.startswith("catalogue.db")
                    and name != "catalogue.db.lock"]

        one.stack.stop(CONTROLLER)
        one.stack.helper(CONTROLLER, "rm", "-f", CATALOGUE, f"{CATALOGUE}-wal", f"{CATALOGUE}-shm")
        assert files() == []
        failed = one.lines("worker-a", "worker: link failed:")
        one.stack.resume(CONTROLLER)
        one.wait(lambda: one.state(CONTROLLER)[0] == "exited" or None, "the controller to exit")
        assert one.state(CONTROLLER) == ("exited", 1)
        assert one.lines(CONTROLLER, "controller: catalogue_missing: ") == 1
        assert one.lines(CONTROLLER, "controller: listening on ") == 1  # only the first start's
        assert files() == []

        # the worker backs off, and its engine runs on into its buffer; nothing launches
        one.assert_live_engine("worker-a", "run-1", engine)
        one.release_offline("worker-a", "run-1", engine)
        assert one.exited("worker-a", "run-1")["outcome"] == "succeeded"
        # the buffer is trimmed below the committed position, so it is its last event that says how far
        buffer = f"{STATE}/events/{hashlib.sha256(b'run-1').hexdigest()}.1.jsonl"
        one.wait(lambda: json.loads(one.read("worker-a", buffer).splitlines()[-1])["seq"]
                 == HELD["events"] or None, "the events to be buffered")
        one.wait(lambda: one.lines("worker-a", "worker: link failed:") >= failed + 3 or None,
                 "the worker to dial again and again")
        assert one.starts("worker-a", "run-1") == [("start", 1), ("lock", 1)]
        one.sh("worker-b", "test", "!", "-e", f"{RUNS}/run-1")

        # a destructive fixture: fresh stores, the journal and the mark gone with the catalogue (P.3 refuses
        # `--init` over what is left of them), with node-a kept from reaching them
        one.stack.disconnect("worker-a")
        one.stack.helper(CONTROLLER, "rm", "-r", STORES["journal_dir"], STORES["marks_dir"])
        one.token_file = f"{FIRST_ADMIN}-fresh"  # the old file holds the lost catalogue's token
        one.provision(CONTROLLER, {"controller": {**CONTROLLER_CONFIG, "first_admin_file": one.token_file}},
                      "ralphd.dist.controller", "controller")
        one.stack.resume(CONTROLLER)
        one.listening(2)
        fresh = one.look("catalogue")["id"]
        assert fresh != old

        # without `register` the hello is refused `node_unknown` and nothing stops
        one.stack.connect("worker-a")
        one.wait(lambda: "worker: link refused: node_unknown" in one.logs("worker-a") or None,
                 "node-a to be refused")
        # an unregistered name is known only by its disconnect history
        assert one.node("worker-a")["disconnects"]
        assert one.node("worker-a")["identity"] is None
        catalogue = one.look("catalogue")
        assert (catalogue["stop"], catalogue["holds"], catalogue["assignments"]) == (None, [], [])

        # registered under its name and identity while cut off, its hello stops the controller
        one.stack.disconnect("worker-a")
        one.register("worker-a")
        assert one.look("catalogue")["stop"] is None
        one.stack.connect("worker-a")
        stop = one.wait(lambda: one.look("catalogue")["stop"], "the stop")
        assert "catalogue_mismatch" in stop["causes"]
        evidence = stop["evidence"]["catalogue_mismatch"]
        assert (evidence["node"], evidence["installation"], evidence["catalogue"]) == (
            NODES["worker-a"], one.identities["worker-a"], old)
        catalogue = one.look("catalogue")
        assert (catalogue["id"], catalogue["assignments"], catalogue["completion_pending"]) == (
            fresh, [], [])
        assert one.items("jobs") == []
        node = one.node("worker-a")
        assert (node["eligible"], node["link"]) == (False, None)  # it was never welcomed
        assert json.loads(one.read("worker-a", f"{STATE}/binding.json"))["catalogue"] == old
        one.wait(lambda: "worker: link refused: stopped" in one.logs("worker-a") or None,
                 "a later hello to be refused")
