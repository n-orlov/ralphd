"""mockmodel serves the OpenAI responses, Anthropic messages and Bedrock shapes.

Every shape is answered from a file in the shared scenario directory (hat-router.yaml: the
router picks task 002, not the deterministic pick 001). One node per shape drives the
engine's own client code, the harness wrapper `engine/runner.py` spawns for that provider,
against a live mockmodel, and checks that the reply the engine's own router validator accepts
is the scenario's:

- responses: `ralphd.harness.codex` over the codex CLI (the `codex` executable on PATH),
- anthropic: `ralphd.harness.claude_code` over the Claude CLI in the `claude-agent-sdk` wheel,
- bedrock: the same wrapper with that CLI set to Bedrock (`invoke-with-response-stream`).

The wire nodes underneath read each shape without a client library, so a lane that has no
codex CLI still checks the responses stream event by event.
"""

from __future__ import annotations

import json
import urllib.request

import pytest

from ralphd.engine import router
from ralphd.testing.mockagent import dsl
from ralphd.testing.mockmodel import shapes
from ralphd.testing.mockmodel.answers import Answerer
from ralphd.testing.mockmodel.server import MockModel
from tests import mockmodel_clients as mc
from tests.event_wait import scaled

CANDIDATES = [{"id": "001", "title": "first", "successCriteria": "c1"},
              {"id": "002", "title": "second", "successCriteria": "c2"}]


def _router_prompt() -> str:
    return router._task_selection_prompt(CANDIDATES, "001")


def _post(url: str, path: str, body: dict) -> tuple[int, dict, bytes]:
    req = urllib.request.Request(url + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=scaled(20)) as resp:
        return resp.status, dict(resp.headers), resp.read()


def _sse(raw: bytes) -> list[tuple[str, dict]]:
    out = []
    for block in raw.decode().split("\n\n"):
        if not block.strip():
            continue
        lines = dict(line.split(": ", 1) for line in block.splitlines())
        out.append((lines["event"], json.loads(lines["data"])))
    return out


@pytest.fixture
def mock():
    with MockModel("hat-router") as mm:
        yield mm


def _assert_router_pick(reply: str) -> None:
    payload, cause = router.validate_task_selection_answer(reply, ["001", "002"])
    assert cause is None, (cause, reply)
    assert payload["candidate_id"] == "002", reply   # the file's pick, not the default "001"


def test_the_responses_shape_is_served_to_the_codex_wrapper(mock, tmp_path):
    if mc.codex_cli() is None:
        if mc.missing_codex_outcome() == "fail":
            pytest.fail(f"no codex executable on PATH, and {mc.REQUIRE_CODEX_ENV} says this lane carries it")
        pytest.skip("no codex executable on PATH (the browser gate lane's image installs it; see docs/testing.md)")
    events, proc = mc.run_codex(tmp_path, mock.url, _router_prompt())
    assert proc.returncode == 0, proc.stdout[-800:] + proc.stderr[-800:]
    _assert_router_pick(mc.reply_text(events))
    calls = [r for r in mock.requests if r["shape"] == "responses"]
    assert calls and calls[0]["path"] == "/v1/responses" and calls[0]["hat"] == "router"
    assert calls[0]["delivered"] is True


def test_the_anthropic_shape_is_served_to_the_claude_code_wrapper(mock, tmp_path):
    events, proc = mc.run_claude(tmp_path, mock.url, "anthropic", _router_prompt())
    assert proc.returncode == 0, proc.stdout[-800:] + (tmp_path / "claude-stderr.log").read_text()
    _assert_router_pick(mc.reply_text(events))
    calls = [r for r in mock.requests if r["shape"] == "anthropic" and not r["side"]]
    assert [c["path"] for c in calls] == ["/v1/messages"] and calls[0]["hat"] == "router"
    assert calls[0]["delivered"] is True and calls[0]["stream"] is True


def test_the_bedrock_shape_is_served_to_the_claude_code_wrapper(mock, tmp_path):
    events, proc = mc.run_claude(tmp_path, mock.url, "bedrock", _router_prompt())
    assert proc.returncode == 0, proc.stdout[-800:] + (tmp_path / "claude-stderr.log").read_text()
    _assert_router_pick(mc.reply_text(events))
    calls = [r for r in mock.requests
             if r["op"] == "invoke-with-response-stream" and not r["side"]]
    assert len(calls) == 1 and calls[0]["hat"] == "router"
    assert calls[0]["path"].startswith("/model/") and calls[0]["delivered"] is True
    assert calls[0]["headers"]["authorization"].startswith("Bearer ")


# -- the wire, read without a client -----------------------------------------------------


