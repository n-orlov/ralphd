"""The controller's report step runs in containers (PRD E.6, steer 007, docs/ci.md "The report step"):
ci/jenkins-report.sh calls no interpreter of the agent, bash included. Its merge, summary and
counts run in the pinned python image and Allure's Java in a digest-pinned multi-arch JRE image,
each through ci/jenkins-step.sh as the lane uid 1000:1000 (`--user`).

The script runs for real over fixture lane results, under an agent PATH that offers only what
docs/ci.md says an agent provides: a POSIX sh (/bin/sh, dash on the lane image) and the file tools
the report names, plus a `docker` stub. PATH also holds a `python3`, `python`, `java` and `bash`
trap that records any call and exits non-zero, and an `id` that answers 2100:2200, an agent account
that is not the lane's. The docker stub records its arguments and runs the inner command locally
with a container PATH of its own (where `python` is this interpreter, and the JRE image carries a
java and an aarch64 uname of its own), so the trap never answers a
containerised step. A copy of the script with one step planted back onto the host's python3 hits
the trap, and a copy with a failing step names it on the console. The other two scripts the
Jenkinsfile's post block runs on the agent (ci/jenkins-reap.sh, ci/jenkins-coverage.sh) run under
the same PATH."""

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
TRAPPED = ("python3", "python", "java", "bash")
LANE_USER = "1000:1000"
# What an agent offers besides docker (docs/ci.md "The report step"): a POSIX sh and these tools.
AGENT_TOOLS = ("sh", "cp", "mv", "mkdir", "rm", "chmod", "ls", "sed", "awk", "grep", "cat",
               "dirname")
POST_BLOCK_SCRIPTS = ("ci/jenkins-reap.sh", "ci/jenkins-coverage.sh", "ci/jenkins-report.sh")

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
if os.environ.get("FAKE_DOCKER_NOEXEC"):
    sys.exit(0)
# the container's own PATH: its python (this interpreter), its sh and bash, never the agent's.
# A JRE image also carries its own java, and its uname answers aarch64 on any host, so the report
# is shown to need neither the agent's java nor an x64 JRE download on an arm64 agent.
env["PATH"] = os.environ["FAKE_CONTAINER_PATH"]
if "jre" in image.split("@")[0]:
    env["PATH"] = os.environ["FAKE_JRE_PATH"] + os.pathsep + env["PATH"]
sys.exit(subprocess.run(command, env=env, cwd=cwd).returncode)
"""


def _executable(path: Path, text: str) -> Path:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.fixture
def agent(tmp_path):
    """An agent that offers docker (a stub), a POSIX sh and a few file tools, answers `id` with an
    account that is not the lane's, and traps every interpreter the report must not use."""
    bindir = tmp_path / "agent-bin"
    bindir.mkdir()
    for name in AGENT_TOOLS:
        real = "/bin/sh" if name == "sh" else shutil.which(name, path="/usr/bin:/bin")
        assert real, f"this host lacks {name}"
        (bindir / name).symlink_to(real)
    traps = tmp_path / "trap-calls.log"
    for name in TRAPPED:
        _executable(bindir / name, f'#!/bin/sh\necho "{name} $*" >> "{traps}"\nexit 97\n')
    _executable(bindir / "id", '#!/bin/sh\ncase "$1" in -u) echo 2100 ;; -g) echo 2200 ;; '
                               '*) echo "uid=2100 gid=2200" ;; esac\n')
    _executable(bindir / "docker", DOCKER_STUB)
    container = tmp_path / "container-bin"
    container.mkdir()
    for name in ("python", "python3"):
        (container / name).symlink_to(sys.executable)
    jre = tmp_path / "jre-bin"
    jre.mkdir()
    _executable(jre / "java", '#!/bin/sh\necho "openjdk 21 (the JRE image\'s own java)"\n')
    _executable(jre / "uname", '#!/bin/sh\ncase "$1" in -s) echo Linux ;; -m) echo aarch64 ;; '
                               '*) echo Linux ;; esac\n')
    return bindir, traps


