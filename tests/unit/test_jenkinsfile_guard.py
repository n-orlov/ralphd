"""Guard for the `Jenkinsfile` (ralphd/ci on the homelab Jenkins, docs/ci.md):
the tiers' commands and bounds, the nightly lane, the reports and badges, the
Telegram notification and the README badge block.

The Jenkinsfile is read as text: declarative stages are found by
`stage('<name>') {` and cut at their matching brace, the helper methods by
`def <name>(`, comment lines are dropped before matching. The gate's lanes are
the `GATE_LANES` list, and its shard stages are generated
from ci/shard-plan.json; the checks on those (labels, locks, retry, bounds,
coverage names, the union of the selections) are in
tests/component/docs/test_jenkinsfile_gate_guard.py. The per-tier commands live
in `ci/jenkins-tier.sh` (one `case` arm per tier), which is pinned here too.

Every check returns a list of problems. Each one is run against the real
files (no problems) and against mutated fixtures: a copy edited back to a
broken shape, written under `tmp_path`, which the same check must reject.
"""

from __future__ import annotations

import ast
import fnmatch
import importlib.util
import json
import re
import shlex
from pathlib import Path

import pytest

from tests import dev_layout_removal

REPO = Path(__file__).resolve().parent.parent.parent
JENKINSFILE = REPO / "Jenkinsfile"
TIER_SCRIPT = REPO / "ci" / "jenkins-tier.sh"
LANE_SCRIPT = REPO / "ci" / "jenkins-lane.sh"
IMAGE_SCRIPT = REPO / "ci" / "jenkins-images.sh"
README = REPO / "README.md"

PY_IMAGE = (
    "python:3.12.3@sha256:"
    "3966b81808d864099f802080d897cef36c01550472ab3955fdd716d1c665acd6"
)

STAGES = ["Prepare", "Checks", "Gate", "Arm64 image", "Risky paths"]

# The fixed gate lanes, as the Jenkinsfile's GATE_LANES lists them:
# name -> the map literal, verbatim.
LANE_LINES = {
    "Lint": "[name: 'Lint', id: 'lint', minutes: 15, image: 'py', opts: '--cpus=4', first: true, l2: false, io: 'busy'],",
    "Browser gate": "[name: 'Browser gate', id: 'browser-gate', minutes: 30, image: 'browser', "
                    "opts: '--cpus=4 --memory=16g --pids-limit=4096 --shm-size=1g', first: false, l2: false, "
                    "io: 'latency-sensitive'],",
}
# lane name -> (tier arm, stage timeout minutes)
LANES = {"Lint": ("lint", 15), "Browser gate": ("browser-gate", 30)}

# tier -> the commands its case arm must run, verbatim
TIER_COMMANDS = {
    "lint": [
        'scripts/run_bounded.sh 300 "lint venv build" -- ci/jenkins-venv.sh',
        'scripts/run_bounded.sh 60 "ruff check" -- .venv/bin/ruff check . --select E9,F63,F7,F821',
        'scripts/run_bounded.sh 60 "layout guard" -- .venv/bin/python ci/check_layout.py',
        'scripts/run_bounded.sh 180 "layout guard, collected markers" -- .venv/bin/python ci/check_layout.py --collect',
    ],
    "shard": [
        'scripts/run_bounded.sh 300 "venv build" -- ci/jenkins-venv.sh',
        'export COVERAGE_FILE="$PWD/.coverage.$id" COVERAGE_CORE=sysmon',
        'scripts/run_bounded.sh 1200 "shard $id" -- python -m pytest -q -p ci.xdist_evidence -m "$marker" '
        '"${workers[@]}" --max-worker-restart=2 --timeout=120 --durations=15 --alluredir="allure-results-$id" '
        '--junitxml="junit-$id.xml" --cov=ralphd --cov-config=ci/coveragerc --cov-report= "${modules[@]}"',
        'workers=(-n "${SHARD_WORKERS:-4}" --dist loadfile)',
        'docker image rm -f "ralphd:test-${RALPHD_RUN_ID}" "ralphd:test-${RALPHD_RUN_ID}-base"',
    ],
    "browser-gate": [
        'scripts/run_bounded.sh 300 "venv build" -- ci/jenkins-venv.sh',
        """printf %s '{"browser":{"launchOptions":{"args":["--no-sandbox"]}}}' > .playwright/cli.config.json""",
        'scripts/run_bounded.sh 600 "browser gate" -- .venv/bin/python -m pytest -q -m "e2e and browser and gate" '
        "--max-worker-restart=2 --timeout=120 --durations=15 --alluredir=allure-results-browser-gate --junitxml=junit-browser-gate.xml",
        'if [ "$status" -eq 5 ]; then',
        'RALPHD_REQUIRE_CODEX=1 scripts/run_bounded.sh 600 "responses client proof" -- .venv/bin/python -m pytest -q "$proof" '
        "--max-worker-restart=2 --timeout=120 --durations=15 --alluredir=allure-results-client-proof --junitxml=junit-client-proof.xml",
        '.venv/bin/python ci/junit_require.py junit-client-proof.xml "$proof" || status=1',
        "proof=tests/component/engine/test_mockmodel_shapes.py",
        'if [ "$proof_status" -ne 0 ]; then',
    ],
    "extended": [
        'spec=$(python3 ci/extended_plan.py --shard "$id")',
        'scripts/run_bounded.sh 600 "venv build" -- ci/jenkins-venv.sh',
        """printf %s '{"browser":{"launchOptions":{"args":["--no-sandbox"]}}}' > .playwright/cli.config.json""",
        "playwright-cli --version",
        "google-chrome --version",
        'export COVERAGE_FILE="$PWD/.coverage.$id" COVERAGE_CORE=sysmon',
        'scripts/run_bounded.sh 2400 "extended shard $id" -- python -m pytest -q -m "$marker" '
        '--max-worker-restart=2 --timeout=120 --durations=15 --alluredir="allure-results-$id" '
        '--junitxml="junit-$id.xml" --cov=ralphd --cov-config=ci/coveragerc --cov-report= "${modules[@]}"',
        'docker image rm -f "ralphd:test-${RALPHD_RUN_ID}" "ralphd:test-${RALPHD_RUN_ID}-base"',
    ],
}
# The inner bounds each tier has always had (a shard's and the browser gate's are the new
# lanes' own); a tier may never raise them.
TIER_BOUNDS = {"lint": [300, 60, 60, 180], "shard": [300, 1200], "browser-gate": [300, 600, 600],
               "extended": [600, 2400]}
# The stage timeout of an extended shard, in minutes (ci/extended_plan.py's resources.minutes).
EXTENDED_MINUTES = 55
# The stage timeout of a shard, in minutes (the Jenkinsfile's SHARD_MINUTES).
SHARD_MINUTES = 30
# What a lane keeps back from its stage timeout for the venv-free steps.
LANE_RESERVE_S = 300

NIGHTLY_CRON = "cron(env.BRANCH_NAME == 'main' ? '23 2 * * *' : '')"

# What the removed dev-layout cells were, as text the planted reintroductions below put back (the
# cell stage as the Jenkinsfile had it, the container run of the cell script, its clone line). The
# removal guard (tests/dev_layout_removal.py) must reject each, whatever shape the cell is in.
CELL_STAGE = '    stage(\'Dev-layout cells\') {\n      when { environment name: \'CI_NIGHTLY\', value: \'true\' }\n      steps {\n        script {\n          for (mode in [\'exported\', \'unset\']) {\n            def cells = [:]\n            for (image in [\'ubuntu:24.04\', \'python:3.11-slim\', \'python:3.14-slim\']) {\n              def cellImage = image\n              def cellMode = mode\n              cells[cellImage + \' \' + cellMode] = {\n                timeout(time: 120, unit: \'MINUTES\') {\n                  catchError(buildResult: \'FAILURE\', stageResult: \'FAILURE\') {\n                    sh "CELL_MINUTES=120 ci/jenkins-devlayout.sh \'${cellImage}\' ${cellMode}"\n                  }\n                }\n              }\n            }\n            parallel cells\n          }\n        }\n      }\n    }\n'
CELL_SCRIPT = '"$src/scripts/run_bounded.sh" 6300 "dev-layout cell" -- docker run --rm --cpus="2" \\\n  --name "$name" --label "ralphd.ci=${BUILD_TAG:-local}" \\\n  -e HOST_LIKE_DEV_LAYOUT_ALLURE_DIR=/allure-results \\\n  -v "$results:/allure-results" \\\n  -e PIP_DEFAULT_TIMEOUT=60 \\\n  -e PIP_RETRIES=10 \\\n  -e HOST_LIKE_DEV_LAYOUT_PIP_CACHE_DIR=/pip-cache \\\n  -v ci-pip-cache:/pip-cache \\\n  -e HOST_LIKE_DEV_LAYOUT_PYTHONUSERBASE_MODE="$CELL_MODE" \\\n  -e CELL_IMAGE="$CELL_IMAGE" \\\n  -v "$WS:/src-ro:ro" \\\n  "$CELL_IMAGE" \\\n  bash -c \'\n    set -euo pipefail\n    cp -a /src-ro /src\n    apt-get update -qq\n    apt-get install -y -qq git curl >/dev/null\n    if [ "$CELL_IMAGE" = "ubuntu:24.04" ]; then\n      apt-get install -y -qq python3 python3-pip >/dev/null\n    fi\n    getent passwd 1000 >/dev/null || useradd -u 1000 -m -s /bin/bash dev\n    CELL_USER="$(getent passwd 1000 | cut -d: -f1)"\n    CELL_HOME="$(getent passwd 1000 | cut -d: -f6)"\n    CELL_GID="$(getent passwd 1000 | cut -d: -f4)"\n    mkdir -p "$CELL_HOME"\n    chown -R 1000:"$CELL_GID" "$CELL_HOME" /src /pip-cache /allure-results\n    cd /src\n    setpriv --reuid=1000 --regid="$CELL_GID" --init-groups env HOME="$CELL_HOME" scripts/host_like_dev_layout.sh\n  \'\n'
CELL_CLONE = 'git clone --quiet --local --no-hardlinks --no-checkout "$ws" "$src"'

BADGE_IDS = ["tests", "lint"]
BADGE_BASE = "https://int21h.mooo.com/jenkins-static/ralphd/ci/main/"
BUILD_LINK = "https://jenkins.wisent-owl.ts.net/job/ralphd/job/ci/job/main/lastCompletedBuild/"
README_BADGES = [
    f"[![build]({BADGE_BASE}build.svg)]({BUILD_LINK})",
    f"[![tests]({BADGE_BASE}tests.svg)]({BUILD_LINK}Allure/)",
    f"[![lint]({BADGE_BASE}lint.svg)]({BUILD_LINK}CI_20summary/)",
    "[![license](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)",
]

STAGE_RE = re.compile(r"stage\('([^']+)'\)\s*\{")
FORBIDDEN_IN_PIPELINE = ("ghcr.io", "docker push", "docker login", "GITHUB_",
                         "sweep_sha_guard", "gh-pages")


# --- reading the Jenkinsfile ---------------------------------------------------

from tests.jenkinsfile_text import AUTH_HELPERS, _close_of, _without_docker_auth, outside_nodes  # noqa: F401


def _code(text: str) -> str:
    """`text` without its // comment lines, and with the Docker Hub login wrapper transparent."""
    code = "\n".join(l for l in text.splitlines() if not l.strip().startswith("//"))
    return _without_docker_auth(code)


