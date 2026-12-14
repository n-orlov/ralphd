"""Task 048 (#177, requirement J.5's last clause): "at the e2e tier the
stub-`pi` (or a capture endpoint) observes the header on a request."

Every earlier task in this PRD requirement proved the header lands in a
FILE the config dir carries (`<cdir>/pi/models.json`,
`tests/test_cli_llm_profiles.py`) or is displayed, redacted, on four
surfaces (`tests/test_llm_header_visibility.py`) -- none of them prove the
header ever reaches an outgoing REQUEST. This module closes that gap end to
end, with three real processes and a real request:

* a real `ralphd-engine` (the STUB_DOCKER_LIVE_ENGINE knob,
  tests/stub-docker/docker + live_engine_supervisor.py, the same mechanism
  tests/test_cli_start_nodetach.py and tests/test_cli_resume_llm_wiring.py
  already use), spawning
* the real `tests/stub-pi/pi` standing in for `pi` itself, which under
  STUB_LLM_REQUEST does what a real LLM client does with the config it was
  handed -- POSTs to the configured provider `baseUrl` with the provider's
  configured `headers` applied to the request -- and
* a CAPTURE ENDPOINT: a loopback HTTP server started by this test, named as
  the profile's own `baseUrl`, which records every request it receives.

The assertion is on what the capture endpoint received, so the evidence is
an observed request header on the wire, not a config file echoed back. The
earlier `.stub-llm-headers.json` marker (the provider `headers` maps the
`pi` process found in its ambient `~/.pi/agent/models.json`) is still
asserted alongside it: it localises a failure to "config never reached the
process" vs "the process never put it on the request".

`live_engine_supervisor.py` mirrors `container/entrypoint.sh`'s own "pi
provider/model config injected by the CLI" step (`<config-dir>/pi/*` copied
into `$HOME/.pi/agent/`) before the engine ever runs, so the config dir
`ralphctl start --llm-header` wrote reaches the ambient home exactly the way
a real container would place it.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from tests.component.cli.test_cli_llm_profiles import Ctl, ctl  # noqa: F401 (fixture factory reused)
from tests.component.cli.test_cli_start_nodetach import _live_env, _wait_for_supervisor
from ralphd.cli.llm_profiles import MASK
from ralphd.cli.ui_server import run_detail
from tests.component.engine.test_llm_api import wait_for_env_marker
from tests.event_wait import scaled, wait_for_event

# the gate runs these nodes, as it ran them below e2e
pytestmark = pytest.mark.gate

__all__ = ["ctl"]


class _CaptureHandler(BaseHTTPRequestHandler):
    """Records every received request and answers a minimal completion."""

    protocol_version = "HTTP/1.1"

    def do_POST(self):  # noqa: N802 (BaseHTTPRequestHandler's own spelling)
        length = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(length) if length else b""
        self.server.captured.append({
            "path": self.path,
            "headers": {k.lower(): v for k, v in self.headers.items()},
            "body": body.decode("utf-8", "replace"),
        })
        payload = json.dumps({
            "id": "capture-1",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        }).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):  # keep pytest output clean
        return


class Capture:
    """A loopback capture endpoint: `url` to configure, `captured` to read."""

    def __init__(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _CaptureHandler)
        self.server.captured = []
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.01},
                                       daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}/v1"

    @property
    def captured(self) -> list[dict]:
        return list(self.server.captured)

    def wait_for_request(self, header_name: str, timeout: float = scaled(30)) -> dict:
        """The first captured request carrying `header_name`, or {} on the
        deadline -- the caller's own assertion reports the failure."""
        key = header_name.lower()

        def seen():
            return next((req for req in self.captured if key in req["headers"]), None)

        try:
            return wait_for_event(seen, what=f"a request carrying {header_name}", bound=timeout)
        except TimeoutError:
            return {}

    def close(self) -> None:
        # Only ever the server THIS object created (never a process or
        # socket selected by pattern): shut its own loop down and join.
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=10)


@pytest.fixture
def capture():
    cap = Capture()
    try:
        yield cap
    finally:
        cap.close()