def _agent_env(tmp_path, bindir: Path, **extra) -> dict:
    return {"PATH": str(bindir), "HOME": str(tmp_path / "home"),
            "FAKE_CONTAINER_PATH": f"{tmp_path / 'container-bin'}{os.pathsep}/usr/bin{os.pathsep}/bin",
            "FAKE_JRE_PATH": str(tmp_path / "jre-bin"),
            **extra}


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
    env = _agent_env(tmp_path, bindir, PY_IMAGE=PY_IMAGE, WHEELHOUSE=WHEELHOUSE,
                     ALLURE_TOOL_CACHE=str(cache), FAKE_DOCKER_LOG=str(log),
                     LINT_RESULT="passing", **(extra_env or {}))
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
    # Allure's Java is the JRE image's own, on an arm64 container too: no JRE is fetched
    assert "fetching Temurin JRE" not in proc.stderr, proc.stderr
    assert "no pinned JRE" not in proc.stderr, proc.stderr
    assert (workspace / "junit" / "junit-merged.xml").is_file()
    assert (workspace / "ci-summary" / "counts.txt").read_text().split() == [
        "pass=2", "fail=1", "skip=0", "flaky=0"]
    assert "Test results by tier" in (workspace / "ci-summary" / "summary.md").read_text()
    assert (workspace / "ci-summary" / "index.html").is_file()
    assert (workspace / "allure-report" / "index.html").is_file()
    assert proc.stdout.split()[-4:] == ["pass=2", "fail=1", "skip=0", "flaky=0"]
    # the lane uid wrote it with umask 0, so the agent's own account can archive and delete it
    assert (workspace / "junit" / "junit-merged.xml").stat().st_mode & 0o666 == 0o666
    assert not (workspace / ".allure-report-stage").exists()


def test_the_agent_offers_no_bash_and_the_report_scripts_are_posix_sh(tmp_path, agent):
    bindir, _ = agent
    assert shutil.which("bash", path=str(bindir)) == str(bindir / "bash"), "bash is the trap"
    for rel in POST_BLOCK_SCRIPTS + ("ci/jenkins-step.sh",):
        first = (REPO / rel).read_text().splitlines()[0]
        assert first == "#!/bin/sh", f"{rel} needs more than a POSIX sh: {first}"
        dash = shutil.which("dash")
        if dash:
            check = subprocess.run([dash, "-n", str(REPO / rel)], capture_output=True, text=True)
            assert check.returncode == 0, f"{rel} is not POSIX sh: {check.stderr}"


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
        assert user == LANE_USER, f"a step runs as the agent's account, not the lane uid: {call}"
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
    env = _agent_env(tmp_path, bindir)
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
    env = _agent_env(tmp_path, bindir, FAKE_DOCKER_LOG=str(log), FAKE_DOCKER_FAIL="img:1",
                     FAKE_DOCKER_FAIL_CODE="9")
    wrapper = str(REPO / "ci" / "jenkins-step.sh")
    bad = subprocess.run([wrapper, "demo", "img:1", "--", "true"], cwd=tmp_path, env=env,
                         capture_output=True, text=True, timeout=30)
    assert bad.returncode == 9
    assert bad.stderr.strip() == "ci/jenkins-step.sh: sub-step demo failed with exit code 9"
    good = subprocess.run([wrapper, "demo", "img:2", "-e", "X=1", "--", "true"], cwd=tmp_path,
                          env=env, capture_output=True, text=True, timeout=30)
    assert good.returncode == 0 and good.stderr == ""
    call = json.loads(log.read_text().splitlines()[-1])
    assert call[:4] == ["run", "--rm", "--user", LANE_USER]
    assert f"{tmp_path}:{tmp_path}" in call and call[call.index("-w") + 1] == str(tmp_path)
    assert call[call.index("img:2"):] == ["img:2", "sh", "-c", 'umask 0 && exec "$@"',
                                          "jenkins-step", "true"]
    assert call[call.index("img:2") - 2:call.index("img:2")] == ["-e", "X=1"]
    usage = subprocess.run([wrapper, "demo", "img:2", "true"], cwd=tmp_path, env=env,
                           capture_output=True, text=True, timeout=30)
    assert usage.returncode == 2 and "missing --" in usage.stderr


