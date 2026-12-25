"""Guard (PRD E.3, DoD 5): the collected nodes' union, and the arm64 worker tier and image, run.

Split out of test_jenkinsfile_gate_guard.py (same nodes, same bodies) so that no one module takes a
large part of a gate shard. The paths, fixtures and checks they share are imported from there.
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests.component.docs import test_jenkinsfile_gate_guard as gate_guard
from tests.component.docs.test_jenkinsfile_gate_guard import (
    EXTENDED_PLAN,
    FAKE_BOUNDED,
    JENKINSFILE,
    PLAN_BRANCH,
    REPO,
    TIER_SCRIPT,
    _plant,
    check_union_is_every_collected_node,
)

plan, membership = gate_guard.plan, gate_guard.membership  # that module's fixtures, per module here


# The nine planted nodes: collected nodes whose markers no gate or full-matrix selection picks.
NINE_PLANTED = {
    "tests/planted/test_a.py::markerless": [],
    "tests/planted/test_b.py::fast_only": ["fast"],
    "tests/planted/test_c.py::smoke_only": ["smoke"],
    "tests/planted/test_d.py::gate_only": ["gate"],
    "tests/planted/test_e.py::docker_only": ["docker"],
    "tests/planted/test_f.py::fast_and_smoke": ["fast", "smoke"],
    "tests/planted/test_g.py::fast_and_docker": ["fast", "docker"],
    "tests/planted/test_h.py::smoke_and_gate": ["smoke", "gate"],
    "tests/planted/test_i.py::gate_and_docker": ["gate", "docker"],
}


def test_nine_planted_nodes_outside_every_selection_fail_the_union(plan, membership):
    assert len(NINE_PLANTED) == 9
    problems = check_union_is_every_collected_node(JENKINSFILE, TIER_SCRIPT, plan,
                                                   {**membership, **NINE_PLANTED})
    for node in NINE_PLANTED:
        assert f"collected node {node} is selected by no lane" in problems, node
    assert len(problems) == 9


def test_a_selection_narrowed_so_a_real_layer_is_left_out_fails_the_union(tmp_path, plan, membership):
    planted = _plant(tmp_path, EXTENDED_PLAN, '"marker": "e2e and not gate and not browser"',
                     '"marker": "e2e and gate"', name="narrowed")
    problems = check_union_is_every_collected_node(JENKINSFILE, TIER_SCRIPT, plan, membership,
                                                   extended_plan=planted)
    assert problems and all("selected by no lane" in p for p in problems)
    planted = _plant(tmp_path, EXTENDED_PLAN, '"marker": "browser and not gate"',
                     '"marker": "browser and gate"', name="browser")
    assert check_union_is_every_collected_node(JENKINSFILE, TIER_SCRIPT, plan, membership,
                                               extended_plan=planted)


def test_a_gate_that_stops_running_the_plans_shards_fails_the_union(tmp_path, plan, membership):
    planted = _plant(tmp_path, JENKINSFILE, PLAN_BRANCH, "echo 'no shards'", name="no-shards")
    assert check_union_is_every_collected_node(planted, TIER_SCRIPT, plan, membership)


# --- the arm64 worker tier, run (PRD E.3, DoD 5) -------------------------------------------
# tests/unit/test_jenkinsfile_guard.py reads the arm64-worker arm as text. Text can be shadowed
# (an earlier `arm64-*)` arm, an exit before the dispatch), so this runs the real
# `ci/jenkins-tier.sh arm64-worker` in a scratch tree where the tools it calls are stubs that log
# their arguments: the bound (scripts/run_bounded.sh) runs its command, the venv's python logs a
# pytest run and writes the JUnit file the run is told to write, and runs anything else (so the
# real ci/junit_require.py judges that file). The tier must run the worker module through pytest
# once and then the run requirement, and must fail when pytest ran no test, skipped them or failed.

ARM64_MODULE = "tests/e2e/test_l2_arm64_worker_docker.py"


ARM64_JUNIT = "junit-arm64-worker.xml"


FAKE_PYTHON = r"""#!/usr/bin/env bash
if [ "${1-}" = -m ] && [ "${2-}" = pytest ]; then
  { printf 'pytest'; printf ' %s' "${@:3}"; printf '\n'; } >> "$FAKE_CALL_LOG"
  for a in "$@"; do
    case "$a" in --junitxml=*) cp "$FAKE_JUNIT" "${a#--junitxml=}" ;; esac
  done
  exit "${FAKE_PYTEST_STATUS:-0}"
fi
{ printf 'python'; printf ' %s' "$@"; printf '\n'; } >> "$FAKE_CALL_LOG"
exec "$REAL_PYTHON" "$@"
"""


FAKE_CALL_LOGGING = """#!/usr/bin/env bash
{{ printf '{name}'; printf ' %s' "$@"; printf '\\n'; }} >> "$FAKE_CALL_LOG"
"""


def _arm64_junit(outcome: str) -> str:
    """A JUnit file in which the worker module's tests all had ``outcome`` (``passed``,
    ``skipped`` or ``none``, the last recording no test at all, as a collect-only run does)."""
    tree = ast.parse((REPO / ARM64_MODULE).read_text())
    names = [n.name for n in tree.body if isinstance(n, ast.FunctionDef) and n.name.startswith("test_")]
    body = {"passed": "", "skipped": '<skipped message="no arm64"/>'}
    classname = ARM64_MODULE[:-3].replace("/", ".")
    cases = "" if outcome == "none" else "".join(
        f'<testcase classname="{classname}" name="{n}" time="1.0">{body[outcome]}</testcase>' for n in names)
    return f'<?xml version="1.0"?><testsuites><testsuite name="pytest">{cases}</testsuite></testsuites>'


def run_arm64_tier(tier_script: Path, root: Path, outcome: str, pytest_status: int = 0) -> tuple[int, list[str]]:
    """Run ``tier_script arm64-worker`` in a scratch tree under ``root``; its exit status and the
    stubs' log, one line per call."""
    root.mkdir(parents=True)
    for rel, text in {"ci/jenkins-tier.sh": tier_script.read_text(),
                      "ci/junit_require.py": (REPO / "ci" / "junit_require.py").read_text(),
                      ARM64_MODULE: (REPO / ARM64_MODULE).read_text(),
                      "ci/jenkins-venv.sh": FAKE_CALL_LOGGING.format(name="venv"),
                      "scripts/allure_env.sh": "#!/usr/bin/env bash\n",
                      "scripts/run_bounded.sh": FAKE_BOUNDED,
                      ".venv/bin/python": FAKE_PYTHON,
                      "bin/docker": FAKE_CALL_LOGGING.format(name="docker"),
                      "junit-fixture.xml": _arm64_junit(outcome)}.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        path.chmod(0o755)
    log = root / "calls.log"
    log.write_text("")
    env = {"PATH": f"{root / 'bin'}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
           "HOME": str(root), "LC_ALL": "C", "RALPHD_RUN_ID": "guard", "RALPHD_EXPECT_ARCH": "arm64",
           "FAKE_CALL_LOG": str(log), "FAKE_JUNIT": str(root / "junit-fixture.xml"),
           "FAKE_PYTEST_STATUS": str(pytest_status), "REAL_PYTHON": sys.executable}
    done = subprocess.run(["bash", "ci/jenkins-tier.sh", "arm64-worker"], cwd=root, env=env,
                          capture_output=True, text=True, timeout=60)
    return done.returncode, log.read_text().splitlines()


