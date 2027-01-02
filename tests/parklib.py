"""One run driven to its parks in this process: the real loop with scripted hats,
the engine's real API on a loopback port, and the real `ralphctl` against both.

The engine waits at a park by calling the next supervisor the test gave it, which
looks at the run and answers through `ralphctl`. Nothing sleeps.
"""

from __future__ import annotations

import asyncio
import json
import re
import shlex
import threading
from collections.abc import Callable
from pathlib import Path

import uvicorn

from ralphd.cli import callbacks_reader
from ralphd.cli.callbacks_store import Run
from ralphd.engine.api import create_app
from ralphd.engine.runner import IterationResult
from tests.component.cli.test_cli_docker import Ctl
from tests.component.cli.test_cli_resume import _seed_run
from tests.conftest import ScriptedRunner, attach_runner, make_supervisor
from tests.endpoint_seed import seed_endpoint
from tests.event_wait import scaled

FAKE_NOW = 1_800_000_000.0


class LeftParked(BaseException):
    """The run parked once more than the test has supervisors for. No `Exception`:
    the engine would turn one into a failed run."""


def ok(payload: dict) -> IterationResult:
    result = IterationResult(exit_code=0)
    result.final_text = json.dumps(payload)
    result.duration_s = 1.0
    result.usage = {"input": 1, "output": 1, "totalTokens": 2}
    return result


def reply(**payload):
    return lambda sup, prompt="": ok(payload)


def task(tid: str, status: str = "pending", *behind: str, **over) -> dict:
    return {"id": tid, "title": f"task {tid}", "status": status,
            "successCriteria": f"task {tid} works", "dependsOn": list(behind),
            **over}


def completing_worker(sup, prompt=""):
    """Completes the task it was given; a pass without one does nothing."""
    claimed = [t["id"] for t in sup.run.read_tasks()["tasks"]
               if t.get("status") == "in-progress"]
    if not claimed:
        return ok({"verdict": "no_verdict"})
    return ok({"verdict": "complete", "task_id": claimed[0]})


class ParkedRun:
    """A resumed run over `tasks`, whose hats follow `script` (one list of steps
    for each phase). `dead_end` and every other setting keep their defaults
    unless `cfg` names them."""

    def __init__(self, tmp_path: Path, monkeypatch, capsys, tasks: list[dict],
                 script: dict | None = None, *, run_id: str = "parked-run",
                 iterations_used: int = 1, **cfg):
        from ralphd.engine import loop as loop_mod

        self.id = run_id
        self.ctl = Ctl(tmp_path, capsys)
        self.root, config = _seed_run(self.ctl, run_id)
        (self.root / "status.json").unlink()
        monkeypatch.setattr(loop_mod, "CONFIG_DIR", config)
        self.cfg = {
            "cfg_defaults": False, "vigilant": False, "on_complete": "exit",
            "iterations": 30, "route_task_selection": False, "prd_brief": False,
            "infra_retry_backoff_s": [0.0], "infra_retry_backoff_max_s": 0.0,
            "infra_outage_budget_s": 0.0, **cfg}
        self.hats = ScriptedRunner({
            "worker": [completing_worker],
            "review": [reply(verdict="verified")], **(script or {})})
        self.parks: list[dict] = []
        self.sup = self._engine(tasks, iterations_used)

    def _engine(self, tasks, iterations_used):
        sup = make_supervisor(
            self.root.parent.parent, run_id=self.id, run_root=self.root,
            workspace="workspace", prd=True, tasks=tasks, approach=1,
            iterations_used=iterations_used, **self.cfg)
        sup._now_epoch = lambda: FAKE_NOW
        self.hats.sup = sup
        attach_runner(sup, self.hats)
        return sup

    def restart(self) -> None:
        """A new engine process over the same run directory."""
        self.sup = self._engine(None, self.sup.iterations_used)

    def drive(self, *supervisors: Callable[[dict], None]) -> str | None:
        """Run the job. At its n-th park the n-th supervisor gets the run's
        status and answers. Returns the state the run ended in, or None when it
        is parked with no supervisor left."""
        waiting = list(supervisors)
        sup = self.sup

        def park() -> None:
            self.parks.append(sup.run.read_status())
            if not waiting:
                raise LeftParked
            waiting.pop(0)(self.parks[-1])
            assert sup._pause.is_set(), "the supervisor did not release the park"

        async def boundary_park() -> float:
            park()
            return 0.0

        async def resumed_park(timeout_s: float) -> bool:
            park()
            return True

        sup._park_until_resumed = boundary_park
        sup._wait_pause_event = resumed_park
        server = uvicorn.Server(uvicorn.Config(
            create_app(sup.cfg, sup.run, sup), host="127.0.0.1", port=0,
            log_level="error"))
        listening = threading.Event()
        startup = server.startup

        async def started(sockets=None):
            await startup(sockets=sockets)
            listening.set()

        server.startup = started
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        try:
            assert listening.wait(scaled(10)), "the API never listened"
            port = server.servers[0].sockets[0].getsockname()[1]
            self._point_ralphctl_at(port)
            return asyncio.run(asyncio.wait_for(sup._run_job_core(), scaled(15)))
        except LeftParked:
            return None
        finally:
            server.should_exit = True
            thread.join(scaled(10))

    def _point_ralphctl_at(self, port: int) -> None:
        host = self.root / "host.json"
        host.write_text(json.dumps({
            **json.loads(host.read_text()), "port": port,
            "apiUrl": f"http://127.0.0.1:{port}"}))
        seed_endpoint(self.ctl.registry, self.id, port)

    def cli(self, *argv: str) -> str:
        done = self.ctl.run(*argv)
        assert done.returncode == 0, (argv, done.stdout, done.stderr)
        return done.stdout

    def run_printed(self, command: str, **blanks: str) -> str:
        """Run a command a question printed, its `<blank>`s filled in."""
        for blank, value in blanks.items():
            command = command.replace(f"<{blank.replace('_', ' ')}>", value)
        assert not re.search(r"<[a-z ]+>", command), command
        program, *argv = shlex.split(command)
        assert program == "ralphctl"
        return self.cli(*argv)

    def events(self, *types: str) -> list[dict]:
        lines = (self.root / "events.jsonl").read_text().splitlines()
        return [e for e in map(json.loads, lines)
                if not types or e["type"] in types]

    def wakes(self) -> list[tuple]:
        """What a callback registered from the start has been told."""
        reading = callbacks_reader.read_run(
            Run.at(self.ctl.registry, self.id), callbacks_reader.Position(),
            launches=[{"id": "launch-1", "offset": 0}])
        return [(w.type, w.reason) for w in reading.events]

    def statuses(self) -> dict[str, str]:
        return {t["id"]: t["status"]
                for t in self.sup.run.read_tasks().get("tasks") or []}


def commands_of(question: dict) -> list[str]:
    return [c["command"] for c in question["commands"]]
