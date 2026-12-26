"""Task 006: the hub route `POST /api/runs/<id>/unpause` -- the SAME engine
verb `ralphctl unpause`/`cli/main.py::cmd_unpause` calls, `POST /resume`
(docs/api.md), so there is no second unpause mechanism.

Same shape as `test_retry_proxy_*` in `test_cli_ui.py`: a pure proxy, an
unreachable run collapsing to 503, an unknown run answering 404, and the
engine's own status code otherwise passed straight through (`StubEngineApi`
covers those three -- no genuine pause needed for them). The module's own
subject -- a real, LIVE run actually paused by the operator
(`pausedBy: "operator"`), released by the hub route -- is proven against
production code on both sides: a real `LoopSupervisor`/`create_app` engine
bound to a real TCP port in a thread (no Docker, no `pi` subprocess needed
since the pause is raised directly through `LoopSupervisor.pause()`,
exactly the method the engine's own `operator_input_needed` escalation
edges call) and the hub's own server served in process (`hub_in_process`,
tests/conftest.py) proxying to it. Neither waits on a clock: the
engine's start is an event its server sets when its startup is done, and
the hub's own 5 s give-up on an engine is held at the event wait's bound
(`tests/hub_inprocess.py::wait_for_the_engine`).
"""

from __future__ import annotations

import asyncio
import json
import threading
import urllib.request
from pathlib import Path

import pytest

from ralphd.engine.api import create_app
from ralphd.engine.config import JobConfig
from ralphd.engine.loop import LoopSupervisor
from ralphd.engine.state import RunDir
from tests.component.hub.test_cli_ui import StubEngineApi, _write_dead_run, _write_run_with_api
from tests.endpoint_seed import seed_endpoint
from tests.event_wait import wait_bound


def _start_signalling_server():
    import uvicorn

    class StartSignallingServer(uvicorn.Server):
        """A uvicorn server that sets `started_event` when its startup is done."""

        def __init__(self, config, started_event: threading.Event):
            super().__init__(config)
            self.started_event = started_event

        async def startup(self, sockets=None) -> None:
            await super().startup(sockets=sockets)
            self.started_event.set()

    return StartSignallingServer


class _RealEngine:
    """A real engine (`LoopSupervisor` + `create_app`, production code on
    both sides) bound to a real `127.0.0.1` TCP port in a background
    thread -- so the hub's proxy (`urllib` against a real socket, exactly
    what a real run's `host.json` `apiUrl` points at) can reach it, with no
    Docker and no `pi` subprocess needed for a test that is only about the
    pause/resume seam itself."""

    def __init__(self, tmp_path: Path, run_id: str):
        self.run_id = run_id
        self.run = RunDir(root=tmp_path / "engine-run")
        self.cfg = JobConfig(run_id=run_id, max_approaches=3,
                             infra_retry_backoff_s=[0.0],
                             infra_retry_backoff_max_s=0.0)
        self.loop = LoopSupervisor(self.cfg, self.run, tmp_path / "engine-ws")
        app = create_app(self.cfg, self.run, self.loop)
        import socket

        import uvicorn

        # Bind port 0 here and hand the listening socket to uvicorn, so the
        # port is the one the kernel gave this socket and nothing else can
        # have taken it in between.
        self._sock = socket.socket()
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(128)
        self.port = self._sock.getsockname()[1]
        self._started = threading.Event()
        self.server = _start_signalling_server()(
            uvicorn.Config(app, host="127.0.0.1", port=self.port,
                           log_level="warning"), self._started)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        # Set by the server once its startup is done, or by `_serve` if it
        # ended first (its error then surfaces as `started` being False).
        self._started.wait()
        assert self.server.started, "the in-thread engine API never started"

    def _serve(self) -> None:
        try:
            asyncio.run(self.server.serve(sockets=[self._sock]))
        finally:
            self._started.set()

    def status(self) -> dict:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}/status", timeout=wait_bound()) as resp:
            return json.loads(resp.read())

    def stop(self) -> None:
        self.server.should_exit = True
        self._thread.join()
        self._sock.close()


def test_unpause_proxy_releases_a_real_operator_pause(tmp_path, hub_in_process):
    """The genuine article: a real run's engine holds `state: "paused"` with
    `pausedBy: "operator"` on `status.json` (`LoopSupervisor.pause`, the
    method `POST /pause` calls -- `paused` is the operator's alone).
    The hub's `POST /api/runs/<id>/unpause` -- never a second, hub-owned
    unpause mechanism -- reaches the SAME `POST /resume` route
    `ralphctl unpause` calls, and the pause is released on the real engine's
    own `/status`, not merely echoed back by the hub."""
    run_id = "hub-unpause-live"
    engine = _RealEngine(tmp_path, run_id)
    try:
        engine.loop.pause("back after lunch")
        paused = engine.status()
        assert paused["state"] == "paused"
        assert paused["pausedBy"] == "operator"
        assert paused["pauseNote"] == "back after lunch"

        registry = tmp_path / "registry"
        run_dir = registry / "runs" / run_id
        run_dir.mkdir(parents=True)
        (run_dir / "status.json").write_text(json.dumps(paused))
        (run_dir / "tasks.json").write_text(json.dumps({"tasks": []}))
        (run_dir / "host.json").write_text(json.dumps({
            "runId": run_id, "port": engine.port,
            "apiUrl": f"http://127.0.0.1:{engine.port}"}))
        seed_endpoint(registry, run_id, engine.port)

        server = hub_in_process(registry)
        code, body = server.post(f"/api/runs/{run_id}/unpause", {})
        assert code == 200, (code, body)
        assert body == {"resumed": True}

        released = engine.status()
        assert released["state"] == "running"
        assert released.get("pauseReason") is None
        assert released.get("pausedBy") is None
    finally:
        engine.stop()


