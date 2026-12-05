"""mockmodel returns a 429, a 5xx, a truncated body and a slow stream on instruction.

One node per fault, each through the engine's own client code: the claude-code harness
wrapper over the Claude CLI that ships in the `claude-agent-sdk` wheel, then the engine's own
fault classifier (`engine/faults.py`) on the error the wrapper ended the stream with. The
fault is instructed over the wire, with the control route (`POST /_mockmodel/fault`). The
429 and the truncated body go over the Anthropic messages shape, the 5xx and the slow stream
over the Bedrock one. The nodes underneath cover the other instruction forms (a request
header, the command line) and the error body each shape uses.
"""

from __future__ import annotations

import json
import subprocess
import sys
import urllib.error
import urllib.request

import pytest

from ralphd.engine import faults
from ralphd.testing.mockmodel.server import MockModel
from tests import mockmodel_clients as mc
from tests.event_wait import scaled

PICK = '"verdict": "verified"'


def _instruct(mm: MockModel, spec: dict) -> None:
    req = urllib.request.Request(mm.url + "/_mockmodel/fault", data=json.dumps(spec).encode(),
                                 method="POST")
    with urllib.request.urlopen(req, timeout=scaled(10)) as resp:
        assert resp.status == 200


def _model_calls(mm: MockModel) -> list[dict]:
    return [r for r in mm.requests if not r["side"] and r["op"] in (
        "stream", "invoke-with-response-stream")]


@pytest.fixture
def mock():
    with MockModel() as mm:
        yield mm


def test_a_429_reaches_the_engine_as_provider_back_pressure(mock, tmp_path):
    _instruct(mock, {"fault": "429", "count": None})
    events, proc = mc.run_claude(tmp_path, mock.url, "anthropic")
    error = mc.end_error(events)
    assert proc.returncode == 1 and "429" in error and mc.reply_text(events) == ""
    assert {r["status"] for r in _model_calls(mock)} == {429}
    assert faults.matched_signature(error)["family"] == "backpressure"
    assert faults.classify_fault(error_text=error, exit_code=1) == "infra"


def test_a_5xx_reaches_the_engine_as_a_gateway_error(mock, tmp_path):
    _instruct(mock, {"fault": "5xx", "count": None, "status": 503})
    events, proc = mc.run_claude(tmp_path, mock.url, "bedrock")
    error = mc.end_error(events)
    assert proc.returncode == 1 and "503" in error and mc.reply_text(events) == ""
    stream_calls = _model_calls(mock)
    assert stream_calls and {r["status"] for r in stream_calls} == {503}
    assert faults.matched_signature(error)["family"] == "http-5xx"
    assert faults.classify_fault(error_text=error, exit_code=1) == "infra"


def test_a_truncated_body_is_cut_mid_stream_and_the_client_retries(mock, tmp_path):
    _instruct(mock, {"fault": "truncated", "count": 1})
    events, proc = mc.run_claude(tmp_path, mock.url, "anthropic")
    calls = _model_calls(mock)
    # the first reply is cut short, the CLI's own retry gets a whole one
    assert [c["delivered"] for c in calls] == [False, True], calls
    assert 0 < calls[0]["frames"] < calls[0]["frames_total"]
    assert calls[1]["frames"] == calls[1]["frames_total"]
    assert proc.returncode == 0 and PICK in mc.reply_text(events)


def test_a_slow_stream_still_completes_and_is_paced(mock, tmp_path):
    _instruct(mock, {"fault": "slow", "count": None, "delay_s": 0.15})
    events, proc = mc.run_claude(tmp_path, mock.url, "bedrock")
    calls = _model_calls(mock)
    assert len(calls) == 1 and calls[0]["delivered"] is True and calls[0]["fault"] == "slow"
    # every frame waited its pause: the reply took at least (frames - 1) pauses
    assert calls[0]["elapsed_s"] >= 0.15 * (calls[0]["frames"] - 1) > 0.5
    assert proc.returncode == 0 and PICK in mc.reply_text(events)


# -- the other ways to instruct a fault, and the shape-native error bodies ----------------


def _post(url: str, path: str, body: dict, headers: dict | None = None):
    req = urllib.request.Request(url + path, data=json.dumps(body).encode(), method="POST",
                                 headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=scaled(20)) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


@pytest.mark.parametrize("path,body,kind,marker", [
    ("/v1/responses", {"input": "hi"}, "rate_limit_error", ("error", "type")),
    ("/v1/messages", {"messages": [{"role": "user", "content": "hi"}]}, "rate_limit_error",
     ("error", "type")),
    ("/model/m.v1/converse", {"messages": []}, "ThrottlingException", None),
])
def test_a_429_carries_each_shapes_own_error_body(mock, path, body, kind, marker):
    status, headers, raw = _post(mock.url, path, body, {"X-Mockmodel-Fault": "429"})
    assert status == 429 and headers["x-should-retry"] == "false"
    if marker:
        assert json.loads(raw)[marker[0]][marker[1]] == kind
    else:
        assert headers["x-amzn-errortype"] == kind
    # the header fault hit one call: the next is served
    assert _post(mock.url, path, body)[0] == 200


def test_an_unknown_fault_is_refused_and_the_queue_runs_in_order(mock):
    status, _, raw = _post(mock.url, "/_mockmodel/fault", {"fault": "meltdown"})
    assert status == 400 and "meltdown" in json.loads(raw)["error"]
    for spec in ({"fault": "5xx", "status": 502}, {"fault": "429"}):
        assert _post(mock.url, "/_mockmodel/fault", spec)[0] == 200
    body = {"messages": [{"role": "user", "content": "hi"}]}
    assert [_post(mock.url, "/v1/messages", body)[0] for _ in range(3)] == [502, 429, 200]
    _post(mock.url, "/_mockmodel/fault", {"fault": "429", "count": None})
    assert _post(mock.url, "/_mockmodel/reset", {})[0] == 200
    assert _post(mock.url, "/v1/messages", body)[0] == 200


def test_the_command_line_queues_a_fault_and_prints_its_address(tmp_path):
    port_file = tmp_path / "port"
    proc = subprocess.Popen(
        [sys.executable, "-m", "ralphd.testing.mockmodel", "serve", "--port-file",
         str(port_file), "--fault", "5xx:1"], stdout=subprocess.PIPE, text=True)
    try:
        line = proc.stdout.readline()
        url = line.split(" on ", 1)[1].strip()
        assert url == f"http://127.0.0.1:{port_file.read_text()}"
        body = {"messages": [{"role": "user", "content": "hi"}]}
        assert [_post(url, "/v1/messages", body)[0] for _ in range(2)] == [503, 200]
    finally:
        proc.terminate()
        assert proc.wait(10) == 0