def check_arm64_worker_tier_runs(tier_script: Path, root: Path) -> list[str]:
    problems = []
    status, calls = run_arm64_tier(tier_script, root / "passed", "passed")
    if status != 0:
        problems.append(f"the tier fails ({status}) when the worker's tests ran and passed")
    runs = [n for n, c in enumerate(calls) if c.startswith("pytest ")]
    if len(runs) != 1:
        return problems + [f"`ci/jenkins-tier.sh arm64-worker` ran pytest {len(runs)} times, want 1: {calls}"]
    n = runs[0]
    args = calls[n].split()[1:]
    if args.count(ARM64_MODULE) != 1 or f"--junitxml={ARM64_JUNIT}" not in args:
        problems.append(f"the tier's pytest run does not run {ARM64_MODULE} into {ARM64_JUNIT}: {args}")
    if n == 0 or not calls[n - 1].startswith("bounded "):
        problems.append("the tier's pytest run is not bounded by scripts/run_bounded.sh")
    require = f"python ci/junit_require.py {ARM64_JUNIT} {ARM64_MODULE}"
    if require not in calls[n + 1:]:
        problems.append("the tier does not check the run's JUnit file with ci/junit_require.py after pytest")
    for outcome, pytest_status, what in (("none", 0, "pytest ran no test"),
                                         ("skipped", 0, "the worker's tests were skipped"),
                                         ("passed", 1, "pytest failed")):
        status, _ = run_arm64_tier(tier_script, root / f"{outcome}-{pytest_status}", outcome, pytest_status)
        if status == 0:
            problems.append(f"the tier exits 0 when {what}")
    return problems


def test_the_arm64_worker_tier_runs_the_worker_and_fails_when_it_did_not_run(tmp_path):
    assert check_arm64_worker_tier_runs(TIER_SCRIPT, tmp_path) == []


@pytest.mark.parametrize("name,old,new", [
    # The review finding's own case: an empty arm above the real one takes the dispatch.
    ("shadowed-by-an-earlier-glob-arm", "  lint)\n", "  arm64-*)\n    ;;\n\n  lint)\n"),
    ("shadowed-by-a-star-arm", "  lint)\n", "  *-worker) ;;\n  lint)\n"),
    ("exit-before-the-dispatch", 'case "$tier" in', '[ "$tier" = arm64-worker ] && exit 0\ncase "$tier" in'),
    ("exit-inside-a-helper-it-calls", "report_cpu() {\n",
     'report_cpu() {\n  [ "$tier" = arm64-worker ] && exit 0\n'),
    ("tier-remapped", "result_name=$tier\n", "result_name=$tier\n[ \"$tier\" = arm64-worker ] && tier=browser-gate\n"),
    ("run-requirement-swallowed", f".venv/bin/python ci/junit_require.py {ARM64_JUNIT} {ARM64_MODULE}",
     f".venv/bin/python ci/junit_require.py {ARM64_JUNIT} {ARM64_MODULE} || true"),
])
def test_a_planted_tier_that_does_not_run_the_arm64_worker_fails(tmp_path, name, old, new):
    planted = _plant(tmp_path, TIER_SCRIPT, old, new, name=name)
    assert check_arm64_worker_tier_runs(planted, tmp_path / "run"), name


# --- the arm64 wrapper invokes the Docker lane with the worker tier ------------------------------
# ci/jenkins-arm64-worker.sh is run as bash runs it, in a scratch tree whose ci/jenkins-images.sh,
# ci/jenkins-lane.sh and uname are recording shims (the wrapper reaches the first two by relative path).
# The wrapper must call the lane once, as the separate arguments `arm64-worker 40 <docker-tier image> ...
# -- ci/jenkins-tier.sh arm64-worker`, with RALPHD_EXPECT_ARCH=arm64, whatever the text says: a planted
# early `exec true` or `exit 0` that returns success without that call must fail the check. It runs
# under the environment the Jenkinsfile gives the Arm64 image stage in an extended branch run and in
# main's nightly timer run (derived from the Jenkinsfile: its parameters, its environment block, the
# env values Prepare's script sets, CI_NIGHTLY=true, which the stage's `when` requires, and the
# variables Jenkins itself exports), and under a bare one, so a bypass gated on one of those values,
# or on its absence, is run. The values are the ones a real stage sees, never placeholders: the run id
# is the Jenkinsfile's own expression over a Jenkins-format BUILD_TAG, PY_IMAGE is the pinned image,
# the lock is a 16-hex hash, the tree is the agent's job workspace, WHEELHOUSE is what the real
# ci/jenkins-wheelhouse.sh locate finds there (cached or stashed), and the image refs are ImageSet's
# (with and without IMAGE_REGISTRY). So a bypass gated on what a real value looks like is run too.
# The lane shim records each argument on its own line, so arguments collapsed into one word read as
# what they are.

JENKINS_STANDARD_ENV = ("BUILD_NUMBER", "BUILD_ID", "BUILD_TAG", "BUILD_URL", "BUILD_DISPLAY_NAME",
                        "JOB_NAME", "JOB_BASE_NAME", "JOB_URL", "BRANCH_NAME", "NODE_NAME", "NODE_LABELS",
                        "WORKSPACE", "JENKINS_URL", "JENKINS_HOME", "HUDSON_URL", "EXECUTOR_NUMBER",
                        "STAGE_NAME", "GIT_COMMIT", "GIT_BRANCH", "GIT_URL")


# The inputs ci/jenkins-arm64-worker.sh documents, and the shell's own.
ARM64_WRAPPER_INPUTS = {"PY_IMAGE", "WHEELHOUSE_LOCK", "WHEELHOUSE", "RALPHD_RUN_ID", "PATH", "HOME", "LC_ALL"}


ARM64_RUNS = {"extended-branch": {"EXTENDED": "true", "BRANCH_NAME": "t1-feature", "JOB_BASE_NAME": "t1-feature"},
              "main-nightly": {"EXTENDED": "false", "BRANCH_NAME": "main", "JOB_BASE_NAME": "main"}}


