"""PRD v0.44 requirement E, and D's header: the engine checks
`X-Ralphd-Correlation-Id` and `X-Ralphd-Principal` after the tokens, repeats a
valid id, stamps it on the events the request's own handler writes and on no
other, and writes one `api.request` per correlated mutating request.

Every request goes through the real app over httpx's ASGI transport, and every
claim about events is read from the run's `events.jsonl`.
"""

from __future__ import annotations

import asyncio
import re
import tempfile
from pathlib import Path

import httpx
import pytest

from ralphd.engine import config, state
from ralphd.engine.api import classify_method, create_app
from ralphd.engine.runner import IterationResult
from tests.component.engine.test_route_inventory import app_routes
from tests.conftest import attach_runner, make_supervisor
from tests.event_wait import scaled

CID_HEADER = "X-Ralphd-Correlation-Id"
PRINCIPAL_HEADER = "X-Ralphd-Principal"
API_TOKEN = "api-secret-for-tests"
CONTROL_TOKEN = "control-secret-for-tests"
CID = "req.A-1:b_2"
BEARER = {"Authorization": f"Bearer {API_TOKEN}"}
TOKENS = {**BEARER, "X-Ralphd-Control-Token": CONTROL_TOKEN}
UNDEFER = "/tasks/{task_id}/undefer"


@pytest.fixture(autouse=True)
def _overlay(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "OVERLAY_DIR", tmp_path / "overlay")


def _supervisor(root: Path, **cfg):
    return make_supervisor(
        root / "run", cfg_defaults=False, iterations=5, prd=True,
        status={"state": "running"}, api_token=API_TOKEN,
        control_token=CONTROL_TOKEN, infra_retry_backoff_s=[0.0],
        infra_retry_backoff_max_s=0.0, **cfg)


def _app(sup):
    return create_app(sup.cfg, sup.run, sup)


def _client(app, **transport) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, **transport),
        base_url="http://engine")


def _routes() -> list[tuple[str, str]]:
    with tempfile.TemporaryDirectory() as tmp:
        return app_routes(_app(_supervisor(Path(tmp))))


ROUTES = _routes()


def _concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", lambda m: "1" if m[0] == "{n}" else "planted",
                  path)


def _events(sup, after: int = 0) -> list[dict]:
    return [e for e in state.read_events(sup.run.root) if e["id"] > after]


def _last_id(sup) -> int:
    return max((e["id"] for e in _events(sup)), default=0)


