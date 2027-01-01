"""One L2 stack: git, controller, cli and two workers, on one labelled network per endpoint.

Every container, network and volume carries ``ralphd.ci=<attempt id>`` (plus a creator and a
creation time, which the session-start reap reads) and its id is recorded as it is created.
``down`` removes by the recorded ids, then sweeps by label: it lists what still carries this
attempt's label and removes that by exact id. Nothing here runs a filtered ``prune`` or a
wildcard remove, and tests/component/l2 keeps a guard over this source that says so.

A session that is SIGKILLed runs no teardown, so ``Stack.up`` starts every session with
``reap_stale``, which removes what an earlier attempt left: an attempt whose creating process is
gone (same machine), or one older than ``MAX_AGE_S`` (created elsewhere). A live sibling
session's objects are left alone.

``DistStack``, at the end of this module, is the stack of one distributed scenario.
"""
from __future__ import annotations

import contextlib
import errno
import functools
import json
import os
import posixpath
import re
import signal
import socket
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from types import FrameType
from urllib.parse import urlencode

from .docker import (
    CREATED_LABEL,
    LABEL,
    OWNER_LABEL,
    ROLE_LABEL,
    Docker,
    DockerError,
    DockerFactory,
    DockerTimeout,
    Result,
    label_args,
    lines,
)
from .images import ROLE_IMAGE, VARIANTS, ImageSet
from .placement import ROLES, WORKERS, Placement
from .records import Records
from .scenario import DEFAULT_DEADLINE, Run, Scenario, last_json

CPUSET_ENV = "RALPHD_L2_CPUSET"
CONCURRENCY_ENV = "RALPHD_L2_CONCURRENCY"
DEFAULT_CONCURRENCY = 8
PROXY_CONTROL_PORT = 8099
MAX_AGE_S = 3 * 3600
PORTS = {"controller": 8000, "git": 9418}
MEM = {"controller": "1g", "cli": "512m", "git": "512m", "worker-1": "3g", "worker-2": "3g",
       **{f"worker-{v}": "3g" for v in VARIANTS}}
# role -> (volume purpose, mount point): state that outlives a container restart
VOLUMES = {"controller": "/state", "git": "/srv/repos", "worker-1": "/state",
           "worker-2": "/state", **{f"worker-{v}": "/state" for v in VARIANTS}}
# Image Dockerfiles run as uid 1000 and create the mount points, so a fresh volume is theirs.
KINDS = ("containers", "networks", "volumes")


class CleanupError(RuntimeError):
    pass


@dataclass
class Overlap:
    """What ``Stack.overlapping`` hands over: the scenarios (still open), one finished run each,
    in the order of the names, and the most submits that were in flight at the same moment."""
    scenarios: list[Scenario]
    runs: list[Run]
    in_flight_peak: int


class StackTimeout(RuntimeError):
    pass


def attempt_id() -> str:
    return time.strftime("%m%d%H%M%S") + uuid.uuid4().hex[:4]


def cpusets_from_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """``RALPHD_L2_CPUSET=a=0-3,b=4-7``: endpoint name -> cpuset. Empty: no pinning."""
    env = os.environ if env is None else env
    out = {}
    for item in filter(None, (env.get(CPUSET_ENV) or "").split(",")):
        name, _, cpus = item.partition("=")
        if name and cpus:
            out[name.strip()] = cpus.strip()
    return out


def concurrency_from_env(env: Mapping[str, str] | None = None) -> int:
    """``RALPHD_L2_CONCURRENCY``: how many scenarios share the stack at once (default 8)."""
    env = os.environ if env is None else env
    raw = (env.get(CONCURRENCY_ENV) or "").strip()
    if not raw:
        return DEFAULT_CONCURRENCY
    if not raw.isdigit() or int(raw) < 1:
        raise ValueError(f"{CONCURRENCY_ENV} must be a positive integer, got {raw!r}")
    return int(raw)


def owner_label() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


def _alive(owner: str) -> bool | None:
    """Is the creating process alive? None when it was created on another machine."""
    host, _, pid = owner.rpartition(":")
    if host != socket.gethostname() or not pid.isdigit():
        return None
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _docker(placement: Placement, endpoint: str, factory: DockerFactory | None,
            records: Records) -> Docker:
    if factory:
        return factory(placement.endpoints[endpoint], endpoint)
    return Docker(placement.endpoints[endpoint], key=endpoint, redact=placement.redact,
                  emit=records.emit)


# ---- listing and removing, by label and by exact id -------------------------------------------
_LS = {"containers": ["ps", "-a"], "networks": ["network", "ls"], "volumes": ["volume", "ls"]}
_FMT = ('{{.ID}}\t{{.Label "' + LABEL + '"}}\t{{.Label "' + OWNER_LABEL + '"}}\t{{.Label "'
        + CREATED_LABEL + '"}}')
_FMT_VOLUME = ('{{.Name}}\t{{.Label "' + LABEL + '"}}\t{{.Label "' + OWNER_LABEL + '"}}\t{{.Label "'
               + CREATED_LABEL + '"}}')


@dataclass
class Found:
    kind: str
    id: str
    attempt: str
    owner: str
    created: float


def list_labelled(d: Docker, attempt: str | None = None, kinds: Sequence[str] = KINDS
                  ) -> list[Found]:
    """Everything on the endpoint carrying ``ralphd.ci`` (this attempt's only, when named)."""
    flt = f"label={LABEL}={attempt}" if attempt else f"label={LABEL}"
    out = []
    for kind in kinds:
        fmt = _FMT_VOLUME if kind == "volumes" else _FMT
        for row in lines(d.out(*_LS[kind], "--filter", flt, "--format", fmt)):
            oid, att, owner, created = (row.split("\t") + ["", "", "", ""])[:4]
            out.append(Found(kind, oid, att, owner, float(created) if created.replace(
                ".", "", 1).isdigit() else 0.0))
    return out


def remove_ids(d: Docker, kind: str, ids: list[str]) -> None:
    if not ids:
        return
    if kind == "containers":
        d.run("rm", "-f", "-v", *ids, check=False)
    elif kind == "networks":
        d.run("network", "rm", *ids, check=False)
    else:
        d.run("volume", "rm", "-f", *ids, check=False)


def remove_found(d: Docker, found: list[Found]) -> dict[str, int]:
    removed = {}
    for kind in KINDS:         # containers first: a network or volume in use cannot go
        ids = [f.id for f in found if f.kind == kind]
        remove_ids(d, kind, ids)
        removed[kind] = len(ids)
    return removed


