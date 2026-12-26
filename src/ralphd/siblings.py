"""A run's container name and labels, and sibling-container reaping (v0.38 E),
shared by `ralphctl` and the engine.

Names and labels start with the installation's label prefix, `ralphd` by default
(below, written with the default).

A job that was granted the host docker socket starts SIBLING containers on the
host daemon. Each carries `ralphd.run=<run>` and `ralphd.role=sibling`; the job
container itself carries `ralphd.run=<run>` and `ralphd.role=job`. Two callers
reap them, with two different label filters on purpose:

* `ralphctl stop`/`rm` (host side) take the WHOLE run down, job container
  included, so they filter on the run label alone (`sibling_only=False`).
* The engine, when its run reaches a terminal state, runs INSIDE the job
  container: the same query would remove the container it is running in. It
  filters on BOTH labels (`sibling_only=True`).

Both leave a container labelled `ralphd.reap=no`.

Every function takes a `runner`: a callable `(docker_argv) -> result` where the
result has `returncode`, `stdout` and `stderr` (a `subprocess.CompletedProcess`
fits). The CLI passes its recording-friendly `sh([DOCKER, ...])`, the engine
passes `docker_runner()`, and a test passes a fake docker client, so nothing in
here talks to a daemon by itself.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

DEFAULT_LABEL_PREFIX = "ralphd"
#: 1 to 32 characters. No hyphen, so `<prefix>-<run-id>` reads only one way.
_LABEL_PREFIX = re.compile(r"[a-z](?:[a-z0-9_.]{0,30}[a-z0-9])?")
JOB_ROLE = "job"
SIBLING_ROLE = "sibling"

#: How long one docker call may take inside the engine before it counts as a
#: per-container error. The reap is best effort and must never hold a finished
#: run up for long.
DOCKER_CALL_TIMEOUT_S = 30.0

Runner = Callable[[list], Any]


def valid_label_prefix(value: object) -> bool:
    return isinstance(value, str) and _LABEL_PREFIX.fullmatch(value) is not None


def job_label_prefix(environ=None) -> str:
    """The prefix of the run this process is the engine of: the launcher sets
    `RALPHD_RUN_LABEL_PREFIX` when it is not the default."""
    env = os.environ if environ is None else environ
    return env.get("RALPHD_RUN_LABEL_PREFIX") or DEFAULT_LABEL_PREFIX


def label_key(name: str, prefix: str = DEFAULT_LABEL_PREFIX) -> str:
    return f"{prefix}.{name}"


def container_name(run_id: str, prefix: str = DEFAULT_LABEL_PREFIX) -> str:
    """The docker name of a run's job container."""
    return f"{prefix}-{run_id}"


def run_labels(run_id: str, role: str,
               prefix: str = DEFAULT_LABEL_PREFIX) -> dict[str, str]:
    """The labels of a run's container with this role."""
    return {label_key("run", prefix): run_id, label_key("role", prefix): role}


def job_label_args(run_id: str, prefix: str = DEFAULT_LABEL_PREFIX) -> list[str]:
    """The `--label` arguments of a run's job container. Under another prefix
    the default run and role labels are set to the empty string, so those the
    image may carry do not count the container as the default installation's."""
    labels = run_labels(run_id, JOB_ROLE, prefix)
    if prefix != DEFAULT_LABEL_PREFIX:
        labels.update(dict.fromkeys(run_labels("", "", DEFAULT_LABEL_PREFIX), ""))
    return [arg for key, value in labels.items()
            for arg in ("--label", f"{key}={value}")]


#: Where every job container binds its run directory.
RUN_MOUNT = "/run/ralphd"


@dataclass(frozen=True)
class Inspection:
    """What one `docker inspect` of a container says: what the owner check
    reads, and where the container listens (`repair --record-address`)."""
    id: str
    running: bool
    labels: dict
    binds: list
    network_mode: str = ""
    ports: dict = field(default_factory=dict)  # the published bindings
    env: tuple = ()                            # the configured environment


