"""The hub's own server over a temp registry, served from a thread of the test's process, with an in-process docker.

`make_hub` (the fixture of `tests/component/hub/conftest.py`) hands a test a `Hub`: seed runs into its registry, call
its DELETE/GET routes, and read the docker argv the CLI's removal sequence sent to `FakeDocker`
(tests/docker_boundary.py). No hub process, no docker process and no `STUB_*` variable is involved.

`hub_ui` (the same conftest) hands a test `ralphctl ui` itself, in process: `ui_factory` parses the `ui` command line
with the CLI's own parser and runs `cmd_ui` in a thread, so the bind guard, the startup line and the server are the
command's own. The factory returns once the server is serving, or once `cmd_ui` ended without serving: it waits on
that event, not on a clock, and a request sent before the first accept waits in the listening socket's backlog.
"""

from __future__ import annotations

import errno
import functools
import json
import sys
import threading
import types
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from ralphd.cli import main as cli_main
from ralphd.cli import ui_server
from tests.docker_boundary import FakeDocker, InProcessCtl, add_job_container, fake_docker_installed
from tests.event_wait import wait_bound

# The hub's own requests to a run's live API: each gives up on the engine after a fixed time.
LIVE_REQUESTS = ("_proxy_json", "_proxy_text", "_other_run_on_port")


def wait_for_the_engine(monkeypatch) -> None:
    """Let the in-process hub wait for a run's engine as long as a test waits for any event.

    The hub gives up on an engine after 5 s of real time and then serves the run as unreachable. An engine
    served from the test's own process writes its run directory before it answers, which on a loaded agent
    takes longer than that, so the hub's answer would depend on the host. How long the hub waits is the
    subject of no test that uses this; a refused connection still answers at once.
    """
    for name in LIVE_REQUESTS:
        monkeypatch.setattr(ui_server, name, functools.partial(getattr(ui_server, name), timeout=wait_bound()))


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
            with urllib.request.urlopen(req, timeout=wait_bound()) as resp:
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
            add_job_container(self.fake, self.registry, run_id)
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
    wait_for_the_engine(monkeypatch)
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




class UiThread:
    """`ralphctl ui --bind <bind> <extra_args>` served from a thread of this process.

    `startup_line` is the line the command printed on start, `port` the port it bound and `base` the loopback URL
    a test talks to (a non-loopback bind still accepts loopback connections). `error` is what ended `cmd_ui`
    before it served (an `OSError` of a lost port race, the `SystemExit` of a refused bind)."""

    def __init__(self, registry: Path, bind: str, extra_args: tuple[str, ...], launches: types.SimpleNamespace):
        self.registry = registry
        self.httpd = None
        self.error: BaseException | None = None
        self.startup_line = ""
        self._serving = threading.Event()
        args = cli_main.build_parser().parse_args(["ui", "--bind", bind, *extra_args])
        self.thread = threading.Thread(target=self._run, args=(args,), daemon=True)
        launches.current = self
        try:
            self.thread.start()
            self._serving.wait()
        finally:
            launches.current = None
        if self.httpd is not None:
            self.port = self.httpd.server_address[1]
            self.base = f"http://127.0.0.1:{self.port}"

    def _run(self, args) -> None:
        try:
            cli_main.cmd_ui(args)
        except BaseException as exc:
            self.error = exc
        finally:
            self._serving.set()

    def _serves(self, httpd) -> None:
        """Called from `cmd_ui`'s own `serve_forever` call: the server is bound and about to accept."""
        self.httpd = httpd
        self._serving.set()

    def _request(self, req: urllib.request.Request) -> tuple[int, dict]:
        try:
            with urllib.request.urlopen(req, timeout=wait_bound()) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def get(self, path: str) -> tuple[int, dict]:
        return self._request(urllib.request.Request(f"{self.base}{path}"))

    def post(self, path: str, body: dict) -> tuple[int, dict]:
        req = urllib.request.Request(f"{self.base}{path}", method="POST", data=json.dumps(body).encode())
        req.add_header("Content-Type", "application/json")
        return self._request(req)

    def delete(self, path: str) -> tuple[int, dict]:
        return self._request(urllib.request.Request(f"{self.base}{path}", method="DELETE"))

    def stop(self) -> None:
        if self.httpd is not None:
            self.httpd.shutdown()
        self.thread.join()


@contextmanager
def ui_factory(monkeypatch, capsys):
    """`hub_ui(registry, bind=..., extra_args=...)`: a started `UiThread` over `registry`. A lost race for the port
    `cmd_ui` probed (EADDRINUSE) is launched again, as a real `ralphctl ui` would be."""
    launches = types.SimpleNamespace(current=None)
    make_server = ui_server.make_server

    def make_and_report(registry, bind, port):
        httpd = make_server(registry, bind, port)
        hub = launches.current
        serve_forever = httpd.serve_forever

        def serve(poll_interval: float = 0.5) -> None:
            hub._serves(httpd)
            serve_forever(poll_interval=0.01)

        httpd.serve_forever = serve
        return httpd

    monkeypatch.setattr(ui_server, "make_server", make_and_report)
    wait_for_the_engine(monkeypatch)
    hubs: list[UiThread] = []

    def make(registry: Path, bind: str = "127.0.0.1", extra_args: tuple[str, ...] = ()) -> UiThread:
        monkeypatch.setenv("RALPHD_REGISTRY", str(registry))
        for _ in range(5):
            hub = UiThread(registry, bind, extra_args, launches)
            hubs.append(hub)
            if not (isinstance(hub.error, OSError) and hub.error.errno == errno.EADDRINUSE):
                break
        if hub.error is not None:
            raise RuntimeError(f"ralphctl ui ended without serving: {hub.error!r}") from hub.error
        captured = capsys.readouterr()
        hub.startup_line = next((line for line in captured.out.splitlines() if "serving hub at" in line), "")
        sys.stdout.write(captured.out)
        sys.stderr.write(captured.err)
        return hub

    yield make
    for hub in hubs:
        hub.stop()
