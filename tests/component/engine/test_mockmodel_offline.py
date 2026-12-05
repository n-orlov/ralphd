"""mockagent and mockmodel need no route out and no credential.

Both run as real processes in a minimal environment with no variable named like a credential,
started through `tests/no_route.py`. That launcher installs a seccomp filter the kernel applies
to the process and to everything below it (a shell, `python -I`, `env -i`, a native binary), so
none of them can `connect` anywhere or send a datagram to an address of its own choosing. A
start-up guard (`sitecustomize` first on `PYTHONPATH`, an audit hook on each socket connect and
name lookup) also records any attempt a Python process makes outside loopback.

The proof nodes come first. One shows that Python's connect and name lookup are refused and
recorded. The other runs a mockagent scenario whose `run_shell` step probes a listener this
test owns (on a non-loopback address where the host has one), once unguarded, which reaches
it, and once guarded, which does not. Then a mockagent scenario on two front-ends and a
mockmodel scenario over its three shapes must each complete under the guard with an empty
attempt log. The credential check reads the running mockmodel's own `/proc/<pid>/environ`, and
mockagent's from its observation log. The last nodes show that mockmodel refuses to bind outside
loopback and serves on each loopback host its docs accept, `::1` included.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path

import pytest

from ralphd.engine import router
from ralphd.testing.mockagent import observe
from ralphd.testing.mockmodel.server import MockModel
from tests.event_wait import scaled

REPO = Path(__file__).resolve().parents[3]
NO_ROUTE = [sys.executable, str(REPO / "tests" / "no_route.py")]
WORKER_PROMPT = "Role: Worker\n\n## Task assigned this iteration\n\n- **id**: 007\n"
CREDENTIAL_NAME = re.compile(
    r"(KEY|TOKEN|SECRET|PASSW|CREDENTIAL|AUTH|BEARER|COOKIE)|^(AWS_|ANTHROPIC_|OPENAI_|AIGW_|"
    r"CODEX_|CLAUDE_|GITHUB_|GH_|JENKINS_)", re.IGNORECASE)

GUARD = '''
import json, os, sys

_LOG = os.environ["NO_ROUTE_LOG"]
_LOOPBACK = {"127.0.0.1", "::1", "localhost"}


def _hook(event, args):
    if event == "socket.connect" or event == "socket.sendto":
        host = args[1][0] if isinstance(args[1], tuple) else None
    elif event in ("socket.getaddrinfo", "socket.gethostbyname"):
        host = args[0]
    else:
        return
    if isinstance(host, bytes):
        host = host.decode()
    if host is None or host in _LOOPBACK:      # a unix socket path or a loopback address
        return
    with open(_LOG, "a") as fh:
        fh.write(json.dumps({"event": event, "host": str(host), "pid": os.getpid()}) + "\\n")
    raise PermissionError(f"no route out: {event} {host}")


sys.addaudithook(_hook)
'''


def _guarded_env(tmp: Path, **extra) -> dict:
    guard = tmp / "guard"
    guard.mkdir(exist_ok=True)
    (guard / "sitecustomize.py").write_text(GUARD)
    (tmp / "home").mkdir(exist_ok=True)
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp / "home"),
           "PYTHONPATH": f"{guard}{os.pathsep}{REPO / 'src'}",
           "NO_ROUTE_LOG": str(tmp / "no-route.jsonl")}
    env.update(extra)
    assert not [k for k in env if CREDENTIAL_NAME.search(k)], sorted(env)
    return env


def _attempts(tmp: Path) -> list[dict]:
    log = tmp / "no-route.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


@pytest.fixture
def listener():
    """A TCP listener on every address of this host that counts the connections it accepts.
    ``targets`` holds this host's non-loopback address (when it has a route) and loopback."""
    srv = socket.create_server(("0.0.0.0", 0))
    srv.settimeout(0.2)
    accepted: list[str] = []
    done = threading.Event()

    def serve():
        while not done.is_set():
            try:
                conn, peer = srv.accept()
            except OSError:
                continue
            accepted.append(peer[0])
            conn.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    targets = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))          # picks a source address, sends nothing
            if probe.getsockname()[0] != "0.0.0.0":
                targets.append(probe.getsockname()[0])
    except OSError:
        pass                                          # no route on this host: loopback only
    try:
        yield {"port": srv.getsockname()[1], "targets": [*targets, "127.0.0.1"],
               "accepted": accepted}
    finally:
        done.set()
        thread.join(5)
        srv.close()


