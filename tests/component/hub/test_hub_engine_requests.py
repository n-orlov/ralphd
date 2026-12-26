"""The hub asks the engine that a run's endpoint record names, and follows no redirect (PRD A.3).

Each run here has a `host.json` that names a listener which is not the engine.
"""

from __future__ import annotations

import json
import select
import socket
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from ralphd.cli import ui_server
from ralphd.engine.state import DEFAULT_LABEL_PREFIX, write_run_namespace
from tests.endpoint_seed import seed_endpoint
from tests.engine_listener import listening
from tests.event_wait import wait_bound
from tests.hub_inprocess import wait_for_the_engine
from tests.other_engine import seed_own_run

RUN = "hubask1"
TOKEN = "dummy-api-token"
CONTROL = "dummy-control-token"
NAMED = "c" * 64


def _write_run(registry: Path, engine_port: int, decoy_url: str) -> Path:
    """A paused run with tokens, an iteration on disk, a `host.json` naming `decoy_url` and an endpoint record for
    `engine_port`."""
    rdir = registry / "runs" / RUN
    seed_own_run(rdir, RUN)
    (rdir / "status.json").write_text(json.dumps({"runId": RUN, "state": "paused", "schemaVersion": 1}))
    (rdir / "host.json").write_text(json.dumps({"runId": RUN, "apiUrl": decoy_url, "container": "d" * 64}))
    control = registry / "control" / RUN
    control.mkdir(parents=True)
    (control / ".api-token").write_text(TOKEN + "\n")
    (control / ".control-token").write_text(CONTROL + "\n")
    seed_endpoint(registry, RUN, engine_port, container=NAMED)
    return rdir


@pytest.fixture(autouse=True)
def fresh_caches():
    ui_server._drop_run_detail_caches(RUN)
    yield
    ui_server._drop_run_detail_caches(RUN)


@pytest.fixture
def token_reads(monkeypatch):
    """The names of the token files read while the test runs."""
    read: list[str] = []
    real = Path.read_text

    def recording(path, *args, **kwargs):
        if path.name in (".api-token", ".control-token"):
            read.append(path.name)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", recording)
    return read


@pytest.fixture
def run(tmp_path):
    with listening(RUN) as engine, listening(RUN) as decoy:
        _write_run(tmp_path, engine.port, decoy.url)
        yield SimpleNamespace(registry=tmp_path, engine=engine, decoy=decoy)


#: each request of the hub: the call, the method and path it sends, whether it carries the control token
REQUESTS = {
    "_proxy_json, reading": (
        lambda reg: ui_server._proxy_json(reg, RUN, "GET", "/tasks", timeout=wait_bound()), "GET", "/tasks", False),
    "_proxy_json, mutating": (
        lambda reg: ui_server._proxy_json(reg, RUN, "POST", "/steering", body=b"{}", timeout=wait_bound()),
        "POST", "/steering", True),
    "_proxy_text": (
        lambda reg: ui_server._proxy_text(reg, RUN, "/logs", timeout=wait_bound()), "GET", "/logs", False),
    "_other_run_on_port": (
        lambda reg: ui_server._other_run_on_port(reg, RUN, timeout=wait_bound()), "GET", "/status", False),
}


@pytest.mark.parametrize("name", list(REQUESTS))
def test_the_request_goes_to_the_recorded_endpoint_with_the_token(run, token_reads, name):
    call, method, path, mutating = REQUESTS[name]

    call(run.registry)

    assert run.decoy.heard == []
    assert run.engine.heard == [(method, path, f"Bearer {TOKEN}", CONTROL if mutating else None)]
    assert token_reads