def test_a_run_started_with_llm_header_shows_the_capture_endpoint_observing_it(
        ctl, capture):
    ctl.write_profile("acme-e2e", {
        "model": "acme/big", "env": {},
        "pi": {"providers": {"acme": {"baseUrl": capture.url}}},
    })
    run_id = "tst-header-e2e"
    res = ctl.run("start", "--prd", str(ctl.prd), "--llm", "acme-e2e",
                  "--llm-header", "X-Jira-ID=EST-6588",
                  "--run-id", run_id, "--on-complete", "idle",
                  "--iterations", "10", "--max-approaches", "1",
                  env={**_live_env(), "STUB_TASKS": "1", "STUB_SLEEP": "0",
                       "STUB_LLM_REQUEST": "1"})
    assert res.returncode == 0, res.stderr
    run_dir = ctl.registry / "runs" / run_id
    sup = _wait_for_supervisor(run_dir)
    assert sup["killed"] is True  # the run really did reach a terminal state

    # 1. the config reached the process that builds the request ...
    observed = wait_for_env_marker(run_dir / ".stub-llm-headers.json")
    assert observed == {"acme": {"X-Jira-ID": "EST-6588"}}, observed
    # 2. ... and that process really did issue a request to the configured
    #    baseUrl (its own record of the attempt: names only, never values) ...
    attempts = wait_for_env_marker(run_dir / ".stub-llm-request.json",
                                   predicate=bool)
    assert [a["provider"] for a in attempts] == ["acme"], attempts
    assert attempts[0]["url"] == f"{capture.url}/chat/completions", attempts
    assert attempts[0]["headerNamesSent"] == ["X-Jira-ID"], attempts
    assert attempts[0]["status"] == 200, attempts
    # 3. ... and the CAPTURE ENDPOINT observed the header on that request.
    req = capture.wait_for_request("X-Jira-ID")
    assert req, f"capture endpoint saw no request carrying the header: {capture.captured}"
    assert req["headers"]["x-jira-id"] == "EST-6588", req
    assert req["path"] == "/v1/chat/completions", req


def test_a_header_ref_derived_value_is_resolved_before_it_reaches_the_request(
        ctl, capture):
    """A `${env:}` header value resolves ON THE HOST, at `start` time (PRD
    requirement J.1) -- the request carries the resolved literal, never the
    `${env:}` spec itself."""
    ctl.write_profile("acme-e2e-ref", {
        "model": "acme/big", "env": {},
        "pi": {"providers": {"acme": {"baseUrl": capture.url}}},
    })
    run_id = "tst-header-e2e-ref"
    res = ctl.run("start", "--prd", str(ctl.prd), "--llm", "acme-e2e-ref",
                  "--llm-header", "X-Jira-ID=${env:E2E_HEADER_VAR}",
                  "--run-id", run_id, "--on-complete", "idle",
                  "--iterations", "10", "--max-approaches", "1",
                  env={**_live_env(), "STUB_TASKS": "1", "STUB_SLEEP": "0",
                       "STUB_LLM_REQUEST": "1",
                       "E2E_HEADER_VAR": "EST-9001"})
    assert res.returncode == 0, res.stderr
    run_dir = ctl.registry / "runs" / run_id
    _wait_for_supervisor(run_dir)

    observed = wait_for_env_marker(run_dir / ".stub-llm-headers.json")
    assert observed == {"acme": {"X-Jira-ID": "EST-9001"}}, observed
    req = capture.wait_for_request("X-Jira-ID")
    assert req, f"capture endpoint saw no request carrying the header: {capture.captured}"
    assert req["headers"]["x-jira-id"] == "EST-9001", req
    assert "${env:" not in req["headers"]["x-jira-id"], req


def test_profile_shorthand_header_reaches_status_hub_and_job_yaml_with_no_flag(ctl):
    """End to end through the REAL CLI, a real run (task 011, PRD
    requirement D.2): a profile's own top-level `headers:` shorthand,
    started with NO `--llm-header` flag on the command line at all, shows
    its name and value on all THREE surfaces this task's own gate names --
    `ralphctl --json status`, the hub's `run_detail` payload, and the
    redacted `ralphctl docs job.yaml` view -- not merely on the reader
    function task 010's own tests called directly
    (`read_llm_wiring_headers`).

    Uses the STUB_DOCKER_LIVE_ENGINE knob (same mechanism as
    `tests/test_cli_start_nodetach.py`/`tests/test_llm_header_e2e.py`) so
    `status.json` is written by a REAL `ralphd-engine` process reaching a
    real terminal state, not fabricated by a test helper -- `ralphctl
    status` genuinely has something on disk (and, before the supervisor's
    kill, a live API) to read.
    """
    ctl.write_profile("acme-d2", {
        "model": "acme/big",
        "headers": {"X-Jira-ID": "PUBLIC-123"},
        "pi": {"providers": {"acme": {"baseUrl": "https://a.example.com"}}},
    })
    run_id = "tst-profile-hdr-e2e"
    res = ctl.run("start", "--prd", str(ctl.prd), "--llm", "acme-d2",
                  "--run-id", run_id, "--on-complete", "idle",
                  "--iterations", "10", "--max-approaches", "1",
                  env={**_live_env(), "STUB_TASKS": "1", "STUB_SLEEP": "0"})
    assert res.returncode == 0, res.stderr
    run_dir = ctl.registry / "runs" / run_id
    sup = _wait_for_supervisor(run_dir)
    assert sup["killed"] is True  # the run really did reach a terminal state

    # surface: `ralphctl --json status`
    json_res = ctl.run("--json", "status", run_id)
    assert json_res.returncode == 0, json_res.stderr
    status_doc = json.loads(json_res.stdout)
    assert status_doc["llmHeaders"] == {"X-Jira-ID": "PUBLIC-123"}

    # surface: the hub's `run_detail` payload
    detail = run_detail(ctl.registry, run_id)
    assert detail is not None
    assert detail["status"]["llmHeaders"] == {"X-Jira-ID": "PUBLIC-123"}

    # surface: the redacted `ralphctl docs job.yaml` view
    doc_res = ctl.run("docs", run_id, "job.yaml")
    assert doc_res.returncode == 0, doc_res.stderr
    assert "X-Jira-ID" in doc_res.stdout
    assert "PUBLIC-123" in doc_res.stdout


