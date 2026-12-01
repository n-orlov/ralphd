"""The mockmodel HTTP server.

Routes (all POST unless noted):

=========================================  ============================================
``/v1/responses``, ``/responses``          the OpenAI responses API (``stream`` honoured)
``/v1/messages``                           Anthropic messages (``stream`` honoured)
``/model/<id>/converse``                   Bedrock runtime, one reply
``/model/<id>/converse-stream``            Bedrock runtime, AWS event stream
``/model/<id>/invoke``                     Bedrock runtime, Anthropic body, one reply
``/model/<id>/invoke-with-response-stream``  Bedrock runtime, Anthropic events in chunks
``GET /health``                            ``{"ok": true}``
``GET /_mockmodel/requests``               every model call served so far
``POST /_mockmodel/fault``                 queue a fault (see ``Fault``)
``POST /_mockmodel/reset``                 clear faults and the request log
=========================================  ============================================

The reply is the scenario's answer for the hat the request's text addresses (see
``answers``). A fault is queued on the control route, passed as ``--fault`` to the CLI or sent
on one request as the ``X-Mockmodel-Fault`` header (``429``, ``5xx``, ``truncated``, ``slow``).
"""
from __future__ import annotations

import ipaddress
import itertools
import json
import re
import socket
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Self

from ..mockagent import dsl
from . import shapes
from .answers import Answer, Answerer

FAULTS = ("429", "5xx", "truncated", "slow")
FAULT_HEADER = "X-Mockmodel-Fault"
SESSION_TITLE_MARKER = "naming a coding session"
DEFAULT_SLOW_DELAY_S = 0.2
_BEDROCK = re.compile(r"^/model/(?P<model>[^/]+)/(?P<op>converse|converse-stream|invoke|"
                      r"invoke-with-response-stream)$")


@dataclass
class Fault:
    """``kind`` is one of ``FAULTS``. ``count`` is how many model calls it hits (``None``:
    every call until reset). ``status`` overrides the 5xx status (default 503). ``delay_s`` is
    the pause before each chunk of a ``slow`` stream (and before a slow whole reply). An error
    reply (429, 5xx) tells the client not to retry (``x-should-retry: false``, the header the
    Anthropic and OpenAI SDKs obey) unless ``retry`` is true, so the client's own backoff does
    not turn one instructed fault into minutes of waiting."""
    kind: str
    count: int | None = 1
    status: int = 503
    delay_s: float = DEFAULT_SLOW_DELAY_S
    retry: bool = False

    def __post_init__(self) -> None:
        if self.kind not in FAULTS:
            raise ValueError(f"unknown fault {self.kind!r} (one of {', '.join(FAULTS)})")


def parse_fault(spec: dict | str) -> Fault:
    if isinstance(spec, str):
        spec = {"fault": spec}
    kind = str(spec.get("fault") or spec.get("kind") or "")
    kw = {}
    if "count" in spec:
        kw["count"] = None if spec["count"] is None else int(spec["count"])
    if "status" in spec:
        kw["status"] = int(spec["status"])
    if "delay_s" in spec:
        kw["delay_s"] = float(spec["delay_s"])
    if "retry" in spec:
        kw["retry"] = bool(spec["retry"])
    return Fault(kind, **kw)


def _texts(node) -> list[str]:
    """Every string a request carries in a text-bearing key."""
    out: list[str] = []
    if isinstance(node, str):
        out.append(node)
    elif isinstance(node, list):
        for item in node:
            out += _texts(item)
    elif isinstance(node, dict):
        for key, value in node.items():
            if key in ("text", "content", "input", "instructions", "system", "messages",
                       "input_text", "prompt"):
                out += _texts(value)
    return out


def _structured_schema(body: dict) -> dict | None:
    """The JSON schema of a structured-output side request (Claude Code asks one to name its
    session), else None. Such a request is answered from the schema and is neither a hat's
    visit nor a target of a queued fault."""
    fmt = (body.get("output_config") or {}).get("format")
    if isinstance(fmt, dict) and fmt.get("type") == "json_schema":
        return fmt.get("schema") or {}
    if SESSION_TITLE_MARKER in "\n".join(_texts(body.get("system"))):
        return {"properties": {"title": {}}}     # the same ask over the Bedrock invoke shape
    return None


def side_answer(schema: dict) -> Answer:
    props = schema.get("properties") or {}
    return Answer(text=json.dumps({k: "mockmodel" for k in props}))


def request_text(body: dict) -> str:
    return "\n".join(_texts(body))