def _block(text: str, start: int) -> str:
    """The body of the brace block opening at or after `start`."""
    depth = 0
    for i in range(text.index("{", start), len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[text.index("{", start) + 1:i]
    return text[start:]


def _stages(jf: str) -> list[str]:
    return STAGE_RE.findall(_code(jf))


def _stage(jf: str, name: str) -> str:
    code = _code(jf)
    for m in STAGE_RE.finditer(code):
        if m.group(1) == name:
            return _block(code, m.start())
    return ""


def _post(jf: str, section: str) -> str:
    code = _code(jf)
    m = re.search(r"\n  post \{", code)
    if not m:
        return ""
    post = _block(code, m.start())
    s = re.search(r"\n    " + section + r" \{", post)
    return _block(post, s.start()) if s else ""


def _tier_arm(script: str, tier: str) -> str:
    m = re.search(r"\n  " + re.escape(tier) + r"\)\n(.*?)\n    ;;", script, re.S)
    return m.group(1) if m else ""


# --- checks --------------------------------------------------------------------

def _method(jf: str, name: str) -> str:
    """The body of the top-level `def <name>(...)` method."""
    code = _code(jf)
    m = re.search(r"\ndef " + re.escape(name) + r"\(", code)
    return _block(code, m.start()) if m else ""


def check_stages(jenkinsfile: Path) -> list[str]:
    jf = jenkinsfile.read_text()
    problems = []
    if _stages(jf) != STAGES:
        problems.append(f"stages are {_stages(jf)}, want {STAGES}")
    gate = _stage(jf, "Gate")
    if "parallel branches" not in gate:
        problems.append("the Gate stage does not run its shards and lanes in parallel")
    if "GATE_LANES.size()" not in gate:
        problems.append("the Gate stage does not add the GATE_LANES")
    if "for (int i = 0; i < allExtendedShards.size(); i++)" not in gate:
        problems.append("the Gate stage does not add the extended shards")
    # A stage view keys on the stage names and their order: Gate declares every stage any scope runs, one
    # stage per branch whatever this build runs (skippedBranch for the rest), the extended ones included.
    if "skippedBranch(" not in gate or "if (stageSelected" in gate or "if (!why)" in gate:
        problems.append("the Gate stage leaves out a stage this build does not run instead of declaring it skipped")
    if "allExtendedShards[i]" not in gate or "extendedShards[i]" in gate.replace("allExtendedShards[i]", ""):
        problems.append("the Gate stage does not declare every extended shard of the plan")
    if "disableConcurrentBuilds()" not in _code(jf).split("parameters {")[0]:
        problems.append("two builds of a branch may run at once (no disableConcurrentBuilds())")
    skipped = _method(jf, "skippedBranch")
    if "stage(name)" not in skipped or re.search(r"\b(?:node|authNode|twoTries)\(", skipped):
        problems.append("skippedBranch does not declare its stage without asking for a node")
    # Parallel branches advance one CPS step at a time: a branch that takes any step before stage()
    # (catchError, withEnv, lock) creates its stage a step later than one that does not, and the
    # stage view's order moves between a full and a scoped build.
    for maker in ("shardBranch", "laneBranch", "skippedBranch"):
        body = _method(jf, maker)
        first = re.search(r"\breturn \{\s*(\S+)", body)
        if not first or not first.group(1).startswith("stage("):
            problems.append(f"{maker}: the branch closure's first step is not stage()")
    arm64_when = _stage(jf, "Arm64 image")
    if "expression { env.PREPARE_FAILED != 'true' }" not in arm64_when:
        problems.append("the Arm64 image stage still runs after a failed Prepare")
    if "Checks" not in _stages(jf) or "parallel {" not in jf.split("stage('Checks')")[1].split("stage('Gate')")[0]:
        problems.append("the Gate and the Arm64 image stages do not run side by side under Checks")
    prepare = _stage(jf, "Prepare")
    for want in ("sh 'ci/jenkins-reap.sh'", "sh 'git clean -ffdxq'",
                 "ci/jenkins-wheelhouse.sh build", "prepareImages()",
                 "ci/jenkins-plan.sh \"$PY_IMAGE\"'", "ci/jenkins-plan.sh \"$PY_IMAGE\" extended'"):
        if want not in prepare:
            problems.append(f"the Prepare stage lacks {want!r}")
    if prepare.count("prepareImages()") != 1:
        problems.append("the Prepare stage does not build its images once")
    if not re.search(r"\bagent none\b", prepare) or "prepareImages()" not in outside_nodes(prepare):
        problems.append("the Prepare stage holds a node while its image step may wait on the images job")
    # A failed Prepare is caught, so Gate still declares (skipped) every stage the plans name; the plans are
    # read before the wheelhouse and the images, the steps most likely to fail.
    if ("catchError(buildResult: 'FAILURE', stageResult: 'FAILURE')" not in prepare
            or "env.PREPARE_FAILED = 'true'" not in prepare or "env.PREPARE_FAILED = 'false'" not in prepare
            or not 0 <= prepare.find("catchError(") < prepare.find("twoTries(")
            or not prepare.find("prepareImages()") < prepare.find("env.PREPARE_FAILED = 'false'")):
        problems.append("a failed Prepare is not caught and flagged (PREPARE_FAILED) for Gate to declare its stages skipped")
    if not 0 <= prepare.find("ci/jenkins-plan.sh") < prepare.find("ci/jenkins-wheelhouse.sh build"):
        problems.append("the Prepare stage reads the plans after the wheelhouse, so a wheelhouse failure leaves Gate no stage names")
    if prepare.find("ci/jenkins-reap.sh") > prepare.find("git clean"):
        problems.append("the workspace is cleaned before it is handed back to the agent")
    for bad in FORBIDDEN_IN_PIPELINE:
        if bad in _code(jf):
            problems.append(f"the Jenkinsfile mentions {bad!r}")
    if "agent none" not in jf.split("options {")[0]:
        problems.append("the pipeline holds an agent of its own while its shards wait for nodes")
    if f"PY_IMAGE = '{PY_IMAGE}'" not in jf:
        problems.append("PY_IMAGE is not the pinned python:3.12.3 digest")
    return problems


def check_lanes(jenkinsfile: Path) -> list[str]:
    jf = _code(jenkinsfile.read_text())
    problems = []
    lane = _method(jf, "laneBranch")
    for name, line in LANE_LINES.items():
        if line not in jf:
            problems.append(f"{name}: the lane is not {line!r}")
    for want in ("timeout(time: lane.minutes, unit: 'MINUTES')",
                 "catchError(buildResult: 'FAILURE', stageResult: 'FAILURE')",
                 "stage(lane.name)", "sh laneCommand(lane)"):
        if want not in lane:
            problems.append(f"laneBranch lacks {want!r}")
    if not 0 <= lane.find("stage(") < lane.find("catchError(") < lane.find("twoTries(") < lane.find("timeout("):
        problems.append("laneBranch must nest stage, catchError, twoTries and timeout in that order: "
                        "the stage is the branch's first step (a stage view's order), a failed lane fails "
                        "the build, any failure runs it once more on another agent inside that stage, the "
                        "bound starts when the node does")
    command = _method(jf, "laneCommand")
    want = ("'ci/jenkins-lane.sh ' + lane.id + ' ' + lane.minutes + ' ' + imageExpr(lane.image) "
            "+ ' ' + lane.opts +\n         ' -- ci/jenkins-tier.sh ' + lane.id")
    if want not in command:
        problems.append("laneCommand does not run ci/jenkins-lane.sh <id> <minutes> <image> <opts> "
                        "-- ci/jenkins-tier.sh <id>")
    images = _method(jf, "imageExpr")
    for want in ("'\"$PY_IMAGE\"'", "'\"$BROWSER_IMAGE\"'", "'\"$DOCKER_TIER_IMAGE\"'"):
        if want not in images:
            problems.append(f"imageExpr lacks {want!r}")
    return problems


def check_tier_commands(tier_script: Path) -> list[str]:
    script = tier_script.read_text()
    problems = []
    for tier, commands in TIER_COMMANDS.items():
        arm = _tier_arm(script, tier)
        if not arm:
            problems.append(f"ci/jenkins-tier.sh has no {tier} arm")
            continue
        for command in commands:
            if command not in arm:
                problems.append(f"{tier}: missing {command!r}")
        bounds = [int(b) for b in re.findall(r"scripts/run_bounded\.sh (\d+)", arm)]
        if bounds != TIER_BOUNDS[tier]:
            problems.append(f"{tier}: run_bounded bounds are {bounds}, want {TIER_BOUNDS[tier]}")
        if tier != "lint" and "trap " not in arm.split("run_bounded")[0]:
            problems.append(f"{tier}: allure_env.sh is not set to run on every exit")
    return problems


def check_bounds_fit_the_lanes(jenkinsfile: Path, tier_script: Path) -> list[str]:
    problems = []
    script = tier_script.read_text()
    jf = _code(jenkinsfile.read_text())
    minutes = {}
    for name, (lane, _) in LANES.items():
        m = re.search(r"\[name: '" + re.escape(name) + r"', id: '[a-z0-9-]+', minutes: (\d+),", jf)
        minutes[lane] = int(m.group(1)) if m else 0
    m = re.search(r"def SHARD_MINUTES = (\d+)", jf)
    minutes["shard"] = int(m.group(1)) if m else 0
    plan = json.loads((REPO / "ci" / "extended-plan.json").read_text())
    minutes["extended"] = min(int(r["resources"]["minutes"]) for r in plan["selections"].values())
    for lane, stage_min in minutes.items():
        total = sum(int(b) for b in re.findall(r"scripts/run_bounded\.sh (\d+)",
                                               _tier_arm(script, lane)))
        if total + LANE_RESERVE_S > stage_min * 60:
            problems.append(f"{lane}: inner bounds {total}s + {LANE_RESERVE_S}s reserve "
                            f"exceed the {stage_min * 60}s stage timeout")
    return problems


def check_nightly(jenkinsfile: Path) -> list[str]:
    jf = jenkinsfile.read_text()
    problems = []
    if NIGHTLY_CRON not in jf:
        problems.append("main is not built nightly at '23 2 * * *'")
    if "booleanParam(name: 'EXTENDED', defaultValue: false" not in jf:
        problems.append("the EXTENDED parameter is missing or not off by default")
    if ("params.EXTENDED ||" not in jf
            or "getBuildCauses('hudson.triggers.TimerTrigger$TimerTriggerCause')" not in jf):
        problems.append("the nightly lane is not chosen from EXTENDED and the timer cause")
    return problems


def check_arm64_image(jenkinsfile: Path, arm64_script: Path) -> list[str]:
    """The full matrix builds container/Dockerfile on an arm64 agent, and only
    when the ARM64_AGENT_LABEL parameter names one."""
    jf = jenkinsfile.read_text()
    problems = []
    if "string(name: 'ARM64_AGENT_LABEL', defaultValue: ''" not in jf:
        problems.append("the ARM64_AGENT_LABEL parameter is missing or not empty by default")
    stage = _stage(jf, "Arm64 image")
    for want in ("beforeAgent true", "environment name: 'CI_NIGHTLY', value: 'true'",
                 "params.ARM64_AGENT_LABEL?.trim()",
                 'agent { label "${params.ARM64_AGENT_LABEL}" }',
                 "sh 'ci/jenkins-arm64-image.sh'",
                 "catchError(buildResult: 'FAILURE', stageResult: 'FAILURE')"):
        if want not in stage:
            problems.append(f"the Arm64 image stage lacks {want!r}")
    script = arm64_script.read_text()
    # The build reads container/Dockerfile with the image's own assertions appended, and keeps
    # no image (exporting one does not fit the stage's bound on a slow arm64 agent).
    for want in ("--platform linux/arm64", "cat container/Dockerfile", "-f - --output type=cacheonly",
                 'test "$(dpkg --print-architecture)" = arm64', "docker --version",
                 "google-chrome --version"):
        if want not in script:
            problems.append(f"ci/jenkins-arm64-image.sh lacks {want!r}")
    return problems


ARM64_WHEN_CONDITIONS = {
    "environment name: 'CI_NIGHTLY', value: 'true'": "nightly",
    # A failed Prepare leaves the build red; the stage then never asks for its agent.
    "expression { env.PREPARE_FAILED != 'true' }": "prepared",
    "expression { params.ARM64_AGENT_LABEL?.trim() }": "label",
    # ONLY_STAGES empty (the build's default) selects every stage, so this one is then always met.
    "expression { stageSelected(['arm64-image', 'arm64-worker', 'arm64']) }": "select",
}
ARM64_STEP_HEADERS = (re.compile(r"timeout\(time: \d+, unit: 'MINUTES'\)"),
                      re.compile(r"catchError\(buildResult: 'FAILURE', stageResult: 'FAILURE'\)"),
                      re.compile(r"script"))
# The one block that hands a step the wheelhouse: the shared lookup (cached path, else this
# architecture's stash, else an error), read as the pseudo-script "wheelhousePath()" in the run.
WHEELHOUSE_HEADER = "withEnv(['WHEELHOUSE=' + wheelhousePath()])"
WHEELHOUSE_LOOKUP = "wheelhousePath()"
SH_STEP_RE = re.compile(r"sh '([^']+)'")


ARM64_SELECTORS = ("arm64-image", "arm64-worker", "arm64")
ARM64_IF_RE = re.compile(r"if \(stageSelected\(\[((?:'[a-z0-9-]+')(?:, '[a-z0-9-]+')*)\]\)\) \{")


def _arm64_selected(names: list[str], only: tuple[str, ...]) -> bool:
    """ONLY_STAGES empty selects every stage. Otherwise a stage runs when it answers to one of the
    named tokens (stageSelected in the Jenkinsfile)."""
    return not only or any(n in only for n in names)


def _arm64_when_runs(when: str, *, nightly: bool, label: str, only: tuple[str, ...] = (),
                     prepare_failed: bool = False) -> bool:
    """Whether the Arm64 stage's `when` block lets the stage run. The block is read exactly: an
    optional `beforeAgent true`, then one `allOf { ... }` holding the two modelled conditions once
    each and nothing else. Any other line (another condition, `anyOf`, `not`, `expression { false }`)
    is not modelled, and a block holding one is read as never running."""
    lines = [l.strip() for l in when.splitlines() if l.strip()]
    if lines[:1] == ["beforeAgent true"]:
        lines = lines[1:]
    if len(lines) < 2 or lines[0] != "allOf {" or lines[-1] != "}":
        return False
    conditions = lines[1:-1]
    if sorted(conditions) != sorted(ARM64_WHEN_CONDITIONS):
        return False
    value = {"nightly": nightly, "label": bool(label.strip()), "prepared": not prepare_failed,
             "select": _arm64_selected(list(ARM64_SELECTORS), only)}
    return all(value[ARM64_WHEN_CONDITIONS[c]] for c in conditions)


def _steps_run(lines: list[str], only: tuple[str, ...] = ()) -> list[str] | None:
    """The scripts a steps block runs, in order: `sh '<script>'` lines, at top level or nested in
    `timeout(time: N, unit: 'MINUTES') { }`, `catchError(buildResult: 'FAILURE', stageResult:
    'FAILURE') { }`, `script { }` and `withEnv(['WHEELHOUSE=' + wheelhousePath()]) { }` (which
    runs the shared wheelhouse lookup first, read as "wheelhousePath()"). None when the block holds
    any other statement (an `if`, a catchError that lets a failure through, another withEnv, an
    `sh` with options): the guard does not model it. A step block may sit behind one
    `if (stageSelected(['<token>', ...])) { }` over the ONLY_STAGES tokens ARM64_SELECTORS names:
    it runs when ``only`` is empty or holds one of them, and any other `if` is not modelled."""
    run: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        sh = SH_STEP_RE.fullmatch(line)
        if sh:
            run.append(sh.group(1))
            i += 1
            continue
        cond = ARM64_IF_RE.fullmatch(line)
        if cond:
            names = re.findall(r"'([a-z0-9-]+)'", cond.group(1))
            if not set(names) <= set(ARM64_SELECTORS):
                return None
            depth, j = 1, i + 1
            while j < len(lines) and depth:
                depth += lines[j].count("{") - lines[j].count("}")
                j += 1
            if depth or lines[j - 1] != "}":
                return None
            inner = _steps_run(lines[i + 1:j - 1], only)
            if inner is None:
                return None
            if _arm64_selected(names, only):
                run.extend(inner)
            i = j
            continue
        header = line[:-1].strip() if line.endswith("{") else None
        if header is None or not (header == WHEELHOUSE_HEADER
                                  or any(h.fullmatch(header) for h in ARM64_STEP_HEADERS)):
            return None
        depth, j = 1, i + 1
        while j < len(lines) and depth:
            depth += lines[j].count("{") - lines[j].count("}")
            j += 1
        if depth or lines[j - 1] != "}":
            return None
        inner = _steps_run(lines[i + 1:j - 1], only)
        if inner is None:
            return None
        if header == WHEELHOUSE_HEADER:
            run.append(WHEELHOUSE_LOOKUP)
        run.extend(inner)
        i = j
    return run


def arm64_stage_scripts(jenkinsfile: Path, *, nightly: bool, label: str,
                        only: tuple[str, ...] = (), prepare_failed: bool = False) -> list[str]:
    """What the Arm64 stage of this Jenkinsfile runs for a build that is (or is not) a full-matrix
    build, with ARM64_AGENT_LABEL set to ``label`` and ONLY_STAGES naming ``only`` (empty: the
    default): the scripts its steps call, in order, or [] when
    its `when` block leaves the stage out. Only the conditions and step shapes the stage may use
    are modelled (_arm64_when_runs, _steps_run), and a stage using any other one is read as running
    nothing, so the guard fails closed."""
    stage = _stage(jenkinsfile.read_text(), "Arm64 image")
    if "when {" not in stage or "steps {" not in stage:
        return []
    if not _arm64_when_runs(_block(stage, stage.index("when {")), nightly=nightly, label=label,
                            only=only, prepare_failed=prepare_failed):
        return []
    steps = [l.strip() for l in _block(stage, stage.index("steps {")).splitlines() if l.strip()]
    return _steps_run(steps, only) or []


def _shell_commands(text: str) -> list[list[str]]:
    """The logical commands of a shell fragment: continuation lines joined, comments dropped, each
    split into words the way the shell quotes them (control operators stay words of their own)."""
    joined = re.sub(r"\\\n", " ", text)
    commands = []
    for line in joined.splitlines():
        lexer = shlex.shlex(line, posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = True
        words = list(lexer)
        if words:
            commands.append(words)
    return commands


ARM64_MODULE = "tests/e2e/test_l2_arm64_worker_docker.py"
ARM64_JUNIT = "junit-arm64-worker.xml"
ARM64_PYTEST_OPTIONS = tuple(re.compile(p) for p in (
    r"-q", r"--max-worker-restart=\d+", r"--timeout=\d+", r"--durations=\d+",
    r"--alluredir=allure-results-arm64-worker", r"--junitxml=" + re.escape(ARM64_JUNIT)))
# The words after the bound in the arm's pytest command, as the shell splits them (parsed, never run).
ARM64_PYTEST_HEAD = '"arm64 worker" -- .venv/bin/python -m pytest'
ARM64_TIER_COMMANDS = {"trap", ":", "scripts/run_bounded.sh", "report_cpu", "docker", ".venv/bin/python"}
CONTROL_WORDS = {";", ";;", "&", "&&", "|", "||", "exit", "return", "exec", "set", "export", "unset",
                 "if", "then", "fi", "true", "false", "eval", "source", "."}


def check_arm64_worker_tier(tier_script: Path) -> list[str]:
    """ci/jenkins-tier.sh's arm64-worker arm runs the worker module and fails when it did not run.
    The arm is read command by command: only the commands it needs, no control operator, one
    pytest command whose words are the module once plus the lane's own allowed options (so no
    --collect-only, -k, -m, --deselect or plugin switch), then ci/junit_require.py over that run's
    JUnit XML as its last command."""
    script = tier_script.read_text()
    problems = []
    if "set -euo pipefail" not in _shell_code(script) or re.search(r"(?m)^\s*set \+", script):
        problems.append("ci/jenkins-tier.sh does not stop on the first failing command")
    if "PYTEST_ADDOPTS" in script:
        problems.append("ci/jenkins-tier.sh sets PYTEST_ADDOPTS")
    arm = _tier_arm(script, "arm64-worker")
    if not arm:
        return problems + ["ci/jenkins-tier.sh has no arm64-worker arm"]
    problems += check_tier_dispatch(script, "arm64-worker")
    commands = _shell_commands(arm)
    for words in commands:
        if re.fullmatch(r"result_name=[\w-]+", words[0]) and len(words) == 1:
            continue
        if words[0] not in ARM64_TIER_COMMANDS:
            problems.append(f"arm64-worker: unmodelled command {words[0]!r}")
        if CONTROL_WORDS & set(words[1:]) and words[0] != "trap":
            problems.append(f"arm64-worker: control word in {' '.join(words)!r}")
        if words[0] in ("trap", ":") and len(words) != {"trap": 3, ":": 2}[words[0]]:
            problems.append(f"arm64-worker: unmodelled {words[0]} command {' '.join(words)!r}")
        if words[0] == "trap" and re.search(r"\b(exit|return)\b", " ".join(words[1:])):
            problems.append("arm64-worker: the EXIT trap sets the arm's exit status")
        if words[0] == "docker" and words[1:2] != ["version"]:
            problems.append(f"arm64-worker: unmodelled docker command {' '.join(words)!r}")
    runs = [n for n, w in enumerate(commands) if "pytest" in w]
    if len(runs) != 1:
        return problems + [f"arm64-worker: {len(runs)} pytest commands, want 1"]
    words = commands[runs[0]]
    head = words[:7]
    if not (len(head) == 7 and head[0] == "scripts/run_bounded.sh" and head[1].isdigit()
            and head[2:] == shlex.split(ARM64_PYTEST_HEAD)):
        problems.append(f"arm64-worker: the pytest command is not a bounded venv pytest run: {head}")
    args = words[7:]
    if args.count(ARM64_MODULE) != 1:
        problems.append(f"arm64-worker: the pytest command does not name {ARM64_MODULE} once")
    for arg in args:
        if arg != ARM64_MODULE and not any(p.fullmatch(arg) for p in ARM64_PYTEST_OPTIONS):
            problems.append(f"arm64-worker: pytest argument {arg!r} is not one the worker run allows")
    if f"--junitxml={ARM64_JUNIT}" not in args:
        problems.append(f"arm64-worker: the pytest command does not write {ARM64_JUNIT}")
    require = [".venv/bin/python", "ci/junit_require.py", ARM64_JUNIT, ARM64_MODULE]
    if commands[-1] != require:
        problems.append("arm64-worker: the arm does not end by requiring the module's tests to have "
                        "run and passed (ci/junit_require.py)")
    return problems


# A `case` arm's pattern line: one or more `|`-separated words, then `)` (an optional leading `(`).
CASE_ARM = re.compile(r"(?m)^[ \t]*\(?([^\s()|]+(?:[ \t]*\|[ \t]*[^\s()|]+)*)[ \t]*\)")
NEVER_IN_THE_PREAMBLE = {"exit", "return", "exec", "kill", "trap", "shift", "set", "eval", "source", "."}


def check_tier_dispatch(script: str, tier: str) -> list[str]:
    """`ci/jenkins-tier.sh <tier>` reaches the tier's own arm: the script dispatches once, on the
    `tier` it read once from $1, with nothing before the `case` that can end or redirect the run
    (no exit, return, exec, trap, kill, shift, set but the errexit line, eval or source), and no
    earlier arm whose pattern also matches the tier's name (bash takes the first arm that
    matches, so an `arm64-*)` above `arm64-worker)` would run instead of it)."""
    code = _shell_code(script)
    problems = []
    if len(re.findall(r'(?m)^case "\$tier" in$', code)) != 1 or len(re.findall(r"(?m)^esac$", code)) != 1:
        return [f"{tier}: ci/jenkins-tier.sh does not dispatch exactly once, on \"$tier\""]
    if len(re.findall(r"\btier\s*\+?=", code)) != 1 or not re.search(r"(?m)^tier=\$\{1:\?", code):
        problems.append(f"{tier}: `tier` is not read exactly once, from $1")
    if re.search(r"\b(read|declare|local|typeset|readonly|printf\s+-v)\b[^\n]*\btier\b", code):
        problems.append(f"{tier}: `tier` is set by a command other than its one assignment")
    preamble, _, body = code.partition('case "$tier" in')
    for words in _shell_commands(preamble):
        if words == ["set", "-euo", "pipefail"]:
            continue
        hit = NEVER_IN_THE_PREAMBLE & set(words)
        if hit:
            problems.append(f"{tier}: {sorted(hit)} before the dispatch in {' '.join(words)!r}")
    body = body.partition("\nesac")[0]
    reached = False
    for m in CASE_ARM.finditer(body):
        patterns = [p.strip().strip("'\"") for p in m.group(1).split("|")]
        if patterns == [tier] and m.group(0).strip() == f"{tier})":
            reached = True
            break
        shadow = [p for p in patterns if fnmatch.fnmatchcase(tier, p)]
        if shadow:
            problems.append(f"{tier}: the arm {m.group(0).strip()!r} above it matches {tier!r} first")
    if not reached:
        problems.append(f"{tier}: no arm `{tier})` is reached in the dispatch")
    return problems


def _shell_code(script: str) -> str:
    return "\n".join(l for l in script.splitlines() if not l.strip().startswith("#"))


def check_arm64_worker_script(worker_script: Path) -> list[str]:
    """ci/jenkins-arm64-worker.sh refuses an agent that is not arm64, takes the arm64 wheelhouse the
    stage located ($WHEELHOUSE, refusing one that is missing, of another architecture or incomplete)
    and never builds one, builds the images natively and
    ends by running the arm64-worker tier in the docker-tier lane. Nothing may end it early with
    success or swallow the lane's failure: no `exit` that is not a failure, no `return`, `trap`,
    `set +e` or `|| true`, and the lane call is the last command, with no control operator."""
    script = worker_script.read_text()
    code = _shell_code(script)
    problems = []
    for want in ("aarch64|arm64) ;;", "export RALPHD_EXPECT_ARCH=arm64", "refs=$(ci/jenkins-images.sh)",
                 "set -eu\n", ': "${WHEELHOUSE:?', '*/"$WHEELHOUSE_LOCK-arm64") ;;',
                 '[ -f "$WHEELHOUSE/.complete" ] ||', "export WHEELHOUSE"):
        if want not in code:
            problems.append(f"ci/jenkins-arm64-worker.sh lacks {want!r}")
    if re.search(r"jenkins-wheelhouse\.sh\s+build|wheelhouse\.py\s+build|pip3?\s+(install|download|wheel)", code):
        problems.append("ci/jenkins-arm64-worker.sh builds a wheelhouse or installs from an index "
                        "instead of taking the one the stage located")
    for bad, why in ((r"\bexit(?!\s+[1-9])", "an exit that is not a failure"),
                     (r"\breturn\b", "a return"), (r"\btrap\b", "a trap"), (r"(?m)^\s*set \+", "set +"),
                     (r"\|\|\s*(true|:)(\s|;|$)", "a swallowed failure"), (r"PYTEST_ADDOPTS", "PYTEST_ADDOPTS")):
        if re.search(bad, code):
            problems.append(f"ci/jenkins-arm64-worker.sh holds {why}")
    commands = _shell_commands(code)
    last = commands[-1] if commands else []
    while last and re.fullmatch(r"[A-Z_]+=.*", last[0]):
        word, last = last[0], last[1:]
        if "$(" in word and not word.endswith(")"):
            while last and not last[0].endswith(")"):
                last = last[1:]
            last = last[1:]
    if not (last[:2] == ["ci/jenkins-lane.sh", "arm64-worker"]
            and last[-3:] == ["--", "ci/jenkins-tier.sh", "arm64-worker"]
            and not CONTROL_WORDS & set(last)):
        problems.append("ci/jenkins-arm64-worker.sh does not end by running the arm64-worker tier "
                        "in its lane (ci/jenkins-lane.sh arm64-worker ... -- ci/jenkins-tier.sh arm64-worker)")
    return problems


def _calls(node: ast.AST) -> list[str]:
    """The dotted names of the calls in an expression, outermost first."""
    names = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            names.append(ast.unparse(sub.func))
    return names


SKIPPING = {"skip", "skipif", "xfail", "importorskip"}


def check_arm64_worker_module(test_module: Path) -> list[str]:
    """The worker module's two tests do their work unconditionally: no skip or xfail anywhere, no
    decorator, no early return or raise. The stub-job test submits the `happy` stub job inside the
    stack's scenario as its first statement there and awaits success and completion. The
    architecture test reads `uname -m` in the worker and compares it with RALPHD_EXPECT_ARCH."""
    if not test_module.is_file():
        return ["the arm64 worker test module is missing"]
    tree = ast.parse(test_module.read_text())
    problems = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in SKIPPING:
            problems.append(f"the arm64 worker module uses {node.attr}")
    tests = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name.startswith("test_")}
    stub = [t for t in tests.values() if "submit('happy')" in ast.unparse(t)]
    arch = [t for t in tests.values() if "RALPHD_EXPECT_ARCH" in ast.unparse(t)]
    if len(stub) != 1:
        problems.append("the arm64 worker module has no single stub-job test")
    if len(arch) != 1:
        problems.append("the arm64 worker module has no single architecture test")
    for test in tests.values():
        if test.decorator_list:
            problems.append(f"{test.name} is decorated")
        for sub in ast.walk(test):
            if isinstance(sub, (ast.Return, ast.Raise, ast.Try, ast.While, ast.For)):
                problems.append(f"{test.name} holds an early exit or a loop ({type(sub).__name__})")
            if isinstance(sub, ast.If) and not (isinstance(sub.test, ast.Name) and sub.test.id == "expected"
                                                and test in arch):
                problems.append(f"{test.name} runs part of itself conditionally")
    for test in stub:
        withs = [s for s in test.body if isinstance(s, ast.With)]
        scenario = [w for w in withs if any("l2_stack.scenario" in _calls(i.context_expr)
                                            for i in w.items)]
        if not scenario:
            problems.append(f"{test.name} does not run inside l2_stack.scenario(...)")
            continue
        first = scenario[0].body[0]
        want = 'sc.submit("happy").expect(state="succeeded").expect_all_done()'
        if not (isinstance(first, ast.Expr) and ast.unparse(first.value).replace("'", '"') == want):
            problems.append(f"{test.name} does not first submit the stub job and await its success")
    for test in arch:
        text = ast.unparse(test)
        if "machine(l2_stack, scenario_worker) == daemon" not in text or "daemon == expected" not in text:
            problems.append(f"{test.name} does not compare the worker's architecture with the expected one")
    machine = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "machine"), None)
    if machine is None or "'uname', '-m'" not in ast.unparse(machine):
        problems.append("the arm64 worker module does not read uname -m in the worker")
    return problems


