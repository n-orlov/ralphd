"""One L2 scenario: its own run id, label namespace, job repo and deadline on a shared stack.

``Stack.scenario()`` hands one out per test. The id is ``s-<attempt>-<n>`` and is also the run id.
The scenario gets a bare repo of its own in the git container, adds the label ``ns=<id>`` to the
worker it was given before it submits, requires that label in its job, and removes it afterwards, so
a job lands on the worker chosen for it and on no other scenario's. Everything is read back through
the controller (``GET /jobs/<id>``, the run service), never off a worker's disk.

Traffic from the cli container to the controller goes through a fault-proxy route named after the
scenario, once the test asks for one (``fault`` or ``route``). A fault set on that route changes
what this scenario's client sees and nothing else: another scenario's route, and the workers' own
connections to the controller, are not on it.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from ..mockagent import dsl
from .docker import DockerError
from .faultproxy import MODES

# the one packaged scenario directory: mockagent's own (L1) and this adapter (L2) read the same files
SCENARIOS = dsl.SCENARIO_DIR
CLAUDE_HATS = ("planning", "worker", "verify", "review", "reflect", "steer")
# the engine's own job.yaml for an L2 scenario: short ladders, no sleeping out a backoff
JOB = {"iterations": 12, "max_approaches": 3, "on_complete": "exit",
       "route_task_selection": False, "prd_brief": False,
       "infra_retry_backoff_s": [0.0], "infra_retry_backoff_max_s": 0.0}
# What a packaged scenario changes of it: an agent that only fails ends its run by spending the
# iterations (planning and two workers). A third worker without progress would park the run for its
# supervisor, and nobody answers one here.
JOB_OF = {"agent-fail": {"iterations": 3}}
DEFAULT_DEADLINE = 60.0
FAULT_EXIT = 3
DONE = ("completed", "validated", "done", "skipped")


class RouteFault(RuntimeError):
    """The scenario's client could not reach the controller: the route it goes through is faulted."""


def scenario_text(ref: str | Path) -> str:
    """A scenario by path, or by bare name from the one packaged directory (``dsl.resolve``)."""
    return dsl.resolve(str(ref)).read_text()


def last_json(text: str) -> dict:
    return json.loads(text.strip().splitlines()[-1])


@dataclass
class Run:
    scenario: Scenario
    result: dict
    expected: str | None = None

    @property
    def outcome(self) -> str:
        """``timeout`` when the deadline ended it, else the terminal state."""
        return self.result["kind"]

    @property
    def state(self) -> str | None:
        return self.result.get("state")

    def expect(self, *, state: str | None = None) -> Run:
        want = state or self.expected
        assert self.outcome == want, (
            f"{self.scenario.id}: ended {self.outcome!r}, expected {want!r}: {self.result}")
        return self

    def job(self) -> dict:
        """The job as the controller holds it."""
        return self.scenario.get(f"/jobs/{self.scenario.id}")["body"]

    def tasks(self) -> list[dict]:
        """The run's tasks, read through the controller's run service."""
        body = self.scenario.get(f"/runs/{self.scenario.id}/tasks")["body"]
        return body["tasks"] if isinstance(body, dict) else body

    def expect_all_done(self) -> Run:
        tasks = self.tasks()
        assert tasks, f"{self.scenario.id}: the controller returned no tasks"
        open_ = [t.get("id") for t in tasks if t.get("status") not in DONE]
        assert not open_, f"{self.scenario.id}: tasks not done: {open_}"
        return self


