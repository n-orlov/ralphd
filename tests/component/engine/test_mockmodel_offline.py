"""mockagent and mockmodel need no route out and no credential.

Both run as real processes in a minimal environment: no variable named like a credential, and a
start-up guard (`sitecustomize` first on `PYTHONPATH`, an audit hook on every socket connect
and name lookup) that refuses any address outside loopback and records the attempt. A
node first proves the guard refuses (a connect to a documentation-range address, a name
lookup), then runs a mockagent scenario on two front-ends and a mockmodel scenario over its
three shapes, and requires that each completed with an empty attempt log. The credential
check reads the running mockmodel's own `/proc/<pid>/environ`, and mockagent's from its
observation log.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

from ralphd.engine import router
from ralphd.testing.mockagent import observe

REPO = Path(__file__).resolve().parents[3]
CREDENTIAL_NAME = re.compile(
    r"(KEY|TOKEN|SECRET|PASSW|CREDENTIAL|AUTH|BEARER|COOKIE)|^(AWS_|ANTHROPIC_|OPENAI_|AIGW_|"
    r"CODEX_|CLAUDE_|GITHUB_|GH_|JENKINS_)", re.IGNORECASE)

GUARD = '''
import json, os, sys

_LOG = os.environ["NO_ROUTE_LOG"]
_LOOPBACK = {"127.0.0.1", "::1", "localhost", "0.0.0.0", "::"}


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


def _post(url: str, path: str, body: dict) -> dict:
    req = urllib.request.Request(url + path, data=json.dumps(body).encode(), method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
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
    proc = subprocess.run([sys.executable, "-c", probe], env=_guarded_env(tmp_path),
                          capture_output=True, text=True, timeout=30)
    assert proc.stdout.count("refused") == 2 and "LEAK" not in proc.stdout, proc
    assert [a["host"] for a in _attempts(tmp_path)] == ["192.0.2.1", "example.invalid"]


def test_mockagent_completes_its_scenario_with_no_route_out_and_no_credential(tmp_path):
    for frontend, argv in (("pi", ["-p", "--mode", "json"]), ("codex", ["exec", "--json"])):
        run = tmp_path / frontend
        (run / "ws").mkdir(parents=True)
        env = _guarded_env(
            tmp_path, RALPHD_RUN_DIR=str(run), RALPHD_WORKSPACE_DIR=str(run / "ws"),
            MOCKAGENT_FRONTEND=frontend, MOCKAGENT_SCENARIO="hat-worker",
            MOCKAGENT_OBSERVE=str(run / "observed.jsonl"))
        proc = subprocess.run(
            [sys.executable, "-m", "ralphd.testing.mockagent", *argv], env=env, cwd=run / "ws",
            input="Role: Worker\n\n## Task assigned this iteration\n\n- **id**: 007\n",
            capture_output=True, text=True, timeout=60)
        assert proc.returncode == 0, proc.stderr
        assert '"task_id": "007"' in proc.stdout.replace('\\"', '"')   # the claim, from the file
        assert (run / "ws" / "out" / "task-007.txt").is_file()          # the file_edit step ran
        invocations = observe.read(str(run / "observed.jsonl"))
        assert [i["hat"] for i in invocations] == ["worker"]
        assert not [n for n in invocations[0]["env_names"] if CREDENTIAL_NAME.search(n)]
    assert _attempts(tmp_path) == []


def test_mockmodel_completes_its_scenario_with_no_route_out_and_no_credential(tmp_path):
    port_file = tmp_path / "port"
    proc = subprocess.Popen(
        [sys.executable, "-m", "ralphd.testing.mockmodel", "serve", "--scenario", "hat-router",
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
