"""The controller's report step runs in containers (PRD E.6, steer 007, docs/ci.md "The report step"):
ci/jenkins-report.sh calls no interpreter of the agent. Its merge, summary and counts run in the
pinned python image and Allure's Java in a digest-pinned multi-arch JRE image, each through
ci/jenkins-step.sh with `--user`.

The script runs for real over fixture lane results. PATH holds a `python3`, `python` and `java`
trap that records any call and exits non-zero, and a `docker` stub that records its arguments and
runs the inner command locally (the interpreter by absolute path, so the trap never answers it).
A copy of the script with one step planted back onto the host's python3 hits the trap, and a copy
with a failing step names it on the console."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
PY_IMAGE = "python:3.12.3@sha256:" + "ab" * 32
WHEELHOUSE = "/opt/wheelhouse-under-test"
TRAPPED = ("python3", "python", "java")

DOCKER_STUB = f"""#!{sys.executable}
import json, os, subprocess, sys
log = os.environ["FAKE_DOCKER_LOG"]
args = sys.argv[1:]
with open(log, "a") as fh:
    fh.write(json.dumps(args) + "\\n")
if args[:1] != ["run"]:
    sys.exit(0)
i, env, cwd = 1, dict(os.environ), None
valued = {{"--user", "-e", "-v", "-w", "--name", "--label"}}
while i < len(args) and args[i].startswith("-"):
    flag = args[i]
    if flag in valued:
        value = args[i + 1]
        i += 2
        if flag == "-e":
            key, _, val = value.partition("=")
            env[key] = val if "=" in value else os.environ.get(key, "")
        elif flag == "-w":
            cwd = value
    else:
        i += 1
image, command = args[i], args[i + 1:]
if os.environ.get("FAKE_DOCKER_FAIL") == image:
    sys.exit(int(os.environ.get("FAKE_DOCKER_FAIL_CODE", "125")))
if command and command[0] in ("python", "python3"):
    command = [{sys.executable!r}] + command[1:]