def reap(placement: Placement, attempt: str | None = None, *, all_attempts: bool = False,
         docker: DockerFactory | None = None, records: Records | None = None,
         select=None) -> dict[str, dict]:
    """Remove what carries the label on every endpoint: one attempt's, or (explicitly) every
    attempt's. The ids to remove are listed by label first and removed by exact id."""
    if not (attempt or all_attempts):
        raise ValueError("reap needs an attempt, or all_attempts=True")
    records = records or Records(placement.redact)
    out = {}
    for ep in placement.endpoints:
        d = _docker(placement, ep, docker, records)
        found = list_labelled(d, attempt)
        if select:
            found = [f for f in found if select(f)]
        out[f"endpoint:{ep}"] = remove_found(d, found)
    records.emit("reap", attempt=attempt, all_attempts=all_attempts, removed=out)
    return out


def reap_stale(placement: Placement, *, docker: DockerFactory | None = None,
               records: Records | None = None, max_age_s: float = MAX_AGE_S,
               now: float | None = None) -> dict[str, dict]:
    """The session-start reap: remove earlier attempts a killed session left behind, never a
    live sibling's."""
    now = time.time() if now is None else now

    def stale(f: Found) -> bool:
        alive = _alive(f.owner)
        if alive is None:
            return f.created > 0 and now - f.created > max_age_s
        return not alive
    return reap(placement, all_attempts=True, docker=docker, records=records, select=stale)


class ProxyControl:
    """The stack's fault proxy: one process in the cli container, one named route per scenario."""

    def __init__(self, stack: Stack):
        self.stack = stack
        self._lock = threading.Lock()
        self._up = False

    def start(self, route_listen: str | None = None) -> ProxyControl:
        with self._lock:
            if not self._up:
                s = self.stack
                listen = [] if route_listen is None else ["--route-listen", route_listen]
                s.dr("cli").run("exec", "-d", s.name("cli"), "python", "/app/faultproxy.py",
                                "serve", "--control-port", str(PROXY_CONTROL_PORT), *listen)
                deadline = time.monotonic() + 30
                while True:
                    r = self.ctl("routes", check=False)
                    if r.returncode == 0:
                        break
                    if time.monotonic() > deadline:
                        raise StackTimeout("the fault proxy did not start in the cli container")
                    time.sleep(0.2)
                self._up = True
        return self

    def ctl(self, *words: str, check: bool = True):
        return self.stack.exec("cli", "python", "/app/faultproxy.py", "ctl",
                               str(PROXY_CONTROL_PORT), *words, check=check, timeout=30)

    def route(self, name: str, target: str | None = None, hold_ends: bool = False) -> dict:
        """A route named ``name`` to the controller, or to ``target`` (host:port), through which that
        scenario's client goes."""
        target = target or self.stack._url("cli", "controller", "http").partition("://")[2]
        out = self.ctl("route", name, target, *(["hold-ends"] if hold_ends else [])).stdout.strip()
        return {"name": name, "port": int(out.split()[1]), "mode": "pass"}

    def mode(self, name: str, mode: str) -> None:
        self.ctl("mode", name, mode)

    def routes(self) -> dict:
        return last_json(self.ctl("routes").stdout)