def _groovy_method(code: str, name: str) -> str:
    """The text of a top-level `def <name>(...) { ... }` of the Jenkinsfile, braces included."""
    m = re.search(r"\ndef " + re.escape(name) + r"\(", code)
    if not m:
        return ""
    depth, start = 0, code.index("{", m.start())
    for i in range(start, len(code)):
        depth += {"{": 1, "}": -1}.get(code[i], 0)
        if depth == 0:
            return code[m.start():i + 1]
    return ""


def check_arm64_bounds_caught(jenkinsfile: Path) -> list[str]:
    """The Arm64 stage's two steps are independent: the image build and the worker each run inside
    their own `catchError(buildResult: 'FAILURE', ...) { timeout(...) { ... } }`. A bound outside
    its catchError rethrows when it fires, ends the stage, and skips the worker unreported (a slow
    image export ran the image step out of time before the worker ever started). Read line by line:
    each step's script must sit in a timeout whose enclosing block is a catchError."""
    stage = _stage(_code(jenkinsfile.read_text()), "Arm64 image")
    if "steps {" not in stage:
        return ["the Arm64 stage has no steps block"]
    lines = [l.strip() for l in _block(stage, stage.index("steps {")).splitlines() if l.strip()]
    timeout_re, catch_re = ARM64_STEP_HEADERS[0], ARM64_STEP_HEADERS[1]
    problems = []
    for script in ("ci/jenkins-arm64-image.sh", "ci/jenkins-arm64-worker.sh"):
        at = [i for i, l in enumerate(lines) if (m := SH_STEP_RE.fullmatch(l)) and m.group(1) == script]
        if len(at) != 1:
            problems.append(f"the Arm64 stage runs {script} {len(at)} times, want 1")
            continue
        # The innermost bound around the step, then the block that encloses that bound.
        depth, bound = 0, None
        for i in range(at[0] - 1, -1, -1):
            depth += lines[i].count("}") - lines[i].count("{")
            if depth < 0:
                depth = 0
                if bound is None:
                    if timeout_re.fullmatch(lines[i][:-1].strip()):
                        bound = i
                else:
                    if not catch_re.fullmatch(lines[i][:-1].strip()):
                        bound = -1
                    break
        else:
            if bound is not None:
                bound = -1
        if bound is None:
            problems.append(f"the Arm64 stage runs {script} without a timeout")
        elif bound == -1:
            problems.append(f"the Arm64 stage's timeout around {script} is not directly inside a "
                            "catchError, so a step that runs out of time skips the rest of the stage")
    return problems