def _run_mockagent(tmp: Path, name: str, scenario: str, frontend: str, argv: list[str],
                   guarded: bool = True) -> tuple[subprocess.CompletedProcess, Path]:
    run = tmp / name
    (run / "ws").mkdir(parents=True)
    env = _guarded_env(
        tmp, RALPHD_RUN_DIR=str(run), RALPHD_WORKSPACE_DIR=str(run / "ws"),
        MOCKAGENT_FRONTEND=frontend, MOCKAGENT_SCENARIO=scenario,
        MOCKAGENT_OBSERVE=str(run / "observed.jsonl"))
    cmd = [sys.executable, "-m", "ralphd.testing.mockagent", *argv]
    proc = subprocess.run([*NO_ROUTE, *cmd] if guarded else cmd, env=env, cwd=run / "ws",
                          input=WORKER_PROMPT, capture_output=True, text=True, timeout=60)
    return proc, run


def _post(url: str, path: str, body: dict) -> dict:
    req = urllib.request.Request(url + path, data=json.dumps(body).encode(), method="POST")
    with urllib.request.urlopen(req, timeout=scaled(20)) as resp:
        return json.loads(resp.read())


def test_the_guard_refuses_a_connect_and_a_lookup_outside_loopback(tmp_path):
    probe = ("import socket\n"
             "for call in (lambda: socket.create_connection(('192.0.2.1', 80), timeout=2),\n"
             "             lambda: socket.getaddrinfo('example.invalid', 80)):\n"
             "    try:\n"
             "        call()\n"
             "    except PermissionError as e:\n"
             "        print('refused', e)\n"
             "    else:\n"
             "        print('LEAK')\n")
    proc = subprocess.run([*NO_ROUTE, sys.executable, "-c", probe], env=_guarded_env(tmp_path),
                          capture_output=True, text=True, timeout=30)
    assert proc.stdout.count("refused") == 2 and "LEAK" not in proc.stdout, proc
    assert [a["host"] for a in _attempts(tmp_path)] == ["192.0.2.1", "example.invalid"]


def test_the_guard_refuses_connects_below_mockagent_run_shell(tmp_path, listener):
    port, targets = listener["port"], listener["targets"]
    lines = []
    for host in targets:
        connect = f"import socket; socket.create_connection(({host!r}, {port}), timeout=2)"
        for label, cmd in (
                ("bash", f"bash -c 'echo x > /dev/tcp/{host}/{port}'"),
                ("python-I", f"{sys.executable} -I -c \"{connect}\""),
                ("env-i", f"env -i /bin/bash -c 'echo x > /dev/tcp/{host}/{port}'")):
            lines.append(f"if {cmd} 2>>probe.err; then echo 'REACHED {label} {host}' >> probe.txt;"
                         f" else echo 'REFUSED {label} {host}' >> probe.txt; fi")
    scenario = tmp_path / "probe.yaml"
    scenario.write_text(json.dumps({"name": "probe", "phases": {"worker": [
        {"tool_call": {"name": "bash", "args": {"command": "probe"},
                       "run": "\n".join(lines)}},
        {"claim": "complete"}]}}))
    probes = 3 * len(targets)

    proc, run = _run_mockagent(tmp_path, "control", str(scenario), "pi",
                               ["-p", "--mode", "json"], guarded=False)
    assert proc.returncode == 0, proc.stderr
    reached = (run / "ws" / "probe.txt").read_text().splitlines()
    assert [ln.split()[0] for ln in reached] == ["REACHED"] * probes, reached
    assert len(listener["accepted"]) == probes        # the probe is a real connect

    proc, run = _run_mockagent(tmp_path, "guarded", str(scenario), "pi",
                               ["-p", "--mode", "json"])
    assert proc.returncode == 0, proc.stderr
    assert '"task_id": "007"' in proc.stdout.replace('\\"', '"')
    refused = (run / "ws" / "probe.txt").read_text().splitlines()
    assert [ln.split()[0] for ln in refused] == ["REFUSED"] * probes, refused
    assert "Operation not permitted" in (run / "ws" / "probe.err").read_text()
    assert len(listener["accepted"]) == probes        # nothing more arrived


def test_mockagent_completes_its_scenario_with_no_route_out_and_no_credential(tmp_path):
    for frontend, argv in (("pi", ["-p", "--mode", "json"]), ("codex", ["exec", "--json"])):
        proc, run = _run_mockagent(tmp_path, frontend, "hat-worker", frontend, argv)
        assert proc.returncode == 0, proc.stderr
        assert '"task_id": "007"' in proc.stdout.replace('\\"', '"')  # the claim, from the file
        assert (run / "ws" / "out" / "task-007.txt").is_file()          # the file_edit step ran
        invocations = observe.read(str(run / "observed.jsonl"))
        assert [i["hat"] for i in invocations] == ["worker"]
        assert [e["argv"][-1] for e in invocations[0]["execs"]
                if e["via"] == "spawn"] == ["echo checking"]           # run_shell ran, guarded
        assert not [n for n in invocations[0]["env_names"] if CREDENTIAL_NAME.search(n)]
    assert _attempts(tmp_path) == []