def parse_inspection(stdout: str) -> Inspection | None:
    """The one container `docker inspect` described; None for an answer that
    is not that."""
    try:
        (doc,) = json.loads(stdout)
        cid = doc["Id"]
        running = doc["State"]["Running"]
        labels = doc["Config"]["Labels"] or {}
        binds = doc["HostConfig"]["Binds"] or []
        network_mode = doc["HostConfig"].get("NetworkMode")
        network = doc.get("NetworkSettings")
        ports = network.get("Ports") if isinstance(network, dict) else None
        env = doc["Config"].get("Env")
    except (ValueError, TypeError, KeyError, RecursionError):
        return None
    if not (isinstance(cid, str) and cid and isinstance(running, bool)
            and isinstance(labels, dict) and isinstance(binds, list)
            and all(isinstance(bind, str) for bind in binds)):
        return None
    # an answer that says nothing usable of the network has no address in it,
    # which is no reason to refuse the owner check
    return Inspection(
        cid, running, labels, binds,
        network_mode if isinstance(network_mode, str) else "",
        ports if isinstance(ports, dict) else {},
        tuple(e for e in env if isinstance(e, str)) if isinstance(env, list) else ())


def _same_directory(source: str, directory: str) -> bool:
    if source == directory:
        return True
    try:
        return os.path.isabs(source) and os.path.samefile(source, directory)
    except (OSError, ValueError):
        return False


def owner_problem(found: Inspection, run_id: str, run_dir: str,
                  prefix: str = DEFAULT_LABEL_PREFIX,
                  recorded_id: str | None = None) -> str | None:
    """Why a job container is not this run's in this registry, or None when it
    is: its run label holds the run id, and it is either the recorded
    container or binds `run_dir` at `/run/ralphd`."""
    key = label_key("run", prefix)
    if found.labels.get(key) != run_id:
        return f"its label {key} does not name the run"
    if found.id == recorded_id:
        return None
    for bind in found.binds:
        source, _, rest = bind.partition(":")
        if (rest.split(":")[0].rstrip("/") == RUN_MOUNT
                and _same_directory(source, run_dir)):
            return None
    return (f"it is not the recorded container, and its {RUN_MOUNT} is not "
            f"{run_dir}")


def docker_runner(docker: str | None = None,
                  timeout: float = DOCKER_CALL_TIMEOUT_S) -> Runner:
    """The real runner: `<docker> <argv>` through subprocess, never raising.

    A missing binary answers rc 127 and a timeout rc 124, both with a stderr
    line, so a caller reads one shape of failure.
    """
    binary = docker or os.environ.get("RALPHD_DOCKER", "docker")

    def run(argv: list) -> subprocess.CompletedProcess:
        cmd = [binary, *argv]
        try:
            return subprocess.run(cmd, capture_output=True, text=True,
                                  timeout=timeout)
        except FileNotFoundError:
            return subprocess.CompletedProcess(
                cmd, 127, stdout="", stderr=f"{binary}: command not found")
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(
                cmd, 124, stdout="",
                stderr=f"{binary} {argv[0] if argv else ''}: timed out")
        except OSError as exc:
            return subprocess.CompletedProcess(cmd, 126, stdout="",
                                               stderr=str(exc))

    return run


def run_filter_args(run_id: str, *, sibling_only: bool,
                    prefix: str = DEFAULT_LABEL_PREFIX) -> list[str]:
    """The `--filter` arguments selecting a run's containers."""
    args: list[str] = []
    for key, value in run_labels(run_id, SIBLING_ROLE, prefix).items():
        args += ["--filter", f"label={key}={value}"]
    return args if sibling_only else args[:2]


@dataclass(frozen=True)
class Candidate:
    """A container a listing by label found: its role label, its name, and
    whether `<prefix>.reap=no` keeps it from every reap."""
    id: str
    role: str = ""
    kept: bool = False
    name: str = ""