def test_profile_ref_derived_header_masks_on_status_hub_and_job_yaml_with_no_flag(ctl):
    """Task 012 (#14, PRD requirement D.3): the reference-derived half of
    task 011's own D.2 test -- a profile's own top-level `headers:`
    shorthand whose value is a `${env:}` reference (not a literal), again
    started with NO `--llm-header` flag on the command line at all, shows
    `***` (never the resolved secret) for that header's value on all
    THREE surfaces this task's own gate names -- `ralphctl --json status`,
    the hub's `run_detail` payload, and the redacted `ralphctl docs
    job.yaml` view. The resolved value must be absent from every one of
    those three surfaces, not merely masked in the ONE that happens to
    print it.

    Uses the same STUB_DOCKER_LIVE_ENGINE mechanism as task 011's D.2
    test so `status.json` is written by a real `ralphd-engine` process
    reaching a real terminal state.
    """
    resolved_secret = "top-secret-jira-value-d3"
    ctl.write_profile("acme-d3", {
        "model": "acme/big",
        "headers": {"X-Jira-ID": "${env:JIRA_ID_D3}"},
        "pi": {"providers": {"acme": {"baseUrl": "https://a.example.com"}}},
    })
    run_id = "tst-profile-hdr-ref-e2e"
    res = ctl.run("start", "--prd", str(ctl.prd), "--llm", "acme-d3",
                  "--run-id", run_id, "--on-complete", "idle",
                  "--iterations", "10", "--max-approaches", "1",
                  env={**_live_env(), "STUB_TASKS": "1", "STUB_SLEEP": "0",
                       "JIRA_ID_D3": resolved_secret})
    assert res.returncode == 0, res.stderr
    run_dir = ctl.registry / "runs" / run_id
    sup = _wait_for_supervisor(run_dir)
    assert sup["killed"] is True  # the run really did reach a terminal state

    # surface: `ralphctl --json status`
    json_res = ctl.run("--json", "status", run_id)
    assert json_res.returncode == 0, json_res.stderr
    assert resolved_secret not in json_res.stdout
    status_doc = json.loads(json_res.stdout)
    assert status_doc["llmHeaders"] == {"X-Jira-ID": MASK}

    # surface: the hub's `run_detail` payload
    detail = run_detail(ctl.registry, run_id)
    assert detail is not None
    assert resolved_secret not in json.dumps(detail)
    assert detail["status"]["llmHeaders"] == {"X-Jira-ID": MASK}

    # surface: the redacted `ralphctl docs job.yaml` view
    doc_res = ctl.run("docs", run_id, "job.yaml")
    assert doc_res.returncode == 0, doc_res.stderr
    assert resolved_secret not in doc_res.stdout
    assert "X-Jira-ID" in doc_res.stdout
    assert MASK in doc_res.stdout

    # the resolved value never even reaches the raw job.yaml on disk (the
    # display copy job.yaml carries is already masked at write time; the
    # SEPARATE llm-wiring.json record intentionally keeps the resolved
    # value plus its own `headerRefNames` provenance marker -- masking
    # happens only at the display readers, exactly as the module docstring
    # above and task 010's own tests already establish)
    job_yaml_text = ctl.config_dir(run_id).joinpath("job.yaml").read_text()
    assert resolved_secret not in job_yaml_text