# ---- the stack --------------------------------------------------------------------------------
@dataclass
class Stack:
    placement: Placement
    images: ImageSet
    attempt: str
    cpusets: dict[str, str] = field(default_factory=dict)
    deadline: float = 60.0
    docker: DockerFactory | None = None
    records: Records | None = None
    objects: list[tuple[str, str, str]] = field(default_factory=list)   # (endpoint, kind, id)
    addr: dict[str, str] = field(default_factory=dict)
    timings: dict = field(default_factory=dict)
    reaped: dict = field(default_factory=dict)      # what the session-start reap removed
    concurrency: int = field(default_factory=concurrency_from_env)
    hosts: dict[str, str] = field(default_factory=dict)   # variant worker id -> placement role
    peak: int = 0                                   # most scenarios open at once so far

    def __post_init__(self):
        self.records = self.records or Records(self.placement.redact)
        self._lock = threading.Lock()
        self._slots = threading.BoundedSemaphore(self.concurrency)
        self._open = 0
        self._n = 0
        self._rr = 0
        self._proxy: ProxyControl | None = None
        self.owner = owner_label()
        self.created = str(int(time.time()))

    # ---- naming -------------------------------------------------------------------------
    def d(self, endpoint: str) -> Docker:
        return _docker(self.placement, endpoint, self.docker, self.records)

    def placed(self, role: str) -> str:
        """The placement role a container runs as (a variant worker runs where its host does)."""
        return role if role in self.placement.roles else self.hosts[role]

    def dr(self, role: str) -> Docker:
        return self.d(self.placement.endpoint_name(self.placed(role)))

    def name(self, role: str) -> str:
        return f"l2-{self.attempt}-{role}"

    def net(self, endpoint: str) -> str:
        return f"l2-{self.attempt}-{endpoint}"

    def labels(self, **extra: str) -> dict[str, str]:
        out = {LABEL: self.attempt, OWNER_LABEL: self.owner, CREATED_LABEL: self.created}
        run = os.environ.get("RALPHD_RUN_ID")
        if run:       # a job container's siblings are reaped with the job, by its own labels
            out.update({"ralphd.run": run, "ralphd.role": "sibling"})
        return {**out, **extra}

    def _record(self, ep: str, kind: str, oid: str) -> None:
        with self._lock:
            self.objects.append((ep, kind, oid))
        self.records.emit("stack.created", attempt=self.attempt, endpoint=f"endpoint:{ep}",
                          kind=kind, id=oid)

    # ---- use ----------------------------------------------------------------------------
    def exec(self, role: str, *args: str, input: str | None = None, timeout: float = 300,
             check: bool = True, env: Mapping[str, str] | None = None):
        flags = (["-i"] if input is not None else []) + [
            x for k, v in (env or {}).items() for x in ("-e", f"{k}={v}")]
        try:
            return self.dr(role).run("exec", *flags, self.name(role), *args, input=input,
                                     timeout=timeout, check=check)
        except DockerTimeout as exc:
            raise StackTimeout(str(exc)) from None

    def log_tail(self, role: str, n: int = 40) -> str:
        """The last ``n`` lines of a container's own log (stdout and stderr), redacted, for an
        error message. Never raises: a missing container or log says so instead."""
        try:
            r = self.dr(role).run("logs", "--tail", str(n), self.name(role), check=False,
                                  timeout=30)
        except DockerError as exc:
            return f"{role} logs: unavailable ({exc})"
        text = (r.stdout + r.stderr).rstrip() or "(empty)"
        return self.placement.redact(f"{role} logs (last {n} lines):\n{text}")

    def get(self, path: str) -> dict:
        """GET ``path`` on the controller, from inside the cli container."""
        r = self.exec("cli", "python", "/app/l2client.py", "get", path)
        return json.loads(r.stdout.strip().splitlines()[-1])


    # ---- scenarios ----------------------------------------------------------------------
    def repo_url(self, sid: str, worker: str) -> str:
        return self._url(worker, "git", "git") + f"/{sid}.git"

    def _next(self, worker: str | None) -> tuple[str, str]:
        with self._lock:
            self._n += 1
            if worker is None:
                worker = WORKERS[self._rr % len(WORKERS)]
                self._rr += 1
            return f"s-{self.attempt}-{self._n}", worker

    @contextlib.contextmanager
    def scenario(self, *, deadline: float = DEFAULT_DEADLINE, worker: str | None = None
                 ) -> Iterator[Scenario]:
        """A scenario of its own on this stack: run id, ``ns`` label, job repo and deadline. Blocks
        while ``concurrency`` scenarios are already open, so a session never runs more than the
        bound at once. Its label and route are released on exit, whatever the test did."""
        with self._slots:
            sid, worker = self._next(worker)
            sc = Scenario(self, sid, worker, deadline)
            with self._lock:
                self._open += 1
                self.peak = max(self.peak, self._open)
            try:
                yield sc.open()
            finally:
                try:
                    sc.close()
                finally:
                    with self._lock:
                        self._open -= 1

    @contextlib.contextmanager
    def overlapping(self, names: Sequence[str], *, workers: Sequence[str | None] | None = None,
                    deadline: float = DEFAULT_DEADLINE) -> Iterator[Overlap]:
        """One scenario per entry of ``names`` (a mockagent scenario each), all open on THIS
        stack together, all submitted at once and waited for. They are opened first and no job is
        submitted until every one is open, so the jobs overlap on the one controller and its
        workers. More names than ``concurrency`` is refused (a single caller holding every slot
        and waiting for one more would never return). The scenarios are still open when the
        ``Overlap`` is handed over, so ``crosstalk(overlap.scenarios)`` can read them, and are
        released on exit."""
        if not 1 <= len(names) <= self.concurrency:
            raise ValueError(f"{len(names)} overlapping scenarios against a bound of "
                             f"{self.concurrency} ({CONCURRENCY_ENV})")
        if workers is not None and len(workers) != len(names):
            raise ValueError("one worker (or None) per scenario name")
        with contextlib.ExitStack() as held:
            scenarios = [held.enter_context(self.scenario(deadline=deadline, worker=w))
                         for w in (workers or [None] * len(names))]
            start = threading.Barrier(len(scenarios))
            live = {"now": 0, "peak": 0}

            def drive(sc: Scenario, name: str):
                start.wait(timeout=deadline)
                with self._lock:
                    live["now"] += 1
                    live["peak"] = max(live["peak"], live["now"])
                try:
                    return sc.submit(name)
                finally:
                    with self._lock:
                        live["now"] -= 1

            with ThreadPoolExecutor(len(scenarios)) as ex:
                runs = list(ex.map(drive, scenarios, names))
            yield Overlap(scenarios, runs, live["peak"])

    @contextlib.contextmanager
    def variant_worker(self, variant: str) -> Iterator[str]:
        """Start one install-variant worker (one of ``VARIANTS``) next to the stack's own,
        wait until it has signed up with the controller, hand over its worker id, and remove it by
        its recorded id on exit."""
        role = f"worker-{variant}"
        if role not in ROLE_IMAGE:
            raise ValueError(f"no install variant {variant!r}")
        self.hosts[role] = WORKERS[0]
        ep = self.placement.endpoint_name(WORKERS[0])
        t0 = time.monotonic()
        self.images.plan_role(ROLE_IMAGE[role])
        self.images.ensure_role(self.d(ep), ROLE_IMAGE[role])
        self.timings[f"variant_{variant}_image_s"] = round(time.monotonic() - t0, 3)
        mark = len(self.objects)
        try:
            self._run(role, ["--controller", self._url(role, "controller", "ws") + "/ws/worker",
                             "--worker-id", role, "--labels",
                             f"pool=l2,host={ep},variant={variant}"])
            self.exec("cli", "python", "/app/l2client.py", "wait-workers",
                      str(len(WORKERS) + 1), "--timeout", str(self.deadline),
                      timeout=self.deadline + 30)
            yield role
        finally:
            mine, self.objects[mark:] = self.objects[mark:], []
            for kind in KINDS:
                remove_ids(self.d(ep), kind, [oid for _, k, oid in mine if k + "s" == kind])

    def fault_proxy(self) -> ProxyControl:
        with self._lock:
            if self._proxy is None:
                self._proxy = ProxyControl(self)
        return self._proxy.start()

    def crosstalk(self, scenarios: list[Scenario]) -> list[str]:
        """What one scenario saw of another's, as a list of problems. ``scenarios`` are all the
        scenarios open on this stack, still open. Each one's job must have run on the worker its
        label was on, that worker must hold the ``ns`` labels of the listed scenarios placed on it
        and no other, its events must name only its own run id, and its repo only its own commits."""
        problems = []
        for s in scenarios:
            seen = s.observed()
            if seen["worker"] not in (None, s.worker):
                problems.append(f"{s.id}: ran on {seen['worker']}, label was on {s.worker}")
            want = sorted(x.ns for x in scenarios if x.worker == s.worker)
            if seen["worker_labels"] != want:
                problems.append(f"{s.id}: {s.worker} holds {seen['worker_labels']}, want {want}")
            if set(seen["event_run_ids"]) - {s.id}:
                problems.append(f"{s.id}: events name {seen['event_run_ids']}")
            if set(seen["repo_ids"]) - {s.id}:
                problems.append(f"{s.id}: repo names {seen['repo_ids']}")
        return problems

    # ---- bring-up -----------------------------------------------------------------------
    def _url(self, from_role: str, to_role: str, scheme: str) -> str:
        if self.placement.same_endpoint(self.placed(from_role), to_role):
            return f"{scheme}://{to_role}:{PORTS[to_role]}"
        return f"{scheme}://{self.addr[to_role]}"

    def _published(self, role: str) -> bool:
        return role in self.placement.reach and any(
            not self.placement.same_endpoint(role, r) for r in ROLES)

    def _volume(self, role: str) -> str:
        ep = self.placement.endpoint_name(self.placed(role))
        vid = self.d(ep).out("volume", "create", *label_args("--label", self.labels(
            **{ROLE_LABEL: role})), f"l2-{self.attempt}-{role}")
        self._record(ep, "volume", vid)
        return f"l2-{self.attempt}-{role}"

    def _run(self, role: str, args: list[str], env: dict | None = None) -> None:
        ep = self.placement.endpoint_name(self.placed(role))
        extra: list[str] = []
        if self.cpusets.get(ep):
            extra += ["--cpuset-cpus", self.cpusets[ep]]
        if self._published(role):
            host = str(self.placement.reach[role]["publish"]).rpartition(":")[0]
            extra += ["-p", f"{host}::{PORTS[role]}"]
        if role in VOLUMES:
            extra += ["--mount", f"type=volume,src={self._volume(role)},dst={VOLUMES[role]}"]
        for k, v in (env or {}).items():
            extra += ["-e", f"{k}={v}"]
        d = self.d(ep)
        cid = d.out("run", "-d", "--name", self.name(role), "--network", self.net(ep),
                    "--network-alias", role, "--memory", MEM[role], "--init",
                    *label_args("--label", self.labels(**{ROLE_LABEL: role})), *extra,
                    self.images.ref(ROLE_IMAGE[role]), *args)
        self._record(ep, "container", cid)
        if self._published(role):
            host = str(self.placement.reach[role]["publish"]).rpartition(":")[0]
            port = d.out("port", self.name(role), f"{PORTS[role]}/tcp").splitlines()[0]
            self.addr[role] = f"{host}:{port.rpartition(':')[2]}"
            self.records.emit("stack.published", role=role, reach=f"reach:{role}")

    def start(self) -> dict:
        t0 = time.monotonic()
        for ep in self.placement.used_endpoints():
            nid = self.d(ep).out("network", "create", *label_args("--label", self.labels()),
                                 self.net(ep))
            self._record(ep, "network", nid)
        self.timings["network_s"] = round(time.monotonic() - t0, 3)
        self._run("git", [])
        self._run("controller", [])
        for w in WORKERS:
            self._run(w, ["--controller", self._url(w, "controller", "ws") + "/ws/worker",
                          "--worker-id", w, "--labels",
                          f"pool=l2,host={self.placement.endpoint_name(w)}"])
        self._run("cli", [], env={"L2_CONTROLLER": self._url("cli", "controller", "http")})
        self.timings["containers_s"] = round(time.monotonic() - t0, 3)
        try:
            r = self.exec("cli", "python", "/app/l2client.py", "wait-workers", str(len(WORKERS)),
                          "--timeout", str(self.deadline), timeout=self.deadline + 30)
        except DockerError as exc:
            # what the controller said about it (a 500 is a traceback in its own log, not in the reply)
            raise DockerError(f"{exc}\n{self.log_tail('controller')}") from None
        self.timings["workers_online"] = json.loads(r.stdout.strip().splitlines()[-1])
        self.timings["ready_s"] = round(time.monotonic() - t0, 3)
        self.records.emit("stack.up", attempt=self.attempt, timings=self.timings)
        return self.timings

    @classmethod
    @contextlib.contextmanager
    def up(cls, placement: Placement, images: ImageSet, attempt: str | None = None, *,
           cpusets: dict[str, str] | None = None, deadline: float = 60.0,
           docker: DockerFactory | None = None, records: Records | None = None
           ) -> Iterator[Stack]:
        """Reap what dead sessions left (``reap_stale``), bring the stack up, hand it over, and
        tear it down on success, on failure and on timeout alike."""
        stack = cls(placement, images, attempt or attempt_id(),
                    cpusets=cpusets if cpusets is not None else cpusets_from_env(),
                    deadline=deadline, docker=docker, records=records or images.records)
        t0 = time.monotonic()
        stack.reaped = reap_stale(placement, docker=docker, records=stack.records)
        stack.timings["reap_s"] = round(time.monotonic() - t0, 3)
        failed = False
        try:
            stack.start()
            yield stack
        except BaseException:
            failed = True
            raise
        finally:
            left = stack.down()["left"]
            if any(ids for kinds in left.values() for ids in kinds.values()) and not failed:
                raise CleanupError(f"attempt {stack.attempt} left objects behind: {left}")

    # ---- teardown -----------------------------------------------------------------------
    def down(self) -> dict:
        """Remove by recorded id, then by label. ``left`` is what still carries the label."""
        t0 = time.monotonic()
        by_ep: dict[str, dict[str, list[str]]] = {}
        for ep, kind, oid in self.objects:
            by_ep.setdefault(ep, {}).setdefault(kind + "s", []).append(oid)
        for ep, kinds in by_ep.items():
            d = self.d(ep)
            for kind in KINDS:
                remove_ids(d, kind, kinds.get(kind, []))
        self.objects.clear()
        left: dict[str, dict] = {}
        for ep in self.placement.endpoints:
            d = self.d(ep)
            found = list_labelled(d, self.attempt)
            if found:
                remove_found(d, found)
                found = list_labelled(d, self.attempt)
            left[f"endpoint:{ep}"] = {k: [f.id for f in found if f.kind == k] for k in KINDS}
        rec = {"teardown_s": round(time.monotonic() - t0, 3), "left": left}
        self.records.emit("stack.down", attempt=self.attempt, **rec)
        return rec