def check_arm64_worker(jenkinsfile: Path, worker_script: Path, tier_script: Path,
                       test_module: Path) -> list[str]:
    """The full matrix runs a worker on the arm64 agent through registration and a completed stub
    job, and an omitted label drops only the arm64 checks: the label is read by no stage but
    the Arm64 one."""
    jf = jenkinsfile.read_text()
    problems = []
    on = arm64_stage_scripts(jenkinsfile, nightly=True, label="arm64")
    if "ci/jenkins-arm64-worker.sh" not in on:
        problems.append("the Arm64 stage does not run ci/jenkins-arm64-worker.sh when the label is set")
    elif on[on.index("ci/jenkins-arm64-worker.sh") - 1] != WHEELHOUSE_LOOKUP:
        problems.append("the Arm64 stage runs ci/jenkins-arm64-worker.sh without the wheelhouse "
                        "the shared lookup located (withEnv WHEELHOUSE=wheelhousePath())")
    elif "git clean -ffdxq" not in on[:on.index(WHEELHOUSE_LOOKUP)]:
        problems.append("the Arm64 stage locates its wheelhouse before it cleans the workspace")
    if "ci/jenkins-arm64-image.sh" not in on:
        problems.append("the Arm64 stage does not build the image when the label is set")
    for nightly, label in ((True, ""), (True, "  "), (False, "arm64"), (False, "")):
        if arm64_stage_scripts(jenkinsfile, nightly=nightly, label=label):
            problems.append(f"the Arm64 stage runs with nightly={nightly} and label={label!r}")
    # ONLY_STAGES: the individually named check runs alone, the group and the default run both,
    # and a token no Arm64 step answers to (or a missing label) runs nothing.
    image, worker = "ci/jenkins-arm64-image.sh", "ci/jenkins-arm64-worker.sh"
    for only, want_image, want_worker in (
            (("arm64-image",), True, False), (("arm64-worker",), False, True),
            (("arm64",), True, True), (("arm64-image", "arm64-worker"), True, True),
            (("unit", "arm64-worker"), False, True), (("unit", "lint"), False, False), ((), True, True)):
        ran = arm64_stage_scripts(jenkinsfile, nightly=True, label="arm64", only=only)
        if (image in ran, worker in ran) != (want_image, want_worker):
            problems.append(f"ONLY_STAGES={','.join(only)!r} runs {[r for r in ran if r in (image, worker)]}, "
                            f"want image={want_image} worker={want_worker}")
        if worker in ran and WHEELHOUSE_LOOKUP not in ran:
            problems.append(f"ONLY_STAGES={','.join(only)!r} runs the worker without the wheelhouse lookup")
        for nightly, label in ((True, ""), (False, "arm64")):
            if arm64_stage_scripts(jenkinsfile, nightly=nightly, label=label, only=only):
                problems.append(f"ONLY_STAGES={','.join(only)!r} runs the Arm64 stage with "
                                f"nightly={nightly} and label={label!r}")
    code = _code(jf)
    stage = _stage(code, "Arm64 image")
    if 'agent { label "${params.ARM64_AGENT_LABEL}" }' not in [l.strip() for l in stage.splitlines()]:
        problems.append("the Arm64 stage does not run on the ARM64_AGENT_LABEL agent")
    labels = _groovy_method(code, "stageLabels")
    if "params.ARM64_AGENT_LABEL" in code.replace(stage, "").replace(labels, ""):
        problems.append("params.ARM64_AGENT_LABEL is read outside the Arm64 stage and stageLabels()")
    arm64_label = "  if (env.CI_NIGHTLY == 'true' && params.ARM64_AGENT_LABEL?.trim()) {\n" \
                  "    labels << params.ARM64_AGENT_LABEL.trim()\n  }\n"
    if arm64_label not in labels or labels.count("ARM64_AGENT_LABEL") != 2:
        problems.append("stageLabels() does not add ARM64_AGENT_LABEL exactly when the Arm64 stage "
                        "runs, so Prepare makes no arm64 wheelhouse for it")
    problems += check_arm64_bounds_caught(jenkinsfile)
    problems += check_arm64_worker_script(worker_script)
    problems += check_arm64_worker_tier(tier_script)
    problems += check_arm64_worker_module(test_module)
    return problems


def check_reports(jenkinsfile: Path) -> list[str]:
    always = _post(jenkinsfile.read_text(), "always")
    problems = []
    for want in (
        "sh 'ci/jenkins-report.sh previous/allure-history'",
        "filter: 'allure-history/**'",
        "junit testResults: 'junit/*.xml'",
        "reportName: 'Allure', reportDir: 'allure-report'",
        "reportName: 'CI summary', reportDir: 'ci-summary'",
        "readFile('ci-summary/counts.txt')",
        "archiveArtifacts",
    ):
        if want not in always:
            problems.append(f"post {{ always }} lacks {want!r}")
    if "copyArtifactPermission('/ralphd/ci/*')" not in jenkinsfile.read_text():
        problems.append("the next build may not copy this build's allure-history")
    return problems


def check_badges(jenkinsfile: Path) -> list[str]:
    jf = _code(jenkinsfile.read_text())
    declared = re.findall(r"addEmbeddableBadgeConfiguration\(id: '([^']+)'", jf)
    problems = []
    if declared != BADGE_IDS:
        problems.append(f"badges declared: {declared}, want {BADGE_IDS}")
    for badge in declared:
        if (f"addEmbeddableBadgeConfiguration(id: '{badge}', subject: '{badge}', "
                "status: 'not run', color: 'lightgrey')") not in jf:
            problems.append(f"badge {badge} does not start as 'not run' on every build")
    if "always {" not in jf or jf.find("addEmbeddableBadgeConfiguration") < jf.find("always {"):
        problems.append("badges are not declared in post { always }")
    return problems


def check_notify_last(jenkinsfile: Path) -> list[str]:
    jf = _code(jenkinsfile.read_text())
    problems = []
    if jf.count("notifyTelegram(") != 1:
        problems.append("notifyTelegram must be called exactly once")
    if not jf.startswith("@Library('homelab') _") and "\n@Library('homelab') _\n" not in jf:
        problems.append("the homelab shared library is not loaded")
    m = re.search(r"\n  post \{", jf)
    post = _block(jf, m.start()) if m else ""
    sections = re.findall(r"\n    (\w+) \{", post)
    if not sections or sections[-1] != "cleanup":
        problems.append(f"cleanup is not the last post section: {sections}")
    cleanup = _post(jenkinsfile.read_text(), "cleanup")
    calls = [l.strip() for l in cleanup.splitlines()
             if l.strip() and l.strip() not in ("script {", "}")]
    first = next((i for i, c in enumerate(calls) if c.startswith("notifyTelegram(")), -1)
    if first < 0:
        problems.append("post { cleanup } does not notify Telegram")
    # Besides the message: its node (whose workspace authNode removes after it, last of all) and the checkout
    # its commit subject is read from, which never stops the message.
    elif any(not (c.startswith("def ") or c.startswith("extra:") or c.startswith("node(agentLabel())")
                  or c.startswith("authNode(agentLabel(), {})") or c in ("try {", "checkout scm", "} catch (err) {")
                  or c.startswith("echo 'no checkout for the Telegram message"))
             for c in calls[:first] + calls[first + 1:]):
        problems.append(f"notifyTelegram is not the last thing in post {{ cleanup }}: {calls}")
    return problems


def check_readme_badges(readme: Path, jenkinsfile: Path) -> list[str]:
    text = readme.read_text()
    head = text[: text.find("# ralphd")]
    lines = [l for l in head.splitlines() if l.strip()]
    problems = []
    if lines != README_BADGES:
        problems.append(f"README badge block is {lines}, want {README_BADGES}")
    declared = set(re.findall(r"addEmbeddableBadgeConfiguration\(id: '([^']+)'",
                              _code(jenkinsfile.read_text())))
    shown = set(re.findall(re.escape(BADGE_BASE) + r"([a-z0-9-]+)\.svg", head))
    if shown != declared | {"build"}:
        problems.append(f"README shows badges {sorted(shown)}, the Jenkinsfile declares "
                        f"{sorted(declared)} plus build")
    for link in re.findall(r"\]\((https://jenkins[^)]*)\)", head):
        if "/lastCompletedBuild/" not in link:
            problems.append(f"badge link {link} is not per build")
    return problems


def check_images(image_script: Path) -> list[str]:
    """The Prepare stage's image step builds through ImageSet (content-hashed tags, tested in
    tests/component/distributed/test_l2_images.py) and pushes only to a parameter's registry."""
    script = image_script.read_text()
    code = "\n".join(l for l in script.splitlines() if not l.strip().startswith("#"))
    problems = []
    if "ralphd.testing.l2 images" not in code:
        problems.append("ci/jenkins-images.sh does not build through ImageSet "
                        "(python -m ralphd.testing.l2 images)")
    if re.search(r"docker\s+(buildx\s+|image\s+)?build\b", code):
        problems.append("ci/jenkins-images.sh runs docker build itself")
    for bad in ("docker push", "docker login", "ghcr.io"):
        if bad in code:
            problems.append(f"ci/jenkins-images.sh mentions {bad!r}")
    if 'RALPHD_L2_REGISTRY="${IMAGE_REGISTRY:-}"' not in code:
        problems.append("the registry is not the IMAGE_REGISTRY parameter's")
    return problems


CHECKOUT_CLONE = 'git clone --quiet --local --no-hardlinks --no-checkout "$ws" "$root/src"'


def check_checkouts(lane_script: Path) -> list[str]:
    """A lane's checkout never shares an inode with the workspace's .git: the
    lane chowns its tree to uid 1000, so a hardlinked pack would change owner
    in the workspace too and the next clone could not link it."""
    problems = []
    text = lane_script.read_text()
    if CHECKOUT_CLONE not in text:
        problems.append(f"ci/jenkins-lane.sh lacks {CHECKOUT_CLONE!r}")
    for line in text.splitlines():
        if line.strip().startswith("#"):
            continue
        if "git clone" in line and "--no-hardlinks" not in line:
            problems.append(f"ci/jenkins-lane.sh clones with hardlinks: {line.strip()!r}")
    return problems


# --- the real files --------------------------------------------------------------

def test_the_stages_run_in_order_with_the_tiers_in_parallel():
    assert check_stages(JENKINSFILE) == []


def test_each_lane_runs_its_tier_with_its_bound_image_and_limits():
    assert check_lanes(JENKINSFILE) == []


def test_each_tier_runs_its_commands_with_its_inner_bounds():
    assert check_tier_commands(TIER_SCRIPT) == []


def test_the_inner_bounds_fit_inside_each_lane_timeout():
    assert check_bounds_fit_the_lanes(JENKINSFILE, TIER_SCRIPT) == []


def test_main_runs_the_nightly_lane_by_cron_or_extended():
    assert check_nightly(JENKINSFILE) == []


def test_the_reports_are_built_and_published_after_every_build():
    assert check_reports(JENKINSFILE) == []


def test_the_badges_are_declared_on_every_build():
    assert check_badges(JENKINSFILE) == []


def test_telegram_is_notified_last_in_cleanup():
    assert check_notify_last(JENKINSFILE) == []


def test_the_readme_badge_block_matches_the_jenkinsfile():
    assert check_readme_badges(README, JENKINSFILE) == []


def test_lane_images_are_built_on_the_agent_by_content_hash():
    assert check_images(IMAGE_SCRIPT) == []


def test_lane_checkouts_are_copied_not_hardlinked():
    assert check_checkouts(LANE_SCRIPT) == []


@pytest.mark.parametrize("which,old,new", [
    ("lane", "--local --no-hardlinks --no-checkout", "--local --no-checkout"),
    ("devlayout", "--local --no-hardlinks --no-checkout", "--local --no-checkout"),
    ("lane", 'git -C "$root/src" checkout', 'git clone --local "$ws" "$root/extra"\ngit -C "$root/src" checkout'),
])
def test_the_checkout_check_rejects_a_hardlinked_clone(tmp_path, which, old, new):
    if which == "lane":
        assert check_checkouts(_mutate(tmp_path, LANE_SCRIPT, which, old, new)), (which, old)
    else:
        # the cell script is removed: a cell script back with a hardlinked clone is rejected
        assert old in CELL_CLONE
        root = _planted_tree(tmp_path, {"ci/jenkins-devlayout.sh": CELL_CLONE.replace(old, new)})
        assert dev_layout_removal.removed_problems(root), (which, old)


def test_no_github_actions_workflow_is_left():
    workflows = REPO / ".github" / "workflows"
    assert not workflows.exists() or not any(workflows.iterdir())


def test_a_lane_runs_as_uid_1000_at_its_own_host_path():
    lane = LANE_SCRIPT.read_text()
    assert '-v "$root:$root" -w "$root/src"' in lane
    assert '-e RALPHD_JOB_BOUND_MINUTES="$minutes"' in lane
    assert '-e RALPHD_TIMEOUT_EVIDENCE_DIR="$root/evidence"' in lane
    assert '--label "ralphd.ci=${BUILD_TAG:-local}"' in lane
    assert '-e CI_UID=1000 -e CI_GID=1000' in lane
    entry = (REPO / "ci" / "jenkins-lane-entry.sh").read_text()
    assert 'exec setpriv --reuid="$uid" --regid="$gid"' in entry
    # the bound's start is stamped inside the container, so the agent needs no `date +%s`
    assert 'export RALPHD_JOB_STARTED_AT="${RALPHD_JOB_STARTED_AT:-$(date +%s)}"' in entry
    assert "date +%s" not in lane