@pytest.mark.parametrize("hub", ["hub_in_process", "hub_ui"])
def test_an_in_process_hub_waits_for_a_runs_engine_as_long_as_a_test_waits_for_an_event(
        tmp_path, request, monkeypatch, hub):
    """The hub gives up on an engine after a fixed 5 s, less than a loaded agent can need to write the run
    directory of an engine in the test's process: each of its live requests gets the event wait's bound."""
    registry = tmp_path / "registry"
    engine = StubEngineApi()
    engine.prd_body = "the PRD"
    bounds: dict[str, float] = {}
    urlopen = urllib.request.urlopen

    def recorded(req, *args, timeout=None, **kw):
        if isinstance(req, urllib.request.Request) and f":{engine.port}/" in req.full_url:
            bounds[f"{req.get_method()} {req.selector}"] = timeout
        return urlopen(req, *args, timeout=timeout, **kw)

    try:
        _write_run_with_api(registry, "run-slow", engine, state="paused")
        server = request.getfixturevalue(hub)(registry)
        monkeypatch.setattr(urllib.request, "urlopen", recorded)
        assert server.post("/api/runs/run-slow/unpause", {}) == (200, {"resumed": True})
        code, _body = server.get("/api/runs/run-slow/prd")
        assert code == 200
        assert bounds == dict.fromkeys(("POST /resume", "GET /prd", "GET /status"), wait_bound())
    finally:
        engine.close()


def test_unpause_proxy_posts_to_the_runs_resume_and_forwards_the_token(
        tmp_path, hub_in_process):
    """Never a second unpause mechanism: the proxy's target is literally
    `/resume` -- the same route `ralphctl unpause` hits -- and the run's
    `.api-token` is forwarded exactly like every other proxied route."""
    registry = tmp_path / "registry"
    engine = StubEngineApi()
    try:
        _write_run_with_api(registry, "run-unpause-tok", engine, token="hub-token",
                            state="paused")
        server = hub_in_process(registry)
        code, body = server.post("/api/runs/run-unpause-tok/unpause", {})
        assert code == 200, (code, body)
        assert body == {"resumed": True}
        posts = [(m, p, t) for m, p, t in engine.requests if m == "POST"]
        assert [(m, p) for m, p, _t in posts] == [("POST", "/resume")], engine.requests
        assert posts[0][2] == "Bearer hub-token"
    finally:
        engine.close()


def test_unpause_proxy_passes_the_engines_status_code_through(tmp_path, hub_in_process):
    """The engine's own status code is passed through unedited -- the hub
    never special-cases `/resume`'s answer the way it never special-cases
    `/retry`'s."""
    registry = tmp_path / "registry"
    engine = StubEngineApi(resume_status=500,
                           resume_body={"detail": "engine-side failure"})
    try:
        _write_run_with_api(registry, "run-unpause-500", engine, state="paused")
        server = hub_in_process(registry)
        code, body = server.post("/api/runs/run-unpause-500/unpause", {})
        assert code == 500, (code, body)
        assert "engine-side failure" in json.dumps(body)
    finally:
        engine.close()


def test_unpause_proxy_returns_503_for_an_unreachable_run(tmp_path, hub_in_process):
    registry = tmp_path / "registry"
    _write_dead_run(registry, "gone", state="paused")  # no host.json at all
    server = hub_in_process(registry)
    code, body = server.post("/api/runs/gone/unpause", {})
    assert code == 503, (code, body)
    assert "unreachable" in body["error"]


def test_unpause_proxy_unknown_run_404(tmp_path, hub_in_process):
    registry = tmp_path / "registry"
    server = hub_in_process(registry)
    code, body = server.post("/api/runs/nope/unpause", {})
    assert code == 404
    assert "not found" in body["error"]


def test_unpause_of_an_awaiting_input_run_is_refused_naming_answer(tmp_path, hub_in_process):
    """v0.36 A.3: the hub never reaches the engine's `/resume` for a run that
    is not `paused` -- an `awaiting_input` run is answered."""
    registry = tmp_path / "registry"
    engine = StubEngineApi()
    try:
        _write_run_with_api(registry, "run-ai", engine, state="awaiting_input",
                            inputQuestion={"kind": "findings"})
        server = hub_in_process(registry)
        code, body = server.post("/api/runs/run-ai/unpause", {})
        assert code == 409, (code, body)
        assert "ralphctl answer run-ai" in json.dumps(body)
        assert not [r for r in engine.requests if r[0] == "POST"]
    finally:
        engine.close()


def test_unpause_of_an_exhausted_run_is_refused_naming_resume_budget(tmp_path, hub_in_process):
    registry = tmp_path / "registry"
    _write_dead_run(registry, "run-ex", state="exhausted",
                    exhaustedBudget="iterations")
    server = hub_in_process(registry)
    code, body = server.post("/api/runs/run-ex/unpause", {})
    assert code == 409, (code, body)
    assert "ralphctl resume run-ex --iterations" in json.dumps(body)