# Where the stage finds the arm64 wheelhouse (ci/jenkins-wheelhouse.sh locate: the cache beside the agent's
# job workspaces, or Prepare's stash unpacked in the workspace), and whether IMAGE_REGISTRY names one.
ARM64_WHEELHOUSES = ("cached", "stashed")


ARM64_REGISTRIES = ("", "registry.example:5000")


ARM64_VARIANTS = [(run, wh, reg) for run in ARM64_RUNS for wh in ARM64_WHEELHOUSES for reg in ARM64_REGISTRIES]


# A dependency-lock hash as ci/wheelhouse.py key prints it (16 hex digits), and a build number.
ARM64_LOCK = "3f9a0c41d27be85e"


ARM64_BUILD = "17"


def jenkins_run_id(jenkinsfile: Path, build_tag: str) -> str:
    """RALPHD_RUN_ID as the Jenkinsfile's Prepare stage derives it from Jenkins' BUILD_TAG."""
    m = re.search(r"env\.RALPHD_RUN_ID = '([^']*)' \+ env\.BUILD_TAG\.toLowerCase\(\)"
                  r"\.replaceAll\('([^']*)', '([^']*)'\)", jenkinsfile.read_text())
    assert m, "the Jenkinsfile no longer derives RALPHD_RUN_ID from BUILD_TAG as this guard reproduces it"
    prefix, pattern, repl = m.groups()
    return prefix + re.sub(pattern, repl, build_tag.lower())


def lane_image_refs(registry: str) -> dict[str, str]:
    """The refs ci/jenkins-images.sh prints (ImageSet.ref, with or without IMAGE_REGISTRY) for the lane images."""
    from types import SimpleNamespace

    from ralphd.testing.l2.images import ImageSet

    fake = SimpleNamespace(placement=SimpleNamespace(registry=registry or None),
                           planned={role: SimpleNamespace(hash="5b0e7d21c9a4f3866e1d")
                                    for role in ("lane-browser", "lane-docker-tier")})
    fake.tag = lambda role: ImageSet.tag(fake, role)
    return {role: ImageSet.ref(fake, role) for role in fake.planned}


def jenkins_arm64_stage_env(jenkinsfile: Path, run: str, workspace: Path | None = None,
                            registry: str = "") -> dict[str, str]:
    """The environment the Jenkinsfile and Jenkins give the Arm64 image stage's shell in ``run`` (a key of
    ARM64_RUNS), with the agent workspace at ``workspace``: the job's parameters, the environment block,
    the env values Prepare's script sets (RALPHD_RUN_ID by the Jenkinsfile's own expression), and the
    variables Jenkins exports in the formats Jenkins gives them. WHEELHOUSE, which the stage sets from
    wheelhousePath(), and the shell's own variables are the caller's."""
    jf = jenkinsfile.read_text()
    branch = ARM64_RUNS[run]["BRANCH_NAME"]
    job = f"ralphd/ci/{branch}"
    workspace = workspace or Path("/home/jenkins/workspace") / job.replace("/", "_")
    env = {}
    for _kind, name, default in re.findall(r"(booleanParam|string)\(name: '(\w+)',\s*defaultValue: ('[^']*'|true|false)", jf):
        env[name] = default.strip("'")
    for name, value in re.findall(r"^\s+([A-Z][A-Z0-9_]*) = '([^']*)'", _block(jf, "environment {")[0], re.M):
        env[name] = value
    for name in re.findall(r"\benv\.([A-Z][A-Z0-9_]*) =", jf):
        env.setdefault(name, f"jenkins-{name.lower()}")
    env.update(ARM64_RUNS[run])
    url = "https://jenkins.example/"
    job_url = url + "".join(f"job/{part}/" for part in job.split("/"))
    build_tag = f"jenkins-{job.replace('/', '-')}-{ARM64_BUILD}"
    refs = lane_image_refs(registry)
    env.update({
        "BUILD_NUMBER": ARM64_BUILD, "BUILD_ID": ARM64_BUILD, "BUILD_DISPLAY_NAME": f"#{ARM64_BUILD}",
        "BUILD_TAG": build_tag, "BUILD_URL": f"{job_url}{ARM64_BUILD}/", "JOB_NAME": job, "JOB_URL": job_url,
        "JENKINS_URL": url, "HUDSON_URL": url, "JENKINS_HOME": "/var/jenkins_home",
        "NODE_NAME": "arm64-agent-1", "NODE_LABELS": "arm64-agent arm64-agent-1", "EXECUTOR_NUMBER": "0",
        "WORKSPACE": str(workspace), "STAGE_NAME": "Arm64 image", "GIT_BRANCH": branch,
        "GIT_COMMIT": "8f14e45fceea167a5a36dedd4bea2543c0d6a7b1", "GIT_URL": "https://github.com/n-orlov/ralphd.git",
        "CI_NIGHTLY": "true", "ARM64_AGENT_LABEL": "arm64-agent", "IMAGE_REGISTRY": registry,
        "RALPHD_RUN_ID": jenkins_run_id(jenkinsfile, build_tag), "WHEELHOUSE_LOCK": ARM64_LOCK,
        "BROWSER_IMAGE": refs["lane-browser"], "DOCKER_TIER_IMAGE": refs["lane-docker-tier"],
        "LINT_RESULT": "passing",
    })
    assert set(JENKINS_STANDARD_ENV) <= set(env)
    return env


def _block(text: str, opener: str) -> tuple[str, int]:
    """The body of the first ``opener ... }`` block in ``text`` (braces balanced) and where it ends."""
    i = text.index(opener) + len(opener)
    depth, j = 1, i
    while depth:
        depth += {"{": 1, "}": -1}.get(text[j], 0)
        j += 1
    return text[i:j - 1], j