# --- mutated fixtures ------------------------------------------------------------

def _mutate(tmp_path: Path, source: Path, name: str, old: str, new: str) -> Path:
    text = source.read_text()
    if source.name == "Jenkinsfile":
        text = _without_docker_auth(text)  # the anchors are the pipeline's structure, not its login wrapper
    assert old in text, f"{name}: fixture anchor {old!r} not found in {source.name}"
    out = tmp_path / f"{name}-{source.name}"
    out.write_text(text.replace(old, new, 1))
    return out


def _planted_tree(tmp_path: Path, files: dict[str, str]) -> Path:
    """A lane tree holding the current Jenkinsfile, with ``files`` written on top."""
    root = tmp_path / "planted"
    root.mkdir()
    (root / "Jenkinsfile").write_text(JENKINSFILE.read_text())
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    return root


@pytest.mark.parametrize("name,old,new", [
    ("lanes-in-series", "          parallel branches\n", "          echo 'no parallel'\n"),
    ("gate-renamed", "stage('Gate')", "stage('Tiers')"),
    ("no-reap", "                sh 'ci/jenkins-reap.sh'\n                sh 'git clean -ffdxq'\n                // The plans first",
     "                sh 'git clean -ffdxq'\n                // The plans first"),
    ("no-images", "          prepareImages()\n", "          echo 'no images'\n"),
    ("images-inside-a-node", "          prepareImages()\n", "          node(agentLabel()) {\n            prepareImages()\n          }\n"),
    ("prepare-holds-a-stage-agent", "      agent none\n      steps {\n        script {\n          // A Prepare that fails",
     "      agent { label agentLabel() }\n      steps {\n        script {\n          // A Prepare that fails"),
    ("no-plan", "ci/jenkins-plan.sh \"$PY_IMAGE\"'", "cat ci/shard-plan.json'"),
    ("ghcr-pull", "          prepareImages()\n", "          sh 'docker pull ghcr.io/n-orlov/x'\n"),
    ("unpinned-python", PY_IMAGE, "python:3.12"),
    ("pipeline-agent", "pipeline {\n  agent none\n", "pipeline {\n  agent { label 'x' }\n"),
    ("extended-shards-dropped", "for (int i = 0; i < allExtendedShards.size(); i++) {\n                def why",
     "for (int i = 0; i < 0; i++) {\n                def why"),
    # The stage set and order a stage view keys on: every stage declared, whatever this build's scope.
    ("selection-drops-a-stage", "branches[planShards[i].id] = why ? skippedBranch(planShards[i].id, why) : shardBranch(planShards[i])",
     "if (!why) {\n                  branches[planShards[i].id] = shardBranch(planShards[i])\n                }"),
    ("only-running-extended-shards-declared",
     "branches[allExtendedShards[i].id] = why ? skippedBranch(allExtendedShards[i].id, why) : shardBranch(allExtendedShards[i])",
     "branches[extendedShards[i].id] = why ? skippedBranch(extendedShards[i].id, why) : shardBranch(extendedShards[i])"),
    ("concurrent-builds", "    disableConcurrentBuilds()\n", ""),
    ("catch-before-the-shard-stage",
     "  return {\n    stage(shard.id) {\n      catchError(buildResult: 'FAILURE', stageResult: 'FAILURE') {\n",
     "  return {\n    catchError(buildResult: 'FAILURE', stageResult: 'FAILURE') {\n      stage(shard.id) {\n"),
    ("step-before-the-skipped-stage", "  return {\n    stage(name) {\n      echo 'skipped",
     "  return {\n    echo name\n    stage(name) {\n      echo 'skipped"),
    ("skipped-stage-takes-a-node", "      echo 'skipped: not in this build", "      node(agentLabel()) { }\n      echo 'skipped: not in this build"),
    ("prepare-failure-not-caught", "          catchError(buildResult: 'FAILURE', stageResult: 'FAILURE') {\n            // A failed step runs once more",
     "          dir('.') {\n            // A failed step runs once more"),
    ("prepare-never-passes", "            env.PREPARE_FAILED = 'false'\n", ""),
    ("plans-after-the-wheelhouse", "                // The plans first,", "                sh 'ci/jenkins-wheelhouse.sh build'\n                // The plans first,"),
    ("arm64-after-a-failed-prepare", "              expression { env.PREPARE_FAILED != 'true' }\n", ""),
    ("no-extended-plan", "ci/jenkins-plan.sh \"$PY_IMAGE\" extended'", "ci/jenkins-plan.sh \"$PY_IMAGE\"'"),
])
def test_the_stage_check_rejects_a_broken_pipeline(tmp_path, name, old, new):
    assert check_stages(_mutate(tmp_path, JENKINSFILE, name, old, new)), name


@pytest.mark.parametrize("name,old,new", [
    ("lint-timeout-raised", "minutes: 15, image: 'py'", "minutes: 45, image: 'py'"),
    ("lint-uncapped", "opts: '--cpus=4', first: true", "opts: '', first: true"),
    ("browser-gate-no-shm", "--pids-limit=4096 --shm-size=1g', first: false, l2: false, io: 'latency-sensitive'],",
     "--pids-limit=4096', first: false, l2: false, io: 'latency-sensitive'],"),
    ("browser-wrong-image", "id: 'browser-gate', minutes: 30, image: 'browser'", "id: 'browser-gate', minutes: 30, image: 'py'"),
    ("browser-gate-bound-drift", "id: 'browser-gate', minutes: 30", "id: 'browser-gate', minutes: 31"),
    ("no-catch", "    stage(lane.name) {\n      catchError(buildResult: 'FAILURE', stageResult: 'FAILURE') {",
     "    stage(lane.name) {\n      {"),
    ("stage-after-the-node",
     "    stage(lane.name) {\n      catchError(buildResult: 'FAILURE', stageResult: 'FAILURE') {\n"
     "        twoTries(name: lane.name, kind: (lane.id == 'lint' ? 'lint' : 'shard'), minutes: lane.minutes, label: { int attempt -> laneLabel(lane) }) { String nodeLabel ->\n",
     "    catchError(buildResult: 'FAILURE', stageResult: 'FAILURE') {\n"
     "      twoTries(name: lane.name, kind: (lane.id == 'lint' ? 'lint' : 'shard'), minutes: lane.minutes, label: { int attempt -> laneLabel(lane) }) { String nodeLabel ->\n"
     "        stage(lane.name) {\n"),
    ("catch-before-the-lane-stage",
     "  return {\n    stage(lane.name) {\n      catchError(buildResult: 'FAILURE', stageResult: 'FAILURE') {\n        twoTries(name: lane.name",
     "  return {\n    catchError(buildResult: 'FAILURE', stageResult: 'FAILURE') {\n      stage(lane.name) {\n        twoTries(name: lane.name"),
    ("timeout-around-the-queue", "      twoTries(name: lane.name",
     "      timeout(time: lane.minutes, unit: 'MINUTES') {\n      twoTries(name: lane.name"),
    ("lane-cmd-without-id", "' -- ci/jenkins-tier.sh ' + lane.id", "' -- ci/jenkins-tier.sh lint'"),
])
def test_the_lane_check_rejects_a_broken_lane(tmp_path, name, old, new):
    assert check_lanes(_mutate(tmp_path, JENKINSFILE, name, old, new)), name


@pytest.mark.parametrize("name,old,new", [
    ("shard-serial", 'workers=(-n "${SHARD_WORKERS:-4}" --dist loadfile)', "workers=()"),
    ("shard-bound-raised", 'run_bounded.sh 1200 "shard $id"', 'run_bounded.sh 2400 "shard $id"'),
    ("shard-shared-coverage-file", 'COVERAGE_FILE="$PWD/.coverage.$id"', 'COVERAGE_FILE="$PWD/.coverage"'),
    ("shard-no-evidence-plugin", " -p ci.xdist_evidence", ""),
    ("shard-no-coverage-plugin", ' --cov=ralphd --cov-config=ci/coveragerc --cov-report=', ""),
    ("extended-bound-raised", 'run_bounded.sh 2400 "extended shard $id"', 'run_bounded.sh 4800 "extended shard $id"'),
    ("extended-shared-coverage-file", 'COVERAGE_FILE="$PWD/.coverage.$id" COVERAGE_CORE=sysmon\n    scripts/run_bounded.sh 2400', 'COVERAGE_FILE="$PWD/.coverage" COVERAGE_CORE=sysmon\n    scripts/run_bounded.sh 2400'),
    ("extended-unwrapped", 'scripts/run_bounded.sh 2400 "extended shard $id" -- python', "python"),
    ("browser-gate-selection-widened", '-m "e2e and browser and gate"', '-m "e2e and browser"'),
    ("client-proof-optional", "RALPHD_REQUIRE_CODEX=1 scripts/run_bounded.sh 600", "scripts/run_bounded.sh 600"),
    ("client-proof-not-required-to-pass", '.venv/bin/python ci/junit_require.py junit-client-proof.xml "$proof" || status=1', "true"),
    ("client-proof-failure-ignored", "if [ \"$proof_status\" -ne 0 ]; then", "if false; then"),
    ("client-proof-module-swapped", "proof=tests/component/engine/test_mockmodel_shapes.py", "proof=tests/component/engine/test_mockmodel_faults.py"),
    ("browser-gate-tolerates-any-exit", 'if [ "$status" -eq 5 ]; then', 'if [ "$status" -ne 99 ]; then'),
    ("lint-wider-selection", "--select E9,F63,F7,F821", "--select E"),
    ("no-sandbox-dropped", '"args":["--no-sandbox"]', '"args":[]'),
    ("no-allure-on-exit", "    trap describe EXIT\n    scripts/run_bounded.sh 300", "    scripts/run_bounded.sh 300"),
    ("images-kept", 'docker image rm -f "ralphd:test-${RALPHD_RUN_ID}"', "true"),
])
def test_the_tier_check_rejects_a_broken_tier(tmp_path, name, old, new):
    assert check_tier_commands(_mutate(tmp_path, TIER_SCRIPT, name, old, new)), name


def test_the_bounds_check_rejects_bounds_that_outgrow_the_lane(tmp_path):
    tier = _mutate(tmp_path, TIER_SCRIPT, "extended-7000",
                   'run_bounded.sh 2400 "extended shard $id"', 'run_bounded.sh 7000 "extended shard $id"')
    assert check_bounds_fit_the_lanes(JENKINSFILE, tier)
    jf = _mutate(tmp_path, JENKINSFILE, "browser-gate-20",
                 "id: 'browser-gate', minutes: 30", "id: 'browser-gate', minutes: 20")
    assert check_bounds_fit_the_lanes(jf, TIER_SCRIPT)
    jf = _mutate(tmp_path, JENKINSFILE, "shard-20", "def SHARD_MINUTES = 30", "def SHARD_MINUTES = 20")
    assert check_bounds_fit_the_lanes(jf, TIER_SCRIPT)


@pytest.mark.parametrize("name,old,new", [
    ("cron-on-every-branch", NIGHTLY_CRON, "cron('23 2 * * *')"),
    ("cron-moved", "'23 2 * * *'", "'0 2 * * *'"),
    ("extended-on", "booleanParam(name: 'EXTENDED', defaultValue: false",
     "booleanParam(name: 'EXTENDED', defaultValue: true"),
    ("timer-ignored", "params.EXTENDED ||", "params.EXTENDED &&"),
    ("cells-every-build", "      when { environment name: 'CI_NIGHTLY', value: 'true' }\n", ""),
    ("cell-dropped", "'python:3.11-slim', ", ""),
    ("one-mode", "['exported', 'unset']", "['exported']"),
    ("cell-timeout-raised", "timeout(time: 120, unit: 'MINUTES') {\n                  catchError",
     "timeout(time: 240, unit: 'MINUTES') {\n                  catchError"),
])
def test_the_nightly_check_rejects_a_broken_jenkinsfile(tmp_path, name, old, new):
    if old in CELL_STAGE and old not in JENKINSFILE.read_text():
        # a cell stage put back into the Jenkinsfile, in any of its shapes, is rejected
        jf = JENKINSFILE.read_text().replace("    // The full matrix's arm64 build",
                                             CELL_STAGE.replace(old, new, 1)
                                             + "\n    // The full matrix's arm64 build", 1)
        root = _planted_tree(tmp_path, {})
        (root / "Jenkinsfile").write_text(jf)
        assert dev_layout_removal.removed_problems(root), name
        return
    assert check_nightly(_mutate(tmp_path, JENKINSFILE, name, old, new)), name


ARM64_SCRIPT = REPO / "ci" / "jenkins-arm64-image.sh"


def test_the_full_matrix_builds_the_product_image_on_arm64_only_when_a_label_is_set():
    assert check_arm64_image(JENKINSFILE, ARM64_SCRIPT) == []


@pytest.mark.parametrize("name,old,new", [
    ("label-default-set", "string(name: 'ARM64_AGENT_LABEL', defaultValue: ''",
     "string(name: 'ARM64_AGENT_LABEL', defaultValue: 'arm64'"),
    ("runs-without-a-label", "          expression { params.ARM64_AGENT_LABEL?.trim() }\n", ""),
    ("not-in-the-full-matrix", "              environment name: 'CI_NIGHTLY', value: 'true'\n", ""),
    ("on-the-default-agent", 'agent { label "${params.ARM64_AGENT_LABEL}" }', "agent any"),
    ("no-build", "sh 'ci/jenkins-arm64-image.sh'", "echo skipped"),
])
def test_the_arm64_check_rejects_a_broken_stage(tmp_path, name, old, new):
    assert check_arm64_image(_mutate(tmp_path, JENKINSFILE, name, old, new), ARM64_SCRIPT), name


@pytest.mark.parametrize("name,old,new", [
    ("exports-the-image", "-f - --output type=cacheonly", "-f - -t ralphd:arm64-ci"),
    ("another-dockerfile", "cat container/Dockerfile", "cat ci/browser/Dockerfile"),
    ("architecture-unchecked", 'test "$(dpkg --print-architecture)" = arm64 && ', ""),
    ("browser-unchecked", " && google-chrome --version", ""),
    ("built-for-the-agents-default-platform", "--platform linux/arm64 ", ""),
])
def test_the_arm64_check_rejects_a_broken_image_script(tmp_path, name, old, new):
    script = ARM64_SCRIPT.read_text()
    assert old in script, name
    broken = tmp_path / "jenkins-arm64-image.sh"
    broken.write_text(script.replace(old, new))
    assert check_arm64_image(JENKINSFILE, broken), name


