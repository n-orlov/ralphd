"""The labelling proxy and the reaps, with real runs on the isolated daemon (PRD A.7).

`ralphctl start --allow-docker` starts the job; a scripted hat (mockagent) runs a probe in it, as the
agent, which creates containers through the job's own docker socket. The test then looks at them in
the daemon: how they are labelled, and which of them the end of the run, `stop` and `rm` remove.

Everything runs on the isolated daemon (`tests/e2e/isolated_docker.py`), and one unrelated container
runs there from the first case to the last.
"""

from __future__ import annotations

import json
import os
import secrets
from pathlib import Path

import pytest

from tests.conftest import call_ralphctl_in_process
from tests.docker_run_report import assert_run_verified
from tests.e2e import isolated_docker
from tests.e2e.isolated_docker import (  # noqa: F401  (pytest fixtures)
    assert_isolated,
    isolated_daemon,
    isolated_env,
    isolated_job_image,
)
from tests.e2e.test_docker_proxy_images_docker import _build_derived
from tests.event_wait import scaled, wait_for_event

pytestmark = pytest.mark.docker

SIBLING_IMAGE = "busybox:stable"
RAW_SOCKET = "/run/ralphd-docker/host.sock"
PROXY_SOCKET = "/run/ralphd-docker-proxy/docker.sock"

# The job: one task, whose worker runs the probe, then a review that passes it.
HAT = {"name": "docker-proxy-probe", "phases": {
    "planning": [{"claim": {"tasks": [
        {"id": "001", "title": "probe docker", "successCriteria": "the probe ran"}]}}],
    "worker": [{"tool_call": {"name": "bash", "args": {"command": "python3 probe.py"},
                              "run": True}},
               {"claim": "complete"}],
    "review": [{"claim": {"verdict": "verified"}}],
}}

# What every probe starts with. It runs in the job's workspace, as the agent, and writes what it
# found to `probe.json`, also when a step of it fails.
PROBE_HEAD = f"""\
import http.client, json, os, socket, stat, subprocess, traceback

RID = os.environ["RALPHD_RUN_ID"]
IMAGE = "{SIBLING_IMAGE}"
RAW_SOCKET = "{RAW_SOCKET}"
PROXY_SOCKET = "{PROXY_SOCKET}"
found = {{}}


def docker(*argv):
    res = subprocess.run(["docker", *argv], capture_output=True, text=True, timeout=50)
    if res.returncode != 0:
        raise RuntimeError(f"docker {{argv}}: {{res.returncode}} {{res.stderr}}")
    return res.stdout.strip()


def run_sibling(*args):
    return docker("run", "-d", *args, IMAGE, "sleep", "900")


def labels(ref):
    return json.loads(docker("inspect", "--format", "{{{{json .Config.Labels}}}}", ref))


def connect(path):
    s = socket.socket(socket.AF_UNIX)
    try:
        s.connect(path)
        return "connected"
    except OSError as exc:
        return type(exc).__name__
    finally:
        s.close()


def owner_and_mode(path):
    st = os.stat(path)
    return [st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)]


class Api(http.client.HTTPConnection):
    def __init__(self):
        super().__init__("docker", timeout=50)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(50)
        self.sock.connect("/var/run/docker.sock")


def api(method, path, body=None):
    conn = Api()
    conn.request(method, path, body=None if body is None else json.dumps(body),
                 headers={{"Content-Type": "application/json"}})
    res = conn.getresponse()
    data = res.read()
    if res.status >= 300:
        raise RuntimeError(f"{{method}} {{path}}: {{res.status}} {{data!r}}")
    return json.loads(data) if data else None


def probe():
"""

PROBE_TAIL = """

try:
    probe()
except Exception:
    found["error"] = traceback.format_exc()
with open("probe.json", "w") as out:
    json.dump(found, out)
"""