def run_arm64_wrapper(wrapper: Path, root: Path, *, uname: str = "aarch64", lane_status: int = 0,
                      complete: bool = True, run: str | None = None, wheelhouse: str = "cached",
                      registry: str = "",
                      jenkinsfile: Path = JENKINSFILE) -> tuple[int, list[tuple[list[str], str]]]:
    """Run ``wrapper`` in a scratch tree under ``root``, under the bare environment or that of ``run``
    (a key of ARM64_RUNS) with the arm64 wheelhouse ``wheelhouse`` (cached or stashed) and IMAGE_REGISTRY
    ``registry``; its exit status and the lane shim's record, one (argv, RALPHD_EXPECT_ARCH) pair per call.
    In a run's environment the tree is the agent's job workspace, and WHEELHOUSE is the path the real
    ci/jenkins-wheelhouse.sh locate prints there."""
    tree = root / "agent" / "workspace" / f"ralphd_ci_{ARM64_RUNS[run]['BRANCH_NAME']}" if run else root
    (tree / "ci").mkdir(parents=True)
    (root / "bin").mkdir()
    record = root / "lane-calls.txt"
    refs = lane_image_refs(registry) if run else {"lane-browser": "browser:shim", "lane-docker-tier": "docker-tier:shim"}
    shims = {
        tree / "ci/jenkins-images.sh": ("#!/bin/sh\n"
                                        f"echo \"images local=${{IMAGES_LOCAL-<unset>}}\" >> '{root / 'registry-env.txt'}'\n"
                                        f"echo lane-browser={refs['lane-browser']}\n"
                                        f"echo lane-docker-tier={refs['lane-docker-tier']}\n"),
        tree / "ci/jenkins-lane.sh": ("#!/bin/sh\n"
                                      f"{{ echo \"CALL $#\"; for a in \"$@\"; do printf 'ARG %s\\n' \"$a\"; done\n"
                                      "  echo \"EXPECT_ARCH=${RALPHD_EXPECT_ARCH-<unset>}\"; echo END\n"
                                      f"}} >> '{record}'\n"
                                      f"echo \"lane local=${{IMAGES_LOCAL-<unset>}}\" >> '{root / 'registry-env.txt'}'\n"
                                      f"exit {lane_status}\n"),
        root / "bin/uname": f"#!/bin/sh\necho {uname}\n",
    }
    for path, text in shims.items():
        path.write_text(text)
        path.chmod(0o755)
    path_var = f"{root / 'bin'}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}"
    if run:
        env = jenkins_arm64_stage_env(jenkinsfile, run, tree, registry)
        lock = env["WHEELHOUSE_LOCK"]
        place = {"cached": tree.parent / ".ralphd-wheelhouse", "stashed": tree / ".wheelhouse-stash"}[wheelhouse]
        (place / f"{lock}-arm64").mkdir(parents=True)
        (place / f"{lock}-arm64" / ".complete").write_text("")
        # wheelhousePath() runs on the stage's agent, which the Arm64 stage's label makes an arm64 one.
        (root / "locate-bin").mkdir()
        (root / "locate-bin" / "uname").write_text("#!/bin/sh\necho aarch64\n")
        (root / "locate-bin" / "uname").chmod(0o755)
        located = subprocess.run(["bash", str(REPO / "ci" / "jenkins-wheelhouse.sh"), "locate"], cwd=tree,
                                 env={**env, "PATH": f"{root / 'locate-bin'}{os.pathsep}/usr/bin:/bin"},
                                 capture_output=True, text=True, timeout=30, check=True).stdout.strip()
        assert Path(located) == place / f"{lock}-arm64", located
        if not complete:
            (place / f"{lock}-arm64" / ".complete").unlink()
    else:
        env, located = {"PY_IMAGE": "python:shim", "WHEELHOUSE_LOCK": "lock123"}, root / "wheelhouses" / "lock123-arm64"
        Path(located).mkdir(parents=True)
        if complete:
            (Path(located) / ".complete").write_text("")
    env.update({"PATH": path_var, "HOME": str(root), "LC_ALL": "C", "WHEELHOUSE": str(located)})
    done = subprocess.run(["bash", str(wrapper)], cwd=tree, env=env, capture_output=True, text=True,
                          timeout=60, check=False)
    return done.returncode, _lane_calls(record.read_text() if record.is_file() else "")


def _lane_calls(text: str) -> list[tuple[list[str], str]]:
    """The lane shim's record as (argv, RALPHD_EXPECT_ARCH) pairs. A call whose argument count does not
    match its ARG lines (an argument with a newline in it) gets an argv that names the mismatch."""
    calls, lines = [], text.splitlines()
    i = 0
    while i < len(lines):
        argc = int(lines[i].removeprefix("CALL "))
        i += 1
        argv = []
        while lines[i].startswith("ARG ") or not lines[i].startswith("EXPECT_ARCH="):
            argv.append(lines[i].removeprefix("ARG "))
            i += 1
        expect = lines[i].removeprefix("EXPECT_ARCH=")
        i += 2  # EXPECT_ARCH, END
        calls.append((argv if len(argv) == argc else [f"<{argc} arguments, {len(argv)} lines>"], expect))
    return calls


def _wrapper_reads(wrapper: Path, names) -> list[str]:
    """The names among ``names`` that the wrapper's code (comments aside) mentions."""
    code = "\n".join(line for line in wrapper.read_text().splitlines() if not line.lstrip().startswith("#"))
    return sorted(n for n in names if re.search(rf"(?<![A-Za-z0-9_]){n}(?![A-Za-z0-9_])", code))


ARM64_MACHINES = ("aarch64", "arm64")


def check_arm64_wrapper_invokes_the_lane(wrapper: Path, root: Path, jenkinsfile: Path = JENKINSFILE) -> list[str]:
    """Every case runs under each machine name the wrapper accepts (``uname -m`` prints aarch64 on Linux
    arm64 hosts and arm64 on others), so a bypass gated on either spelling is run too."""
    problems = []
    want_tail = ["--", "ci/jenkins-tier.sh", "arm64-worker"]
    for machine in ARM64_MACHINES:
        for run, wheelhouse, registry in [(None, "", ""), *ARM64_VARIANTS]:
            if run:
                where = (f"in the {run} run's environment ({wheelhouse} wheelhouse, "
                         f"{'registry ' + registry if registry else 'no registry'})")
                image = lane_image_refs(registry)["lane-docker-tier"]
            else:
                where, image = "in a bare environment", "docker-tier:shim"
            if machine != ARM64_MACHINES[0]:
                where += f" with uname -m {machine}"
            tag = f"{machine}-" + (f"{run}-{wheelhouse}-{'reg' if registry else 'local'}" if run else "bare")
            opts = {"run": run, "wheelhouse": wheelhouse or "cached", "registry": registry,
                    "jenkinsfile": jenkinsfile, "uname": machine}
            want_head = ["arm64-worker", "40", image]
            status, calls = run_arm64_wrapper(wrapper, root / f"ok-{tag}", **opts)
            if status != 0:
                problems.append(f"the arm64 wrapper exits {status} on an arm64 agent with a complete wheelhouse {where}")
            if len(calls) != 1:
                problems.append(f"the arm64 wrapper called the Docker lane {len(calls)} times, want 1, {where}")
            else:
                argv, expect = calls[0]
                if argv[:3] != want_head or argv[-3:] != want_tail or argv.count("--") != 1:
                    problems.append(f"the arm64 wrapper ran the lane with the arguments {argv!r} {where}, not as "
                                    "arm64-worker 40 <docker-tier image> ... -- ci/jenkins-tier.sh arm64-worker")
                if expect != "arm64":
                    problems.append(f"the arm64 wrapper gave the lane RALPHD_EXPECT_ARCH={expect} {where}, want arm64")
            status, _ = run_arm64_wrapper(wrapper, root / f"failing-{tag}", lane_status=7, **opts)
            if status == 0:
                problems.append(f"the arm64 wrapper exits 0 when the Docker lane fails {where}")
            refusals = [("a wheelhouse that is not complete", {"complete": False})]
            if machine == ARM64_MACHINES[0]:  # the machine name is what this case replaces
                refusals.insert(0, ("an agent that is not arm64", {"uname": "x86_64"}))
            for what, kwargs in refusals:
                status, calls = run_arm64_wrapper(wrapper, root / f"{what.replace(' ', '-')}-{tag}",
                                                  **{**opts, **kwargs})
                if status == 0 or calls:
                    problems.append(f"the arm64 wrapper does not refuse {what} before the lane {where} "
                                    f"(exit {status}, {len(calls)} lane calls)")
    # A value no run here gives (a node label, a build number) can still gate a bypass, so the wrapper
    # may read no variable of the stage's environment beyond its documented inputs.
    stage_names = set().union(*(jenkins_arm64_stage_env(jenkinsfile, run) for run in ARM64_RUNS))
    if read := _wrapper_reads(wrapper, stage_names - ARM64_WRAPPER_INPUTS):
        problems.append(f"the arm64 wrapper reads {', '.join(read)} of the Jenkins stage environment, "
                        f"beyond its inputs {', '.join(sorted(ARM64_WRAPPER_INPUTS))}")
    return problems