def list_candidates(run_id: str, runner: Runner,
                    prefix: str = DEFAULT_LABEL_PREFIX, *,
                    sibling_only: bool = False, running_only: bool = False
                    ) -> tuple[list[Candidate], str | None]:
    """The containers with the run's label (with `sibling_only`, and the role
    `sibling`), and why docker could not list them (then the list is empty).
    Stopped ones are included unless `running_only`. The one listing reads the
    role and `<prefix>.reap` too, so there is no second answer that could be
    missing."""
    template = "\t".join(["{{.ID}}", *(
        f'{{{{.Label "{label_key(name, prefix)}"}}}}'
        for name in ("role", "reap")), "{{.Names}}"])
    try:
        res = runner(["ps", *([] if running_only else ["-a"]), "--no-trunc",
                      *run_filter_args(run_id, sibling_only=sibling_only,
                                       prefix=prefix),
                      "--format", template])
    except Exception as exc:  # a fake or odd runner: still best effort
        return [], f"{type(exc).__name__}: {exc}"
    if res.returncode != 0:
        return [], (str(res.stderr).strip()
                    or f"docker ps exited {res.returncode}")
    found = []
    for line in str(res.stdout).splitlines():
        cid, role, reap, name = [*line.split("\t"), "", "", ""][:4]
        if cid.strip():
            found.append(Candidate(cid.strip(), role, reap == "no",
                                   name.strip()))
    return found, None


@dataclass
class ReapResult:
    """Outcome of one reap: how many containers were removed, and a
    `{container id: message}` entry for every one that was not. `refused` says
    why a `job`-role container it found kept it from removing anything.
    `kept` are those `<prefix>.reap=no` left in place."""
    count: int = 0
    errors: dict = field(default_factory=dict)
    listing_error: str | None = None
    refused: str | None = None
    kept: list[Candidate] = field(default_factory=list)

    def event_fields(self) -> dict:
        """The payload of the engine's `siblings.reaped` event."""
        out: dict = {"count": self.count, "errors": dict(self.errors)}
        if self.listing_error:
            out["error"] = self.listing_error
        return out


def reap_siblings(run_id: str, runner: Runner, *,
                  sibling_only: bool = False,
                  prefix: str = DEFAULT_LABEL_PREFIX,
                  job_problem: Callable[[str], str | None] | None = None
                  ) -> ReapResult:
    """Best-effort removal of a run's containers; never raises.

    Containers labelled `<prefix>.reap=no` are left, and a listing that fails
    removes nothing. `sibling_only=False` (the host's `stop`/`rm`) filters on
    the run label alone. Every container it would remove with the role `job`
    is put to `job_problem(id)` before the first removal: if that names a
    problem for any of them, nothing is removed and it is the result's
    `refused`. `sibling_only=True` (the engine) also requires
    `ralphd.role=sibling`, so the job container survives.
    """
    result = ReapResult()
    found, result.listing_error = list_candidates(run_id, runner, prefix,
                                                  sibling_only=sibling_only)
    result.kept = [candidate for candidate in found if candidate.kept]
    found = [candidate for candidate in found if not candidate.kept]
    if job_problem is not None:
        for candidate in found:
            if candidate.role != JOB_ROLE:
                continue
            try:
                result.refused = job_problem(candidate.id)
            except Exception as exc:  # not known to be this run's
                result.refused = f"{type(exc).__name__}: {exc}"
            if result.refused:
                return result
    for candidate in found:
        cid = candidate.id
        try:
            rm = runner(["rm", "-f", cid])
        except Exception as exc:
            result.errors[cid] = f"{type(exc).__name__}: {exc}"
            continue
        if rm.returncode == 0:
            result.count += 1
        else:
            result.errors[cid] = (str(rm.stderr).strip()
                                  or f"docker rm exited {rm.returncode}")
    return result


def live_containers(run_id: str, runner: Runner,
                    prefix: str = DEFAULT_LABEL_PREFIX
                    ) -> tuple[int, int] | None:
    """Of the RUNNING containers with `ralphd.run=<run_id>` (any role): how
    many a reap would take, and how many `<prefix>.reap=no` keeps. None when
    docker could not answer."""
    found, error = list_candidates(run_id, runner, prefix, running_only=True)
    if error:
        return None
    kept = sum(candidate.kept for candidate in found)
    return len(found) - kept, kept


def engine_has_docker_access(environ=None) -> bool:
    """Does this job container have the host docker socket?

    `ralphctl start --allow-docker` exports the `RALPHD_HOST_*` coordinates
    only when it mounts the socket (the engine's own prompt guidance keys off
    the same variables), so their presence is the engine-side record of the
    grant; no docker call is needed to ask.
    """
    env = os.environ if environ is None else environ
    return any(env.get(k) for k in ("RALPHD_HOST_WORKSPACE",
                                    "RALPHD_HOST_WORKSPACES",
                                    "RALPHD_HOST_RUN_DIR"))