# A.7 (1): what a default run makes of four ways to create a container
BY_DEFAULT = """\
    found["unlabelled"] = run_sibling()
    other = api("POST", "/v1.44/containers/create", {
        "Image": IMAGE, "Cmd": ["sleep", "900"],
        "Labels": {"ralphd.run": "another-run", "ralphd.role": "sibling"}})["Id"]
    api("POST", f"/v1.44/containers/{other}/start")
    found["other_run"] = other
    found["labelled"] = run_sibling("--label", f"ralphd.run={RID}",
                                    "--label", "ralphd.role=sibling")
    found["labelled_labels"] = labels(found["labelled"])
    found["restarting"] = run_sibling("--restart", "always")
"""

# A.7 (2): a sibling with the socket creates a container of its own. It runs the job's image, which
# has a docker client.
THROUGH_A_SIBLING = """\
    mounting = f"{RID}-mounting"
    with open("job-image") as ref:
        job_image = ref.read()
    found["inner"] = docker(
        "run", "--name", mounting, "-v", "/var/run/docker.sock:/var/run/docker.sock",
        "--entrypoint", "docker", job_image, "run", "-d", IMAGE, "sleep", "900")
    found["mounting"] = docker("inspect", "--format", "{{.Id}}", mounting)
    found["mounting_labels"] = labels(mounting)
    found["inner_labels"] = labels(found["inner"])
    found["mounting_sources"] = [m["Source"] for m in json.loads(
        docker("inspect", "--format", "{{json .Mounts}}", mounting))]
"""

# A.7 (4): the two sockets as the agent finds them, and one create
THE_SOCKETS = """\
    found["uid"] = os.getuid()
    found["groups"] = os.getgroups()
    found["raw"] = connect(RAW_SOCKET)
    found["raw_dir"] = owner_and_mode(os.path.dirname(RAW_SOCKET))
    found["proxy_socket"] = owner_and_mode(PROXY_SOCKET)
    found["unlabelled"] = run_sibling()
    found["unlabelled_labels"] = labels(found["unlabelled"])
"""

# The credentials' setup script tries the raw socket too, before the proxy runs.
SETUP_SCRIPT = f"""\
#!/bin/sh
exec python3 - > /workspace/setup.json <<'EOF'
import json, os, socket
s = socket.socket(socket.AF_UNIX)
try:
    s.connect("{RAW_SOCKET}")
    raw = "connected"
except OSError as exc:
    raw = type(exc).__name__
print(json.dumps({{"raw": raw, "uid": os.getuid(), "groups": os.getgroups()}}))
EOF
"""


# --- images -----------------------------------------------------------------------------------

def _with_scripted_hat(daemon, base: str, tag: str, user: str) -> str:
    """`base` with mockagent's launchers ahead of the real agents on `PATH`."""
    ctx = daemon.new_dir("m")
    (ctx / "Dockerfile").write_text(
        f"FROM {base}\n"
        "USER root\n"
        "RUN python3 -m ralphd.testing.mockagent launchers /usr/local/bin\n"
        + (f"USER {user}\n" if user else ""))
    daemon.inner("build", "-t", tag, str(ctx), timeout=300)
    return tag


@pytest.fixture(scope="module")
def shipped(isolated_daemon, isolated_job_image) -> str:
    return _with_scripted_hat(isolated_daemon, isolated_docker.BASE_TAG,
                              "ralphd:isolated-scripted", "")


@pytest.fixture(scope="module")
def derived(isolated_daemon, isolated_job_image) -> str:
    return _with_scripted_hat(isolated_daemon, _build_derived(isolated_daemon),
                              "ralphd:isolated-scripted-derived", "1000")


@pytest.fixture(scope="module")
def sibling_image(isolated_daemon) -> str:
    isolated_daemon.load(SIBLING_IMAGE)
    return SIBLING_IMAGE


# --- the unrelated container ------------------------------------------------------------------

def _identity(daemon, cid: str) -> str:
    return daemon.inner("inspect", "--format", "{{.Id}} {{.State.StartedAt}} {{.State.Running}}",
                        cid, check=False).stdout.strip()