WORKER_SCRIPT = REPO / "ci" / "jenkins-arm64-worker.sh"
TIER_SCRIPT = REPO / "ci" / "jenkins-tier.sh"
WORKER_TEST = REPO / "tests" / "e2e" / "test_l2_arm64_worker_docker.py"


def test_the_arm64_stage_runs_the_image_and_the_worker_with_a_label_and_nothing_without_one(tmp_path):
    on = arm64_stage_scripts(JENKINSFILE, nightly=True, label="arm64")
    assert on == ["ci/jenkins-reap.sh", "git clean -ffdxq", "ci/jenkins-arm64-image.sh",
                  "wheelhousePath()", "ci/jenkins-arm64-worker.sh"]
    assert arm64_stage_scripts(JENKINSFILE, nightly=True, label="") == []
    assert arm64_stage_scripts(JENKINSFILE, nightly=True, label=" \t") == []
    assert arm64_stage_scripts(JENKINSFILE, nightly=False, label="arm64") == []
    # A failed Prepare (the build is already red) never asks for the arm64 agent.
    assert arm64_stage_scripts(JENKINSFILE, nightly=True, label="arm64", prepare_failed=True) == []
    # The individual selectors run exactly their own check (the group and the default run both).
    pick = lambda *only: arm64_stage_scripts(JENKINSFILE, nightly=True, label="arm64", only=only)
    assert pick("arm64-image") == ["ci/jenkins-reap.sh", "git clean -ffdxq", "ci/jenkins-arm64-image.sh"]
    assert pick("arm64-worker") == ["ci/jenkins-reap.sh", "git clean -ffdxq", "wheelhousePath()",
                                    "ci/jenkins-arm64-worker.sh"]
    assert pick("arm64") == pick() == on
    assert pick("arm64-image", "arm64-worker") == on
    assert pick("unit") == pick("risky") == []
    assert arm64_stage_scripts(JENKINSFILE, nightly=True, label="", only=("arm64-image",)) == []
    # The guard catches a selector that runs the wrong check, both checks, or none.
    jf = JENKINSFILE.read_text()
    image_if = "if (stageSelected(['arm64-image', 'arm64'])) {"
    worker_if = "if (stageSelected(['arm64-worker', 'arm64'])) {"
    for name, old, new in (
            ("worker-answers-to-image", worker_if, "if (stageSelected(['arm64-image', 'arm64'])) {"),
            ("image-answers-to-worker", image_if, "if (stageSelected(['arm64-worker', 'arm64'])) {"),
            ("image-unconditional", image_if, "if (true) {"),
            ("worker-answers-to-no-token", worker_if, "if (stageSelected(['arm64-worker'])) {")):
        assert old in jf, name
        broken = tmp_path / name
        broken.write_text(jf.replace(old, new, 1))
        assert check_arm64_worker(broken, WORKER_SCRIPT, TIER_SCRIPT, WORKER_TEST), name


def test_the_full_matrix_runs_a_worker_on_arm64_through_registration_and_a_stub_job():
    assert check_arm64_worker(JENKINSFILE, WORKER_SCRIPT, TIER_SCRIPT, WORKER_TEST) == []


@pytest.mark.parametrize("name,old,new", [
    ("worker-step-removed", "sh 'ci/jenkins-arm64-worker.sh'", "echo skipped"),
    ("worker-step-renamed", "sh 'ci/jenkins-arm64-worker.sh'", "sh 'ci/jenkins-arm64-image.sh'"),
    ("worker-runs-without-a-label", "          expression { params.ARM64_AGENT_LABEL?.trim() }\n", ""),
    ("label-read-by-a-gate-stage", "agent { label agentLabel() }\n      steps {\n        timeout(time: 10",
     "agent { label params.ARM64_AGENT_LABEL }\n      steps {\n        timeout(time: 10"),
    # The stage can never run with a configured label (the review finding's own case, then others).
    ("when-expression-false", "          expression { params.ARM64_AGENT_LABEL?.trim() }\n",
     "          expression { params.ARM64_AGENT_LABEL?.trim() }\n          expression { false }\n"),
    ("when-not-nightly", "          environment name: 'CI_NIGHTLY', value: 'true'\n",
     "          not { environment name: 'CI_NIGHTLY', value: 'true' }\n"),
    ("when-branch-never", "        allOf {\n", "        allOf {\n          branch 'never-a-branch'\n"),
    ("when-anyof", "        allOf {\n", "        anyOf {\n"),
    # The worker step is present but cannot run, or cannot fail the build.
    ("worker-step-behind-if", "sh 'ci/jenkins-arm64-worker.sh'",
     "script { if (false) { sh 'ci/jenkins-arm64-worker.sh' } }"),
    ("worker-step-swallowed", "sh 'ci/jenkins-arm64-worker.sh'", "sh 'ci/jenkins-arm64-worker.sh || true'"),
    ("worker-step-status-ignored", "sh 'ci/jenkins-arm64-worker.sh'",
     "sh script: 'ci/jenkins-arm64-worker.sh', returnStatus: true"),
    ("worker-failure-let-through",
     "catchError(buildResult: 'FAILURE', stageResult: 'FAILURE') {\n                timeout(time: 60",
     "catchError(buildResult: 'SUCCESS', stageResult: 'FAILURE') {\n                timeout(time: 60"),
    # A step's bound outside its catchError: when it fires it ends the stage, so a slow image build
    # skips the worker (the finding's case), and the same for the worker's own bound.
    ("image-bound-outside-its-catcherror",
     "              catchError(buildResult: 'FAILURE', stageResult: 'FAILURE') {\n                timeout(time: 30, unit: 'MINUTES') {\n",
     "              timeout(time: 30, unit: 'MINUTES') {\n                catchError(buildResult: 'FAILURE', stageResult: 'FAILURE') {\n"),
    ("worker-bound-outside-its-catcherror",
     "              catchError(buildResult: 'FAILURE', stageResult: 'FAILURE') {\n                timeout(time: 60, unit: 'MINUTES') {\n",
     "              timeout(time: 60, unit: 'MINUTES') {\n                catchError(buildResult: 'FAILURE', stageResult: 'FAILURE') {\n"),
    ("image-step-unbounded",
     "                timeout(time: 30, unit: 'MINUTES') {\n                  sh 'ci/jenkins-arm64-image.sh'\n                }\n",
     "                script {\n                  sh 'ci/jenkins-arm64-image.sh'\n                }\n"),
    # The worker runs without the wheelhouse the shared lookup located for its architecture (the
    # second review finding's own case, then others of the same rule).
    ("worker-without-the-located-wheelhouse",
     "                    withEnv(['WHEELHOUSE=' + wheelhousePath()]) {\n                      sh 'ci/jenkins-arm64-worker.sh'\n                    }\n",
     "                    sh 'ci/jenkins-arm64-worker.sh'\n"),
    ("worker-given-a-fixed-wheelhouse",
     "withEnv(['WHEELHOUSE=' + wheelhousePath()]) {\n                      sh 'ci/jenkins-arm64-worker.sh'",
     "withEnv(['WHEELHOUSE=/var/cache/wheelhouse']) {\n                      sh 'ci/jenkins-arm64-worker.sh'"),
    ("wheelhouse-located-for-the-image-step-only",
     "            sh 'ci/jenkins-arm64-image.sh'\n",
     "            script { withEnv(['WHEELHOUSE=' + wheelhousePath()]) { sh 'ci/jenkins-arm64-image.sh' } }\n"),
    ("prepare-skips-the-arm64-label",
     "  if (env.CI_NIGHTLY == 'true' && params.ARM64_AGENT_LABEL?.trim()) {\n    labels << params.ARM64_AGENT_LABEL.trim()\n  }\n", ""),
    ("prepare-adds-the-arm64-label-on-every-build",
     "  if (env.CI_NIGHTLY == 'true' && params.ARM64_AGENT_LABEL?.trim()) {",
     "  if (params.ARM64_AGENT_LABEL?.trim()) {"),
    ("worker-on-another-agent", 'agent { label "${params.ARM64_AGENT_LABEL}" }', "agent { label agentLabel() }"),
])
def test_the_arm64_worker_check_rejects_a_broken_jenkinsfile(tmp_path, name, old, new):
    mutated = _mutate(tmp_path, JENKINSFILE, name, old, new)
    assert check_arm64_worker(mutated, WORKER_SCRIPT, TIER_SCRIPT, WORKER_TEST), name


WORKER_LANE = WORKER_SCRIPT.read_text()[WORKER_SCRIPT.read_text().index("ci/jenkins-lane.sh arm64-worker"):].rstrip("\n")
ARM64_PYTEST = "-m pytest -q tests/e2e/test_l2_arm64_worker_docker.py"
ARM64_REQUIRE = ".venv/bin/python ci/junit_require.py junit-arm64-worker.xml tests/e2e/test_l2_arm64_worker_docker.py"
ARM64_TRAP_END = "\"ralphd:test-${RALPHD_RUN_ID}-job\" >/dev/null 2>&1 || true' EXIT\n    : \"${RALPHD_RUN_ID:?the arm64"


DISPATCH_MUTATIONS = {"tier-removed", "shadowed-by-an-earlier-glob-arm", "shadowed-by-an-alternation",
                      "shadowed-by-a-quoted-arm", "exit-before-the-dispatch", "exit-inside-a-helper-it-calls",
                      "tier-remapped", "dispatch-on-another-word"}


@pytest.mark.parametrize("source,name,old,new", [
    (WORKER_SCRIPT, "no-arch-assertion", "export RALPHD_EXPECT_ARCH=arm64",
     "export RALPHD_EXPECT_ARCH=any"),
    (WORKER_SCRIPT, "no-lane", "ci/jenkins-lane.sh arm64-worker", "echo arm64-worker"),
    (WORKER_SCRIPT, "no-images", "refs=$(ci/jenkins-images.sh)", "refs="),
    (WORKER_SCRIPT, "exit-before-the-lane", "ci/jenkins-lane.sh arm64-worker",
     "exit 0\nci/jenkins-lane.sh arm64-worker"),
    (WORKER_SCRIPT, "worker-builds-its-own-wheelhouse", "refs=$(ci/jenkins-images.sh)",
     "ci/jenkins-wheelhouse.sh build >/dev/null\nrefs=$(ci/jenkins-images.sh)"),
    (WORKER_SCRIPT, "worker-installs-from-an-index", "refs=$(ci/jenkins-images.sh)",
     "pip install -r requirements.txt\nrefs=$(ci/jenkins-images.sh)"),
    (WORKER_SCRIPT, "worker-needs-no-wheelhouse", ': "${WHEELHOUSE:?', ': "${WHEELHOUSE:-'),
    (WORKER_SCRIPT, "worker-takes-another-architecture", '*/"$WHEELHOUSE_LOCK-arm64") ;;', '*) ;;'),
    (WORKER_SCRIPT, "worker-takes-an-incomplete-one", '[ -f "$WHEELHOUSE/.complete" ] ||', 'true ||'),
    (WORKER_SCRIPT, "wrong-arch-exits-green", "not arm64\" >&2; exit 2", "not arm64\" >&2; exit 0"),
    (WORKER_SCRIPT, "lane-swallowed", "-- ci/jenkins-tier.sh arm64-worker", "-- ci/jenkins-tier.sh arm64-worker || true"),
    (WORKER_SCRIPT, "lane-backgrounded", "-- ci/jenkins-tier.sh arm64-worker", "-- ci/jenkins-tier.sh arm64-worker &"),
    (WORKER_SCRIPT, "lane-in-an-uncalled-function", WORKER_LANE, "never() {\n" + WORKER_LANE + "\n}"),
    (WORKER_SCRIPT, "lane-behind-if-false", WORKER_LANE, "if false; then\n" + WORKER_LANE + "\nfi"),
    (WORKER_SCRIPT, "errexit-off", "set -eu\n", "set -eu\nset +e\n"),
    (TIER_SCRIPT, "tier-removed", "  arm64-worker)", "  arm64-worker-gone)"),
    (TIER_SCRIPT, "tier-runs-nothing", "tests/e2e/test_l2_arm64_worker_docker.py", "tests/e2e"),
    # The arm is intact but the dispatch never reaches it (the second review finding's own case
    # first). tests/component/docs/test_jenkinsfile_gate_guard.py runs the tier for the same cases.
    (TIER_SCRIPT, "shadowed-by-an-earlier-glob-arm", "  lint)\n", "  arm64-*)\n    ;;\n\n  lint)\n"),
    (TIER_SCRIPT, "shadowed-by-an-alternation", "  lint)\n", "  lint|arm64-worker)\n"),
    (TIER_SCRIPT, "shadowed-by-a-quoted-arm", "  lint)\n", "  'arm64-worker')\n    ;;\n  lint)\n"),
    (TIER_SCRIPT, "exit-before-the-dispatch", 'case "$tier" in', '[ "$tier" = arm64-worker ] && exit 0\ncase "$tier" in'),
    (TIER_SCRIPT, "exit-inside-a-helper-it-calls", "report_cpu() {\n",
     'report_cpu() {\n  [ "$tier" = arm64-worker ] && exit 0\n'),
    (TIER_SCRIPT, "tier-remapped", "result_name=$tier\n",
     'result_name=$tier\n[ "$tier" = arm64-worker ] && tier=browser-gate\n'),
    (TIER_SCRIPT, "dispatch-on-another-word", 'case "$tier" in', 'case "${tier}x" in'),
    # pytest runs but executes no test (the review finding's own case, then others).
    (TIER_SCRIPT, "collect-only", ARM64_PYTEST, "-m pytest -q --collect-only tests/e2e/test_l2_arm64_worker_docker.py"),
    (TIER_SCRIPT, "collect-only-short", ARM64_PYTEST, "-m pytest -q --co tests/e2e/test_l2_arm64_worker_docker.py"),
    (TIER_SCRIPT, "deselect-all", ARM64_PYTEST, "-m pytest -q -k nothing tests/e2e/test_l2_arm64_worker_docker.py"),
    (TIER_SCRIPT, "setup-only", ARM64_PYTEST, "-m pytest -q --setup-only tests/e2e/test_l2_arm64_worker_docker.py"),
    (TIER_SCRIPT, "marker-deselects", ARM64_PYTEST, "-m pytest -q -m browser tests/e2e/test_l2_arm64_worker_docker.py"),
    (TIER_SCRIPT, "addopts", ARM64_PYTEST, "-m pytest -q tests/e2e/test_l2_arm64_worker_docker.py"
     " --max-worker-restart=2\n    export PYTEST_ADDOPTS=--collect-only\n    true"),
    (TIER_SCRIPT, "exit-before-pytest", "    scripts/run_bounded.sh 1800 \"arm64 worker\"",
     "    exit 0\n    scripts/run_bounded.sh 1800 \"arm64 worker\""),
    (TIER_SCRIPT, "exit-after-a-check", ': "${RALPHD_EXPECT_ARCH:?the arm64 worker lane names the architecture it expects}"',
     ': "${RALPHD_EXPECT_ARCH:?the arm64 worker lane names the architecture it expects}"; exit 0'),
    (TIER_SCRIPT, "pytest-swallowed", "--junitxml=junit-arm64-worker.xml\n",
     "--junitxml=junit-arm64-worker.xml || true\n"),
    (TIER_SCRIPT, "no-run-requirement", ARM64_REQUIRE + "\n", ""),
    (TIER_SCRIPT, "run-requirement-swallowed", ARM64_REQUIRE, ARM64_REQUIRE + " || true"),
    (TIER_SCRIPT, "trap-sets-status", ARM64_TRAP_END, ARM64_TRAP_END.replace("|| true' EXIT", "|| true; exit 0' EXIT")),
    (WORKER_TEST, "no-stub-job", 'sc.submit("happy")', 'sc.submit("nothing")'),
    (WORKER_TEST, "no-arch-check", 'uname", "-m"', 'uname", "-r"'),
    (WORKER_TEST, "job-not-awaited", 'expect(state="succeeded")', "expect()"),
    (WORKER_TEST, "stub-job-returns-early", "    with l2_stack.scenario(", "    return\n    with l2_stack.scenario("),
    (WORKER_TEST, "stub-job-behind-if", "    with l2_stack.scenario(",
     "    if os.environ.get('NEVER'):\n      with l2_stack.scenario("),
    (WORKER_TEST, "stub-job-skipped", "def test_a_worker_signs_up", "@pytest.mark.skip\ndef test_a_worker_signs_up"),
    (WORKER_TEST, "module-skipif", "pytestmark = [pytest.mark.docker, pytest.mark.ambient]",
     "pytestmark = [pytest.mark.docker, pytest.mark.ambient, pytest.mark.skipif(True, reason='x')]"),
    (WORKER_TEST, "arch-check-never-asserts", "    if expected:", "    if expected and False:"),
])
def test_the_arm64_worker_check_fails_when_worker_execution_is_removed(tmp_path, source, name, old, new):
    mutated = _mutate(tmp_path, source, name, old, new)
    if source == TIER_SCRIPT and name not in DISPATCH_MUTATIONS:
        assert _tier_arm(mutated.read_text(), "arm64-worker") != _tier_arm(source.read_text(), "arm64-worker"), \
            f"{name}: the mutation does not land in the arm64-worker arm"
    paths = {WORKER_SCRIPT: WORKER_SCRIPT, TIER_SCRIPT: TIER_SCRIPT, WORKER_TEST: WORKER_TEST}
    paths[source] = mutated
    assert check_arm64_worker(JENKINSFILE, paths[WORKER_SCRIPT], paths[TIER_SCRIPT],
                              paths[WORKER_TEST]), name