@pytest.mark.parametrize("script", ["ci/jenkins-reap.sh", "ci/jenkins-coverage.sh"])
def test_the_post_blocks_other_agent_side_scripts_need_only_sh_and_docker(tmp_path, agent, script):
    """The post block's reap and coverage steps run on the agent too: under the same PATH (no bash,
    no python) they reach docker and finish, so a missing host tool cannot set the build UNSTABLE."""
    bindir, traps = agent
    workspace = tmp_path / "workspace"
    (workspace / ".lanes" / "unit-01" / "src").mkdir(parents=True)
    (workspace / ".lanes" / "unit-01" / "src" / ".coverage.unit-01").write_text("data")
    log = tmp_path / "docker.log"
    env = _agent_env(tmp_path, bindir, PY_IMAGE=PY_IMAGE, WHEELHOUSE=WHEELHOUSE,
                     FAKE_DOCKER_LOG=str(log), FAKE_DOCKER_NOEXEC="1", BUILD_TAG="jenkins-x-1")
    proc = subprocess.run([str(REPO / script), PY_IMAGE], cwd=workspace, env=env,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert not traps.exists(), traps.read_text()
    runs = [json.loads(line) for line in log.read_text().splitlines()
            if json.loads(line)[0] == "run"]
    assert len(runs) == 1 and _image_of(runs[0]) == PY_IMAGE
    if script.endswith("coverage.sh"):
        assert (workspace / "coverage" / ".coverage.unit-01").is_file()
        assert "combining 1 per-shard data files" in proc.stdout


def test_the_coverage_step_runs_through_the_step_wrapper_as_the_lane_uid(tmp_path, agent):
    """ci/jenkins-coverage.sh combines through ci/jenkins-step.sh, never an ad-hoc docker run of its
    own: the one container it starts runs as the lane uid 1000:1000 whatever account the agent is
    (the agent's `id` answers 2100:2200 here), with the wheelhouse mounted read-only, in the
    pinned image, and coverage/ is left writable for that uid."""
    bindir, traps = agent
    workspace = tmp_path / "workspace"
    for shard in ("unit-01", "component-02"):
        (workspace / ".lanes" / shard / "src").mkdir(parents=True)
        (workspace / ".lanes" / shard / "src" / f".coverage.{shard}").write_text("data")
    log = tmp_path / "docker.log"
    env = _agent_env(tmp_path, bindir, PY_IMAGE=PY_IMAGE, WHEELHOUSE=WHEELHOUSE,
                     FAKE_DOCKER_LOG=str(log), FAKE_DOCKER_NOEXEC="1")
    proc = subprocess.run([str(REPO / "ci" / "jenkins-coverage.sh"), PY_IMAGE], cwd=workspace,
                          env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert not traps.exists(), traps.read_text()
    assert "combining 2 per-shard data files" in proc.stdout
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    runs = [c for c in calls if c[0] == "run"]
    assert len(runs) == 1, calls
    call = runs[0]
    assert call[:4] == ["run", "--rm", "--user", LANE_USER]
    assert call.count("--user") == 1 and "2100:2200" not in " ".join(call)
    image_at = call.index(PY_IMAGE)
    options = call[:image_at]
    assert f"{WHEELHOUSE}:{WHEELHOUSE}:ro" in options
    assert options[options.index(f"{WHEELHOUSE}:{WHEELHOUSE}:ro") - 1] == "-v"
    assert not any(o.startswith(f"{WHEELHOUSE}:") and not o.endswith(":ro") for o in options)
    assert f"{workspace}:{workspace}" in options and options[options.index("-w") + 1] == str(workspace)
    # the wrapper's own command form: umask 0, then the combine script under the image's sh
    assert call[image_at + 1:image_at + 5] == ["sh", "-c", 'umask 0 && exec "$@"', "jenkins-step"]
    assert call[image_at + 5:image_at + 7] == ["sh", "-euc"]
    assert "coverage combine" in call[image_at + 7]
    assert stat.S_IMODE((workspace / "coverage").stat().st_mode) & 0o007 == 0o007
    for shard in ("unit-01", "component-02"):
        copy = workspace / "coverage" / f".coverage.{shard}"
        assert stat.S_IMODE(copy.stat().st_mode) & 0o004


def test_the_post_block_runs_only_posix_sh_scripts_on_the_agent():
    """Every `sh '...'` the Jenkinsfile's post block runs on the agent is git or one of the
    POSIX sh scripts above, so it cannot fail for a missing or broken bash or python."""
    text = (REPO / "Jenkinsfile").read_text()
    post = text[text.index("\n  post {"):]
    post = post[:post.index("archiveArtifacts")]
    commands = re.findall(r"\bsh\s+'([^']*)'", post)
    assert commands, "the post block runs nothing on the agent"
    for command in commands:
        word = command.split()[0]
        assert word == "git" or word in POST_BLOCK_SCRIPTS, (
            f"the post block runs a host tool outside the POSIX sh scripts: {command}")