# ---- one stack per distributed scenario -------------------------------------------------------
# container name -> image role: the controller and two workers, each a container of its own
DIST_ROLES = {"controller": "dist-controller", "worker-a": "dist-worker", "worker-b": "dist-worker"}
# image role -> where its state volume is mounted (the controller's holds the catalogue)
STATE_DIRS = {"dist-controller": "/state", "dist-worker": "/state"}
DIST_MEM = {"dist-controller": "1g", "dist-worker": "1g", "cli": "512m"}
DEFAULT_MEM = "512m"
STATE_DIR = "/state"
# what a scenario makes on its volumes for keys and TLS (PRD H.3): nothing of it is in the tree or in an
# image, and teardown removes the volumes by label
TLS_CERT = f"{STATE_DIR}/tls/server.pem"     # the controller's `tls_cert_file`
TLS_KEY = f"{STATE_DIR}/tls/server.key"      # the controller's `tls_key_file`
CA_FILE = f"{STATE_DIR}/ca.pem"              # a worker's `ca_file`
ADMIN_SOCKET = f"{STATE_DIR}/admin.sock"
FIRST_ADMIN = f"{STATE_DIR}/first-admin"     # the controller's `first_admin_file` under `auth: token`
# The scripts below run in a helper, each given the state directory first.
# closes the volume to others, writes the configurations it reads from stdin, runs `<module> --init`
PROVISION = """
import json, os, subprocess, sys
state, module, config = sys.argv[1:]
os.umask(0o077)
os.chmod(state, 0o700)
for name, value in json.load(sys.stdin).items():
    with open(os.path.join(state, name + ".json"), "w") as out:
        json.dump(value, out)
    if "catalogue" in value:  # its directory lies beside the journal's and the mark's
        os.makedirs(os.path.dirname(value["catalogue"]), mode=0o700, exist_ok=True)
sys.exit(subprocess.call([sys.executable, "-m", module, "--init", os.path.join(state, config + ".json")]))
"""
# a throwaway CA and one server certificate it signs, for the hosts named: the CA's key stays in this
# process, the server's is written to the volume, and the CA's certificate is what is printed
MAKE_CA = """
import datetime, ipaddress, os, sys
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

state, *hosts = sys.argv[1:]
now = datetime.datetime.now(datetime.timezone.utc)
ca_key, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())


def named(common):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common)])


def certificate(subject, held, *extensions):
    builder = (x509.CertificateBuilder().subject_name(named(subject)).issuer_name(named("l2-ca"))
               .public_key(held.public_key()).serial_number(x509.random_serial_number())
               .not_valid_before(now - datetime.timedelta(hours=1))
               .not_valid_after(now + datetime.timedelta(days=1))
               .add_extension(x509.SubjectKeyIdentifier.from_public_key(held.public_key()), False)
               .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), False))
    for extension, critical in extensions:
        builder = builder.add_extension(extension, critical)
    return builder.sign(ca_key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM)


def address(host):
    try:
        return x509.IPAddress(ipaddress.ip_address(host))
    except ValueError:
        return x509.DNSName(host)


signs = x509.KeyUsage(False, False, False, False, False, True, True, False, False)
ca = certificate("l2-ca", ca_key, (x509.BasicConstraints(True, 0), True), (signs, True))
server = certificate(hosts[0], key, (x509.BasicConstraints(False, None), True),
                     (x509.SubjectAlternativeName([address(host) for host in hosts]), False),
                     (x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False))
os.umask(0o077)
os.chmod(state, 0o700)
os.mkdir(os.path.join(state, "tls"), 0o700)
private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
for name, data in (("server.pem", server), ("server.key", private)):
    with open(os.path.join(state, "tls", name), "wb") as out:
        out.write(data)
sys.stdout.write(ca.decode())
"""
# the CA's certificate, from stdin, on a volume closed to others
TRUST = """
import os, sys
state = sys.argv[1]
os.umask(0o077)
os.chmod(state, 0o700)
with open(os.path.join(state, "ca.pem"), "w") as out:
    out.write(sys.stdin.read())
"""
SCENARIO_DEADLINE_S = 100.0      # inside the suite's per-test timeout
TEARDOWN_RESERVE_S = 30.0
INTERRUPT_AGAIN_S = 0.5          # until a body that caught the interrupt has ended
SWEEP_AGAIN_S = 1.0              # between two tries of teardown to remove or list what it could not
LATE_CREATE_S = 5.0              # how long an object whose create was never answered may still appear
# What a role's image does once before the scenario's time starts: the first start of an image on a
# node reads its layers from disk, which a slow node has taken half a scenario's body over.
WARM_IMAGE = """
if command -v python >/dev/null; then
  python -c '
import importlib
for name in ("ralphd.dist.controller.start", "ralphd.dist.worker.start",
             "ralphd.dist.launcher.launcher", "ralphd.testing.distfake.engine"):
    try:
        importlib.import_module(name)
    except ImportError:
        pass
'
else
  caddy version
fi
"""