ARM64_WRAPPER = REPO / "ci" / "jenkins-arm64-worker.sh"


ARM64_LANE_CALL = 'ci/jenkins-lane.sh arm64-worker 40 "$image"'


ARM64_TIER_WORDS = "-- ci/jenkins-tier.sh arm64-worker"


def test_the_arm64_wrapper_invokes_the_docker_lane_with_the_worker_tier_and_the_arm64_expectation(tmp_path):
    assert check_arm64_wrapper_invokes_the_lane(ARM64_WRAPPER, tmp_path) == []


def test_the_arm64_wrapper_passes_the_lane_options_and_its_status_through(tmp_path):
    status, calls = run_arm64_wrapper(ARM64_WRAPPER, tmp_path / "ok")
    assert status == 0
    argv, expect = calls[0]
    assert argv[:5] == ["arm64-worker", "40", "docker-tier:shim", "--cpus=4", "--memory=12g"]
    assert argv[-3:] == ARM64_TIER_WORDS.split()
    assert expect == "arm64"
    assert run_arm64_wrapper(ARM64_WRAPPER, tmp_path / "fail", lane_status=3)[0] == 3


@pytest.mark.parametrize("run", sorted(ARM64_RUNS))
def test_the_arm64_worker_asks_its_image_step_and_lane_for_local_images_whatever_registry_the_stage_inherits(tmp_path, run):
    """The Arm64 stage inherits Prepare's IMAGE_REGISTRY. With one set, ImageSet publishes every image
    for linux/amd64 and linux/arm64 and fails on the arm64 agent ("not served for linux/amd64": a
    build never emulates the other architecture). The worker builds its images into this agent's
    daemon: both the image step and the lane are told so (IMAGES_LOCAL), which they honour by
    dropping the registry (tests below, and test_host_scripts_on_a_bare_agent.py)."""
    status, calls = run_arm64_wrapper(ARM64_WRAPPER, tmp_path, run=run, registry="registry.example:5000")
    assert status == 0 and len(calls) == 1
    seen = (tmp_path / "registry-env.txt").read_text().splitlines()
    assert seen == ["images local=1", "lane local=1"], seen


def test_the_lane_script_drops_the_registry_for_local_images_before_it_reads_one():
    text = (REPO / "ci" / "jenkins-lane.sh").read_text()
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    drop = code.index('if [ -n "${IMAGES_LOCAL:-}" ]; then')
    assert 'IMAGE_REGISTRY=""' in code[drop:drop + 200]
    assert code.index("IMAGE_REGISTRY", drop + 200) > drop


@pytest.mark.parametrize("run", sorted(ARM64_RUNS))
def test_the_arm64_wrapper_calls_the_lane_in_the_environment_of_each_full_matrix_run(tmp_path, run):
    env = jenkins_arm64_stage_env(JENKINSFILE, run)
    # The Arm64 image stage runs only with CI_NIGHTLY=true and a label: the guard's environment has both,
    # and the run's own parameter values.
    assert (env["CI_NIGHTLY"], env["ARM64_AGENT_LABEL"]) == ("true", "arm64-agent")
    assert env["EXTENDED"] == ARM64_RUNS[run]["EXTENDED"]
    assert {"AGENT_LABEL", "DOCKER_AGENT_LABEL", "WHEELHOUSE_DIR", "PY_IMAGE", "WHEELHOUSE_LOCK"} <= set(env)
    status, calls = run_arm64_wrapper(ARM64_WRAPPER, tmp_path, run=run)
    assert status == 0
    assert len(calls) == 1
    assert calls[0][0][-3:] == ["--", "ci/jenkins-tier.sh", "arm64-worker"]
    assert calls[0][1] == "arm64"


def test_the_lane_shim_records_arguments_one_by_one():
    record = "CALL 2\nARG a b\nARG c\nEXPECT_ARCH=arm64\nEND\nCALL 1\nARG x\ny\nEXPECT_ARCH=<unset>\nEND\n"
    assert _lane_calls(record) == [(["a b", "c"], "arm64"), (["<1 arguments, 2 lines>"], "<unset>")]


def test_the_arm64_wrapper_accepts_both_arm64_machine_names_and_refuses_the_rest(tmp_path):
    for n, machine in enumerate(("aarch64", "arm64")):
        status, calls = run_arm64_wrapper(ARM64_WRAPPER, tmp_path / f"a{n}", uname=machine)
        assert (status, len(calls)) == (0, 1), machine
    for n, machine in enumerate(("x86_64", "amd64", "armv7l", "riscv64")):
        assert run_arm64_wrapper(ARM64_WRAPPER, tmp_path / f"m{n}", uname=machine) == (2, []), machine