def _files(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


async def _response_headers(app, path: str, headers: dict) -> tuple[int, dict]:
    """A GET's status and headers, with the client gone as soon as they
    arrive: the event stream never ends by itself."""
    started: asyncio.Future = asyncio.get_running_loop().create_future()
    asked = False

    async def receive():
        nonlocal asked
        if asked:
            await asyncio.Event().wait()
        asked = True
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            started.set_result(message)

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "GET", "scheme": "http", "path": path,
        "raw_path": path.encode(), "query_string": b"", "root_path": "",
        "headers": [(k.lower().encode(), v.encode())
                    for k, v in headers.items()],
        "client": ("127.0.0.1", 1), "server": ("engine", 80)}
    task = asyncio.ensure_future(app(scope, receive, send))
    try:
        start = await asyncio.wait_for(asyncio.shield(started), scaled(5))
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    return start["status"], {k.decode(): v.decode()
                             for k, v in start["headers"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("method,path", ROUTES)
async def test_every_route_repeats_a_valid_correlation_id(tmp_path, method,
                                                          path):
    app = _app(_supervisor(tmp_path))
    url = _concrete(path)
    refused = [{"Authorization": "Bearer wrong"}]
    if classify_method(method) == "mutating":
        refused.append({**BEARER, "X-Ralphd-Control-Token": "wrong"})
    async with _client(app) as client:
        if path == "/events":
            status, headers = await _response_headers(
                app, url, {**TOKENS, CID_HEADER: CID})
            assert status == 200
        else:
            response = await client.request(
                method, url, headers={**TOKENS, CID_HEADER: CID})
            status, headers = response.status_code, response.headers
        assert status not in (400, 401)
        assert headers[CID_HEADER.lower()] == CID
        for tokens in refused:
            response = await client.request(
                method, url, headers={**tokens, CID_HEADER: CID})
            # `/healthz` asks for no token.
            assert response.status_code == (200 if path == "/healthz" else 401)
            assert response.headers[CID_HEADER] == CID


# Bodies with which a route would have an effect if it were reached.
_EFFECTS: dict[tuple[str, str], dict] = {
    ("PATCH", "/config/budget"): {"json": {"iterations": "+1"}},
    ("PUT", "/config/prompts/{name}"): {"content": b"planted prompt"},
    ("PUT", "/config/creds/{name}"): {"content": b"KEY=value\n"},
    ("POST", "/steering"): {"json": {"message": "planted"}},
    ("POST", "/interrupt"): {"json": {"message": "planted"}},
    ("POST", "/rule"): {"json": {"text": "planted"}},
    ("POST", "/abort"): {"json": {"reason": "planted"}},
}

BAD_IDS = [b"", b"a b", b"a/b", b"a,b", b"x" * 129, "café".encode()]
BAD_PRINCIPALS = [b"", b" lead", b"trail ", b"tab\there", b"x" * 129,
                  "café".encode()]


@pytest.mark.asyncio
@pytest.mark.parametrize("method,path", ROUTES)
async def test_a_bad_header_is_refused_with_no_effect_and_no_event(
        tmp_path, method, path):
    sup = _supervisor(tmp_path)
    before = _files(tmp_path)
    mutating = classify_method(method) == "mutating"
    kwargs = _EFFECTS.get((method, path), {})
    bad = [({CID_HEADER: value}, None) for value in BAD_IDS]
    if mutating:
        bad += [({PRINCIPAL_HEADER: value}, None) for value in BAD_PRINCIPALS]
        bad += [({CID_HEADER: CID, PRINCIPAL_HEADER: value}, CID)
                for value in BAD_PRINCIPALS]
    async with _client(_app(sup)) as client:
        for extra, echoed in bad:
            response = await client.request(
                method, _concrete(path), headers={**TOKENS, **extra}, **kwargs)
            assert response.status_code == 400, extra
            assert response.headers.get(CID_HEADER) == echoed, extra
        assert _files(tmp_path) == before
        assert sup._pause.is_set()


@pytest.mark.asyncio
async def test_tokens_are_checked_before_the_headers(tmp_path):
    sup = _supervisor(tmp_path)
    mark = _last_id(sup)
    bad = {CID_HEADER: "a b", PRINCIPAL_HEADER: ""}
    async with _client(_app(sup)) as client:
        for tokens in ({}, BEARER):
            response = await client.post(
                "/steering", json={"message": "x"}, headers={**tokens, **bad})
            assert response.status_code == 401
            assert CID_HEADER not in response.headers
    assert _events(sup, mark) == []


@pytest.mark.asyncio
async def test_a_read_ignores_the_principal_header(tmp_path):
    async with _client(_app(_supervisor(tmp_path))) as client:
        response = await client.get(
            "/status", headers={**TOKENS, PRINCIPAL_HEADER: ""})
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_the_longest_valid_values_are_accepted(tmp_path):
    sup = _supervisor(tmp_path)
    cid, principal = "c" * 128, "Ex Ample <ex@example.invalid>".ljust(128, "~")
    async with _client(_app(sup)) as client:
        response = await client.post(
            "/steering", json={"message": "x"},
            headers={**TOKENS, CID_HEADER: cid, PRINCIPAL_HEADER: principal})
    assert response.status_code == 202
    assert response.headers[CID_HEADER] == cid
    assert _events(sup)[-1]["principal"] == principal


# -- the same calls with and without the header ----------------------------

async def _steer_abort_refused_get(root: Path, correlation: dict):
    """A steer, a refused request, a `GET`, and an abort of a running loop;
    the events each one wrote, and the events the loop wrote after the
    abort's request."""
    sup = _supervisor(root)
    entered, release = asyncio.Event(), asyncio.Event()

    class _Held:
        def interrupt(self) -> bool:
            release.set()
            return True

        async def run(self, prompt, transcript, **kw):
            entered.set()
            await release.wait()
            return IterationResult(exit_code=0, interrupted=True)

    attach_runner(sup, _Held())
    job = asyncio.ensure_future(sup.run_job())
    await asyncio.wait_for(entered.wait(), scaled(5))
    headers = {**TOKENS, **correlation}
    written = {}
    async with _client(_app(sup)) as client:
        for name, method, url, body, status in (
                ("steer", "POST", "/steering", {"message": "x"}, 202),
                ("refused", "POST", "/tasks/absent/undefer", None, 404),
                ("get", "GET", "/status", None, 200),
                ("abort", "POST", "/abort", {"reason": "test"}, 200)):
            mark = _last_id(sup)
            response = await client.request(method, url, json=body,
                                            headers=headers)
            assert response.status_code == status, name
            assert response.headers.get(CID_HEADER) == correlation.get(
                CID_HEADER), name
            written[name] = _events(sup, mark)
    mark = _last_id(sup)
    release.set()
    await asyncio.wait_for(job, scaled(10))
    return written, _events(sup, mark)


def _types(events: list[dict]) -> list[str]:
    return [e["type"] for e in events]


@pytest.mark.asyncio
async def test_a_request_is_traced_to_the_events_of_its_own_handler(tmp_path):
    written, later = await _steer_abort_refused_get(tmp_path, {CID_HEADER: CID})

    assert _types(written["steer"]) == ["steering.received", "api.request"]
    assert _types(written["refused"]) == ["api.request"]
    assert written["get"] == []
    assert _types(written["abort"])[-1] == "api.request"
    for events in written.values():
        assert all(e["correlationId"] == CID for e in events), events

    assert "state" in _types(later)
    assert [e for e in later if "correlationId" in e] == []


@pytest.mark.asyncio
async def test_without_the_header_the_events_are_todays(tmp_path):
    written, later = await _steer_abort_refused_get(tmp_path, {})

    assert _types(written["steer"]) == ["steering.received"]
    assert written["refused"] == [] and written["get"] == []
    assert _types(written["abort"]) == ["log"]
    every = [e for events in written.values() for e in events] + later
    assert [e for e in every
            if "correlationId" in e or e["type"] == "api.request"] == []


@pytest.mark.asyncio
async def test_concurrent_requests_each_keep_their_own_id(tmp_path):
    sup = _supervisor(tmp_path)
    mark = _last_id(sup)
    inside = {name: asyncio.Event() for name in ("worker", "review")}
    release = asyncio.Event()

    def held_body(name):
        async def body():
            # Pulled only once the handler is reading the request's body.
            inside[name].set()
            await release.wait()
            yield b"planted prompt"
        return body()

    async with _client(_app(sup)) as client:
        held = [asyncio.ensure_future(client.put(
            f"/config/prompts/{name}", content=held_body(name),
            headers={**TOKENS, CID_HEADER: f"cid-{name}"}))
            for name in inside]
        await asyncio.wait_for(
            asyncio.gather(*(e.wait() for e in inside.values())), scaled(5))
        # Neither another request nor the engine itself takes their ids.
        other = await client.post("/steering", json={"message": "x"},
                                  headers=TOKENS)
        sup.run.emit("log", message="from the loop")
        release.set()
        responses = await asyncio.wait_for(asyncio.gather(*held), scaled(5))
    assert [r.status_code for r in [other, *responses]] == [202, 204, 204]

    events = _events(sup, mark)
    assert [e["type"] for e in events if "correlationId" not in e] == [
        "steering.received", "log"]
    for name in inside:
        own = [e for e in events if e.get("correlationId") == f"cid-{name}"]
        assert _types(own) == ["log", "api.request"]
        assert own[0]["message"] == f"prompt overridden via API: {name}"
        assert own[1]["route"] == "/config/prompts/{name}"


@pytest.mark.asyncio
async def test_work_a_handler_leaves_for_later_has_no_id(tmp_path, monkeypatch):
    sup = _supervisor(tmp_path)
    answered = asyncio.Event()
    tasks = []

    async def later():
        await answered.wait()
        sup.run.emit("log", message="later")

    monkeypatch.setattr(
        sup, "pause", lambda note: tasks.append(asyncio.ensure_future(later())))
    async with _client(_app(sup)) as client:
        await client.post("/pause", headers={**TOKENS, CID_HEADER: CID})
    answered.set()
    await asyncio.wait_for(tasks[0], scaled(5))
    event = _events(sup)[-1]
    assert event["message"] == "later" and "correlationId" not in event


# -- api.request -------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("principal", [None, "Ex Ample"])
@pytest.mark.parametrize("method,route,url,kwargs,status", [
    ("POST", UNDEFER, "/tasks/private-name/undefer", {}, 404),
    ("POST", "/steering", "/steering", {"json": {"message": ""}}, 422),
    ("POST", "/steering", "/steering", {"json": ["not an object"]}, 422),
    ("POST", "/answer", "/answer", {}, 409),
    ("PUT", "/config/llm", "/config/llm", {"json": {}}, 422),
    ("POST", "/pause", "/pause", {}, 200),
])
async def test_a_correlated_mutating_request_writes_one_api_request(
        tmp_path, method, route, url, kwargs, status, principal):
    sup = _supervisor(tmp_path)
    headers = {**TOKENS, CID_HEADER: CID}
    if principal:
        headers[PRINCIPAL_HEADER] = principal
    async with _client(_app(sup)) as client:
        response = await client.request(method, url, headers=headers, **kwargs)
    assert response.status_code == status
    [event] = [e for e in _events(sup) if e["type"] == "api.request"]
    del event["id"], event["ts"]
    assert event == {
        "type": "api.request", "method": method, "route": route,
        "status": status, "correlationId": CID,
        **({"principal": principal} if principal else {})}


@pytest.mark.asyncio
async def test_a_handler_that_raises_is_answered_and_recorded(tmp_path,
                                                             monkeypatch):
    sup = _supervisor(tmp_path)

    def broken(note):
        raise OSError("planted")

    monkeypatch.setattr(sup, "pause", broken)
    mark = _last_id(sup)
    async with _client(_app(sup), raise_app_exceptions=False) as client:
        response = await client.post(
            "/pause", headers={**TOKENS, CID_HEADER: CID})
    assert response.status_code == 500
    assert response.headers[CID_HEADER] == CID
    [event] = _events(sup, mark)
    assert (event["type"], event["status"], event["correlationId"]) == (
        "api.request", 500, CID)


@pytest.mark.asyncio
async def test_a_get_and_a_refused_token_write_nothing(tmp_path):
    sup = _supervisor(tmp_path)
    mark = _last_id(sup)
    correlated = {CID_HEADER: CID, PRINCIPAL_HEADER: "Ex Ample"}
    async with _client(_app(sup)) as client:
        assert (await client.get(
            "/status", headers={**TOKENS, **correlated})).status_code == 200
        for tokens in ({}, {"Authorization": "Bearer wrong"}, BEARER,
                       {**BEARER, "X-Ralphd-Control-Token": "wrong"}):
            response = await client.post(
                "/steering", json={"message": "x"},
                headers={**tokens, **correlated})
            assert response.status_code == 401
    assert _events(sup, mark) == []
