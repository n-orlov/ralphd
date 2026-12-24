"""Docker tier, PRD v0.43 E.1: `ralphctl llm test` pings a pi profile in the real image.

`llm test` used to bind-mount each pi file read-only into `~/.pi/agent` and run
`ralphd-engine` past the image's entrypoint. Docker then created `~/.pi/agent` root-owned, and
pi could not open `auth.json` beside the config ("Credential store read failed ... EACCES").
Now the CLI stages the files in a host directory it mounts at `/config`, the way a run does,
and the image's entrypoint copies them into an agent-owned, writable `~/.pi/agent` and forwards
the `--llm-ping` arguments to the engine.

This module builds the real image (the real npm-installed `pi`, no stub overlay), starts a
fake OpenAI-compatible endpoint on this host that the ping container can reach, and runs the
real `ralphctl llm test` against it. A `docker` shim keeps the throwaway container (it swaps the
CLI's `--rm` for an exact `--name`) so the test can read `~/.pi/agent` back with `docker cp`;
the container is removed by that exact name.
"""

from __future__ import annotations

import io
import json
import os
import socket
import subprocess
import tarfile
import tempfile
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

from tests import docker_image_share
from tests.conftest import call_ralphctl_in_process
from tests.e2e.nested_prefix import NESTED_PREFIX
from tests.e2e.test_docker_sibling_e2e import (  # noqa: F401  (fixtures are used by name)
    REAL_DOCKER,
    REPO,
    RALPHD_RUN_ID,
    WRAPPER,
    _reap_stale_litter,
    gateway_ip,
    pytestmark,
    work_root,
)
from tests.event_wait import scaled

REAL_PI_TAG = f"ralphd:test-{RALPHD_RUN_ID}-realpi"
REAL_PI_JOB_TAG = f"ralphd:test-{RALPHD_RUN_ID}-realpi-job"
MODEL_REF = "fakegw/fake-m"

# swaps the CLI's `--rm` for an exact `--name` so the exited container can be read back
KEEP_SHIM = '''#!/usr/bin/env python3
import os, sys
real = os.environ["KEEP_REAL_DOCKER"]
argv = sys.argv[1:]
if argv[:1] == ["run"] and "--rm" in argv:
    i = argv.index("--rm")
    argv[i:i + 1] = ["--name", os.environ["KEEP_NAME"],
                     "--label", os.environ["KEEP_PREFIX"] + ".run=" + os.environ["KEEP_RUN_LABEL"],
                     "--label", os.environ["KEEP_PREFIX"] + ".role=sibling"]
os.execv(real, [real, *argv])
'''