@pytest.mark.parametrize("name,old,new", [
    # The review finding's own case: a successful early exec after the wheelhouse setup.
    ("exec-true-after-the-wheelhouse-setup", "export RALPHD_EXPECT_ARCH=arm64\n",
     "export RALPHD_EXPECT_ARCH=arm64\nexec true\n"),
    # Other successful early exits.
    ("exec-true-before-the-images", "refs=$(ci/jenkins-images.sh)", "exec true\nrefs=$(ci/jenkins-images.sh)"),
    ("exit-zero-after-the-image-lookup", '[ -n "$image" ] ||', 'exit 0\n[ -n "$image" ] ||'),
    ("exit-zero-behind-an-env-test", "export WHEELHOUSE\n",
     'export WHEELHOUSE\n[ -n "${CI_NIGHTLY:-}" ] || exit 0\n'),
    ("exec-exit-zero-before-the-checks", ': "${PY_IMAGE:?', "exec sh -c 'exit 0'\n: \"${PY_IMAGE:?"),
    # The lane call is replaced, swallowed, backgrounded or changed.
    ("lane-call-replaced-by-true", ARM64_LANE_CALL, "true " + ARM64_LANE_CALL),
    ("lane-failure-swallowed", ARM64_TIER_WORDS, ARM64_TIER_WORDS + " || true"),
    ("lane-run-in-the-background", ARM64_TIER_WORDS, ARM64_TIER_WORDS + " &"),
    ("another-tier-in-the-lane", ARM64_TIER_WORDS, "-- ci/jenkins-tier.sh lint"),
    ("lane-named-for-another-tier", "ci/jenkins-lane.sh arm64-worker 40", "ci/jenkins-lane.sh lint 40"),
    ("lane-run-in-the-browser-image", "lane-docker-tier=", "lane-browser="),
    ("lane-called-twice", "  " + ARM64_TIER_WORDS, "  " + ARM64_TIER_WORDS + "\n" + ARM64_LANE_CALL + " " + ARM64_TIER_WORDS),
    # The architecture expectation or a refusal goes missing.
    ("wrong-architecture-expected", "export RALPHD_EXPECT_ARCH=arm64", "export RALPHD_EXPECT_ARCH=amd64"),
    ("architecture-expectation-dropped", "export RALPHD_EXPECT_ARCH=arm64", "unset RALPHD_EXPECT_ARCH"),
    ("any-architecture-accepted", '  *) echo "ci/jenkins-arm64-worker.sh: this agent is $arch, not arm64" >&2; exit 2 ;;',
     "  *) ;;"),
    ("incomplete-wheelhouse-accepted", '[ -f "$WHEELHOUSE/.complete" ] ||',
     '[ -f "$WHEELHOUSE/.complete" ] || [ -d "$WHEELHOUSE" ] ||'),
    # The review's retry probe: a bypass gated on the value the full matrix runs set.
    ("exec-true-when-ci-nightly", ARM64_LANE_CALL,
     'if [[ "${CI_NIGHTLY:-}" == true ]]; then exec true; fi\n' + ARM64_LANE_CALL),
    # Other bypasses gated on the stage environment (each run, or a value no run here gives).
    ("exit-zero-on-main", ARM64_LANE_CALL, '[ "${BRANCH_NAME:-}" = main ] && exit 0\n' + ARM64_LANE_CALL),
    ("exec-true-when-extended", ARM64_LANE_CALL, '[ "${EXTENDED:-}" = true ] && exec true\n' + ARM64_LANE_CALL),
    ("exit-zero-when-a-label-is-set", "export WHEELHOUSE\n",
     'export WHEELHOUSE\n[ -n "${ARM64_AGENT_LABEL:-}" ] && exit 0\n'),
    ("exit-zero-in-a-ci-run-id", ARM64_LANE_CALL,
     'case "$RALPHD_RUN_ID" in ci-*) exit 0 ;; esac\n' + ARM64_LANE_CALL),
    ("exit-zero-on-a-node-label", ARM64_LANE_CALL,
     '[ "${NODE_LABELS:-}" = big ] || exit 0\n' + ARM64_LANE_CALL),
    ("exit-zero-through-printenv", ARM64_LANE_CALL, "printenv CI_NIGHTLY >/dev/null && exit 0\n" + ARM64_LANE_CALL),
    # The review's second retry probe: a bypass gated on the run id Jenkins-format BUILD_TAGs give.
    ("exec-true-in-a-jenkins-run-id", ARM64_LANE_CALL,
     'case "$RALPHD_RUN_ID" in ci-jenkins-*) exec true ;; esac\n' + ARM64_LANE_CALL),
    # Other bypasses gated on the value, not the name, of a documented input or the stage's surroundings.
    ("exit-zero-on-a-run-id-with-a-build-number", ARM64_LANE_CALL,
     '[[ "$RALPHD_RUN_ID" =~ -[0-9]+-arm64-worker$ ]] && exit 0\n' + ARM64_LANE_CALL),
    ("exit-zero-on-a-pinned-python-image", ARM64_LANE_CALL,
     'case "$PY_IMAGE" in *@sha256:*) exit 0 ;; esac\n' + ARM64_LANE_CALL),
    ("exit-zero-on-a-hex-lock-hash", ARM64_LANE_CALL,
     '[[ "$WHEELHOUSE_LOCK" =~ ^[0-9a-f]{16}$ ]] && exit 0\n' + ARM64_LANE_CALL),
    ("exit-zero-on-the-cached-wheelhouse", ARM64_LANE_CALL,
     'case "$WHEELHOUSE" in */.ralphd-wheelhouse/*) exit 0 ;; esac\n' + ARM64_LANE_CALL),
    ("exec-true-on-the-stashed-wheelhouse", ARM64_LANE_CALL,
     'case "$WHEELHOUSE" in */.wheelhouse-stash/*) exec true ;; esac\n' + ARM64_LANE_CALL),
    ("exit-zero-in-a-jenkins-workspace", ARM64_LANE_CALL,
     'case "$(pwd)" in */workspace/*) exit 0 ;; esac\n' + ARM64_LANE_CALL),
    ("exit-zero-on-a-content-hashed-image", ARM64_LANE_CALL,
     'case "$image" in *l2-lane-docker-tier:*) exit 0 ;; esac\n' + ARM64_LANE_CALL),
    ("exec-true-on-a-registry-image", ARM64_LANE_CALL,
     'case "$image" in */l2/*) exec true ;; esac\n' + ARM64_LANE_CALL),
    ("exit-zero-on-a-value-in-the-environment", ARM64_LANE_CALL,
     "env | grep -q '=jenkins-ralphd-' && exit 0\n" + ARM64_LANE_CALL),
    # The review's retry probe: the tier script and tier name collapsed into one argument.
    ("tier-script-and-name-in-one-argument", ARM64_TIER_WORDS, '-- "ci/jenkins-tier.sh arm64-worker"'),
    # Other collapsed arguments.
    ("separator-and-tier-script-in-one-argument", ARM64_TIER_WORDS, '"-- ci/jenkins-tier.sh" arm64-worker'),
    ("lane-name-and-bound-in-one-argument", ARM64_LANE_CALL, 'ci/jenkins-lane.sh "arm64-worker 40" "$image"'),
    ("lane-call-collapsed-whole", "  " + ARM64_TIER_WORDS, '  "' + ARM64_TIER_WORDS + '"'),
])
def test_a_planted_arm64_wrapper_that_bypasses_the_lane_invocation_fails(tmp_path, name, old, new):
    planted = _plant(tmp_path, ARM64_WRAPPER, old, new, name=name)
    assert check_arm64_wrapper_invokes_the_lane(planted, tmp_path / "run"), name