def test_mockmodel_completes_its_scenario_with_no_route_out_and_no_credential(tmp_path):
    port_file = tmp_path / "port"
    proc = subprocess.Popen(
        [*NO_ROUTE, sys.executable, "-m", "ralphd.testing.mockmodel", "serve", "--scenario", "hat-router",
         "--port-file", str(port_file)], env=_guarded_env(tmp_path), stdout=subprocess.PIPE,
        text=True)
    try:
        assert proc.stdout.readline().startswith("mockmodel listening on http://127.0.0.1:")
        url = f"http://127.0.0.1:{port_file.read_text()}"
        environ = Path(f"/proc/{proc.pid}/environ").read_bytes().split(b"\0")
        names = [e.split(b"=", 1)[0].decode() for e in environ if e]
        assert names and not [n for n in names if CREDENTIAL_NAME.search(n)], names
        prompt = router._task_selection_prompt(
            [{"id": "001", "title": "a", "successCriteria": "x"},
             {"id": "002", "title": "b", "successCriteria": "y"}], "001")
        picks = [
            json.loads(_post(url, "/v1/responses", {"input": prompt})["output"][-1][
                "content"][0]["text"]),
            json.loads(_post(url, "/v1/messages", {"messages": [
                {"role": "user", "content": prompt}]})["content"][-1]["text"]),
            json.loads(_post(url, "/model/m.v1/converse", {"messages": [
                {"role": "user", "content": [{"text": prompt}]}]})["output"]["message"][
                "content"][-1]["text"])]
        assert [p["candidate_id"] for p in picks] == ["002"] * 3
    finally:
        proc.terminate()
        proc.wait(10)
    assert _attempts(tmp_path) == []


def test_mockmodel_refuses_to_bind_outside_loopback(tmp_path, listener):
    for host in ["0.0.0.0", "::", *listener["targets"][:-1]]:
        proc = subprocess.run(
            [sys.executable, "-m", "ralphd.testing.mockmodel", "serve", "--host", host],
            env=_guarded_env(tmp_path), capture_output=True, text=True, timeout=30)
        assert proc.returncode == 2, (host, proc)
        assert "loopback only" in proc.stderr and "listening" not in proc.stdout, (host, proc)
        with pytest.raises(ValueError, match="loopback only"):
            MockModel(host=host)
    with MockModel(host="localhost") as mm:
        assert mm.url.startswith("http://127.0.0.1:")


def _host_binds_ipv6_loopback() -> bool:
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
            s.bind(("::1", 0))
        return True
    except OSError:
        return False


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.2", "localhost", "::1"])
def test_mockmodel_serves_on_each_loopback_host_the_docs_accept(tmp_path, host):
    """docs/testing.md: ``--host`` takes a loopback address or ``localhost``. An IPv6 loopback
    (``::1``) is served over an AF_INET6 socket, with the address bracketed in the URL. Where the
    host itself cannot bind ``::1`` (IPv6 switched off), the CLI says so and exits 1 with no
    traceback and no port file, instead of crashing."""
    port_file = tmp_path / "port"
    cmd = [*NO_ROUTE, sys.executable, "-m", "ralphd.testing.mockmodel", "serve",
           "--scenario", "hat-router", "--host", host, "--port-file", str(port_file)]
    if host == "::1" and not _host_binds_ipv6_loopback():
        proc = subprocess.run(cmd, env=_guarded_env(tmp_path), capture_output=True, text=True,
                              timeout=30)
        assert proc.returncode == 1, proc
        assert "cannot bind ::1" in proc.stderr and "Traceback" not in proc.stderr, proc
        assert not port_file.exists()
        return
    proc = subprocess.Popen(cmd, env=_guarded_env(tmp_path), stdout=subprocess.PIPE, text=True)
    try:
        line = proc.stdout.readline()
        authority = {"localhost": "127.0.0.1", "::1": "[::1]"}.get(host, host)
        url = f"http://{authority}:{port_file.read_text()}"
        assert line.strip() == f"mockmodel listening on {url}", line
        reply = _post(url, "/v1/messages", {"messages": [{"role": "user", "content": "hi"}]})
        assert reply["type"] == "message" and reply["content"], reply
    finally:
        proc.terminate()
        proc.wait(10)
    with MockModel(host=host) as mm:
        assert mm.url == f"http://{authority}:{mm.port}"
        assert _post(mm.url, "/v1/messages", {"messages": [{"role": "user", "content": "hi"}]})[
            "content"]
    assert _attempts(tmp_path) == []
