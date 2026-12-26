"""A loopback listener that stands for a run's engine, or for an address that is not it.

It records each request with the two token headers, so a test can tell which listener a command
asked and what it sent along.
"""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

EVENT = {"id": 1, "ts": "t", "type": "log"}
LOG_LINE = '{"type": "text", "text": "ENGINE line"}'


@dataclass
class Listener:
    port: int
    #: (method, path without query, Authorization header, control token header) of each request
    heard: list = field(default_factory=list)
    #: `(status, Location)` to answer every request with, instead of the engine's answers
    redirect: tuple[int, str] | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


@contextmanager
def listening(run_id: str, bodies: dict[str, tuple[str, bytes]] | None = None):
    """Serve a stand-in for run `run_id`'s engine on a free loopback port. `bodies` answers a
    path with `(content type, body)` of the test's own."""
    answers = {
        "/status": ("application/json", json.dumps({"state": "running", "runId": run_id})),
        "/events": ("text/event-stream", f"data: {json.dumps(EVENT)}\n\n"),
        "/logs": ("application/x-ndjson", LOG_LINE + "\n"),
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            listener.heard.append((self.command, path, self.headers.get("Authorization"),
                                   self.headers.get("X-Ralphd-Control-Token")))
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            kind, body = answers.get(path, ("application/json", "{}"))
            kind, data = (bodies or {}).get(path, (kind, body.encode()))
            if listener.redirect is None:
                self.send_response(200)
            else:
                self.send_response(listener.redirect[0])
                self.send_header("Location", listener.redirect[1] + path)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_POST = do_GET

        def log_message(self, *_args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    listener = Listener(httpd.server_address[1])
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield listener
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=10)