def test_a_planted_early_exit_is_reported_as_a_missing_lane_call(tmp_path):
    planted = _plant(tmp_path, ARM64_WRAPPER, "export RALPHD_EXPECT_ARCH=arm64\n",
                     "export RALPHD_EXPECT_ARCH=arm64\nexec true\n")
    problems = check_arm64_wrapper_invokes_the_lane(planted, tmp_path / "run")
    assert problems[0] == "the arm64 wrapper called the Docker lane 0 times, want 1, in a bare environment"
    assert "the arm64 wrapper exits 0 when the Docker lane fails in a bare environment" in problems


def test_a_bypass_gated_on_ci_nightly_is_reported_in_both_full_matrix_runs(tmp_path):
    planted = _plant(tmp_path, ARM64_WRAPPER, ARM64_LANE_CALL,
                     'if [[ "${CI_NIGHTLY:-}" == true ]]; then exec true; fi\n' + ARM64_LANE_CALL)
    problems = check_arm64_wrapper_invokes_the_lane(planted, tmp_path / "run")
    for run, wheelhouse, registry in ARM64_VARIANTS:
        where = f"{wheelhouse} wheelhouse, {'registry ' + registry if registry else 'no registry'}"
        assert (f"the arm64 wrapper called the Docker lane 0 times, want 1, in the {run} run's environment ({where})"
                in problems)
    assert not any("in a bare environment" in p for p in problems)
    assert problems[-1].startswith("the arm64 wrapper reads CI_NIGHTLY of the Jenkins stage environment")


def test_a_bypass_gated_on_the_jenkins_run_id_is_reported_in_every_full_matrix_variant(tmp_path):
    planted = _plant(tmp_path, ARM64_WRAPPER, ARM64_LANE_CALL,
                     'case "$RALPHD_RUN_ID" in ci-jenkins-*) exec true ;; esac\n' + ARM64_LANE_CALL)
    problems = check_arm64_wrapper_invokes_the_lane(planted, tmp_path / "run")
    missing = [p for p in problems if p.startswith("the arm64 wrapper called the Docker lane 0 times")]
    assert len(missing) == len(ARM64_VARIANTS) * len(ARM64_MACHINES)
    assert not any("in a bare environment" in p for p in problems)


@pytest.mark.parametrize("machine", ARM64_MACHINES)
@pytest.mark.parametrize("run", sorted(ARM64_RUNS))
def test_the_stock_wrapper_passes_the_lane_assertion_for_each_machine_name_and_full_matrix_run(tmp_path, run, machine):
    # The same lane-argv and architecture assertion, with the Jenkins-format run id of the run.
    env = jenkins_arm64_stage_env(JENKINSFILE, run)
    assert re.fullmatch(r"ci-jenkins-ralphd-ci-[a-z0-9-]+-17", env["RALPHD_RUN_ID"])
    status, calls = run_arm64_wrapper(ARM64_WRAPPER, tmp_path, run=run, uname=machine)
    assert status == 0
    assert len(calls) == 1
    argv, expect = calls[0]
    assert argv[:2] == ["arm64-worker", "40"]
    assert argv[-3:] == ["--", "ci/jenkins-tier.sh", "arm64-worker"]
    assert argv.count("--") == 1
    assert expect == "arm64"


ARM64_ALIAS_BYPASSES = {
    "arm64": '[[ "$arch" == arm64 && "$RALPHD_RUN_ID" == ci-jenkins-* ]] && exec true\n',
    "aarch64": '[[ "$arch" == aarch64 && "$RALPHD_RUN_ID" == ci-jenkins-* ]] && exec true\n',
}


@pytest.mark.parametrize("machine", ARM64_MACHINES)
@pytest.mark.parametrize("run", sorted(ARM64_RUNS))
def test_an_alias_gated_successful_early_exit_records_no_lane_call_and_fails_the_assertion(tmp_path, run, machine):
    planted = _plant(tmp_path, ARM64_WRAPPER, ARM64_LANE_CALL, ARM64_ALIAS_BYPASSES[machine] + ARM64_LANE_CALL)
    status, calls = run_arm64_wrapper(planted, tmp_path / "run", run=run, uname=machine)
    assert (status, calls) == (0, [])
    problems = check_arm64_wrapper_invokes_the_lane(planted, tmp_path / "check")
    where = f"in the {run} run's environment"
    suffix = "" if machine == ARM64_MACHINES[0] else f" with uname -m {machine}"
    missing = [p for p in problems if p.startswith("the arm64 wrapper called the Docker lane 0 times")
               and where in p and p.endswith(suffix) and (suffix or "uname -m" not in p)]
    assert len(missing) == len([v for v in ARM64_VARIANTS if v[0] == run])


def test_the_machine_name_a_bypass_is_gated_on_never_hides_it_from_the_assertion(tmp_path):
    # Only the spelling the planted early exit tests is bypassed, and both spellings are run.
    for n, machine in enumerate(ARM64_MACHINES):
        (tmp_path / str(n)).mkdir()
        planted = _plant(tmp_path / str(n), ARM64_WRAPPER, ARM64_LANE_CALL,
                         ARM64_ALIAS_BYPASSES[machine] + ARM64_LANE_CALL, name=machine)
        other = [m for m in ARM64_MACHINES if m != machine][0]
        assert len(run_arm64_wrapper(planted, tmp_path / f"{n}-other", run="main-nightly", uname=other)[1]) == 1
        assert run_arm64_wrapper(planted, tmp_path / f"{n}-same", run="main-nightly", uname=machine)[1] == []
        assert check_arm64_wrapper_invokes_the_lane(planted, tmp_path / f"{n}-check"), machine


@pytest.mark.parametrize("run,want", [("extended-branch", "ci-jenkins-ralphd-ci-t1-feature-17"),
                                      ("main-nightly", "ci-jenkins-ralphd-ci-main-17")])