def _mount_value(*fields: str, dst: str) -> str:
    """``--mount``'s value for a mount at ``dst``, a cleaned path, which the daemon cleans back to
    ``dst`` from what it is sent. The command line reads the value as one line of CSV: it drops the
    CR of a CRLF, so each CR before an LF is written twice, and it refuses a value that ends in
    whitespace, so the destination ends in ``/.``, which the daemon's cleaning takes off again."""
    fields = (*fields, f"dst={dst.removesuffix('/')}/.")
    line = ",".join('"' + x.replace('"', '""') + '"' if set(x) & set(',"\r\n') else x
                    for x in fields)
    return line.replace("\r\n", "\r\r\n")


def _create_request(name: str, config: Mapping) -> str:
    """What ``docker system dial-stdio`` is to write to the daemon to create the container ``name``.

    ``dial-stdio`` ends the connection's sending half with its input, and the daemon gives up a create
    whose connection has ended. It looks for that by reading on while it answers, so a second request
    follows, of more than the 4 KiB it may have read already; the answer to it closes the
    connection."""
    body = json.dumps(config)                            # ASCII: as many bytes as characters
    return (f"POST /containers/create?{urlencode({'name': name})} HTTP/1.1\r\nHost: docker\r\n"
            f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n{body}"
            f"GET /_ping HTTP/1.1\r\nHost: docker\r\nConnection: close\r\nX-Fill: {'x' * 8192}"
            "\r\n\r\n")


def _created_id(d: Docker, answer: str) -> str:
    """The container's id in the answer of ``d``'s daemon to ``_create_request``."""
    status, _, rest = answer.partition("\n")
    try:
        said = json.JSONDecoder().raw_decode(rest, rest.index("{"))[0]
    except ValueError:                                   # no body, or one cut short
        said = {}
    if status.split()[1:2] != ["201"] or not said.get("Id"):
        raise DockerError(d._redact(f"create on endpoint:{d.key} was not answered with a container: "
                                    f"{status[:80]!r} {str(said.get('message', ''))[-2000:]}"))
    return said["Id"]


class _Bounded(Docker):
    """``inner`` with every command's timeout cut by ``cap``, and its record written by ``emit``."""

    def __init__(self, inner: Docker, cap: Callable[[float], float],
                 emit: Callable[..., None] | None):
        super().__init__(inner.endpoint, key=inner.key, runner=inner._runner,
                         redact=inner._redact, emit=emit)
        self._cap = cap

    def run(self, *args: str, input: str | None = None, check: bool = True,
            timeout: float = 900) -> Result:
        return super().run(*args, input=input, check=check, timeout=self._cap(timeout))