@pytest.fixture(scope="module")
def unrelated(isolated_daemon, sibling_image) -> tuple[str, str]:
    cid = isolated_daemon.inner(
        "run", "-d", "--label", "ralphd.run=unrelated-run", "--label", "ralphd.role=sibling",
        sibling_image, "sleep", "100000").stdout.strip()
    identity = _identity(isolated_daemon, cid)
    assert identity.startswith(cid) and identity.endswith(" true")
    return cid, identity


@pytest.fixture(autouse=True)
def unrelated_keeps_running(isolated_daemon, unrelated):
    cid, identity = unrelated
    assert _identity(isolated_daemon, cid) == identity
    yield
    assert _identity(isolated_daemon, cid) == identity


# --- a job ------------------------------------------------------------------------------------

class Job:
    """One run of a scripted job with docker access, and the containers it leaves."""

    def __init__(self, daemon, capsys):
        self.daemon = daemon
        self.capsys = capsys
        self.run_id = f"proxy-{secrets.token_hex(4)}"
        self.workspace = daemon.new_dir("w")
        self.workspace.chmod(0o777)        # the agent's uid need not be the test's

    def cli(self, *argv: str):
        # `isolated_env` points this process's environment at the daemon and at a registry in it
        res = call_ralphctl_in_process(list(argv), env=dict(os.environ), capsys=self.capsys)
        assert res.returncode == 0, f"ralphctl {argv}: {res.stdout}\n{res.stderr}"
        return res

    @property
    def run_dir(self):
        return Path(os.environ["RALPHD_REGISTRY"]) / "runs" / self.run_id

    def run(self, image: str, probe: str, *extra: str) -> dict:
        """Start the job on `image`, wait until it has ended and its engine is gone, and give back
        what the probe found."""
        daemon = self.daemon
        (self.workspace / "hat.json").write_text(json.dumps(HAT))
        (self.workspace / "job-image").write_text(image)
        (self.workspace / "probe.py").write_text(PROBE_HEAD + probe + PROBE_TAIL)
        prd = daemon.new_dir("p") / "prd.md"
        prd.write_text("# Probe\n\nRun the probe.\n")
        self.cli("start", "--prd", str(prd), "--llm", "none", "--run-id", self.run_id,
                      "--image", image, "--api-bind", daemon.address,
                      "--workspace", str(self.workspace), "--allow-docker",
                      "--iterations", "8", "--env", "MOCKAGENT_SCENARIO=/workspace/hat.json",
                      *extra)
        container = json.loads((self.run_dir / "host.json").read_text())["container"]
        assert_isolated(daemon, container)

        def ended():
            res = daemon.inner("inspect", "--format", "{{.State.Running}}", container)
            return True if res.stdout.strip() == "false" else None

        def account() -> str:
            logs = daemon.inner("logs", "--tail", "100", container, check=False)
            return f"{logs.stdout[-3000:]}{logs.stderr[-3000:]}"

        try:
            wait_for_event(ended, what="the job's engine to end", bound=scaled(240), interval=0.5)
        except TimeoutError as exc:
            raise AssertionError(f"{exc}: {account()}") from exc
        assert_run_verified(json.loads((self.run_dir / "status.json").read_text()), self.run_dir,
                            container=container)
        found = json.loads((self.workspace / "probe.json").read_text())
        assert "error" not in found, found["error"]
        return found

    def labels_event(self) -> dict:
        events = [json.loads(line)
                  for line in (self.run_dir / "events.jsonl").read_text().splitlines()]
        (event,) = [e for e in events if e["type"] == "docker_access.labels"]
        return event

    def labels(self, cid: str) -> dict:
        res = self.daemon.inner("inspect", "--format", "{{json .Config.Labels}}", cid)
        return json.loads(res.stdout)

    def exists(self, cid: str) -> bool:
        res = self.daemon.inner("inspect", "--type", "container", "--format", "{{.Id}}", cid,
                                check=False)
        return res.returncode == 0

    def running(self, cid: str) -> bool:
        res = self.daemon.inner("inspect", "--format", "{{.State.Running}}", cid, check=False)
        return res.stdout.strip() == "true"


