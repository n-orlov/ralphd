"""A stand-in for the engine that holds a run's recorded port (F.5): `GET /status`, `/tasks`, `/logs`, `/prd` and
`/steering`, every one of them marked `ENGINE`, over the run directory `seed_own_run` fills with data marked `OWN`."""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ralphd.engine.state import CORRELATION_HEADER
from tests.endpoint_seed import seed_endpoint

ASKED = "r-asked"
OTHER = "r-other"


def seed_own_run(rdir: Path, run_id: str = ASKED, *, transcript: bool = True) -> None:
    """The run directory's own status, plan, PRD, steering history and, with `transcript`, one iteration."""
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "status.json").write_text(json.dumps(
        {"runId": run_id, "state": "succeeded", "phase": "OWN-phase", "schemaVersion": 1, "iterationsUsed": 1}))
    (rdir / "tasks.json").write_text(json.dumps(
        {"tasks": [{"id": "001", "title": "OWN task", "status": "completed"}]}))
    (rdir / "prd.md").write_text("# OWN prd\n")
    (rdir / "steering").mkdir(exist_ok=True)
    (rdir / "steering" / "001-own.md").write_text("OWN steering\n")
    if transcript:
        idir = rdir / "iterations" / "0001"
        idir.mkdir(parents=True)
        (idir / "meta.json").write_text(json.dumps(
            {"number": 1, "phase": "worker", "approach": 1, "startedAt": "2026-01-01T00:01:00Z",
             "endedAt": "2026-01-01T00:01:30Z", "exitCode": 0, "error": None}))
        (idir / "output.jsonl").write_text(_line("OWN line"))


def _line(text: str) -> str:
    return json.dumps({"type": "message_end", "message": {"content": [{"type": "text", "text": text}]}}) + "\n"


def _answers(status_run_id: str | None) -> dict[str, tuple[str, str]]:
    status = {"state": "running", "phase": "ENGINE-phase", "approach": 1, "iterationsUsed": 9}
    if status_run_id is not None:
        status["runId"] = status_run_id
    return {
        "/status": ("application/json", json.dumps(status)),
        "/tasks": ("application/json", json.dumps(
            {"tasks": [{"id": "900", "title": "ENGINE task", "status": "pending"}]})),
        "/logs": ("application/x-ndjson", _line("ENGINE line")),
        "/prd": ("text/plain", "# ENGINE prd\n"),
        "/events": ("text/event-stream", ""),
        "/steering": ("application/json", json.dumps(
            [{"file": "002-engine.md", "consumed": False, "body": "ENGINE steering"}])),
    }


@contextmanager
def engine_on_recorded_port(rdir: Path, status_run_id: str | None = OTHER, *, status_fails: bool = False,
                            heard: list | None = None):
    """Serve the stand-in and record its port in the run's `host.json`. `status_run_id` is the `runId` of its
    `/status` (None: the answer has none); `status_fails` makes `/status` answer 500 while the reads are answered.
    `heard` collects `(method, path, correlation id or None)` of each request; every POST is answered `{}`."""
    answers = _answers(status_run_id)
    asked: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            asked.append(path)
            self._hear(path)
            code = 500 if path == "/status" and status_fails else 200 if path in answers else 404
            kind, body = answers.get(path, ("text/plain", ""))
            data = body.encode() if code == 200 else b"{}"
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self._hear(self.path.split("?")[0])
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def _hear(self, path):
            if heard is not None:
                heard.append((self.command, path, self.headers.get(CORRELATION_HEADER)))

        def log_message(self, *_args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    port = httpd.server_address[1]
    (rdir / "host.json").write_text(json.dumps(
        {"runId": rdir.name, "port": port, "apiUrl": f"http://127.0.0.1:{port}"}))
    seed_endpoint(rdir.parents[1], rdir.name, port)
    try:
        yield asked
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=10)