def _error_body(shape: str, status: int) -> tuple[dict, dict]:
    """(body, extra headers) of an error reply in ``shape``'s own error format."""
    if status == 429:
        text = "Rate limit exceeded: too many requests"
        if shape == "responses":
            return {"error": {"message": text, "type": "rate_limit_error",
                              "code": "rate_limit_exceeded"}}, {}
        if shape == "anthropic":
            return {"type": "error", "error": {"type": "rate_limit_error",
                                               "message": text}}, {}
        return {"message": "Too many requests, please wait before trying again."}, {
            "x-amzn-errortype": "ThrottlingException"}
    text = "The server had an error while processing your request"
    if shape == "responses":
        return {"error": {"message": text, "type": "server_error", "code": "server_error"}}, {}
    if shape == "anthropic":
        return {"type": "error", "error": {"type": "api_error", "message": text}}, {}
    return {"message": "Service unavailable"}, {"x-amzn-errortype": "ServiceUnavailableException"}


def is_loopback(host: str) -> bool:
    """True for ``localhost`` and for a loopback address (``127.0.0.0/8``, ``::1``)."""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _server_class(host: str) -> type[ThreadingHTTPServer]:
    """The server class for ``host``: an IPv6 literal (``::1``) needs an ``AF_INET6`` socket,
    which ``ThreadingHTTPServer`` (``AF_INET``) cannot bind."""
    try:
        v6 = ipaddress.ip_address(host).version == 6
    except ValueError:
        v6 = False
    if not v6:
        return ThreadingHTTPServer
    return type("ThreadingHTTPServerV6", (ThreadingHTTPServer,), {"address_family": socket.AF_INET6})


class MockModel:
    """An in-process mockmodel on loopback. ``MockModel().start()`` then ``.url``."""

    def __init__(self, scenario: str | dsl.Scenario | None = None, host: str = "127.0.0.1",
                 port: int = 0, scratch: str | None = None):
        if not is_loopback(host):
            raise ValueError(f"loopback only: refusing to bind {host!r}")
        if isinstance(scenario, str):
            scenario = dsl.load(scenario)
        self.answerer = Answerer(scenario, scratch)
        self.faults: list[Fault] = []
        self.requests: list[dict] = []
        self.lock = threading.Lock()
        self.ids = itertools.count(1)
        self._server = _server_class(host)((host, port), _handler(self))
        self._server.daemon_threads = True
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return self._server.server_address[1]

    @property
    def url(self) -> str:
        host = self._server.server_address[0]
        return f"http://[{host}]:{self.port}" if ":" in host else f"http://{host}:{self.port}"

    def start(self) -> MockModel:
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True,
                                        name="mockmodel")
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self._thread:
            self._thread.join(5)

    def __enter__(self) -> Self:
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    def serve_forever(self) -> None:
        self._server.serve_forever()

    def add_fault(self, fault: Fault | dict | str) -> None:
        with self.lock:
            self.faults.append(fault if isinstance(fault, Fault) else parse_fault(fault))

    def take_fault(self, header: str | None) -> Fault | None:
        if header:
            return parse_fault(header)
        with self.lock:
            if not self.faults:
                return None
            fault = self.faults[0]
            if fault.count is not None:
                fault.count -= 1
                if fault.count <= 0:
                    self.faults.pop(0)
            return fault

    def reset(self) -> None:
        with self.lock:
            self.faults.clear()
            self.requests.clear()