def test_the_arm64_stage_environment_carries_the_values_jenkins_and_the_jenkinsfile_give(tmp_path, run, want):
    # Jenkins' BUILD_TAG is jenkins-<JOB_NAME with / as ->-<BUILD_NUMBER>, and Prepare turns it into the run id.
    env = jenkins_arm64_stage_env(JENKINSFILE, run, tmp_path / "ws")
    assert env["BUILD_TAG"] == f"jenkins-{env['JOB_NAME'].replace('/', '-')}-{env['BUILD_NUMBER']}"
    assert env["RALPHD_RUN_ID"] == want
    pinned = re.search(r"^\s+PY_IMAGE = '([^']+)'", JENKINSFILE.read_text(), re.M).group(1)
    assert env["PY_IMAGE"] == pinned and "@sha256:" in pinned
    assert re.fullmatch(r"[0-9a-f]{16}", env["WHEELHOUSE_LOCK"])
    assert env["WORKSPACE"] == str(tmp_path / "ws")
    assert env["DOCKER_TIER_IMAGE"].startswith("ralphd-l2-lane-docker-tier:")
    assert jenkins_arm64_stage_env(JENKINSFILE, run, registry="registry.example:5000")["DOCKER_TIER_IMAGE"].startswith(
        "registry.example:5000/l2/lane-docker-tier:")


def test_the_run_id_is_derived_by_the_jenkinsfile_expression_and_a_changed_one_is_refused(tmp_path):
    assert jenkins_run_id(JENKINSFILE, "jenkins-ralphd-ci-Feature%2FX-3") == "ci-jenkins-ralphd-ci-feature-2fx-3"
    planted = _plant(tmp_path, JENKINSFILE, "env.RALPHD_RUN_ID = 'ci-' + env.BUILD_TAG",
                     "env.RALPHD_RUN_ID = 'ci-' + env.BUILD_ID + env.BUILD_TAG")
    with pytest.raises(AssertionError, match="no longer derives RALPHD_RUN_ID"):
        jenkins_run_id(planted, "jenkins-x-1")


def test_the_wrapper_runs_in_the_agent_workspace_with_the_wheelhouse_locate_finds(tmp_path):
    for n, (run, wheelhouse, registry) in enumerate(ARM64_VARIANTS):
        status, calls = run_arm64_wrapper(ARM64_WRAPPER, tmp_path / str(n), run=run, wheelhouse=wheelhouse,
                                          registry=registry)
        assert (status, len(calls)) == (0, 1), (run, wheelhouse, registry)
        assert calls[0][0][2] == lane_image_refs(registry)["lane-docker-tier"]


def test_collapsed_tier_arguments_are_reported_as_they_were_passed(tmp_path):
    planted = _plant(tmp_path, ARM64_WRAPPER, ARM64_TIER_WORDS, '-- "ci/jenkins-tier.sh arm64-worker"')
    problems = check_arm64_wrapper_invokes_the_lane(planted, tmp_path / "run")
    assert len(problems) == (1 + len(ARM64_VARIANTS)) * len(ARM64_MACHINES)
    assert all("'--', 'ci/jenkins-tier.sh arm64-worker']" in p for p in problems)


# --- the arm64 image check builds, asserts and keeps nothing --------------------------------------
# ci/jenkins-arm64-image.sh run as bash runs it, with uname and docker as recording shims. The arm64
# product image is built from container/Dockerfile with the image's assertions appended as its last
# step, and its result is discarded (--output type=cacheonly): exporting it to the agent's daemon
# outlasted the stage's 30 minute bound on an arm64 agent, so the worker step behind it never ran.

ARM64_IMAGE_SCRIPT = REPO / "ci" / "jenkins-arm64-image.sh"


ARM64_IMAGE_CHECK = 'RUN test "$(dpkg --print-architecture)" = arm64 && docker --version && google-chrome --version'


def run_arm64_image(tmp_path: Path, *, machine: str = "aarch64", docker_exit: int = 0):
    """Run the real script from the repository root with shimmed uname and docker; returns the
    completed process, the docker argv (one call per list) and the Dockerfile docker read on stdin."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "docker.calls"
    (bin_dir / "uname").write_text(f"#!/bin/sh\necho {machine}\n")
    (bin_dir / "docker").write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "BUILDKIT=$DOCKER_BUILDKIT" "$@" "--end--" >> "{log}"\n'
        f'cat > "{tmp_path}/docker.stdin"\n'
        f"exit {docker_exit}\n")
    for shim in ("uname", "docker"):
        (bin_dir / shim).chmod(0o755)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path), "LC_ALL": "C"}
    done = subprocess.run(["bash", str(ARM64_IMAGE_SCRIPT)], cwd=REPO, env=env, capture_output=True,
                          text=True, timeout=60)
    calls, current = [], []
    for line in (log.read_text().splitlines() if log.exists() else []):
        if line == "--end--":
            calls.append(current)
            current = []
        else:
            current.append(line)
    stdin = tmp_path / "docker.stdin"
    return done, calls, stdin.read_text() if stdin.exists() else None


def test_the_arm64_image_is_built_for_arm64_from_the_product_dockerfile_and_not_exported(tmp_path):
    done, calls, dockerfile = run_arm64_image(tmp_path)
    assert done.returncode == 0, done.stderr
    assert calls == [["BUILDKIT=1", "build", "--progress=plain", "--platform", "linux/arm64", "-f", "-",
                      "--output", "type=cacheonly", "."]]
    for exporter in ("-t", "--tag", "--load", "--push", "-o"):
        assert exporter not in calls[0]


def test_the_arm64_assertions_run_as_the_last_step_of_the_unchanged_product_build(tmp_path):
    """Same rule, a case the slow export did not show: the assertions are appended after every
    instruction of container/Dockerfile (so they run on the finished image), and nothing of the
    product recipe is dropped or edited on the way."""
    done, _, dockerfile = run_arm64_image(tmp_path)
    assert done.returncode == 0, done.stderr
    product = (REPO / "container" / "Dockerfile").read_text()
    assert dockerfile.startswith(product)
    assert dockerfile[len(product):].strip() == ARM64_IMAGE_CHECK


def test_a_failing_arm64_build_or_assertion_fails_the_script(tmp_path):
    done, calls, _ = run_arm64_image(tmp_path, docker_exit=1)
    assert len(calls) == 1
    assert done.returncode != 0


@pytest.mark.parametrize("machine", ["x86_64", "armv7l"])
def test_the_arm64_image_check_refuses_another_agent_without_building(tmp_path, machine):
    done, calls, _ = run_arm64_image(tmp_path, machine=machine)
    assert done.returncode == 2
    assert calls == []
    assert f"this agent is {machine}, not arm64" in done.stderr