@dataclass
class DistStack(Stack):
    """A sibling of ``Stack.up``, one per distributed scenario and never shared between tests.

    ``roles`` maps each container's name (its network alias) to the image role it runs, all on the
    endpoint the placement gives the controller. ``DistStack.up`` reaps what dead sessions left,
    ensures each image role (with a registry, pull only: a miss fails and nothing is built into it or
    pushed) and starts each once (``WARM_IMAGE``) before the scenario's time starts, and makes the
    stack's network and volumes. The
    scenario then starts its containers in the order it needs (``run``), runs one-off helpers on their
    volumes (``helper``) and restarts, stops or cuts them off by their recorded ids.

    Every container, network and volume carries ``Stack.labels``' full set and is recorded. No mount
    is a volume the daemon makes by itself, for a path an image declares as one: on each such path a
    container of the scenario mounts a volume made here, and a warm-up container, which keeps
    nothing, a tmpfs that ends with it. ``deadline`` bounds the whole
    scenario, the images' pull, build and first start not included, and its last ``reserve`` seconds
    are kept for teardown: each docker command in the body is cut to what is left before the
    reserve, and when the reserve begins an interval timer raises ``StackTimeout`` in the body,
    whatever it is doing (a wait or a loop without docker included). Teardown runs however far
    ``up`` got: when it ends before the scenario's time has started, whatever ended it, teardown has
    the reserve from that moment. Teardown as a whole ends by the deadline, however slow the daemon
    is: each of its commands may use at most half of the time teardown has left, so a hung one
    leaves the later ones theirs. Teardown removes by recorded id, then by label, and goes on until
    a listing of each kind has come back empty: a removal or a listing that fails is tried again
    while there is time, the last try beginning within ``reserve`` seconds. After a create that was
    never answered an empty listing counts only if it began ``LATE_CREATE_S`` or more into
    teardown: the daemon may still be making the object, and a reply that arrives later than that
    shows no more than the daemon held when it was asked. What teardown cannot remove (or cannot
    prove gone) in that time raises ``CleanupError``, chained onto the failure that was already under way. A record that
    cannot be written keeps no removal from running: teardown goes on, and the error is raised after
    it unless there is a failure to report already.

    The timer is ``SIGALRM``'s, so ``up`` runs on the main thread, as a ``with`` statement of the
    test itself, and refuses when something else already uses that timer.
    """

    roles: dict[str, str] = field(default_factory=lambda: dict(DIST_ROLES))
    deadline: float = SCENARIO_DEADLINE_S
    reserve: float = TEARDOWN_RESERVE_S
    clock: Callable[[], float] = time.monotonic
    pause: Callable[[float], None] = time.sleep                        # between teardown's tries
    ids: dict[str, str] = field(default_factory=dict)                  # container name -> id
    mounts: dict[str, list[tuple[str, str]]] = field(default_factory=dict)  # name -> (volume, dir)
    network_id: str = ""

    def __post_init__(self):
        super().__post_init__()
        if not 0 < self.reserve < self.deadline:
            raise ValueError(f"the teardown reserve ({self.reserve:g}s) must be above 0 and below "
                             f"the scenario deadline ({self.deadline:g}s)")
        self.endpoint = self.placement.endpoint_name("controller")
        self._ends: float | None = None                # None until the scenario's time starts
        self._teardown_ends: float | None = None       # set once teardown begins
        self._unwritten: list[Exception] = []          # what kept teardown's records from being made
        self._unanswered = 0                           # creates of which no id came back
        self._helpers = 0
        self._handler_before: object = None            # SIGALRM's, while the timer is ours
        self._armed = False

    # ---- the deadline -------------------------------------------------------------------
    def remaining(self) -> float:
        """Seconds the scenario's body still has: what bounds its own waits."""
        if self._ends is None:
            return self.deadline - self.reserve
        return max(0.0, self._ends - self.reserve - self.clock())

    def _begin_teardown(self) -> None:
        """From here on no interrupt is raised, and teardown ends by the scenario's deadline. A
        scenario whose time never started has none, so teardown gets the whole reserve from now."""
        if self._teardown_ends is None:
            self._teardown_ends = (self.clock() + self.reserve if self._ends is None
                                   else self._ends)

    def _cap(self, timeout: float) -> float:
        if self._teardown_ends is not None:
            left = self._teardown_ends - self.clock()
            if left <= 0:
                raise DockerTimeout("not run: the time for teardown has passed")
            return min(timeout, left / 2)
        left = self.remaining()
        if left <= 0:
            raise self._body_is_over()
        return min(timeout, left)

    def _body_is_over(self) -> StackTimeout:
        return StackTimeout(f"the scenario deadline ({self.deadline:g}s, {self.reserve:g}s of it "
                            f"reserved for teardown) has passed")

    def _arm(self) -> None:
        """Have the body interrupted when the reserve begins, and again until it has ended."""
        if threading.current_thread() is not threading.main_thread():
            raise RuntimeError("a distributed scenario's stack runs on the main thread: its deadline "
                               "interrupts the body by a signal")
        if signal.getitimer(signal.ITIMER_REAL) != (0.0, 0.0):
            raise RuntimeError("SIGALRM's timer is already in use: the scenario deadline needs it")
        self._handler_before = signal.signal(signal.SIGALRM, self._interrupt)
        self._armed = True
        signal.setitimer(signal.ITIMER_REAL, max(self.remaining(), 0.001), INTERRUPT_AGAIN_S)

    def _disarm(self) -> None:
        if self._armed:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, self._handler_before)
            self._armed = False

    def _interrupt(self, _signum: int, frame: FrameType) -> None:
        # An exception raised in contextlib's own frames, or in ``up``'s, could leave the ``with``
        # statement without its teardown. Control is there only in passing: the next tick raises.
        passing = (frame.f_globals.get("__name__") == contextlib.__name__
                   or frame.f_code is DistStack.up.__wrapped__.__code__)
        if self._teardown_ends is None and not passing:
            raise self._body_is_over()

    # ---- docker -------------------------------------------------------------------------
    def d(self, endpoint: str) -> Docker:
        inner = super().d(endpoint)
        return _Bounded(inner, self._cap, inner._emit and functools.partial(
            self._note, inner._emit))

    def _note(self, emit: Callable, event: str, **fields) -> None:
        """Write a record; once teardown has begun, one that cannot be written stops nothing."""
        try:
            emit(event, **fields)
        except Exception as exc:
            if self._teardown_ends is None:
                raise
            self._unwritten.append(exc)

    def dr(self, role: str) -> Docker:
        return self.d(self.endpoint)

    def log_tail(self, role: str, n: int = 40) -> str:
        try:
            return super().log_tail(role, n)
        except StackTimeout as exc:
            return f"{role} logs: unavailable ({exc})"

    # ---- bring-up -----------------------------------------------------------------------
    def _make(self, d: Docker, kind: str, *args: str, input: str | None = None,
              read: Callable[[str], str] = str) -> str:
        """Create one object and record its id, which ``read`` finds in the command's output. Until
        it is recorded it counts as unanswered: the daemon may have made it, or be making it still,
        and only its label can find it. A command this host refuses to execute for its size asked
        nothing of the daemon."""
        self._cap(0)                     # past the body's time nothing is asked of the daemon
        with self._lock:
            self._unanswered += 1
        try:
            out = d.out(*args, input=input)
        except OSError as exc:
            if exc.errno == errno.E2BIG:             # refused by exec: no process ran
                with self._lock:
                    self._unanswered -= 1
            raise
        oid = read(out)
        self._record(self.endpoint, kind, oid)
        with self._lock:
            self._unanswered -= 1
        return oid

    def ensure_images(self, d: Docker) -> None:
        """Each role's image on the endpoint; with a registry by pull only."""
        for role in sorted(set(self.roles.values())):
            self.images.plan_role(role)
            self.images.ensure_role(d, role, no_build=bool(self.placement.registry))

    def _declared_volumes(self, d: Docker, role: str) -> list[str]:
        """The paths ``role``'s image declares as volumes, each once and as the daemon reads it: an
        image may spell one path twice, and the daemon refuses two mounts on it. On a path where a
        container mounts nothing of its own the daemon mounts a new volume, with no label of ours and
        no record."""
        declared = json.loads(d.out("image", "inspect", "--format", "{{json .Config.Volumes}}",
                                    self.images.ref(role))) or {}
        return sorted({posixpath.normpath(re.sub("^/+", "/", path)) for path in declared})

    def warm_images(self, d: Docker) -> None:
        """Start each role's image once and let it end (``WARM_IMAGE``), with a tmpfs on every path
        it declares as a volume. The container is made and recorded before it is started, so
        teardown removes it with the rest; one whose ``create`` reply never came is found there by
        its label. A create that no process can be given is sent to the daemon as a request: the
        daemon accepts a NUL in a path, and more paths than this host's exec takes. That limit
        moves with the stack limit and the environment, so the command is tried, not measured."""
        for role in sorted(set(self.roles.values())):
            targets, image = self._declared_volumes(d, role), self.images.ref(role)
            name, labels = self.name(f"warm-{role}"), self.labels(**{ROLE_LABEL: "warm"})
            create = ["create", "--name", name, "--network", "none",
                      *[x for target in targets
                        for x in ("--mount", _mount_value("type=tmpfs", dst=target))],
                      *label_args("--label", labels), "--entrypoint", "sh", image, "-c", WARM_IMAGE]
            cid = None
            if "\0" not in "".join(create):
                try:
                    cid = self._make(d, "container", *create)
                except OSError as exc:
                    if exc.errno != errno.E2BIG:
                        raise
            if cid is None:
                cid = self._make(d, "container", "system", "dial-stdio",
                                 read=functools.partial(_created_id, d),
                                 input=_create_request(name, {
                                     "Image": image, "Entrypoint": ["sh"], "Cmd": ["-c", WARM_IMAGE],
                                     "Labels": labels, "HostConfig": {
                                         "NetworkMode": "none",
                                         "Mounts": [{"Type": "tmpfs", "Target": target}
                                                    for target in targets]}}))
            d.run("start", "-a", cid)

    def prepare(self) -> None:
        """The images and their first start, then the scenario's time: what an endpoint that does
        not hold them yet needs to pull or build them, and what a node needs to start one it has
        not read for a while, is no part of the scenario. ``start`` then finds each one there.

        The scenario's time starts with the last statement: whatever fails before it, teardown
        finds no deadline that preparing could have used up (``_begin_teardown``)."""
        t0 = self.clock()
        d = super().d(self.endpoint)                     # not cut to the scenario's deadline
        self.ensure_images(d)
        self.warm_images(d)
        self.timings["prepare_s"] = round(self.clock() - t0, 3)
        print(f"l2 {self.attempt}: images ready after {self.timings['prepare_s']:g}s")
        self._ends = self.clock() + self.deadline

    def start(self) -> dict:
        """The images, the network and the volumes. No container: ``run`` starts those."""
        t0 = self.clock()
        if self._ends is None:                           # brought up without ``prepare``
            self._ends = t0 + self.deadline
        d = self.d(self.endpoint)
        self.ensure_images(d)
        declared: dict[str, list[str]] = {}
        for role in sorted(set(self.roles.values())):
            declared[role] = self._declared_volumes(d, role)
        self.timings["images_s"] = round(self.clock() - t0, 3)
        self.network_id = self._make(d, "network", "network", "create", *label_args(
            "--label", self.labels()), self.net(self.endpoint))
        for name, role in self.roles.items():
            state = [STATE_DIRS[role]] if role in STATE_DIRS else []
            dirs = state + [x for x in declared[role] if x not in state]
            self.mounts[name] = []
            for i, target in enumerate(dirs):
                volume = f"l2-{self.attempt}-{name}" + (f"-{i}" if i else "")
                self._make(d, "volume", "volume", "create", *label_args("--label", self.labels(
                    **{ROLE_LABEL: name})), volume)
                self.mounts[name].append((volume, target))
        self.timings["ready_s"] = round(self.clock() - t0, 3)
        self.records.emit("stack.up", attempt=self.attempt, timings=self.timings)
        return self.timings

    def _container_args(self, name: str, container: str, part: str) -> list[str]:
        """The flags of ``docker run``/``create`` for a container on ``name``'s image and volumes."""
        cpus = self.cpusets.get(self.endpoint)
        return ["--name", container, "--network", self.net(self.endpoint),
                "--memory", DIST_MEM.get(self.roles[name], DEFAULT_MEM), "--init",
                *label_args("--label", self.labels(**{ROLE_LABEL: part})),
                *(["--cpuset-cpus", cpus] if cpus else []),
                *[x for volume, target in self.mounts[name]
                  for x in ("--mount", _mount_value("type=volume", f"src={volume}",
                                                    dst=target))]]

    def run(self, name: str, *command: str, env: Mapping[str, str] | None = None) -> str:
        """Start the container ``name`` (a key of ``roles``), reachable by that name."""
        cid = self._make(
            self.d(self.endpoint), "container", "run", "-d",
            *self._container_args(name, self.name(name), name),
            "--network-alias", name,
            *[x for k, v in (env or {}).items() for x in ("-e", f"{k}={v}")],
            self.images.ref(self.roles[name]), *command)
        self.ids[name] = cid
        return cid

    def helper(self, name: str, *command: str, input: str | None = None) -> Result:
        """Run ``command`` to its end in a throwaway container with ``name``'s image and volumes
        (``name``'s own container may be stopped, or not started yet)."""
        d = self.d(self.endpoint)
        with self._lock:
            self._helpers += 1
            part = f"helper-{self._helpers}"
        stdin = ["-i"] if input is not None else []
        cid = self._make(d, "container", "create", *stdin,          # teardown removes it
                         *self._container_args(name, self.name(part), "helper"),
                         self.images.ref(self.roles[name]), *command)
        return d.run("start", "-a", *stdin, cid, input=input)

    # ---- keys, certificates and enrolment, on the scenario's volumes (PRD H.3) ----------
    def provision(self, name: str, configs: Mapping[str, object], module: str, config: str) -> str:
        """Close ``name``'s state volume to others, write ``configs`` (file stem to object) into it
        and run ``python -m <module> --init`` on the one ``config`` names; what that printed."""
        done = self.helper(name, "python", "-c", PROVISION, STATE_DIR, module, config,
                           input=json.dumps(configs))
        return done.stdout.strip()

    def make_ca(self, server: str, *hosts: str) -> str:
        """This scenario's throwaway CA: ``server``'s volume gets ``TLS_CERT`` and ``TLS_KEY`` for
        ``hosts`` (by default the name ``server``), and the CA's certificate, PEM, is returned. The
        CA's own key is written nowhere."""
        return self.helper(server, "python", "-c", MAKE_CA, STATE_DIR, *(hosts or (server,))).stdout

    def trust(self, name: str, ca: str) -> None:
        """Write ``ca``, a certificate, to ``name``'s volume as ``CA_FILE``."""
        self.helper(name, "python", "-c", TRUST, STATE_DIR, input=ca)

    def register(self, name: str, *, controller: str = "controller", config: str = "worker",
                 token_file: str | None = None) -> None:
        """``register`` the node of ``name``'s installation with its key, as the worker's
        ``identity`` prints them, through the running controller's admin socket, with the token of
        ``token_file`` (``FIRST_ADMIN``) under ``auth: token``."""
        held = self.helper(name, "python", "-m", "ralphd.dist.worker", "identity",
                           f"{STATE_DIR}/{config}.json").stdout.strip()
        token = ["--token-file", token_file] if token_file else []
        done = self.exec(controller, "python", "-m", "ralphd.dist.admin", *token, ADMIN_SOCKET,
                         "register", held, check=False)
        if done.returncode != 0:
            raise DockerError(f"register {name}: {done.stdout.strip()} {done.stderr.strip()[-2000:]}")

    # ---- restarts and faults, each by recorded id ---------------------------------------
    def restart(self, name: str) -> None:
        self.d(self.endpoint).run("restart", self.ids[name])

    def stop(self, name: str) -> None:
        self.d(self.endpoint).run("stop", self.ids[name])

    def resume(self, name: str) -> None:
        """``docker start`` of a stopped container."""
        self.d(self.endpoint).run("start", self.ids[name])

    def disconnect(self, name: str) -> None:
        self.d(self.endpoint).run("network", "disconnect", self.network_id, self.ids[name])

    def connect(self, name: str) -> None:
        self.d(self.endpoint).run("network", "connect", "--alias", name, self.network_id,
                                  self.ids[name])

    # ---- the whole life -----------------------------------------------------------------
    @classmethod
    @contextlib.contextmanager
    def up(cls, placement: Placement, images: ImageSet, attempt: str | None = None, *,
           roles: Mapping[str, str] | None = None, deadline: float = SCENARIO_DEADLINE_S,
           reserve: float = TEARDOWN_RESERVE_S, cpusets: dict[str, str] | None = None,
           docker: DockerFactory | None = None, records: Records | None = None,
           clock: Callable[[], float] = time.monotonic,
           pause: Callable[[float], None] = time.sleep) -> Iterator[DistStack]:
        """``Stack.up`` for one scenario: images, reap, bring up, hand over, tear down by the
        deadline, which starts once the images are there."""
        stack = cls(placement, images, attempt or attempt_id(),
                    roles=dict(DIST_ROLES if roles is None else roles), deadline=deadline,
                    reserve=reserve, clock=clock, pause=pause, docker=docker,
                    records=records or images.records,
                    cpusets=cpusets if cpusets is not None else cpusets_from_env())
        failure: BaseException | None = None
        try:
            stack.prepare()
            stack.reaped = reap_stale(placement, docker=lambda _url, key: stack.d(key),
                                      records=stack.records)
            stack._arm()
            stack.start()
            yield stack
        except BaseException as exc:
            failure = exc
            raise
        finally:
            stack._begin_teardown()
            stack._disarm()
            down = stack.down()
            if down["unverified"] or any(ids for kinds in down["left"].values()
                                         for ids in kinds.values()):
                raise CleanupError(
                    f"attempt {stack.attempt} left objects behind: {down['left']}; could not "
                    f"verify: {down['unverified']}; errors: {down['errors']}") from failure
            if stack._unwritten and failure is None:
                raise stack._unwritten[0]

    def down(self) -> dict:
        """Remove by recorded id, then by label, one command per kind (docker goes on past an id it
        cannot remove), until every kind's listing is empty. A command that fails or times out keeps
        no other one from running and is tried again (see the class). ``left`` is what was last
        known of each kind not proven gone, ``unverified`` the endpoints whose last answer about a
        kind was none, or came from a listing begun before an unanswered create could no longer
        appear."""
        t0 = self.clock()
        self._begin_teardown()
        until = min(self._teardown_ends, t0 + self.reserve)       # no try begins after that
        errors: list[str] = []

        def attempted(call: Callable, *args):
            try:
                return call(*args)
            except Exception as exc:    # docker's answer, or docker could not be run at all
                errors.append(str(exc) or repr(exc))
                return None

        # containers first: what they use cannot go before them
        everything = [(kind, ep) for kind in KINDS for ep in self.placement.endpoints]
        known = {(kind, ep): [oid for at, made, oid in self.objects
                              if (at, f"{made}s") == (ep, kind)]
                 for kind, ep in everything}
        for (kind, ep), ids in known.items():
            attempted(remove_ids, self.d(ep), kind, ids)
        unproven, unlisted = everything, set(everything)
        settled = t0 + LATE_CREATE_S if self._unanswered else t0
        early: set = set()              # its last listing began before ``settled``
        for sweep in range(int(self.reserve / SWEEP_AGAIN_S) + 2):    # time ends it, not the count
            if sweep > 1:               # the second only looks whether the first one's removals held
                if until - self.clock() <= SWEEP_AGAIN_S:
                    break
                self.pause(SWEEP_AGAIN_S)
            for kind, ep in unproven:
                began = self.clock()
                found = attempted(list_labelled, self.d(ep), self.attempt, [kind])
                if found is None:       # not listed: what is known to have been there is tried again
                    unlisted.add((kind, ep))
                else:
                    unlisted.discard((kind, ep))
                    known[kind, ep] = [f.id for f in found]
                    (early.add if began < settled else early.discard)((kind, ep))
                attempted(remove_ids, self.d(ep), kind, known[kind, ep])
            unproven = [at for at in everything if at in unlisted or at in early or known[at]]
            if not unproven:
                break
        self.objects.clear()
        left = {f"endpoint:{ep}": {kind: known[kind, ep] for kind in KINDS}
                for ep in self.placement.endpoints}
        unverified = [f"endpoint:{ep}" for ep in self.placement.endpoints
                      if any((kind, ep) in unlisted | early for kind in KINDS)]
        rec = {"teardown_s": round(self.clock() - t0, 3), "left": left, "unverified": unverified,
               "errors": list(dict.fromkeys(errors))}
        self._note(self.records.emit, "stack.down", attempt=self.attempt, **rec)
        return rec