@pytest.fixture
def job(isolated_env, sibling_image, capsys) -> Job:
    return Job(isolated_env, capsys)


# --- the cases --------------------------------------------------------------------------------

def test_by_default_a_run_labels_every_create_and_reaps_only_its_labelled_sibling(job, shipped):
    found = job.run(shipped, BY_DEFAULT)
    assert job.labels_event()["reap"] == "caller"
    kept = [found["unlabelled"], found["other_run"], found["restarting"]]

    def assert_kept():
        for cid in kept:
            assert job.running(cid), cid
            labels = job.labels(cid)
            assert labels["ralphd.run"] == job.run_id
            assert labels["ralphd.reap"] == "no"

    # the run has ended
    assert_kept()
    assert found["labelled_labels"]["ralphd.run"] == job.run_id
    assert found["labelled_labels"]["ralphd.reap"] == "yes"
    assert not job.exists(found["labelled"])

    job.cli("stop", job.run_id)
    assert not job.exists(f"ralphd-{job.run_id}")
    assert_kept()

    job.cli("rm", job.run_id, "--yes")
    assert not job.run_dir.exists()
    assert_kept()


def test_under_all_the_run_and_rm_reap_what_siblings_create(job, shipped):
    found = job.run(shipped, THROUGH_A_SIBLING, "--docker-reap", "all")
    assert job.labels_event()["reap"] == "all"
    # the sibling was given the proxy's socket, so what it created is labelled
    assert [s.endswith(f"/sockets/{job.run_id}/docker.sock")
            for s in found["mounting_sources"]] == [True], found["mounting_sources"]
    for name in ("mounting", "inner"):
        labels = found[f"{name}_labels"]
        assert labels["ralphd.run"] == job.run_id, name
        assert labels["ralphd.role"] == "sibling", name
        assert labels["ralphd.reap"] == "yes", name
        assert not job.exists(found[name]), name

    # the engine is gone, its job container is not: `rm` reaps on its own
    labelled = ["--label", f"ralphd.run={job.run_id}", "--label", "ralphd.role=sibling"]
    late = [job.daemon.inner("run", "-d", *labelled, SIBLING_IMAGE, "sleep", "900").stdout.strip(),
            job.daemon.inner("create", *labelled, SIBLING_IMAGE, "true").stdout.strip()]
    assert all(job.exists(cid) for cid in late)
    job.cli("rm", job.run_id, "--yes", "--force")
    assert not any(job.exists(cid) for cid in late)
    assert not job.exists(f"ralphd-{job.run_id}")


@pytest.mark.parametrize("image_name,mode", [("shipped", "enforced"), ("derived", "unprotected")])
def test_the_raw_socket_is_shut_to_the_agent_where_the_image_allows_it(
        request, job, image_name, mode):
    image = request.getfixturevalue(image_name)
    creds = job.daemon.new_dir("s")
    (creds / "setup.sh").write_text(SETUP_SCRIPT)
    found = job.run(image, THE_SOCKETS, "--creds", str(creds))
    setup = json.loads((job.workspace / "setup.json").read_text())

    assert job.labels_event()["mode"] == mode
    raw_gid = os.stat(job.daemon.socket).st_gid
    assert found["uid"] == setup["uid"] == 1000
    # both hold the socket's group: what shuts them out is the directory, not the socket's mode
    assert raw_gid in found["groups"] and raw_gid in setup["groups"]
    assert found["proxy_socket"] == [found["uid"], raw_gid, 0o660]
    if mode == "enforced":
        assert found["raw_dir"][0] == 0 and found["raw_dir"][2] == 0o700, found["raw_dir"]
        assert found["raw"] == setup["raw"] == "PermissionError"
    else:
        assert found["raw"] == setup["raw"] == "connected"
    assert found["unlabelled_labels"]["ralphd.run"] == job.run_id