sys.exit(subprocess.run(command, env=env, cwd=cwd).returncode)
"""


def _executable(path: Path, text: str) -> Path:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.fixture
def agent(tmp_path):
    """An agent that offers docker (a stub) and traps every interpreter the report must not use."""
    bindir = tmp_path / "agent-bin"
    bindir.mkdir()
    traps = tmp_path / "trap-calls.log"
    for name in TRAPPED:
        _executable(bindir / name, f'#!/bin/sh\necho "{name} $*" >> "{traps}"\nexit 97\n')
    _executable(bindir / "docker", DOCKER_STUB)
    return bindir, traps


def _lane_results(workspace: Path) -> None:
    src = workspace / ".lanes" / "unit-01" / "src"
    results = src / "allure-results-unit-01"
    results.mkdir(parents=True)
    for i, status in enumerate(("passed", "passed", "failed")):
        (results / f"{i}-result.json").write_text(json.dumps({
            "uuid": f"0000000{i}-0000-0000-0000-000000000000", "historyId": f"h{i}",
            "name": f"t{i}", "fullName": f"fixture.t{i}", "status": status, "stage": "finished",
            "start": 1000, "stop": 2000,
            "labels": [{"name": "parentSuite", "value": "unit"}, {"name": "suite", "value": "m"}]}))
    (src / "junit-unit-01.xml").write_text(
        '<?xml version="1.0"?><testsuites><testsuite name="pytest" tests="3" failures="1" '
        'errors="0" skipped="0" time="1.0">'
        + "".join(f'<testcase classname="tests.unit.m" name="t{i}" time="0.1"/>' for i in range(3))
        + "</testsuite></testsuites>")


def _seed_allure_cache(root: Path, repo: Path) -> Path:
    """A tool cache holding a 'verified' fake Allure CLI, as scripts/allure_report.sh reuses it."""
    text = (repo / "scripts" / "allure_report.sh").read_text()
    version = re.search(r'^ALLURE_VERSION="([^"]+)"', text, re.M).group(1)
    sha = re.search(r'^ALLURE_SHA256="([0-9a-f]+)"', text, re.M).group(1)
    cli = root / "allure" / version / "x64"
    (cli / "bin").mkdir(parents=True)
    (cli / ".verified").write_text(sha)
    _executable(cli / "bin" / "allure", '#!/bin/sh\nmkdir -p "$4"\necho ok > "$4/index.html"\n')
    return root


def _scratch_repo(tmp_path: Path) -> Path:
    """A copy of the files the report runs, so a test can plant a change in one of them."""
    copy = tmp_path / "repo-copy"
    for rel in ("ci/jenkins-report.sh", "ci/jenkins-step.sh", "ci/merge_junit.py",
                "scripts/allure_summary.py", "scripts/allure_report.sh"):
        (copy / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO / rel, copy / rel)
    return copy


def _run_report(tmp_path, agent, repo: Path = REPO, *, extra_env=None, args=()):
    bindir, traps = agent
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _lane_results(workspace)
    cache = _seed_allure_cache(tmp_path / "tool-cache", repo)
    log = tmp_path / "docker-calls.log"
    env = {
        "PATH": f"{bindir}{os.pathsep}/usr/bin{os.pathsep}/bin",
        "HOME": str(tmp_path / "home"), "PY_IMAGE": PY_IMAGE, "WHEELHOUSE": WHEELHOUSE,
        "ALLURE_TOOL_CACHE": str(cache), "FAKE_DOCKER_LOG": str(log), "LINT_RESULT": "passing",
        **(extra_env or {}),
    }
    proc = subprocess.run([str(repo / "ci" / "jenkins-report.sh"), *args], cwd=workspace, env=env,
                          capture_output=True, text=True, timeout=120)
    calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    trapped = traps.read_text().splitlines() if traps.exists() else []
    return proc, workspace, calls, trapped


def _image_of(call: list[str]) -> str:
    """The image a recorded `docker run` names: the first word after the options and their values."""
    valued = {"--user", "-e", "-v", "-w", "--name", "--label"}
    i = 1
    while call[i].startswith("-"):
        i += 2 if call[i] in valued else 1
    return call[i]


def test_the_report_never_calls_an_interpreter_of_the_agent(tmp_path, agent):
    proc, workspace, calls, trapped = _run_report(tmp_path, agent)
    assert proc.returncode == 0, proc.stderr
    assert trapped == [], f"the report called a host interpreter: {trapped}"
    assert (workspace / "junit" / "junit-merged.xml").is_file()
    assert (workspace / "ci-summary" / "counts.txt").read_text().split() == [
        "pass=2", "fail=1", "skip=0", "flaky=0"]
    assert "Test results by tier" in (workspace / "ci-summary" / "summary.md").read_text()
    assert (workspace / "ci-summary" / "index.html").is_file()
    assert (workspace / "allure-report" / "index.html").is_file()
    assert proc.stdout.split()[-4:] == ["pass=2", "fail=1", "skip=0", "flaky=0"]


def test_every_tool_runs_in_the_pinned_image_as_a_user_with_the_wheelhouse_read_only(tmp_path, agent):
    proc, _, calls, _ = _run_report(tmp_path, agent)
    assert proc.returncode == 0, proc.stderr
    runs = [c for c in calls if c[0] == "run"]
    assert len(runs) == 4, f"merge-junit, allure, summary and counts are four runs: {runs}"
    script = (REPO / "ci" / "jenkins-report.sh").read_text()
    pin = re.search(r"ALLURE_IMAGE=\$\{ALLURE_IMAGE:-([^}]+)\}", script).group(1)
    assert re.fullmatch(r"[\w./-]+:[\w.-]*jre[\w.-]*@sha256:[0-9a-f]{64}", pin), (
        f"the Allure JRE image is not a digest-pinned JRE image: {pin}")
    images = sorted(_image_of(c) for c in runs)
    assert images == sorted([PY_IMAGE] * 3 + [pin])
    for call in runs:
        assert "--user" in call, f"a step runs as the image's own user: {call}"
        user = call[call.index("--user") + 1]
        assert user == f"{os.getuid()}:{os.getgid()}"
        assert f"{WHEELHOUSE}:{WHEELHOUSE}:ro" in call, f"the wheelhouse is not read-only: {call}"
    # the pin is a multi-arch image's digest: no architecture is chosen in this script
    assert "x64" not in script and "x86_64" not in script and "aarch64" not in script
    assert "uname" not in script


def test_a_step_planted_back_onto_the_host_python_is_caught(tmp_path, agent):
    repo = _scratch_repo(tmp_path)
    script = repo / "ci" / "jenkins-report.sh"
    text = script.read_text()
    planted = text.replace('step counts "$PY_IMAGE" -- python "$here',
                           'python3 "$here', 1)
    assert planted != text, "could not plant the host call"
    script.write_text(planted)
    proc, _, calls, trapped = _run_report(tmp_path, agent, repo)
    assert trapped and trapped[0].startswith("python3 "), (
        "the trap did not catch a step planted onto the host's python3")
    assert len([c for c in calls if c[0] == "run"]) == 3


def test_a_failing_step_is_named_with_its_exit_code_on_one_console_line(tmp_path, agent):
    repo = _scratch_repo(tmp_path)
    (repo / "ci" / "merge_junit.py").write_text("import sys\nsys.exit(7)\n")
    proc, workspace, calls, trapped = _run_report(tmp_path, agent, repo)
    lines = [line for line in proc.stderr.splitlines() if "failed with exit code" in line]
    assert lines == ["ci/jenkins-step.sh: sub-step merge-junit failed with exit code 7"]
    assert proc.returncode == 1
    assert "failed sub-steps: merge-junit" in proc.stderr
    assert trapped == []
    # the other steps still ran, so the page carries what could be built
    assert (workspace / "ci-summary" / "counts.txt").read_text().split()[0] == "pass=2"
    assert (workspace / "ci-summary" / "index.html").is_file()
    assert (workspace / "allure-report" / "index.html").is_file()


@pytest.mark.parametrize("code", ["125", "126", "127", "3"])
def test_a_container_that_cannot_run_reports_docker_exit_code(tmp_path, agent, code):
    proc, _, _, trapped = _run_report(
        tmp_path, agent, extra_env={"FAKE_DOCKER_FAIL": PY_IMAGE, "FAKE_DOCKER_FAIL_CODE": code})
    lines = [line for line in proc.stderr.splitlines() if "failed with exit code" in line]
    assert lines == [
        f"ci/jenkins-step.sh: sub-step merge-junit failed with exit code {code}",
        f"ci/jenkins-step.sh: sub-step summary failed with exit code {code}",
        f"ci/jenkins-step.sh: sub-step counts failed with exit code {code}"]
    assert proc.returncode == 1
    assert trapped == []


def test_the_report_without_its_image_stops_with_a_message_naming_it(tmp_path, agent):
    bindir, traps = agent
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = {"PATH": f"{bindir}{os.pathsep}/usr/bin{os.pathsep}/bin", "HOME": str(tmp_path)}
    proc = subprocess.run([str(REPO / "ci" / "jenkins-report.sh")], cwd=workspace, env=env,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode != 0
    assert "PY_IMAGE" in proc.stderr
    assert not traps.exists()


def test_no_line_of_the_report_script_runs_an_interpreter_outside_a_step():
    """The static twin of the trap: python, java and allure only ever stand in a step's command."""
    text = (REPO / "ci" / "jenkins-report.sh").read_text().splitlines()
    command_position = re.compile(r"(^|[;|&(]\s*|\$\(\s*)(python3?|java|pip3?|uv|node|allure)(\s|$)")
    offenders = []
    for n, line in enumerate(text, 1):
        stripped = line.strip()
        if stripped.startswith("#") or stripped.startswith("step ") or stripped.startswith("python"):
            # a comment, a step line, or a step's command on its continuation line
            if not (stripped.startswith("python") and not text[n - 2].rstrip().endswith("-- \\")):
                continue
        if command_position.search(stripped):
            offenders.append((n, stripped))
    assert offenders == [], f"a tool is run outside ci/jenkins-step.sh: {offenders}"