def test_the_arm64_worker_check_fails_for_a_missing_module_or_a_skipping_one(tmp_path):
    assert check_arm64_worker(JENKINSFILE, WORKER_SCRIPT, TIER_SCRIPT, tmp_path / "gone.py")
    skipping = tmp_path / "skipping.py"
    skipping.write_text(WORKER_TEST.read_text() + "\npytest.skip('no arm64')\n")
    assert check_arm64_worker(JENKINSFILE, WORKER_SCRIPT, TIER_SCRIPT, skipping)

# --- ci/junit_require.py: the arm64-worker lane fails unless its module's tests ran and passed ---

_jr_spec = importlib.util.spec_from_file_location("junit_require", REPO / "ci" / "junit_require.py")
junit_require = importlib.util.module_from_spec(_jr_spec)
_jr_spec.loader.exec_module(junit_require)

ARM64_CLASS = "tests.e2e.test_l2_arm64_worker_docker"
ARM64_TESTS = ("test_the_worker_runs_on_the_architecture_of_the_daemon_that_started_it",
               "test_a_worker_signs_up_and_finishes_a_stub_job_on_the_daemons_architecture")


def _junit(path: Path, cases: str) -> Path:
    path.write_text(f'<?xml version="1.0"?><testsuites><testsuite name="pytest">{cases}</testsuite></testsuites>')
    return path


def _case(name: str, body: str = "", classname: str = ARM64_CLASS) -> str:
    return f'<testcase classname="{classname}" name="{name}" time="1.0">{body}</testcase>'


def _require(junit: Path, module: Path = WORKER_TEST) -> int:
    return junit_require.main(["junit_require.py", str(junit), str(module)])


def test_the_run_requirement_names_the_worker_modules_two_tests():
    assert tuple(junit_require.module_tests(WORKER_TEST)) == ARM64_TESTS


def test_the_run_requirement_passes_when_both_worker_tests_ran_and_passed(tmp_path):
    assert _require(_junit(tmp_path / "j.xml", "".join(_case(n) for n in ARM64_TESTS))) == 0


@pytest.mark.parametrize("name,cases", [
    ("collect-only", ""),
    ("one-test-missing", _case(ARM64_TESTS[0])),
    ("all-skipped", "".join(_case(n, '<skipped message="no docker daemon"/>') for n in ARM64_TESTS)),
    ("one-skipped", _case(ARM64_TESTS[0]) + _case(ARM64_TESTS[1], '<skipped message="x"/>')),
    ("one-failed", _case(ARM64_TESTS[0], '<failure message="x"/>') + _case(ARM64_TESTS[1])),
    ("one-errored", _case(ARM64_TESTS[0]) + _case(ARM64_TESTS[1], '<error message="x"/>')),
    ("another-modules-tests", "".join(_case(n, classname="tests.e2e.test_other") for n in ARM64_TESTS)),
])
def test_the_run_requirement_fails_when_a_worker_test_did_not_run_and_pass(tmp_path, name, cases):
    assert _require(_junit(tmp_path / "j.xml", cases)) == 1, name


def test_the_run_requirement_fails_for_a_missing_or_broken_junit_file_or_an_empty_module(tmp_path):
    assert _require(tmp_path / "absent.xml") == 1
    broken = tmp_path / "broken.xml"
    broken.write_text("<testsuites><testsuite")
    assert _require(broken) == 1
    empty = tmp_path / "test_l2_arm64_worker_docker.py"
    empty.write_text("def helper():\n    pass\n")
    assert _require(_junit(tmp_path / "j.xml", "".join(_case(n) for n in ARM64_TESTS)), empty) == 1


@pytest.mark.parametrize("name,old,new", [
    ("no-pip-timeout", "  -e PIP_DEFAULT_TIMEOUT=60 \\\n", ""),
    ("no-pip-retries", "-e PIP_RETRIES=10", "-e PIP_RETRIES=1"),
    ("no-pip-cache", "  -v ci-pip-cache:/pip-cache \\\n", ""),
    ("cell-uncapped", '--cpus="2"', '--cpus="4"'),
    ("cell-as-root", "setpriv --reuid=1000", "env --reuid=1000"),
    ("writable-source", '-v "$WS:/src-ro:ro"', '-v "$WS:/src-ro"'),
])
def test_the_nightly_check_rejects_a_broken_cell(tmp_path, name, old, new):
    # the cell script is removed: it back, in any of its shapes, is rejected
    assert old in CELL_SCRIPT, name
    root = _planted_tree(tmp_path, {"ci/jenkins-devlayout.sh": CELL_SCRIPT.replace(old, new, 1)})
    assert dev_layout_removal.removed_problems(root), name


@pytest.mark.parametrize("name,old,new", [
    ("no-report", "sh 'ci/jenkins-report.sh previous/allure-history'", "echo 'no report'"),
    ("no-history", "filter: 'allure-history/**'", "filter: 'nothing/**'"),
    ("no-allure", "reportName: 'Allure', reportDir: 'allure-report'", "reportName: 'X', reportDir: 'allure-report'"),
    ("no-summary", "reportName: 'CI summary'", "reportName: 'Summary'"),
    ("no-copy-permission", "copyArtifactPermission('/ralphd/ci/*')", "copyArtifactPermission('/other/*')"),
])
def test_the_report_check_rejects_a_missing_report(tmp_path, name, old, new):
    assert check_reports(_mutate(tmp_path, JENKINSFILE, name, old, new)), name


@pytest.mark.parametrize("name,old,new", [
    ("lint-badge-dropped",
     "            def lintBadge = addEmbeddableBadgeConfiguration(id: 'lint', subject: 'lint', status: 'not run', color: 'lightgrey')\n",
     "            def lintBadge = null\n"),
    ("tests-badge-stale", "id: 'tests', subject: 'tests', status: 'not run'", "id: 'tests', subject: 'tests', status: 'unknown'"),
    ("extra-badge", "          def lintBadge =",
     "          addEmbeddableBadgeConfiguration(id: 'coverage', subject: 'coverage', status: 'not run', color: 'lightgrey')\n          def lintBadge ="),
])
def test_the_badge_check_rejects_a_broken_badge(tmp_path, name, old, new):
    assert check_badges(_mutate(tmp_path, JENKINSFILE, name, old, new)), name


@pytest.mark.parametrize("name,old,new", [
    ("notify-not-last", "                         extra: env.CI_NIGHTLY == 'true' ? 'nightly' : null)\n",
     "                         extra: env.CI_NIGHTLY == 'true' ? 'nightly' : null)\n          sh 'ci/jenkins-reap.sh'\n"),
    ("notify-in-always", "    always {\n", "    always {\n      notifyTelegram(notifyOn: 'ALL')\n"),
    ("cleanup-not-last", "    cleanup {", "    failure {\n      echo 'red'\n    }\n    cleanup {"),
    ("no-library", "@Library('homelab') _", ""),
    ("workspace-removed-before-the-message", "          def watched = env.BRANCH_NAME == 'main'",
     "          deleteDir()\n          def watched = env.BRANCH_NAME == 'main'"),
])
def test_the_notify_check_rejects_a_misplaced_notification(tmp_path, name, old, new):
    # the nightly build's description lost its cells (the parameters keep their ids)
    old, new = (x.replace("nightly (dev-layout cells)", "nightly") for x in (old, new))
    jf = _mutate(tmp_path, JENKINSFILE, name, old, new)
    if name == "cleanup-not-last":
        # failure {} before cleanup {} is fine; moving cleanup first is not.
        jf.write_text(jf.read_text().replace("    failure {\n      echo 'red'\n    }\n    cleanup {", "    cleanup {", 1))
        text = jf.read_text()
        cleanup = text[text.index("    cleanup {"):text.rindex("\n  }\n}")]
        jf.write_text(text.replace(cleanup, cleanup + "\n    failure {\n      echo 'red'\n    }", 1))
    assert check_notify_last(jf), name


@pytest.mark.parametrize("name,old,new", [
    ("no-lint-badge", README_BADGES[2] + "\n", ""),
    ("tests-to-last-build", f"{BUILD_LINK}Allure/", BUILD_LINK.replace("lastCompletedBuild/", "Allure/")),
    ("build-to-job", f"build.svg)]({BUILD_LINK})", "build.svg)](https://jenkins.wisent-owl.ts.net/job/ralphd/)"),
    ("no-license", README_BADGES[3] + "\n", ""),
    ("other-branch", "ralphd/ci/main/tests.svg", "ralphd/ci/jenkins-ci/tests.svg"),
])
def test_the_readme_check_rejects_a_broken_badge_block(tmp_path, name, old, new):
    assert check_readme_badges(_mutate(tmp_path, README, name, old, new), JENKINSFILE), name


@pytest.mark.parametrize("name,old,new", [
    ("not-imageset", "ralphd.testing.l2 images", "ralphd.testing.l2 reap"),
    ("builds-itself", 'ci/jenkins-step.sh images "$image" "$@"', 'true; docker build -t x ci/browser; ci/jenkins-step.sh images "$image" "$@"'),
    ("pushed", 'wh=$(ci/jenkins-wheelhouse.sh locate)', 'wh=$(ci/jenkins-wheelhouse.sh locate); docker push x'),
    ("registry-fixed", 'RALPHD_L2_REGISTRY="${IMAGE_REGISTRY:-}"', 'RALPHD_L2_REGISTRY="registry.example"'),
])
def test_the_image_check_rejects_a_registry_or_hand_built_image(tmp_path, name, old, new):
    assert check_images(_mutate(tmp_path, IMAGE_SCRIPT, name, old, new)), name


# --- the Docker Hub login ------------------------------------------------------------------------
# Docker Hub's anonymous pull limit is per source address, and the fleet shares a few. Every node of the
# build logs in with a pull-only Jenkins credential into a throwaway DOCKER_CONFIG. The blanket ban on
# `docker login` is gone; what stays banned is a login anywhere else, a push, and a leaked secret.

def _raw_code(jf: str) -> str:
    return "\n".join(l for l in jf.splitlines() if not l.strip().startswith("//"))


def _auth_helper(jf: str) -> str:
    code = _raw_code(jf)
    m = re.search(r"\ndef withDockerAuth\([^)]*\) \{", code)
    return code[m.start():_close_of(code, m.end() - 1) + 1] if m else ""


def docker_hub_login_problems(jf: str, lane_script: str) -> list[str]:
    problems = []
    helper = _auth_helper(jf)
    code = _raw_code(jf)
    if not helper:
        return ["the Jenkinsfile has no withDockerAuth helper"]
    if "docker login" in code.replace(helper, ""):
        problems.append("a docker login outside withDockerAuth")
    if "docker push" in code:
        problems.append("the pipeline pushes to a registry")
    for need, why in (
        ("withCredentials([usernamePassword(credentialsId: id,", "the login does not take the credential its id parameter names"),
        ("pwd(tmp: true)", "the config is not a throwaway directory beside the workspace"),
        ("ci/jenkins-docker-login.sh", "the login is not done by ci/jenkins-docker-login.sh"),
        ("finally {", "the config is not removed when the node's work ends"),
        ("FlowInterruptedException", "an abort is swallowed as a login failure"),
    ):
        if need not in helper:
            problems.append(why)
    cleanup = helper[helper.rfind("finally {"):] if "finally {" in helper else ""
    if "rm -rf" not in cleanup:
        problems.append("the throwaway config is never removed")
    if re.search(r'script: "', helper) or "${DOCKER_AUTH_PASS}" in helper or "DOCKER_AUTH_PASS +" in helper:
        problems.append("the token is interpolated by Groovy, not read from the environment by the shell")
    if "DOCKERHUB" in code or "dockerhub-pull" in code.replace("defaultValue: 'dockerhub-pull'", ""):
        problems.append("a credential's name or value is spelled in the pipeline outside the parameter default")
    if not re.search(r"string\(name: 'DOCKER_CREDENTIALS_ID', defaultValue: 'dockerhub-pull'", code):
        problems.append("DOCKER_CREDENTIALS_ID does not default to the pull credential")
    # every node of the build goes through the login: no bare node(), and each declarative agent stage wraps its steps
    outside = code.replace(helper, "")
    outside = re.sub(r"\ndef authNode\([^)]*\) \{.*?\n\}\n", "\n", outside, flags=re.S)
    if re.search(r"(?<![A-Za-z])node\(", outside):
        problems.append("a node() that does not log in to Docker Hub (use authNode)")
    for m in re.finditer(r"agent \{ label [^}]*\}\s*steps \{", outside):
        body = _block(outside, m.end() - len("steps {"))
        if "withDockerAuth {" not in body:
            problems.append("a declarative agent stage whose steps do not log in to Docker Hub")
    login = (REPO / "ci" / "jenkins-docker-login.sh").read_text()
    if "--password-stdin" not in login or re.search(r"docker login[^\n]*(-p |--password )", login):
        problems.append("the token is not given to docker login on stdin")
    if "docker login" in lane_script:
        problems.append("the lane script logs in itself")
    if "DOCKER_CONFIG" not in lane_script or "-e DOCKER_CONFIG=/tmp/.docker-hub" not in lane_script:
        problems.append("the lane container does not get the node's Docker Hub config")
    return problems


