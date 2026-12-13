"""The hub's own server over a temp registry, served from a thread of the test's process, with an in-process docker.

`make_hub` (the fixture of `tests/component/hub/conftest.py`) hands a test a `Hub`: seed runs into its registry, call
its DELETE/GET routes, and read the docker argv the CLI's removal sequence sent to `FakeDocker`
(tests/docker_boundary.py). No hub process, no docker process and no `STUB_*` variable is involved.
"""

from __future__ import annotations

import json
import threading
import types
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from ralphd.cli import main as cli_main
from ralphd.cli import ui_server
from tests.docker_boundary import FakeDocker, InProcessCtl, fake_docker_installed


def seed_run(registry: Path, run_id: str, state: str | None = "succeeded",
          status: str | None = None) -> Path:
    """A run dir + config dir on disk, as `start` would have left them."""
    rdir = registry / "runs" / run_id
    rdir.mkdir(parents=True)
    (rdir / "iterations").mkdir()
    if status is not None:
        (rdir / "status.json").write_text(status)
    elif state is not None:
        (rdir / "status.json").write_text(
            json.dumps({"runId": run_id, "state": state, "schemaVersion": 1}))
    (rdir / "tasks.json").write_text(json.dumps({"tasks": []}))
    cdir = registry / "configs" / run_id
    cdir.mkdir(parents=True)
    (cdir / "job.yaml").write_text("iterations: 3\n")
    return rdir


class _Server:
    """The hub's own server, served from a thread of this process."""

    def __init__(self, registry: Path):
        self.httpd = ui_server.make_server(registry, "127.0.0.1", 0)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()

    def _call(self, method: str, path: str) -> tuple[int, dict]:
        req = urllib.request.Request(f"{self.base}{path}", method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def get(self, path: str) -> tuple[int, dict]:
        return self._call("GET", path)

    def delete(self, path: str) -> tuple[int, dict]:
        return self._call("DELETE", path)

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=10)


class Hub:
    """The hub's server over a temp registry and a `FakeDocker`."""

    def __init__(self, ctl: InProcessCtl, fake: FakeDocker, *, container: bool,
                 siblings: tuple[str, ...]):
        self.ctl, self.fake = ctl, fake
        self.registry = ctl.registry
        (self.registry / "runs").mkdir(parents=True, exist_ok=True)
        fake.listed = list(siblings)
        self._container = container
        self.server = _Server(self.registry)

    def seed(self, run_id: str, **kw) -> Path:
        if self._container:
            self.fake.records.add(f"ralphd-{run_id}")
        return seed_run(self.registry, run_id, **kw)

    def delete(self, run_id: str) -> tuple[int, dict]:
        return self.server.delete(f"/api/runs/{run_id}")

    def recorded(self) -> list[list[str]]:
        return [list(a) for a in self.fake.calls]

    def run_dir(self, run_id: str) -> Path:
        return self.registry / "runs" / run_id

    def config_dir(self, run_id: str) -> Path:
        return self.registry / "configs" / run_id

    def run_ids(self) -> list[str]:
        _, body = self.server.get("/api/runs")
        return [r["runId"] for r in body["runs"]]


@contextmanager
def hub_factory(tmp_path, monkeypatch, capsys):
    """`hub(container=..., siblings=...)`: a hub whose docker is an in-process fake that knows a
    job container record for every seeded run (when `container`) and lists `siblings` for a reap."""
    servers = []
    with fake_docker_installed(monkeypatch, tmp_path) as fake:
        ctl = InProcessCtl(tmp_path, capsys, fake)
        monkeypatch.setenv("RALPHD_REGISTRY", str(ctl.registry))
        # the teardown waits a second for the engine to shut down: no real wait in a test
        monkeypatch.setattr(cli_main, "time", types.SimpleNamespace(
            **{**vars(cli_main.time), "sleep": lambda seconds: None}))

        def make(*, container: bool = False, siblings: tuple[str, ...] = ()) -> Hub:
            made = Hub(ctl, fake, container=container, siblings=siblings)
            servers.append(made.server)
            return made

        yield make
        for server in servers:
            server.close()