def test_the_step_wrapper_passes_the_exit_status_through_and_names_the_sub_step(tmp_path, agent):
    bindir, _ = agent
    log = tmp_path / "docker.log"
    env = {"PATH": f"{bindir}{os.pathsep}/usr/bin{os.pathsep}/bin", "HOME": str(tmp_path),
           "FAKE_DOCKER_LOG": str(log), "FAKE_DOCKER_FAIL": "img:1", "FAKE_DOCKER_FAIL_CODE": "9"}
    wrapper = str(REPO / "ci" / "jenkins-step.sh")
    bad = subprocess.run([wrapper, "demo", "img:1", "--", "true"], cwd=tmp_path, env=env,
                         capture_output=True, text=True, timeout=30)
    assert bad.returncode == 9
    assert bad.stderr.strip() == "ci/jenkins-step.sh: sub-step demo failed with exit code 9"
    good = subprocess.run([wrapper, "demo", "img:2", "-e", "X=1", "--", "true"], cwd=tmp_path,
                          env=env, capture_output=True, text=True, timeout=30)
    assert good.returncode == 0 and good.stderr == ""
    call = json.loads(log.read_text().splitlines()[-1])
    assert call[:3] == ["run", "--rm", "--user"]
    assert f"{tmp_path}:{tmp_path}" in call and call[call.index("-w") + 1] == str(tmp_path)
    assert call[-2:] == ["img:2", "true"]
    usage = subprocess.run([wrapper, "demo", "img:2", "true"], cwd=tmp_path, env=env,
                           capture_output=True, text=True, timeout=30)
    assert usage.returncode == 2 and "missing --" in usage.stderr