class FakeEndpoint:
    """A minimal OpenAI-compatible `/v1/chat/completions` that streams one reply, and
    records the request bodies it received. With `reject_developer`, it answers a request
    carrying a `developer`-role message with the 400 a gateway that lacks the role returns."""

    def __init__(self, reject_developer: bool = False) -> None:
        self.requests: list[dict] = []
        endpoint = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # noqa: D401
                pass

            def do_POST(self):  # noqa: N802
                body = self.rfile.read(int(self.headers.get("content-length") or 0))
                doc = json.loads(body or b"{}")
                endpoint.requests.append({"path": self.path, "body": doc})
                if reject_developer and any(
                        m.get("role") == "developer" for m in doc.get("messages", [])):
                    self.send_response(400)
                    self.send_header("content-type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": {
                        "message": "unsupported role: developer",
                        "type": "invalid_request_error"}}).encode())
                    return
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.end_headers()

                def chunk(delta, finish=None):
                    doc = {"id": "c1", "object": "chat.completion.chunk", "created": 1,
                           "model": "fake-m",
                           "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                    self.wfile.write(f"data: {json.dumps(doc)}\n\n".encode())

                chunk({"role": "assistant", "content": ""})
                chunk({"content": "ok"})
                chunk({}, "stop")
                self.wfile.write(b"data: [DONE]\n\n")

        self.server = ThreadingHTTPServer(("0.0.0.0", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "FakeEndpoint":
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture(scope="module")
def real_pi_image():
    """`container/Dockerfile` as built (the real `pi`), tagged for this run."""
    _reap_stale_litter()

    def build() -> None:
        if not docker_image_share.job_image_from_base(
                REAL_DOCKER, REAL_PI_TAG, run_tag=REAL_PI_JOB_TAG, repo=REPO,
                labels=["--label", f"ralphd.run={RALPHD_RUN_ID}"]):
            res = subprocess.run(
                [REAL_DOCKER, "build", "-f", str(REPO / "container" / "Dockerfile"),
                 "-t", REAL_PI_TAG, "--label", f"ralphd.run={RALPHD_RUN_ID}", str(REPO)],
                capture_output=True, text=True, timeout=scaled(1800))
            assert res.returncode == 0, res.stdout[-4000:] + res.stderr[-4000:]

    def present() -> bool:
        return subprocess.run([REAL_DOCKER, "image", "inspect", REAL_PI_TAG],
                              capture_output=True, timeout=scaled(60)).returncode == 0

    def remove() -> None:
        subprocess.run([REAL_DOCKER, "rmi", "-f", REAL_PI_TAG], capture_output=True)

    state = docker_image_share.state_path(REAL_PI_TAG)
    docker_image_share.acquire(state, build, present)
    yield REAL_PI_TAG
    docker_image_share.release(state, remove)


def endpoint_host(gateway_ip: str) -> str:
    """The address a sibling container dials to reach a listener of this process.

    On the host's own network (or on the host) docker0's gateway address is local, and a
    sibling reaches this process there. A CI lane runs in a container on the default bridge:
    the gateway is then the host, not the lane, and only the lane's own bridge address reaches
    the fake endpoint. The source address the kernel picks to reach the gateway is the right
    one in both cases (the gateway itself when it is local, the lane's own bridge IP otherwise).
    """
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect((gateway_ip, 9))  # a UDP connect sends nothing; it only selects a route
        return probe.getsockname()[0]


def _docker(*args: str, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run([REAL_DOCKER, *args], capture_output=True, timeout=scaled(timeout))


def test_a_pi_profile_pings_in_the_real_image_with_a_writable_auth_json(
        work_root, gateway_ip, real_pi_image, monkeypatch, capsys):
    registry = work_root / "registry"
    tmp = work_root / "llm-test-tmp"  # under the repo, so the path translator maps the staging dir
    tmp.mkdir()
    shim = work_root / "keep-docker"
    shim.write_text(KEEP_SHIM)
    shim.chmod(0o755)
    keep_name = f"e2e-llmtest-{uuid.uuid4().hex[:8]}"
    with FakeEndpoint() as endpoint:
        profiles = registry / "llm-profiles"
        profiles.mkdir(parents=True, exist_ok=True)
        (profiles / "e2e-pi.yaml").write_text(yaml.safe_dump({
            "description": "fake OpenAI-compatible endpoint",
            "model": MODEL_REF,
            "pi": {"providers": {"fakegw": {
                "baseUrl": f"http://{endpoint_host(gateway_ip)}:{endpoint.port}/v1",
                "api": "openai-completions", "apiKey": "fake-key-0123456789",
                "models": [{"id": "fake-m", "name": "fake-m", "reasoning": False,
                            "input": ["text"], "contextWindow": 32000, "maxTokens": 2000,
                            "cost": {"input": 0, "output": 0, "cacheRead": 0,
                                     "cacheWrite": 0}}]}}},
        }))
        env = {
            **os.environ,
            "RALPHD_REGISTRY": str(registry),
            "RALPHD_LABEL_PREFIX": NESTED_PREFIX,
            "RALPHD_DOCKER": str(WRAPPER),
            "RALPHD_REAL_DOCKER": str(shim),
            "RALPHD_HOSTPATH_MAP": json.dumps(
                {str(REPO): os.environ.get("RALPHD_HOST_WORKSPACE", str(REPO))}),
            "KEEP_REAL_DOCKER": REAL_DOCKER,
            "KEEP_NAME": keep_name,
            "KEEP_RUN_LABEL": RALPHD_RUN_ID,
            "KEEP_PREFIX": NESTED_PREFIX,
        }
        # the CLI's staging directory goes under the repo, where the path translator maps it
        monkeypatch.setattr(tempfile, "tempdir", str(tmp))
        try:
            res = call_ralphctl_in_process(
                ["--json", "llm", "test", "e2e-pi", "--image", real_pi_image],
                env=env, capsys=capsys)
            assert res.returncode == 0, res.stdout + res.stderr
            (verdict,) = json.loads(res.stdout)
            assert verdict["ok"] is True, verdict
            assert (verdict["harness"], verdict["model"]) == ("pi", MODEL_REF)
            # the ping reached the endpoint through pi, not through a stand-in
            assert [r["path"] for r in endpoint.requests] == ["/v1/chat/completions"]
            # what pi left in the agent's home, read back from the exited container
            cp = _docker("cp", f"{keep_name}:/home/agent/.pi/agent", "-")
            assert cp.returncode == 0, cp.stderr
        finally:
            _docker("rm", "-f", keep_name)
    with tarfile.open(fileobj=io.BytesIO(cp.stdout)) as tar:
        members = {m.name: m for m in tar.getmembers()}
    agent_dir, auth, models = (members["agent"], members["agent/auth.json"],
                               members["agent/models.json"])
    # `~/.pi/agent` is the agent's own directory, and pi could create and own `auth.json`
    assert agent_dir.uid == 1000 and agent_dir.mode & 0o200
    assert auth.uid == 1000 and auth.mode & 0o200
    assert models.uid == 1000 and models.mode & 0o200  # a copy, not a read-only mount


def _roles(endpoint: FakeEndpoint) -> list[str]:
    return [m["role"] for r in endpoint.requests for m in r["body"].get("messages", [])]


def _ping_reasoning_model(work_root, gateway_ip, image, monkeypatch, capsys, *, compat):
    """`ralphctl llm test` of a pi profile whose one model has reasoning enabled, against a
    fake endpoint that rejects the `developer` role. Returns (result, verdict, endpoint)."""
    tag = "compat" if compat else "plain"
    registry = work_root / f"registry-{tag}"
    tmp = work_root / f"llm-test-tmp-{tag}"
    tmp.mkdir()
    shim = work_root / f"keep-docker-{tag}"
    shim.write_text(KEEP_SHIM)
    shim.chmod(0o755)
    keep_name = f"e2e-llmtest-{uuid.uuid4().hex[:8]}"
    model = {"id": "fake-m", "name": "fake-m", "reasoning": True, "input": ["text"],
             "contextWindow": 32000, "maxTokens": 2000,
             "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}}
    if compat:
        model["compat"] = {"supportsDeveloperRole": False}
    with FakeEndpoint(reject_developer=True) as endpoint:
        profiles = registry / "llm-profiles"
        profiles.mkdir(parents=True, exist_ok=True)
        # pi sends the `developer` role to reasoning models of the `openai` provider by default
        (profiles / "e2e-dev.yaml").write_text(yaml.safe_dump({
            "description": "fake endpoint without the developer role",
            "model": "openai/fake-m",
            "pi": {"providers": {"openai": {
                "baseUrl": f"http://{endpoint_host(gateway_ip)}:{endpoint.port}/v1",
                "api": "openai-completions", "apiKey": "fake-key-0123456789",
                "models": [model]}}},
        }))
        env = {
            **os.environ,
            "RALPHD_REGISTRY": str(registry),
            "RALPHD_LABEL_PREFIX": NESTED_PREFIX,
            "RALPHD_DOCKER": str(WRAPPER),
            "RALPHD_REAL_DOCKER": str(shim),
            "RALPHD_HOSTPATH_MAP": json.dumps(
                {str(REPO): os.environ.get("RALPHD_HOST_WORKSPACE", str(REPO))}),
            "KEEP_REAL_DOCKER": REAL_DOCKER,
            "KEEP_NAME": keep_name,
            "KEEP_RUN_LABEL": RALPHD_RUN_ID,
            "KEEP_PREFIX": NESTED_PREFIX,
        }
        monkeypatch.setattr(tempfile, "tempdir", str(tmp))
        try:
            res = call_ralphctl_in_process(
                ["--json", "llm", "test", "e2e-dev", "--image", image], env=env, capsys=capsys)
        finally:
            _docker("rm", "-f", keep_name)
        (verdict,) = json.loads(res.stdout)
        return res, verdict, endpoint


def test_a_reasoning_model_pings_through_a_gateway_without_the_developer_role_only_with_compat(
        work_root, gateway_ip, real_pi_image, monkeypatch, capsys):
    # without `compat`, pi 1.10.0 sends the system prompt of a reasoning model as `developer`
    # and the endpoint refuses it: the ping fails, and the rejected message was recorded
    res, verdict, endpoint = _ping_reasoning_model(
        work_root, gateway_ip, real_pi_image, monkeypatch, capsys, compat=False)
    assert res.returncode != 0 and verdict["ok"] is False, verdict
    assert "developer" in _roles(endpoint)
    # with `compat: {supportsDeveloperRole: false}` on the model, the same prompt goes out as
    # `system`: the ping passes and the endpoint never saw a `developer` message
    res, verdict, endpoint = _ping_reasoning_model(
        work_root, gateway_ip, real_pi_image, monkeypatch, capsys, compat=True)
    assert res.returncode == 0, res.stdout + res.stderr
    assert verdict["ok"] is True, verdict
    roles = _roles(endpoint)
    assert "system" in roles and "developer" not in roles