def _handler(mm: MockModel):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args) -> None:       # quiet: tests read mm.requests
            pass

        # -- plumbing -----------------------------------------------------------
        def _read_json(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                return {}
            return body if isinstance(body, dict) else {}

        def _reply(self, status: int, body: dict, headers: dict | None = None) -> None:
            raw = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _error(self, status: int, body: dict, headers: dict) -> None:
            self.rec["status"] = status
            self._reply(status, body, headers)
            self._finish_rec(False)

        def _finish_rec(self, delivered: bool, after=None) -> None:
            """Stamp the request record: was the whole reply written, and how long it took."""
            self.rec["delivered"] = delivered
            self.rec["elapsed_s"] = round(time.monotonic() - self.rec.pop("t0"), 3)
            if after:
                after()

        def _drop(self) -> None:
            """End the connection with no terminating chunk and no closing bytes."""
            self.close_connection = True
            try:
                self.wfile.flush()
                self.connection.shutdown(2)
            except OSError:
                pass

        def _stream(self, frames: list[bytes], content_type: str, fault: Fault | None) -> None:
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            cut = max(1, len(frames) // 2) if fault and fault.kind == "truncated" else None
            self.rec["frames_total"] = len(frames)
            for i, frame in enumerate(frames):
                if cut is not None and i >= cut:
                    return self._finish_rec(False, self._drop)
                if fault and fault.kind == "slow":
                    time.sleep(fault.delay_s)
                self.wfile.write(f"{len(frame):x}\r\n".encode() + frame + b"\r\n")
                self.wfile.flush()
                self.rec["frames"] = i + 1
            self.wfile.write(b"0\r\n\r\n")
            self._finish_rec(True)

        def _whole(self, body: dict, fault: Fault | None) -> None:
            raw = json.dumps(body).encode()
            if fault and fault.kind == "slow":
                time.sleep(fault.delay_s)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            if fault and fault.kind == "truncated":
                self.wfile.write(raw[: max(1, len(raw) // 2)])
                return self._finish_rec(False, self._drop)
            self.wfile.write(raw)
            self._finish_rec(True)

        # -- routes -------------------------------------------------------------
        def do_GET(self) -> None:
            if self.path == "/health":
                return self._reply(200, {"ok": True})
            if self.path == "/_mockmodel/requests":
                with mm.lock:
                    return self._reply(200, {"requests": list(mm.requests)})
            if self.path in ("/v1/models", "/models"):
                return self._reply(200, {"object": "list", "data": []})
            self._reply(404, {"error": f"no route {self.path}"})

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            body = self._read_json()
            if path == "/_mockmodel/fault":
                try:
                    mm.add_fault(body)
                except ValueError as exc:
                    return self._reply(400, {"error": str(exc)})
                return self._reply(200, {"ok": True})
            if path == "/_mockmodel/reset":
                mm.reset()
                return self._reply(200, {"ok": True})
            shape, model, op = self._route(path, body)
            if shape is None:
                return self._reply(404, {"error": f"no route {path}"})
            self._model_call(shape, model, op, body, path)

        @staticmethod
        def _route(path: str, body: dict):
            if path in ("/v1/responses", "/responses"):
                return "responses", str(body.get("model") or "mockmodel"), "stream" \
                    if body.get("stream") else "json"
            if path == "/v1/messages":
                return "anthropic", str(body.get("model") or "mockmodel"), "stream" \
                    if body.get("stream") else "json"
            m = _BEDROCK.match(path)
            if m:
                return "bedrock", m["model"], m["op"]
            return None, None, None

        def _model_call(self, shape: str, model: str, op: str, body: dict, path: str) -> None:
            text = request_text(body)
            side = _structured_schema(body)
            fault = None if side else mm.take_fault(self.headers.get(FAULT_HEADER))
            answer: Answer = (side_answer(side) if side
                              else mm.answerer.answer(text))
            self.rec = {"t0": time.monotonic()}
            with mm.lock:
                mm.requests.append(self.rec)
                self.rec.update({
                    "shape": shape, "path": path, "model": model, "op": op,
                    "hat": answer.hat, "side": bool(side), "fault": fault.kind if fault else None,
                    "stream": op in ("stream", "converse-stream", "invoke-with-response-stream"),
                    "headers": {k.lower(): v for k, v in self.headers.items()
                                if k.lower() in ("authorization", "x-api-key", "content-type",
                                                 "user-agent")},
                    "prompt_chars": len(text), "delivered": None, "frames": 0})
            if fault and fault.kind in ("429", "5xx"):
                status = 429 if fault.kind == "429" else fault.status
                err, extra = _error_body(shape, status)
                if not fault.retry:
                    extra = {**extra, "x-should-retry": "false"}
                return self._error(status, err, extra)
            if answer.fail:
                err, extra = _error_body(shape, answer.fail["status"])
                err = _with_message(err, answer.fail["text"])
                return self._error(answer.fail["status"], err, extra)
            n = next(mm.ids)
            if shape == "responses":
                rid = f"resp_mock{n}"
                if op == "stream":
                    frames = shapes.sse(shapes.responses_events(answer, model, rid, mm.ids))
                    return self._stream(frames, "text/event-stream", fault)
                return self._whole(shapes.responses_json(answer, model, rid, mm.ids), fault)
            mid = f"msg_mock{n}"
            if shape == "anthropic":
                if op == "stream":
                    frames = shapes.sse(shapes.anthropic_events(answer, model, mid))
                    return self._stream(frames, "text/event-stream", fault)
                return self._whole(shapes.anthropic_json(answer, model, mid), fault)
            if op == "converse":
                return self._whole(shapes.bedrock_converse_json(answer), fault)
            if op == "invoke":
                return self._whole(shapes.anthropic_json(answer, model, mid), fault)
            if op == "converse-stream":
                frames = shapes.eventstream(shapes.bedrock_converse_events(answer))
            else:
                frames = shapes.eventstream(shapes.bedrock_invoke_chunks(answer, model, mid))
            return self._stream(frames, "application/vnd.amazon.eventstream", fault)

    return Handler


def _with_message(err: dict, text: str) -> dict:
    if isinstance(err.get("error"), dict):
        err["error"]["message"] = text
    else:
        err["message"] = text
    return err