@contextmanager
def _bare_listener():
    """A listening socket nothing accepts from: a completed connect stays readable on it."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        yield listener


def _connected(listener: socket.socket, timeout: float = 0) -> bool:
    return bool(select.select([listener], [], [], timeout)[0])


def test_the_run_lists_probe_connects_to_the_recorded_endpoint_alone(tmp_path, token_reads):
    with _bare_listener() as engine, _bare_listener() as decoy:
        _write_run(tmp_path, engine.getsockname()[1], f"http://127.0.0.1:{decoy.getsockname()[1]}")

        assert ui_server._api_reachable(tmp_path, RUN, timeout=wait_bound())

        assert _connected(engine, wait_bound())
        assert not _connected(decoy)
        assert token_reads == []


def _unlink(registry: Path) -> None:
    (registry / "configs" / RUN / "endpoint.json").unlink()


def _garble(registry: Path) -> None:
    (registry / "configs" / RUN / "endpoint.json").write_text("not json")


def _another_container(registry: Path) -> None:
    write_run_namespace(registry / "configs" / RUN, DEFAULT_LABEL_PREFIX, "e" * 64)


REASONS = {"missing": _unlink, "invalid": _garble, "stale": _another_container}


@pytest.fixture
def served(make_hub, monkeypatch):
    """The hub's server over a run whose endpoint record names a port that nothing listens on: an unreachable API."""
    wait_for_the_engine(monkeypatch)
    with listening(RUN) as decoy:
        hub = make_hub()
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            closed = s.getsockname()[1]
        _write_run(hub.registry, closed, decoy.url)
        yield SimpleNamespace(hub=hub, decoy=decoy)


def _post(served, path: str, body: dict) -> tuple[int, dict]:
    req = urllib.request.Request(f"{served.hub.server.base}{path}", data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=wait_bound()) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


@pytest.mark.parametrize("reason", list(REASONS))
def test_without_an_endpoint_the_log_tail_is_the_one_of_an_unreachable_api(served, token_reads, reason):
    path = f"/api/runs/{RUN}/logs?tail=50"
    unreachable = served.hub.server.get(path)
    assert token_reads, "the unreachable API was asked"
    token_reads.clear()
    ui_server._drop_run_detail_caches(RUN)
    REASONS[reason](served.hub.registry)

    code, body = served.hub.server.get(path)

    assert (code, body) == unreachable
    assert code == 200 and body["live"] is False and "OWN line" in json.dumps(body["lines"]), body
    assert token_reads == []
    assert served.decoy.heard == []


#: each route that passes a request on to the engine, with its body
MUTATING_ROUTES = {
    "steer": ("steer", {"message": "go"}),
    "steer now": ("steer", {"message": "go", "now": True}),
    "retry": ("retry", {}),
    "undefer": ("tasks/001/undefer", {}),
    "unpause": ("unpause", {}),
    "rule": ("rule", {"text": "so ruled"}),
    "answer": ("answer", {"text": "yes"}),
}


@pytest.mark.parametrize("reason", list(REASONS))
@pytest.mark.parametrize("route", list(MUTATING_ROUTES))
def test_without_an_endpoint_a_mutating_route_says_why(served, token_reads, route, reason):
    tail, body = MUTATING_ROUTES[route]
    path = f"/api/runs/{RUN}/{tail}"
    code, unreachable = _post(served, path, body)
    assert code == 503, unreachable
    token_reads.clear()
    REASONS[reason](served.hub.registry)

    code, answer = _post(served, path, body)

    assert code == 503, answer
    assert answer.keys() == unreachable.keys()
    assert answer["error"].startswith(unreachable["error"])
    assert f"its endpoint record is {reason}" in answer["error"]
    assert f"ralphctl repair {RUN} --record-address" in answer["error"]
    assert token_reads == []
    assert served.decoy.heard == []


@pytest.mark.parametrize("code", [302, 307])
@pytest.mark.parametrize("name", list(REQUESTS))
def test_a_redirect_is_not_followed(run, name, code):
    with listening(RUN) as second:
        run.engine.redirect = (code, second.url)

        answer = REQUESTS[name][0](run.registry)

        assert run.engine.heard
        assert second.heard == []
    if name.startswith("_proxy_json"):
        assert answer[:2] == (False, code)
    elif name == "_proxy_text":
        assert answer == (False, "")
    else:
        assert answer is False