@dataclass
class Scenario:
    stack: object
    id: str
    worker: str
    deadline: float = DEFAULT_DEADLINE
    runs: list[Run] = field(default_factory=list)
    _route: dict | None = None
    _opened: bool = False

    @property
    def run_id(self) -> str:
        return self.id

    @property
    def ns(self) -> str:
        return f"ns={self.id}"

    @property
    def repo(self) -> str:
        return f"{self.id}.git"

    # ---- setup and teardown -------------------------------------------------------------
    def open(self) -> Scenario:
        s = self.stack
        s.exec("git", "sh", "-ec",
               f"git init -q --bare --initial-branch=main /srv/repos/{self.repo}; "
               f"t=$(mktemp -d); git clone -q /srv/repos/{self.repo} $t/w 2>/dev/null; "
               f"cd $t/w; echo {self.id} > README; git add README; "
               f"git -c user.name=l2 -c user.email=l2@l2.invalid commit -q -m 'seed {self.id}'; "
               f"git push -q origin HEAD:main; rm -rf $t")
        self._direct("labels", self.worker, "--add", self.ns)
        self._opened = True
        return self

    def close(self) -> None:
        if self._opened:
            self._direct("labels", self.worker, "--remove", self.ns, check=False)
            self._opened = False
        if self._route:
            self.stack.fault_proxy().mode(self.id, "pass")

    def _direct(self, *args: str, check: bool = True, **kw):
        return self.stack.exec("cli", "python", "/app/l2client.py", *args, check=check, **kw)

    # ---- the scenario's own route and its faults ----------------------------------------
    def route(self) -> dict:
        """This scenario's route to the controller (created on first use)."""
        if self._route is None:
            self._route = self.stack.fault_proxy().route(self.id)
        return self._route

    def fault(self, mode: str) -> None:
        """Put ``mode`` (drop, stall, blackhole) on this scenario's route and no other."""
        if mode not in MODES:
            raise ValueError(f"unknown fault {mode!r}")
        self.route()
        self.stack.fault_proxy().mode(self.id, mode)

    def clear_fault(self) -> None:
        if self._route:
            self.stack.fault_proxy().mode(self.id, "pass")

    def _client(self, *args: str, input: str | None = None, timeout: float = 120):
        env = ({"L2_CONTROLLER": f"http://127.0.0.1:{self._route['port']}", "L2_FAULT_ROUTE": "1"}
               if self._route else None)
        r = self.stack.exec("cli", "python", "/app/l2client.py", *args, input=input,
                            timeout=timeout, check=False, env=env)
        if r.returncode == FAULT_EXIT:
            raise RouteFault(f"{self.id}: {last_json(r.stdout).get('error')}")
        if r.returncode != 0:
            raise DockerError(f"l2client {args[0]} failed ({r.returncode}): {r.stderr.strip()[-400:]}")
        return last_json(r.stdout)

    # ---- use ----------------------------------------------------------------------------
    def get(self, path: str) -> dict:
        """GET ``path`` on the controller through this scenario's route."""
        return self._client("get", path)

    def submit(self, scenario: str | Path, *, frontend: str = "pi", deadline: float | None = None,
               prd: str | None = None) -> Run:
        """Submit the job for a mockagent scenario file (a path, or a name in the packaged scenarios) and
        wait for its terminal state, or for the deadline, which sends an abort."""
        deadline = deadline or self.deadline
        text = scenario_text(scenario)
        engine = {"repo": self.stack.repo_url(self.id, self.worker), "scenario": text,
                  "job": {**JOB, **JOB_OF.get(str(scenario), {})}}
        if prd:
            engine["prd"] = prd
        if frontend == "claude":
            engine["job"]["harnesses"] = {h: "claude-code" for h in CLAUDE_HATS}
            engine["env"] = {"RALPHD_CLAUDE_CLI_PATH": "/opt/mockagent/bin/claude"}
        spec = {"job_id": self.id, "run_id": self.id, "labels": [self.ns], "engine": engine}
        t0 = time.monotonic()
        res = self._client("submit", "--deadline", str(deadline), input=json.dumps(spec),
                           timeout=deadline + 90)
        res["wall_s"] = round(time.monotonic() - t0, 3)
        expected = (yaml.safe_load(text).get("expect") or {}).get("state")
        run = Run(self, res, expected)
        self.runs.append(run)
        return run

    # ---- what the scenario can see of itself --------------------------------------------
    def events(self) -> list[dict]:
        return self.get(f"/runs/{self.id}/events")["body"]

    def observed(self) -> dict:
        """Its own labels, repo and records as they stand, read through the controller and the
        git container: the worker its job ran on and the ``ns`` labels that worker holds, the run
        ids its events name, and its repo's commit subjects."""
        job = self.get(f"/jobs/{self.id}")["body"]
        pat = re.compile(rf"s-{re.escape(self.stack.attempt)}-\d+")
        ids = set(pat.findall(json.dumps(self.events())))
        log = self.stack.exec("git", "git", "-C", f"/srv/repos/{self.repo}", "log", "--format=%s",
                              "--all").stdout.split("\n")
        worker = job.get("worker_id")
        held = self.get("/workers")["body"].get("labels", {}).get(worker or self.worker, [])
        return {"worker": worker, "worker_labels": sorted(x for x in held if x.startswith("ns=")),
                "event_run_ids": sorted(ids),
                "repo_ids": sorted({m for line in log for m in pat.findall(line)}),
                "commits": [m for m in log if m]}
