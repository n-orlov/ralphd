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
"""
from __future__ import annotations

import contextlib
import json
import os
import socket
import threading
import time
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field

from .docker import (
    CREATED_LABEL,
    LABEL,
    OWNER_LABEL,
    ROLE_LABEL,
    Docker,
    DockerFactory,
    DockerTimeout,
    label_args,
    lines,
)
from .images import ROLE_IMAGE, ImageSet
from .placement import ROLES, WORKERS, Placement
from .records import Records

CPUSET_ENV = "RALPHD_L2_CPUSET"
MAX_AGE_S = 3 * 3600
PORTS = {"controller": 8000, "git": 9418}
MEM = {"controller": "1g", "cli": "512m", "git": "512m", "worker-1": "3g", "worker-2": "3g"}
# role -> (volume purpose, mount point): state that outlives a container restart
VOLUMES = {"controller": "/state", "git": "/srv/repos", "worker-1": "/state",
           "worker-2": "/state"}
# Image Dockerfiles run as uid 1000 and create the mount points, so a fresh volume is theirs.
KINDS = ("containers", "networks", "volumes")


class CleanupError(RuntimeError):
    pass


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


def list_labelled(d: Docker, attempt: str | None = None) -> list[Found]:
    """Everything on the endpoint carrying ``ralphd.ci`` (this attempt's only, when named)."""
    flt = f"label={LABEL}={attempt}" if attempt else f"label={LABEL}"
    out = []
    for kind in KINDS:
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

    def __post_init__(self):
        self.records = self.records or Records(self.placement.redact)
        self._lock = threading.Lock()
        self.owner = owner_label()
        self.created = str(int(time.time()))

    # ---- naming -------------------------------------------------------------------------
    def d(self, endpoint: str) -> Docker:
        return _docker(self.placement, endpoint, self.docker, self.records)

    def dr(self, role: str) -> Docker:
        return self.d(self.placement.endpoint_name(role))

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
             check: bool = True):
        try:
            return self.dr(role).run("exec", *(["-i"] if input is not None else []),
                                     self.name(role), *args, input=input, timeout=timeout,
                                     check=check)
        except DockerTimeout as exc:
            raise StackTimeout(str(exc)) from None

    def get(self, path: str) -> dict:
        """GET ``path`` on the controller, from inside the cli container."""
        r = self.exec("cli", "python", "/app/l2client.py", "get", path)
        return json.loads(r.stdout.strip().splitlines()[-1])

    # ---- bring-up -----------------------------------------------------------------------
    def _url(self, from_role: str, to_role: str, scheme: str) -> str:
        if self.placement.same_endpoint(from_role, to_role):
            return f"{scheme}://{to_role}:{PORTS[to_role]}"
        return f"{scheme}://{self.addr[to_role]}"

    def _published(self, role: str) -> bool:
        return role in self.placement.reach and any(
            not self.placement.same_endpoint(role, r) for r in ROLES)

    def _volume(self, role: str) -> str:
        ep = self.placement.endpoint_name(role)
        vid = self.d(ep).out("volume", "create", *label_args("--label", self.labels(
            **{ROLE_LABEL: role})), f"l2-{self.attempt}-{role}")
        self._record(ep, "volume", vid)
        return f"l2-{self.attempt}-{role}"

    def _run(self, role: str, args: list[str], env: dict | None = None) -> None:
        ep = self.placement.endpoint_name(role)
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
        r = self.exec("cli", "python", "/app/l2client.py", "wait-workers", str(len(WORKERS)),
                      "--timeout", str(self.deadline), timeout=self.deadline + 30)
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