def test_docker_hub_login_is_a_pull_only_wrapper_every_node_goes_through():
    assert docker_hub_login_problems(JENKINSFILE.read_text(), (REPO / "ci" / "jenkins-lane.sh").read_text()) == []


@pytest.mark.parametrize("name,old,new", [
    pytest.param("login-outside-the-helper", "def authNode(String label, Closure placed, Closure body) {",
     "def stray() { sh 'docker login' }\ndef authNode(String label, Closure placed, Closure body) {", id="login-outside-the-helper-def authNode(String label, Closure body) {-def stray() { sh 'docker login' }\ndef authNode(String label, Closure body) {"),
    ("config-never-removed", "rm -rf \"$DOCKER_AUTH_CFG\" || true", "true"),
    ("login-script-dropped", "script: 'ci/jenkins-docker-login.sh'", "script: 'true'"),
    ("abort-swallowed", "FlowInterruptedException", "SomethingElse"),
    pytest.param("bare-node", "        authNode(asks[i], {", "        node(asks[i], {", id='bare-node-        authNode(asks[i]) {-        node(asks[i]) {'),
    pytest.param("push-added", "def authNode(String label, Closure placed, Closure body) {",
     "def push() { sh 'docker push x' }\ndef authNode(String label, Closure placed, Closure body) {", id="push-added-def authNode(String label, Closure body) {-def push() { sh 'docker push x' }\ndef authNode(String label, Closure body) {"),
])
def test_the_docker_hub_login_check_rejects_a_broken_jenkinsfile(name, old, new):
    jf = JENKINSFILE.read_text()
    assert old in jf, name
    assert docker_hub_login_problems(jf.replace(old, new, 1), (REPO / "ci" / "jenkins-lane.sh").read_text()), name


def test_the_lane_passes_the_docker_hub_config_only_when_the_node_made_one():
    script = (REPO / "ci" / "jenkins-lane.sh").read_text()
    assert 'if [ -n "${DOCKER_CONFIG:-}" ] && [ -r "$DOCKER_CONFIG/config.json" ]; then' in script


IMAGES_JENKINSFILE = REPO / "ci" / "images.Jenkinsfile"


def registry_push_problems(jf: str, images_jf: str) -> list[str]:
    """ralphd/ci builds every branch, so its Jenkinsfile must never push or log in to push (the push
    credential lives where only the images job reads it), and it names the images job only through
    RALPHD_CI_IMAGES_JOB. The images job logs in for its pushes and stops when it cannot."""
    problems = []
    code = _raw_code(jf)
    for bad, why in (
        ("jenkins-registry-login.sh", "the pipeline logs in to the registry"),
        ("REGISTRY_CREDENTIALS_ID", "the pipeline names a registry push credential"),
        ("withRegistryPush", "the pipeline wraps a step in a registry push login"),
        ("--push", "the pipeline pushes an image"),
        ("build-dev-images", "the images job is named by a hardcoded path, not RALPHD_CI_IMAGES_JOB"),
    ):
        if bad in code:
            problems.append(why)
    helper = re.search(r"\ndef imagesJob\(\) \{.*?\n\}\n", code, flags=re.S)
    if not helper or "env.RALPHD_CI_IMAGES_JOB" not in helper.group(0) or "error(" not in helper.group(0):
        problems.append("imagesJob() does not read RALPHD_CI_IMAGES_JOB and stop when it is unset")
    images = _raw_code(images_jf)
    push = re.search(r"\ndef withRegistryPush\(Closure body\) \{.*?\n\}\n", images, flags=re.S)
    if not push:
        problems.append("the images job has no withRegistryPush")
    else:
        body = push.group(0)
        if "error(" not in body:
            problems.append("the images job pushes anonymously when it has no credential")
        if "returnStatus" in body or "catch (" in body:
            problems.append("the images job goes on after a failed registry login")
    return problems


def test_the_pipeline_never_pushes_and_the_images_job_always_logs_in():
    assert registry_push_problems(JENKINSFILE.read_text(), IMAGES_JENKINSFILE.read_text()) == []


@pytest.mark.parametrize("name,target,old,new", [
    ("ci-logs-in", "jf", "def runImages(Map o) {\n", "def runImages(Map o) {\n  sh 'ci/jenkins-registry-login.sh login'\n"),
    ("ci-hardcodes-the-job", "jf", "def job = (env.RALPHD_CI_IMAGES_JOB ?: '').trim()",
     "def job = (env.RALPHD_CI_IMAGES_JOB ?: '/ralphd/build-dev-images').trim()"),
    ("job-unset-goes-on", "jf",
     "    error('RALPHD_CI_IMAGES_JOB (the absolute path of the job that publishes the heavy images) is not set')\n", ""),
    ("images-anonymous", "images",
     "    error('no registry credential: set REGISTRY_CREDENTIALS_ID or RALPHD_CI_REGISTRY_CREDENTIALS_ID; the registry refuses anonymous pushes')\n",
     "    return body()\n"),
    ("images-login-failure-swallowed", "images", "      sh 'ci/jenkins-registry-login.sh login'\n",
     "      sh(returnStatus: true, script: 'ci/jenkins-registry-login.sh login')\n"),
])
def test_the_registry_push_check_rejects_a_broken_pipeline(name, target, old, new):
    jf, images = JENKINSFILE.read_text(), IMAGES_JENKINSFILE.read_text()
    if target == "jf":
        assert old in jf, name
        jf = jf.replace(old, new, 1)
    else:
        assert old in images, name
        images = images.replace(old, new, 1)
    assert registry_push_problems(jf, images), name


# --- bounded workspace and build history (B.1) ---------------------------------------------------------------
# An images build keeps no checkout on the agent (onNode's finally removes its own workspace and that
# workspace's @tmp), and every job's builds are kept by age: 14 days, with a branch other than main of the
# root job keeping at most 10 builds. The reports the root job publishes keep only the last build's copy.

MUTATION_JENKINSFILE = REPO / "ci" / "mutation.Jenkinsfile"


def _def_body(code: str, name: str) -> str:
    m = re.search(r"\ndef " + re.escape(name) + r"\([^)]*\) \{", code)
    return code[m.start():_close_of(code, m.end() - 1) + 1] if m else ""


def _discarder(jf: str) -> str:
    m = re.search(r"buildDiscarder\(logRotator\(([^\n]*)\)\)", _raw_code(jf))
    return m.group(1) if m else ""


def workspace_and_history_problems(jf: str, images_jf: str, mutation_jf: str) -> list[str]:
    problems = []
    on_node = _def_body(_raw_code(images_jf), "onNode")
    clean = _def_body(_raw_code(images_jf), "cleanJobWorkspace")
    try_shape = re.search(r"\n  node\(label\) \{\n    try \{\n(.*)\n    \} finally \{\n      cleanJobWorkspace\(\)\n    \}\n  \}\n\}",
                           on_node, flags=re.S)
    if not try_shape:
        problems.append("onNode's node block is not a try whose finally runs cleanJobWorkspace")
    elif "body()" not in try_shape.group(1) or "checkout(" not in try_shape.group(1):
        problems.append("onNode's try does not hold the checkout and the body")
    if not clean:
        problems.append("the images job has no cleanJobWorkspace")
    else:
        tmp_open = re.search(r"\bdir\(pwd\(tmp: true\)\) \{", clean)
        tmp_scope = clean[tmp_open.start():_close_of(clean, tmp_open.end() - 1) + 1] if tmp_open else ""
        if "deleteDir()" not in tmp_scope:
            problems.append("cleanJobWorkspace does not delete its workspace's @tmp (no deleteDir() in dir(pwd(tmp: true)))")
        if "deleteDir()" not in clean.replace(tmp_scope, "", 1):
            problems.append("cleanJobWorkspace does not delete its own workspace (no deleteDir() outside the @tmp block)")
        if re.search(r"\bdir\((?!pwd\(tmp: true\))", clean) or "rm -rf" in clean or "deleteDir(" in clean.replace("deleteDir()", ""):
            problems.append("cleanJobWorkspace removes something other than its own workspace and @tmp")
        if "FlowInterruptedException" not in clean:
            problems.append("cleanJobWorkspace swallows an abort")
    for name, text in (("Jenkinsfile", jf), ("ci/images.Jenkinsfile", images_jf), ("ci/mutation.Jenkinsfile", mutation_jf)):
        d = _discarder(text)
        if "daysToKeepStr: '14'" not in d:
            problems.append(f"{name}: the build discarder does not keep by age, 14 days")
    root = _discarder(jf)
    if "numToKeepStr: env.BRANCH_NAME == 'main' ? '' : '10'" not in root:
        problems.append("the root job's non-main branches do not keep at most 10 builds (main keeps none by count)")
    for name in (images_jf, mutation_jf):
        if "numToKeepStr" in _discarder(name):
            problems.append("a job other than the root keeps builds by count")
    code = _raw_code(jf)
    reports = re.findall(r"publishHTML\(\[[^\]]*\]\)", code)
    if len(reports) != 2:
        problems.append("the root job does not publish its two HTML reports")
    for r in reports:
        if "keepAll: false" not in r:
            problems.append("a published report keeps every build's copy: " + r.split(",")[0])
    return problems


def test_the_images_job_cleans_its_workspace_and_every_job_bounds_its_history():
    assert workspace_and_history_problems(
        JENKINSFILE.read_text(), IMAGES_JENKINSFILE.read_text(), MUTATION_JENKINSFILE.read_text()) == []


@pytest.mark.parametrize("name,target,old,new", [
    ("cleanup-dropped", "images", "    } finally {\n      cleanJobWorkspace()\n    }\n  }\n}",
     "    } finally {\n    }\n  }\n}"),
    ("cleanup-not-in-finally", "images", "    } finally {\n      cleanJobWorkspace()\n    }\n  }\n}",
     "    }\n    cleanJobWorkspace()\n  }\n}"),
    ("tmp-kept", "images", "    dir(pwd(tmp: true)) {\n      deleteDir()\n    }\n", ""),
    ("tmp-delete-dropped", "images", "    dir(pwd(tmp: true)) {\n      deleteDir()\n    }\n",
     "    dir(pwd(tmp: true)) {\n    }\n"),
    ("workspace-kept", "images", "    deleteDir()\n    dir(pwd(tmp: true)) {\n", "    dir(pwd(tmp: true)) {\n"),
    ("workspace-delete-moved-into-tmp", "images", "    deleteDir()\n    dir(pwd(tmp: true)) {\n      deleteDir()\n",
     "    dir(pwd(tmp: true)) {\n      deleteDir()\n      deleteDir()\n"),
    ("deletes-the-parent", "images", "    dir(pwd(tmp: true)) {\n", "    dir('..') {\n"),
    ("cleanup-abort-swallowed", "images",
     "== 'FlowInterruptedException') {\n      throw err\n    }\n    echo 'workspace cleanup",
     "== 'SomethingElse') {\n      throw err\n    }\n    echo 'workspace cleanup"),
    ("images-count-only", "images", "daysToKeepStr: '14'", "numToKeepStr: '30'"),
    ("images-wrong-age", "images", "daysToKeepStr: '14'", "daysToKeepStr: '30'"),
    ("mutation-count-only", "mutation", "daysToKeepStr: '14'", "numToKeepStr: '50'"),
    ("root-count-only", "jf", "daysToKeepStr: '14', ", ""),
    ("root-no-branch-limit", "jf", "numToKeepStr: env.BRANCH_NAME == 'main' ? '' : '10'", "numToKeepStr: ''"),
    ("root-branch-limit-20", "jf", "? '' : '10'", "? '' : '20'"),
    ("report-keeps-all", "jf", "reportName: 'Allure', reportDir: 'allure-report', reportFiles: 'index.html',\n                       keepAll: false",
     "reportName: 'Allure', reportDir: 'allure-report', reportFiles: 'index.html',\n                       keepAll: true"),
])
def test_the_workspace_and_history_check_rejects_a_broken_job(name, target, old, new):
    texts = {"jf": JENKINSFILE.read_text(), "images": IMAGES_JENKINSFILE.read_text(),
             "mutation": MUTATION_JENKINSFILE.read_text()}
    assert old in texts[target], name
    texts[target] = texts[target].replace(old, new, 1)
    assert workspace_and_history_problems(texts["jf"], texts["images"], texts["mutation"]), name


def test_the_workspace_and_history_check_fails_on_the_0_42_files():
    jf, images, mutation = (JENKINSFILE.read_text(), IMAGES_JENKINSFILE.read_text(), MUTATION_JENKINSFILE.read_text())
    jf = jf.replace("logRotator(daysToKeepStr: '14', numToKeepStr: env.BRANCH_NAME == 'main' ? '' : '10')",
                    "logRotator(numToKeepStr: '30')").replace("keepAll: false", "keepAll: true")
    images = images.replace("logRotator(daysToKeepStr: '14')", "logRotator(numToKeepStr: '30')").replace(
        "    } finally {\n      cleanJobWorkspace()\n    }\n  }\n}", "    } finally {\n    }\n  }\n}")
    mutation = mutation.replace("logRotator(daysToKeepStr: '14')", "logRotator(numToKeepStr: '50')")
    problems = workspace_and_history_problems(jf, images, mutation)
    assert len(problems) >= 6