def test_the_responses_stream_runs_created_to_completed_with_the_scenarios_text(mock):
    status, headers, raw = _post(mock.url, "/v1/responses", {
        "model": "gpt-mock", "stream": True, "input": [
            {"role": "user", "content": [{"type": "input_text", "text": _router_prompt()}]}]})
    assert status == 200 and headers["Content-Type"] == "text/event-stream"
    events = _sse(raw)
    names = [n for n, _ in events]
    assert names[0] == "response.created" and names[-1] == "response.completed"
    assert names.index("response.output_item.added") < names.index("response.output_text.done")
    assert [p["sequence_number"] for _, p in events] == list(range(len(events)))
    text = "".join(p["delta"] for n, p in events if n == "response.output_text.delta")
    _assert_router_pick(text)
    done = events[-1][1]["response"]
    assert done["status"] == "completed" and done["model"] == "gpt-mock"
    assert done["usage"]["input_tokens"] > 0
    assert done["output"][-1]["content"][0]["text"] == text


def test_the_anthropic_stream_and_the_whole_reply_agree(mock):
    body = {"model": "claude-mock", "max_tokens": 64,
            "messages": [{"role": "user", "content": _router_prompt()}]}
    _, _, whole = _post(mock.url, "/v1/messages", body)
    whole = json.loads(whole)
    _, _headers, raw = _post(mock.url, "/v1/messages", {**body, "stream": True})
    events = _sse(raw)
    assert next(n for n, _ in events) == "message_start" and events[-1][0] == "message_stop"
    streamed = "".join(p["delta"]["text"] for n, p in events
                       if n == "content_block_delta" and p["delta"]["type"] == "text_delta")
    assert whole["content"][-1]["text"] == streamed
    _assert_router_pick(streamed)
    assert whole["stop_reason"] == "end_turn" and whole["role"] == "assistant"
    assert events[-2][1]["usage"]["output_tokens"] == whole["usage"]["output_tokens"]


def test_the_bedrock_event_stream_is_framed_and_checksummed(mock):
    body = {"messages": [{"role": "user", "content": [{"text": _router_prompt()}]}]}
    _, _, whole = _post(mock.url, "/model/m.v1/converse", body)
    text = json.loads(whole)["output"]["message"]["content"][-1]["text"]
    _assert_router_pick(text)
    _, headers, raw = _post(mock.url, "/model/m.v1/converse-stream", body)
    assert headers["Content-Type"] == "application/vnd.amazon.eventstream"
    frames = shapes.decode_eventstream(raw)       # raises on a bad length or CRC
    names = [n for n, _ in frames]
    assert names[0] == "messageStart" and names[-2:] == ["messageStop", "metadata"]
    streamed = "".join(p["delta"]["text"] for n, p in frames if n == "contentBlockDelta")
    assert streamed == text
    assert frames[-1][1]["usage"]["totalTokens"] == (frames[-1][1]["usage"]["inputTokens"]
                                                     + frames[-1][1]["usage"]["outputTokens"])


def test_the_bedrock_invoke_stream_wraps_anthropic_events_in_chunks(mock):
    import base64
    _, _, raw = _post(mock.url, "/model/m.v1/invoke-with-response-stream", {
        "messages": [{"role": "user", "content": _router_prompt()}]})
    frames = shapes.decode_eventstream(raw)
    assert {n for n, _ in frames} == {"chunk"}
    inner = [json.loads(base64.b64decode(p["bytes"])) for _, p in frames]
    assert inner[0]["type"] == "message_start" and inner[-1]["type"] == "message_stop"
    _assert_router_pick("".join(e["delta"]["text"] for e in inner
                                if e["type"] == "content_block_delta"
                                and e["delta"]["type"] == "text_delta"))


def test_thinking_and_usage_steps_reach_each_shape():
    scenario = dsl.parse({"name": "t", "phases": {"worker": [
        {"think": "weighing it"}, {"emit_usage": {"input_tokens": 7, "output_tokens": 3}},
        {"claim": {"verdict": "complete"}}]}})
    answer = Answerer(scenario).answer("Role: Worker\n- **id**: 009\n")
    assert answer.thinking == ["weighing it"] and '"task_id": "009"' in answer.text
    resp = shapes.responses_json(answer, "m", "r1", iter(range(1, 99)))
    assert resp["output"][0]["summary"][0]["text"] == "weighing it"
    assert (resp["usage"]["input_tokens"], resp["usage"]["output_tokens"]) == (7, 3)
    anth = shapes.anthropic_json(answer, "m", "a1")
    assert anth["content"][0] == {"type": "thinking", "thinking": "weighing it",
                                  "signature": "mockmodel"}
    assert (anth["usage"]["input_tokens"], anth["usage"]["output_tokens"]) == (7, 3)
    conv = shapes.bedrock_converse_json(answer)
    assert conv["output"]["message"]["content"][0]["reasoningContent"]["reasoningText"][
        "text"] == "weighing it"
    assert conv["usage"]["totalTokens"] == 10
