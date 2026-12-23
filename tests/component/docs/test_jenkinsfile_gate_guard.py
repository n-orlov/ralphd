"""Guard (PRD E.3, E.4, steer 001): the Jenkinsfile's gate is a set of self-contained stages
generated from the shard plan (ci/shard-plan.json), each on a parameter-labelled node, bounded,
run once more on another agent after an infrastructure failure only (every failed try classed and listed, a
pass on that retry reported as retried, never hidden), with its job workspace removed when its node block ends, with a per-resource lock that only
the L2 stages take, and the union of the gate's and the full matrix's selections is every collected node.

Every check returns a list of problems. Each runs against the real files (none) and against a
planted bad Jenkinsfile (or tier script, or node set) that the same check must reject, one
planting per check. The checks read the Jenkinsfile as text, the way tests/unit/test_jenkinsfile_guard.py
does; the union check evaluates each selection's `-m` expression over the node set of a real
`pytest --collect-only` session (tests/tier_layers.py, the one the shard plan's guard shares).
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

import pytest
from _pytest.mark.expression import Expression

from tests import tier_layers

from tests.jenkinsfile_text import _close_of, _without_docker_auth, outside_nodes

REPO = Path(__file__).resolve().parents[3]
JENKINSFILE = REPO / "Jenkinsfile"
TIER_SCRIPT = REPO / "ci" / "jenkins-tier.sh"
PLAN = REPO / "ci" / "shard-plan.json"
LANE_SCRIPT = REPO / "ci" / "jenkins-lane.sh"
VENV_SCRIPT = REPO / "ci" / "jenkins-venv.sh"
WHEELHOUSE_PY = REPO / "ci" / "wheelhouse.py"
WHEELHOUSE_SH = REPO / "ci" / "jenkins-wheelhouse.sh"
REPORT_SH = REPO / "ci" / "jenkins-report.sh"

MAX_STAGE_MINUTES = 30
# An extended shard (ci/extended-plan.json) holds whole e2e or browser modules, so its own bound is
# larger; the tier arm's inner bounds (600 + 2400 s) and the lane reserve still have to fit inside it.
MAX_EXTENDED_MINUTES = 60
# The one retry of the build: twoTries' own, around every node block; it runs the block again only for a
# failed try ci/failure_class.py classed as infrastructure (twoTries itself holds the condition).
RETRY = "retry(count: 2)"
# The node blocks that run through twoTries, and the label closure each one's tries ask for.
TWO_TRIES_SITES = {"shardBranch": "shardAttemptLabel(shard, attempt)", "laneBranch": "laneLabel(lane)",
                   "onImageAgent": "imageAgentLabel()", "prepareOtherWheelhouses": "label",
                   "Prepare": "agentLabel()"}


# --- reading the Jenkinsfile ---------------------------------------------------------------

def _code(text: str) -> str:
    return _without_docker_auth("\n".join(l for l in text.splitlines() if not l.strip().startswith("//")))


def _braces(text: str, start: int) -> str:
    depth = 0
    first = text.index("{", start)
    for i in range(first, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[first + 1:i]
    return text[first + 1:]


def _method(code: str, name: str) -> str:
    m = re.search(r"\ndef " + re.escape(name) + r"\(", code)
    return _braces(code, m.start()) if m else ""


def _tier_arm(script: str, tier: str) -> str:
    m = re.search(r"\n  " + re.escape(tier) + r"\)\n(.*?)\n    ;;", script, re.S)
    return m.group(1) if m else ""


def _stage_body(code: str, name: str) -> str:
    m = re.search(r"stage\('" + re.escape(name) + r"'\)\s*\{", code)
    return _braces(code, m.start()) if m else ""


# --- the checks ----------------------------------------------------------------------------

# The Gate's one branch per shard of each plan: a stage on every build, in the plan's order, run when it is
# in this build's scope and otherwise declared and skipped (skippedBranch), so a stage view never resets.
PLAN_BRANCH = "branches[planShards[i].id] = why ? skippedBranch(planShards[i].id, why) : shardBranch(planShards[i])"
EXTENDED_BRANCH = ("branches[allExtendedShards[i].id] = why ? skippedBranch(allExtendedShards[i].id, why) : "
                   "shardBranch(allExtendedShards[i])")

def check_shards_are_generated_from_the_plan(jenkinsfile: Path) -> list[str]:
    """No shard stage is written by hand: the Prepare stage reads the plan through
    ci/jenkins-plan.sh, the Gate stage makes one branch per plan shard, and the only
    `stage(` calls with a literal name are the declarative ones."""
    code = _code(jenkinsfile.read_text())
    problems = []
    if "script: 'ci/jenkins-plan.sh \"$PY_IMAGE\"')" not in _stage_body(code, "Prepare"):
        problems.append("the Prepare stage does not read the shard plan (ci/jenkins-plan.sh)")
    gate = _stage_body(code, "Gate")
    if PLAN_BRANCH not in gate:
        problems.append("the Gate stage does not make one branch per plan shard")
    if EXTENDED_BRANCH not in gate:
        problems.append("the Gate stage does not make one branch per extended plan shard")
    if "ci/jenkins-plan.sh \"$PY_IMAGE\" extended" not in _stage_body(code, "Prepare"):
        problems.append("the Prepare stage does not read the extended plan (ci/jenkins-plan.sh ... extended)")
    literal = set(re.findall(r"\bstage\(\s*['\"]([^'\"]+)['\"]", code))
    extra = literal - {"Prepare", "Checks", "Gate", "Arm64 image", "Risky paths"}
    if extra:
        problems.append(f"stages written by hand, not generated from the plan: {sorted(extra)}")
    for name in re.findall(r"branches\[\s*['\"]([^'\"]+)['\"]", code):
        problems.append(f"a parallel branch named {name!r} is written by hand")
    if re.search(r"['\"](?:unit|component|e2e-gate)-\d+['\"]", code):
        problems.append("a shard id is written into the Jenkinsfile by hand")
    if "stage(shard.id)" not in _method(code, "shardBranch"):
        problems.append("shardBranch does not name its stage by the plan's shard id")
    return problems


def check_stage_bounds(jenkinsfile: Path) -> list[str]:
    """Every shard stage and every gate lane has a timeout of 30 minutes or less, and a full-matrix
    lane has one."""
    code = _code(jenkinsfile.read_text())
    problems = []
    m = re.search(r"def SHARD_MINUTES = (\d+)", code)
    minutes = int(m.group(1)) if m else None
    if minutes is None or minutes > MAX_STAGE_MINUTES:
        problems.append(f"SHARD_MINUTES is {minutes}, want at most {MAX_STAGE_MINUTES}")
    if "timeout(time: shardMinutes(shard), unit: 'MINUTES')" not in _method(code, "shardBranch"):
        problems.append("a shard stage carries no timeout of shardMinutes(shard) minutes")
    if "return shard.ext ? shard.minutes : SHARD_MINUTES" not in _method(code, "shardMinutes"):
        problems.append("shardMinutes is not the gate's SHARD_MINUTES or the extended shard's own bound")
    ext = json.loads((REPO / "ci" / "extended-plan.json").read_text(encoding="utf-8"))
    for name, sel in ext["selections"].items():
        if not 0 < int(sel["resources"]["minutes"]) <= MAX_EXTENDED_MINUTES:
            problems.append(f"extended selection {name} has a bound of {sel['resources']['minutes']} "
                            f"minutes, over {MAX_EXTENDED_MINUTES}")
    if "timeout(time: lane.minutes, unit: 'MINUTES')" not in _method(code, "laneBranch"):
        problems.append("a lane stage carries no timeout of lane.minutes minutes")
    gate = re.search(r"def GATE_LANES = \[(.*?)\n\]", code, re.S)
    for name, lane_minutes in re.findall(r"\[name: '([^']+)', id: '[^']+', minutes: (\d+)",
                                         gate.group(1) if gate else ""):
        if int(lane_minutes) > MAX_STAGE_MINUTES:
            problems.append(f"gate lane {name} has a bound of {lane_minutes} minutes, "
                            f"over {MAX_STAGE_MINUTES}")
    if not gate:
        problems.append("the Jenkinsfile lists no GATE_LANES")
    return problems


def _two_tries(body: str) -> dict[str, str] | None:
    """The one `twoTries(..., label: { int attempt -> <label> }) { String <param> -> <body> }` call in ``body``:
    its argument text, the label expression its tries ask for, the name its body takes that label by, the body,
    and the text before and after the call. None when there is not exactly one such call."""
    calls = list(re.finditer(r"\btwoTries\(", body))
    if len(calls) != 1:
        return None
    at = calls[0].end() - 1
    args = _call_args(body, at)
    end = at + len(args) + 2
    head = re.match(r"\s*\{\s*String ([A-Za-z_]\w*) ->", body[end:])
    label = re.search(r"\blabel: \{ int attempt -> ([^\n{}]+?) \}", args)
    if not head or not label:
        return None
    close = _close_of(body, body.index("{", end))
    return {"args": args, "label": label.group(1).strip(), "param": head.group(1),
            "body": _braces(body, end).split("->", 1)[1], "before": body[:calls[0].start()], "after": body[close + 1:]}


def _try_label(body: str) -> str:
    """The label expression the tries of the one twoTries call in ``body`` ask for ('' without one)."""
    call = _two_tries(body)
    return call["label"] if call else ""


def check_labels_come_from_parameters(jenkinsfile: Path) -> list[str]:
    """No `node()` or `agent { label }` names a literal label, and the label parameters exist
    empty by default, so a label resolves from the parameter, then the site's global, then the dedicated
    label as the last resort."""
    text = jenkinsfile.read_text()
    code = _code(text)
    problems = []
    for m in re.finditer(r"\bnode\(\s*(['\"])(?!\$\{)([^'\"]*)\1", code):
        problems.append(f"node({m.group(1)}{m.group(2)}{m.group(1)}) names a literal agent label")
    for m in re.finditer(r"\blabel\s+(['\"])(?!\$\{)([^'\"]*)\1", code):
        problems.append(f"agent label {m.group(2)!r} is a literal")
    for m in re.finditer(r"\blabel: \{ int attempt -> (['\"])(?!\$\{)([^'\"]*)\1 \}", code):
        problems.append(f"twoTries label {m.group(2)!r} is a literal")
    for want in ("string(name: 'AGENT_LABEL', defaultValue: ''",
                 "string(name: 'DOCKER_AGENT_LABEL', defaultValue: ''",
                 "string(name: 'SHARD_TARGET_SECONDS', defaultValue: ''",
                 "string(name: 'SHARD_COUNT', defaultValue: ''",
                 "def DEFAULT_AGENT_LABEL = 'ralphd-dedicated'"):
        if want not in code:
            problems.append(f"the Jenkinsfile lacks {want!r}")
    if _try_label(_method(code, "shardBranch")) != "shardAttemptLabel(shard, attempt)":
        problems.append("a shard's node() does not take the label of its plan selection and attempt")
    if "string(name: 'AGENT_LABEL', defaultValue: 'ralphd-dedicated'" in code:
        problems.append("AGENT_LABEL defaults to the dedicated label, so the site's RALPHD_CI_AGENT_LABEL never applies")
    if ("(params.AGENT_LABEL ?: env.RALPHD_CI_AGENT_LABEL ?: '').trim() ?: DEFAULT_AGENT_LABEL"
            not in _method(code, "agentLabel")):
        problems.append("agentLabel() does not resolve the parameter, then the site's RALPHD_CI_AGENT_LABEL, "
                        "then the dedicated label")
    if "shard.docker ? dockerAgentLabel() : agentLabel()" not in _method(code, "shardLabel"):
        problems.append("the docker shards do not take the docker label parameter")
    return problems


def _groovy_regexes(method: str) -> list[str]:
    return re.findall(r"==~ /((?:[^/\\\n]|\\.)+)/", method)


def wait_scale_for_label(jenkinsfile: Path, label: str | None, params: Mapping[str, str]) -> str | None:
    """What `waitScaleFor(label)` returns for the given job parameter values, evaluated from the
    Jenkinsfile's own method text: DOCKER_AGENT_WAIT_SCALE when it is set and the label is the docker label
    (DOCKER_AGENT_LABEL, else AGENT_LABEL), else FALLBACK_AGENT_WAIT_SCALE when it is set and the label is a set
    FALLBACK_AGENT_LABEL, else AGENT_WAIT_SCALE; not a positive plain number: 1."""
    method = _method(_code(jenkinsfile.read_text()), "waitScaleFor")
    patterns = _groovy_regexes(method)
    if len(patterns) != 2 or label is None:
        return None
    agent = (params.get("AGENT_LABEL") or "").strip() or "ralphd-dedicated"
    docker_label = (params.get("DOCKER_AGENT_LABEL") or "").strip() or agent
    fallback_label = (params.get("FALLBACK_AGENT_LABEL") or "").strip()
    raw = (params.get("AGENT_WAIT_SCALE") or "").strip()
    docker = (params.get("DOCKER_AGENT_WAIT_SCALE") or "").strip()
    fallback = (params.get("FALLBACK_AGENT_WAIT_SCALE") or "").strip()
    if docker and label == docker_label:
        raw = docker
    elif fallback and fallback_label and label == fallback_label:
        raw = fallback
    plain, zero = patterns
    return raw if re.fullmatch(plain, raw) and not re.fullmatch(zero, raw) else "1"


def stage_tries(jenkinsfile: Path, method: str, params: Mapping[str, str], *, docker: bool = False,
                lane: Mapping[str, object] | None = None, tries: int = 2) -> list[tuple[str | None, str | None]]:
    """Per try of a shard stage (`shardBranch`) or a fixed lane (`laneBranch`), as the Jenkinsfile's own text
    runs it: (the label class its node asks for, the label its `stageWaitScale(...)` is given). The method runs
    its node block through twoTries: try n evaluates the `label: { int attempt -> ... }` closure with attempt n
    (twoTries then only excludes the node the first try failed on, so the class stays that label's), hands it
    to the body as its `String <param> ->` parameter, then evaluates the `def` bindings before the scale and the
    scale's argument. An expression this reader does not know is None."""
    body = _method(_code(jenkinsfile.read_text()), method)
    call = _two_tries(body)
    if not call:
        return []
    scale = re.search(r"'RALPHD_TEST_WAIT_SCALE=' \+ (?:waitScaleFor|stageWaitScale)\(([^()]*(?:\([^()]*\))?[^()]*)\)",
                      call["body"])
    if not scale:
        return []
    binds = [(b.group(1), b.group(2).strip())
             for b in re.finditer(r"\bdef ([A-Za-z_]\w*) = ([^\n]+)", call["body"][:scale.start()])]
    agent = (params.get("AGENT_LABEL") or "").strip() or "ralphd-dedicated"
    docker_label = (params.get("DOCKER_AGENT_LABEL") or "").strip() or agent
    fallback = (params.get("FALLBACK_AGENT_LABEL") or "").strip()
    registry = (params.get("IMAGE_REGISTRY") or "").strip()
    own = docker_label if docker else agent
    lane = lane or {"l2": False, "image": "py"}
    lane_label = (docker_label if lane["l2"] else
                  docker_label if lane["image"] != "py" and not registry else agent)

    def value(expr: str, env: dict[str, str | None], attempt: int) -> str | None:
        expr = expr.strip()
        if expr in env:
            return env[expr]
        fixed = {"agentLabel()": agent, "dockerAgentLabel()": docker_label, "fallbackLabel()": fallback,
                 "imageAgentLabel()": docker_label, "shardLabel(shard)": own, "laneLabel(lane)": lane_label}
        if expr in fixed:
            return fixed[expr]
        m = re.fullmatch(r"shardAttemptLabel\(shard, (attempt|\d+)\)", expr)
        if m:
            n = attempt if m.group(1) == "attempt" else int(m.group(1))
            return shard_attempt_label(jenkinsfile, n, fallback, own)
        return None

    out = []
    for attempt in range(1, tries + 1):
        label = value(call["label"], {}, attempt)
        env: dict[str, str | None] = {call["param"]: label}
        for name, expr in binds:
            env[name] = value(expr, env, attempt)
        out.append((label, value(scale.group(1), env, attempt)))
    return out


# Parameter sets a stage's per-try scale is judged under. The first is the verifier's probe: the slow class
# (2.75) loses an agent and the shard retries on the fast docker class (1). The others are cases of the same
# rule it did not list: a docker shard retried on the slow class, a third fallback class with its own scale,
# a fallback class with no scale of its own, and docker and agent label naming one class.
SCALE_PARAMS = [
    {"AGENT_LABEL": "slow", "AGENT_WAIT_SCALE": "2.75", "DOCKER_AGENT_LABEL": "dk",
     "DOCKER_AGENT_WAIT_SCALE": "1", "FALLBACK_AGENT_LABEL": "dk"},
    {"AGENT_LABEL": "slow", "AGENT_WAIT_SCALE": "2.75", "DOCKER_AGENT_LABEL": "dk",
     "DOCKER_AGENT_WAIT_SCALE": "1", "FALLBACK_AGENT_LABEL": "slow"},
    {"AGENT_LABEL": "slow", "AGENT_WAIT_SCALE": "2.75", "DOCKER_AGENT_LABEL": "dk",
     "DOCKER_AGENT_WAIT_SCALE": "1.5", "FALLBACK_AGENT_LABEL": "spare", "FALLBACK_AGENT_WAIT_SCALE": "0.5"},
    {"AGENT_LABEL": "fast", "AGENT_WAIT_SCALE": "1", "DOCKER_AGENT_LABEL": "dk",
     "DOCKER_AGENT_WAIT_SCALE": "3", "FALLBACK_AGENT_LABEL": "spare"},
    {"AGENT_WAIT_SCALE": "2", "DOCKER_AGENT_WAIT_SCALE": "4", "FALLBACK_AGENT_LABEL": "ralphd-dedicated"},
    {},
]


def check_wait_scale_is_per_agent_class(jenkinsfile: Path) -> list[str]:
    """CI sets the tests' event-wait scale once per agent class, never as one pipeline-wide value:
    no `RALPHD_TEST_WAIT_SCALE` in `environment { }`, every try of every shard and lane stage exports the
    scale of the label that try's `node()` takes (a shard retried on FALLBACK_AGENT_LABEL included), the
    parameters exist with a fast-agent default of 1, and the lane script passes the variable into the container."""
    code = _code(jenkinsfile.read_text())
    problems = []
    env_block = re.search(r"\n  environment \{(.*?)\n  \}", code, re.S)
    if env_block and "RALPHD_TEST_WAIT_SCALE" in env_block.group(1):
        problems.append("RALPHD_TEST_WAIT_SCALE is one pipeline-wide value in environment { }")
    kinds = [("shardBranch", {"docker": False}), ("shardBranch", {"docker": True}),
             ("laneBranch", {"lane": {"l2": False, "image": "py"}}),
             ("laneBranch", {"lane": {"l2": False, "image": "browser"}}),
             ("laneBranch", {"lane": {"l2": True, "image": "docker-tier"}})]
    for method, kind in kinds:
        for params in SCALE_PARAMS:
            tries = stage_tries(jenkinsfile, method, params, **kind)
            if not tries:
                problems.append(f"{method} does not set RALPHD_TEST_WAIT_SCALE from stageWaitScale(<the label twoTries hands its body>)")
                break
            for n, (node_label, scale_label) in enumerate(tries, 1):
                got = wait_scale_for_label(jenkinsfile, scale_label, params)
                want = wait_scale_for_label(jenkinsfile, node_label, params)
                if node_label is None or got is None or got != want:
                    problems.append(f"{method} {dict(kind)} try {n} with {params}: node({node_label!r}) exports "
                                    f"scale {got!r}, the class's scale is {want!r}")
    for want in ("string(name: 'AGENT_WAIT_SCALE', defaultValue: '1'",
                 "string(name: 'DOCKER_AGENT_WAIT_SCALE', defaultValue: ''",
                 "string(name: 'FALLBACK_AGENT_WAIT_SCALE', defaultValue: ''"):
        if want not in code:
            problems.append(f"the Jenkinsfile lacks {want!r}")
    scale_method = _method(code, "waitScaleFor")
    if "if (docker && label == dockerAgentLabel())" not in scale_method:
        problems.append("waitScaleFor does not give the docker agent class its own scale")
    if "else if (fallback && fallbackLabel() && label == fallbackLabel())" not in scale_method:
        problems.append("waitScaleFor does not give the fallback agent class its own scale")
    if "(params.FALLBACK_AGENT_WAIT_SCALE ?: '').trim()" not in scale_method:
        problems.append("waitScaleFor does not read FALLBACK_AGENT_WAIT_SCALE")
    cases = [
        ({}, "x", "1"),
        ({"AGENT_WAIT_SCALE": "2.5"}, "ralphd-dedicated", "2.5"),
        ({"AGENT_WAIT_SCALE": "fast"}, "ralphd-dedicated", "1"),
        ({"AGENT_WAIT_SCALE": "0"}, "ralphd-dedicated", "1"),
        ({"AGENT_WAIT_SCALE": "-3"}, "ralphd-dedicated", "1"),
        ({"AGENT_WAIT_SCALE": "2", "DOCKER_AGENT_LABEL": "dk", "DOCKER_AGENT_WAIT_SCALE": "4"}, "dk", "4"),
        ({"AGENT_WAIT_SCALE": "2", "DOCKER_AGENT_LABEL": "dk", "DOCKER_AGENT_WAIT_SCALE": "4"}, "ralphd-dedicated", "2"),
        ({"AGENT_WAIT_SCALE": "2", "FALLBACK_AGENT_LABEL": "fb", "FALLBACK_AGENT_WAIT_SCALE": "3"}, "fb", "3"),
        ({"AGENT_WAIT_SCALE": "2", "FALLBACK_AGENT_LABEL": "fb"}, "fb", "2"),
        ({"AGENT_WAIT_SCALE": "2", "FALLBACK_AGENT_WAIT_SCALE": "3"}, "ralphd-dedicated", "2"),
        ({"AGENT_WAIT_SCALE": "2", "DOCKER_AGENT_LABEL": "dk", "DOCKER_AGENT_WAIT_SCALE": "4",
          "FALLBACK_AGENT_LABEL": "dk", "FALLBACK_AGENT_WAIT_SCALE": "3"}, "dk", "4"),
    ]
    for params, label, want in cases:
        got = wait_scale_for_label(jenkinsfile, label, params)
        if got != want:
            problems.append(f"waitScaleFor({label!r}) with {dict(params)} is {got!r}, not {want!r}")
    if "-e RALPHD_TEST_WAIT_SCALE" not in LANE_SCRIPT.read_text():
        problems.append("ci/jenkins-lane.sh does not pass RALPHD_TEST_WAIT_SCALE into the container")
    return problems


def _without_io_exclusion(code: str) -> str:
    """The code with the ``ioExclusion`` method cut out (its slot locks are checked by
    ``check_io_exclusion``)."""
    m = re.search(r"\ndef ioExclusion\(", code)
    if not m:
        return code
    body = _braces(code, m.start())
    end = code.index(body, m.start()) + len(body) + 1
    return code[:m.start()] + code[end:]


def check_locks(jenkinsfile: Path) -> list[str]:
    """No global lock, and a `lock(` only around the L2 stages (the docker shards, the lanes marked l2)
    and in the per-node IO exclusion."""
    code = _without_io_exclusion(_code(jenkinsfile.read_text()))
    problems = []
    if "ralphd-ci" in code:
        problems.append("the global lock('ralphd-ci') is back")
    if re.search(r"options \{[^}]*\block\(", code, re.S):
        problems.append("a lock in options { } serialises the whole pipeline")
    for m in re.finditer(r"\block\(", code):
        before = code[:m.start()].rstrip().splitlines()[-1].strip()
        if before not in ("if (needsL2Lock(shard)) {", "if (lane.l2) {"):
            problems.append(f"a lock outside the L2 stages (after {before!r})")
    if len(re.findall(r"\block\(", code)) != 2:
        problems.append("the L2 stages (docker shards and l2 lanes) do not both take the per-resource lock")
    if "'ralphd-l2-' + env.NODE_NAME" not in code:
        problems.append("the lock is not per resource (one per docker host)")
    return problems


L2_LOCK_RESOURCE = "'ralphd-l2-' + env.NODE_NAME"

IO_SLOT_PREFIX = "def slot = 'ralphd-io-' + env.NODE_NAME + '-'"
IO_HEAVY_LOCK = "lock(resource: slot + (((env.EXECUTOR_NUMBER ?: '0') as int) % IO_SLOTS)) {"
IO_LATENCY_LOCK = "lock(resource: slot + 0, extra: rest) {"
IO_ALL_SLOTS = "for (int i = 1; i < IO_SLOTS; i++) {\n      rest << [resource: slot + i]"
IO_WIRING = ("              def work = run\n              run = { ioExclusion(shard, work) }\n"
             "              if (needsL2Lock(shard)) {")
IO_LANE_WIRING = ("              def work = run\n              run = { ioExclusion(lane, work) }\n"
                  "              if (lane.l2) {")
IO_GATE_DOCKER = "io: f[3] == 'true' ? 'heavy-io' : 'busy'"
IO_ONE_SLOT = "if (shard.io == 'heavy-io' || (shard.io == 'busy' && onGateWorker())) {"
IO_ON_WORKER = "return workers ? labelMatches(workers, (env.NODE_LABELS ?: '').trim().split(/\\s+/) as List) : false"


def check_io_exclusion(jenkinsfile: Path) -> list[str]:
    """On any node a latency-sensitive extended shard never runs beside a heavy-io one, and heavy-io
    shards still share a node: the slots are named per node (never per build), a heavy-io shard holds
    the one slot its executor names, a latency-sensitive shard holds every slot at once, every shard
    stage goes through the exclusion, and the plan's io class reaches the shard map."""
    code = _code(jenkinsfile.read_text())
    body = _method(code, "ioExclusion")
    if not body:
        return ["no ioExclusion method in the Jenkinsfile"]
    problems = []
    if IO_SLOT_PREFIX not in body:
        problems.append("the IO slots are not named per node ('ralphd-io-' + env.NODE_NAME + '-')")
    heavy = re.search(re.escape(IO_ONE_SLOT) + r"(.*?)\n  \}", body, re.S)
    latency = re.search(r"else if \(shard\.io == 'latency-sensitive'\) \{(.*?)\n  \}", body, re.S)
    if not heavy or IO_HEAVY_LOCK not in heavy.group(1) or "extra:" in heavy.group(1):
        problems.append("a heavy-io shard does not hold exactly the one slot its executor names")
    if not latency or IO_LATENCY_LOCK not in latency.group(1) or IO_ALL_SLOTS not in latency.group(1):
        problems.append("a latency-sensitive shard does not hold every slot of its node at once")
    if len(re.findall(r"\block\(", body)) != 2:
        problems.append("the IO exclusion takes other locks than the heavy-io slot and the latency-sensitive set")
    if not re.search(r"@Field def IO_SLOTS = (\d+)\n", code) or int(re.search(r"@Field def IO_SLOTS = (\d+)", code).group(1)) < 8:
        problems.append("IO_SLOTS is missing or fewer than 8 (heavy-io shards past it would share a slot)")
    if IO_WIRING not in _method(code, "shardBranch"):
        problems.append("the shard stage does not run through ioExclusion inside the L2 lock")
    if "io: f[13]" not in code or "f.size() < 15" not in code:
        problems.append("the extended plan's io class (field 14) does not reach the shard map")
    if IO_LANE_WIRING not in _method(code, "laneBranch"):
        problems.append("a lane stage does not run through ioExclusion inside the L2 lock")
    if IO_GATE_DOCKER not in code:
        problems.append("a docker gate shard is not heavy-io, or a unit or component shard not busy")
    if IO_ONE_SLOT not in body:
        problems.append("a busy stage does not hold one slot like a heavy-io one on a gate worker")
    if IO_ON_WORKER not in _method(code, "onGateWorker"):
        problems.append("onGateWorker() does not match GATE_WORKER_LABEL against the node's labels")
    for name in ("labelMatches", "labelOr", "labelAnd", "labelNot"):
        if "@NonCPS\ndef " + name + "(" not in code:
            problems.append(f"the label evaluator {name} is missing or not @NonCPS")
    if "return (v == null || pos[0] != toks.size()) ? true : v" not in _method(code, "labelMatches"):
        problems.append("an expression the evaluator cannot read does not count as a match (fail toward the slot)")
    lanes = {m.group(1): m.group(2) for m in re.finditer(r"id: '([a-z0-9-]+)'[^\]]*\bio: '([a-z-]*)'", code)}
    if lanes.get("browser-gate") != "latency-sensitive":
        problems.append("the Browser gate lane is not latency-sensitive")
    if lanes.get("lint") != "busy":
        problems.append("the Lint lane is not busy")
    return problems


# Each shard and lane try logs the scale it exports, so a site default is verifiable off the console.
WAIT_SCALE_ECHO = 'echo "ralphd: wait scale ${env.RALPHD_TEST_WAIT_SCALE} on ${env.NODE_NAME} (label ${nodeLabel})"'


def check_gate_workers(jenkinsfile: Path) -> list[str]:
    """GATE_WORKER_LABEL widens only the gate's stages: a gate shard and a lane ask for
    `(own label) || (gate workers)`, an extended shard placed on the gate's class keeps the gate's own label,
    Prepare, the image node and the controller never take the workers, and Prepare visits the workers (and
    each architecture they span) so every architecture a gate label spans has a wheelhouse."""
    code = _code(jenkinsfile.read_text())
    problems = []
    if "(params.GATE_WORKER_LABEL ?: env.RALPHD_CI_GATE_WORKER_LABEL ?: '').trim()" not in _method(code, "gateWorkerLabel"):
        problems.append("gateWorkerLabel() does not resolve the parameter, then the site's RALPHD_CI_GATE_WORKER_LABEL")
    if "return workers ? '(' + own + ') || (' + workers + ')' : own" not in _method(code, "gateLabel"):
        problems.append("gateLabel(own) is not (own) || (gate workers), or own when none is set")
    shard = _method(code, "shardLabel")
    if "return (shard.ext || shard.docker) ? own : gateLabel(own)" not in shard:
        problems.append("a unit or component shard does not take the gate workers, or a docker gate shard or "
                        "gate-placed extended shard does")
    lane = _method(code, "laneLabel")
    if lane.count("gateLabel(") != 1 or "return lane.image == 'py' ? gateLabel(agentLabel()) : agentLabel()" not in lane or \
            "return imageAgentLabel()" not in lane:
        problems.append("Lint does not take the gate workers, or Browser gate, an L2 lane or one queued on the "
                        "image node does")
    for name in ("agentLabel", "dockerAgentLabel", "imageAgentLabel", "onImageAgent", "prepareImages",
                 "extendedLabel"):
        if "gateLabel(" in _method(code, name) or "gateWorkerLabel(" in _method(code, name):
            problems.append(f"{name} takes the gate workers")
    labels = _method(code, "stageLabels")
    if "labels << gateWorkerLabel()" not in labels or \
            "labels << '(' + gateWorkerLabel() + ') && ' + workerArches[i]" not in labels:
        problems.append("Prepare does not visit the gate workers and each architecture they span")
    wait = _method(code, "stageWaitScale")
    for want in ("if (workers && onGateWorker()) {",
                 "(params.GATE_WORKER_WAIT_SCALE ?: env.RALPHD_CI_GATE_WORKER_WAIT_SCALE ?: '').trim()",
                 ": waitScaleFor(extendedLabel())", "return waitScaleFor(label)"):
        if want not in wait:
            problems.append(f"stageWaitScale lacks {want!r}: any stage on a worker (gate or extended) must run at "
                            "the workers' scale")
    if code.count("'RALPHD_TEST_WAIT_SCALE=' + stageWaitScale(nodeLabel)") != 2:
        problems.append("the shard and lane stages do not export stageWaitScale(nodeLabel)")
    if code.count(WAIT_SCALE_ECHO) != 2:
        problems.append("the shard and lane stages do not echo their effective wait scale")
    for want in ("string(name: 'GATE_WORKER_LABEL', defaultValue: ''", "string(name: 'GATE_WORKER_ARCHES', defaultValue: ''",
                 "string(name: 'GATE_WORKER_WAIT_SCALE', defaultValue: ''"):
        if want not in code:
            problems.append(f"the Jenkinsfile lacks {want!r}")
    return problems


def _call_args(code: str, start: int) -> str:
    """The text between the parentheses of the call whose `(` is at ``start``, balanced."""
    depth = 0
    for i in range(start, len(code)):
        if code[i] == "(":
            depth += 1
        elif code[i] == ")":
            depth -= 1
            if depth == 0:
                return code[start + 1:i]
    return code[start + 1:]


def check_shard_closure_locks(jenkinsfile: Path) -> list[str]:
    """Inside the shard closure (``def shardBranch``) the only `lock(` is the L2 lock named per
    node: its resource is exactly ``'ralphd-l2-' + env.NODE_NAME``, so shards on different nodes
    never wait on one another and nothing is build-wide or constant."""
    code = _code(jenkinsfile.read_text())
    start = code.find("def shardBranch(")
    if start < 0:
        return ["no shardBranch closure in the Jenkinsfile"]
    body = _braces(code, start)
    problems = []
    words = list(re.finditer(r"\block\b", body))
    calls = list(re.finditer(r"\block\s*\(", body))
    if len(words) != len(calls):
        problems.append("a `lock` in a shard closure that is not a plain `lock(...)` call")
    for m in calls:
        args = " ".join(_call_args(body, m.end() - 1).split())
        named = re.fullmatch(r"resource:\s*(.*)", args)
        resource = named.group(1).strip() if named else args
        if resource != L2_LOCK_RESOURCE:
            problems.append(f"a lock in a shard closure whose resource is {resource!r}, not {L2_LOCK_RESOURCE}")
    if len(calls) != 1:
        problems.append(f"{len(calls)} lock calls in the shard closure, the one L2 lock is allowed")
    return problems


def _groovy_single_quoted(text: str) -> str:
    """The value of a Groovy single-quoted string literal's body (``\\`` and the escaped quotes)."""
    return re.sub(r"\\(.)", r"\1", text)


def other_agent_label(jenkinsfile: Path, label: str, excluded: str | list[str]) -> str | None:
    """What `otherAgentLabel(label, nodes)` returns for the excluded node names (one name or a list), evaluated
    from the Jenkinsfile's own text: its shape is read exactly (the label kept bare when it is one plain name,
    parenthesised otherwise, then ` && !` and the node's quoted atom for each node; the plain label when no node
    is excluded) and quotedLabelAtom's `"` + name with each `.replace(a, b)` applied in order + `"`. None for
    a shape this reader does not know."""
    code = _code(jenkinsfile.read_text())
    other = " ".join(_method(code, "otherAgentLabel").split())
    m = re.fullmatch(r"def expr = label ==~ /\[A-Za-z0-9_\.-\]\+/ \? label : '\(' \+ label \+ '\)' "
                     r"for \(int i = 0; i < nodes\.size\(\); i\+\+\) \{ "
                     r"expr \+= '((?:[^'\\]|\\.)*)' \+ quotedLabelAtom\(nodes\[i\]\) \} "
                     r"return nodes \? expr : label", other)
    atom = " ".join(_method(code, "quotedLabelAtom").split())
    q = re.fullmatch(r"return '((?:[^'\\]|\\.)*)' \+ name"
                     r"((?:\.replace\('(?:[^'\\]|\\.)*', '(?:[^'\\]|\\.)*'\))*)"
                     r" \+ '((?:[^'\\]|\\.)*)'", atom)
    if not m or not q:
        return None
    nodes = [excluded] if isinstance(excluded, str) else list(excluded)
    nodes = [n for n in nodes if n]
    if not nodes:
        return label
    expr = label if re.fullmatch(r"[A-Za-z0-9_.-]+", label) else "(" + label + ")"
    for node in nodes:
        quoted = node
        for old, new in re.findall(r"\.replace\('((?:[^'\\]|\\.)*)', '((?:[^'\\]|\\.)*)'\)", q.group(2)):
            quoted = quoted.replace(_groovy_single_quoted(old), _groovy_single_quoted(new))
        quoted = _groovy_single_quoted(q.group(1)) + quoted + _groovy_single_quoted(q.group(3))
        expr += _groovy_single_quoted(m.group(1)) + quoted
    return expr


def check_one_retry_on_another_agent(jenkinsfile: Path) -> list[str]:
    """Every node block of the build (each shard, each lane, Prepare's own node, each image step's node, each
    visit to another label's wheelhouse) runs through twoTries, which wraps it in the build's one retry. A failed
    try is classified on its node (classifiedTry, ci/failure_class.py); only an infrastructure failure runs the
    block once more, on `<label> && !"<failed node>"` (and the nodes the build excluded), so on another agent,
    and a test failure is the block's failure as it stands. Every failed try is recorded with its class and reason (failedTries). The second try's
    wait is bounded and falls back to the plain label once before it fails naming the stage; a first try that
    never got a node is not retried. Both tries ask through onAgent, the one node request. A pass on the second try is recorded (retriedStages) and the body is handed
    the try's label class, never the exclusion. Nothing else retries."""
    code = _code(jenkinsfile.read_text())
    problems = []
    retries = re.findall(r"\bretry\([^)]*\)", code)
    if retries != [RETRY]:
        problems.append(f"the build retries through {retries}, not twoTries' one {RETRY}")
    two = _method(code, "twoTries")
    if RETRY not in two:
        problems.append(f"twoTries lacks {RETRY}")
    else:
        inside = _braces(two, two.index(RETRY))
        one = inside.find("if (attempt == 1)")
        first = _braces(inside, one) if one >= 0 else ""
        rest = inside[inside.index(first, one) + len(first) + 1:] if one >= 0 else ""
        second = _braces(rest, 0) if rest.lstrip().startswith("else {") else ""
        if "def label = o.label.call(attempt)" not in inside or "attempt++" not in inside \
                or not 0 <= two.find("def attempt = 0") < two.find(RETRY):
            problems.append("twoTries does not ask its label closure for each try's label, counted outside the retry")
        if "def tried = { String l -> classifiedTry(o, l, body, failure) }" not in two:
            problems.append("twoTries does not run its body through classifiedTry, which classes a failed try on its node")
        if "onAgent(o, label, '', firstTryBound(o), held, tried)" not in first:
            problems.append("twoTries' first try does not run the body on a node of its label (onAgent), noting that node")
        if not re.search(r"catch \(err\) \{\s*failedNode = held\.node[^}]*recordFailedTry\(o, 1, failedNode, failure, firstError\)[^}]*throw err\s*\}", first):
            problems.append("twoTries' first try does not record its class and hand its failure on to the retry")
        if not re.search(r"if \(!failedNode\) \{\s*error\(", second):
            problems.append("twoTries retries a first try that never got a node (a label nothing schedules)")
        condition = "if (firstTry.cls != 'infrastructure') {"
        on_other = "passedOn = onAgent(o, label, failedNode, RETRY_AGENT_MINUTES + o.minutes, held, tried)"
        record = "retriedStages << [stage: o.name, failed: failedNode, node: passedOn, error: firstError]"
        if condition not in second or not re.search(
                re.escape(condition) + r"[^}]*throw firstFailure\s*\}", second):
            problems.append("twoTries runs a first try that was not an infrastructure failure again "
                            "(it must throw the first failure unless firstTry.cls is infrastructure)")
        if not 0 <= second.find(condition) < second.find(on_other) < second.find(record):
            problems.append("twoTries' second try does not check the class, run on another agent and then record "
                            "the pass as retried, in that order")
        if "recordFailedTry(o, 2, held.node," not in second or "firstTry.retry = passedOn" not in second:
            problems.append("twoTries does not record a failed second try with the node it was placed on, or the "
                            "node a retried try passed on")
    classified = _method(code, "classifiedTry")
    if not re.search(r"try \{\s*body\(label\)\s*\} catch \(err\) \{.*classifyFailure\(o, err, bound\).*"
                     r"failure\.cls = found\.cls\s*failure\.reason = found\.reason\s*throw err", classified, re.S):
        problems.append("classifiedTry does not class a failed try on its node and hand the failure on unchanged")
    classify = _method(code, "classifyFailure")
    for want in ("ci/failure_class.py", "--junit", "--log", "--error-file", "--status", "--bound",
                 "cls == 'infrastructure' || cls == 'test'"):
        if want not in classify:
            problems.append(f"classifyFailure lacks {want!r}")
    if "'classifier-unavailable" not in classify:
        problems.append("classifyFailure does not class a node that cannot run the classifier")
    recorded = _method(code, "recordFailedTry")
    if "failedTries << entry" not in recorded or "cls: failure.cls, reason: failure.reason" not in recorded:
        problems.append("recordFailedTry does not put a failed try's class and reason on the record")
    if "@Field def failedTries = []" not in code:
        problems.append("the build keeps no list of failed tries")
    other = _method(code, "onAgent")
    if "def asks = nodeAsks(label, failedNode)" not in other:
        problems.append("onAgent does not ask for the labels of nodeAsks")
    asks = _method(code, "nodeAsks")
    for want in ("def nodes = excludedNodeNames()", "def asks = [otherAgentLabel(label, nodes)]", "asks << label"):
        if want not in asks:
            problems.append(f"nodeAsks lacks {want!r}")
    if "timeout(time: minutes, unit: 'MINUTES')" not in _method(code, "timeoutMinutes"):
        problems.append("timeoutMinutes does not bound its body")
    if " ".join(_method(code, "firstTryBound").split()) != "return o.boundFirst ? o.minutes : 0":
        problems.append("firstTryBound does not bound a boundFirst try by its own minutes, and only that try")
    if not re.search(r"timeoutMinutes\(bound\) \{\s*placedWithin\(place, placing\) \{\s*node\(asks\[i\], \{\s*"
                     r"placedOn = placedNode\(placing\)\s*held\.node = placedOn\s*\}\) \{\s*body\(label\)", other):
        problems.append("the second try's wait for another agent is not bounded, or its body is not given the "
                        "try's label class")
    if not re.search(r"if \(bound <= 0 \|\| placedOn \|\| System\.currentTimeMillis\(\) - started < bound \* 60000L[^)]*\) \{\s*throw err", other):
        problems.append("the second try moves on to the plain label after a failure on a node (or an abort), "
                        "not only when no node was placed in time")
    if not re.search(r"\n\s*error\(o\.name \+", other) or other.rstrip().endswith("return placedOn"):
        problems.append("a second try that finds no node does not fail naming its stage")
    bound = re.search(r"@Field def RETRY_AGENT_MINUTES = (\d+)\n", code)
    if not bound or not 0 < int(bound.group(1)) <= 30:
        problems.append("RETRY_AGENT_MINUTES is not a bound of 30 minutes or less")
    if "@Field def retriedStages = []" not in code:
        problems.append("the build keeps no list of retried stages")
    cases = [("ralphd-dedicated", "agent-1", 'ralphd-dedicated && !"agent-1"'),
             ("L", ["n1", "n2"], 'L && !"n1" && !"n2"'),
             ("a || b", "agent 2", '(a || b) && !"agent 2"'),
             ("a || b", ["n1", "n2"], '(a || b) && !"n1" && !"n2"'),
             ("x", 'odd"name\\', 'x && !"odd\\"name\\\\"'),
             ("x", "", "x"), ("a || b", [], "a || b")]
    for label, failed, want in cases:
        got = other_agent_label(jenkinsfile, label, failed)
        if got != want:
            problems.append(f"otherAgentLabel({label!r}, {failed!r}) is {got!r}, not {want!r}")
    # Every node block runs through twoTries, which alone holds a node block, and it wraps that block alone.
    for name, want in TWO_TRIES_SITES.items():
        body = _stage_body(code, name) if name == "Prepare" else _method(code, name)
        call = _two_tries(body)
        if not call:
            problems.append(f"{name} does not run its node block through one twoTries call")
            continue
        if call["label"] != want:
            problems.append(f"{name}'s tries ask for {call['label']!r}, not {want!r}")
        if re.search(r"\bnode\(|\btwoTries\(", call["body"]):
            problems.append(f"{name} takes a node inside its twoTries body")
        minutes = re.search(r"\bminutes: ([\w.()]+)", call["args"])
        if not minutes or f"timeout(time: {minutes.group(1)}, unit: 'MINUTES')" not in call["body"]:
            problems.append(f"{name}'s body is not bounded by the minutes twoTries is told (the retry's bound)")
        if name in ("shardBranch", "laneBranch"):
            # The stage opens before twoTries asks for a node, so parallel branches declare their stages
            # in the map's order (a stage view's), and a retry runs inside the same stage.
            stage = "stage(shard.id)" if name == "shardBranch" else "stage(lane.name)"
            if call["before"].split() != ["return", "{", stage, "{", "catchError(buildResult:", "'FAILURE',",
                                          "stageResult:", "'FAILURE')", "{"] \
                    or set(call["after"].split()) - {"}"}:
                problems.append(f"{name}: twoTries does not wrap the node block alone inside its catchError, "
                                "inside its stage (the branch's first step)")
        if name == "onImageAgent" and (call["before"].strip() or call["after"].strip()):
            problems.append("onImageAgent: twoTries does not wrap the node block alone")
    if "boundFirst: true" not in (_two_tries(_method(code, "prepareOtherWheelhouses")) or {}).get("args", ""):
        problems.append("a visit to another label's wheelhouse waits for its first node without a bound")
    nodes = len(re.findall(r"\bnode\(", code))
    if nodes != len(re.findall(r"\bnode\(", two + other)) + 2:
        problems.append("a node block outside twoTries (only the controller's two post blocks may hold one)")
    prepare = _stage_body(code, "Prepare")
    if ("planShards = gate" not in prepare or "allExtendedShards = full" not in prepare
            or re.search(r"\b(?:planShards|extendedShards|allExtendedShards) <<", prepare)):
        problems.append("Prepare's retried node does not set the plans whole from its own lists (a retry would double every shard)")
    stash = _method(code, "stashLane")
    if "if (!stashNames.contains(name))" not in stash:
        problems.append("a retried stage stashes its name twice (stashNames lists it once, the second try's stash wins)")
    if ".clear()" in code:
        problems.append("Collection.clear() is not on the Jenkins sandbox whitelist (the build fails at Prepare); assign a new list")
    if "--reruns" in code or "flaky_infra" in code:
        problems.append("a test rerun is back in the Jenkinsfile")
    return problems


def check_retried_stages_are_reported(jenkinsfile: Path, report_sh: Path) -> list[str]:
    """Every failed try stays visible without failing the build for it: the controller writes failedTries to
    retried.tsv (stage, failed node, retry node, error, class, reason, try, `excluded`), adds the stages that passed only on
    their second try to the build page and the build description, and ci/jenkins-report.sh puts the lines in the CI
    summary as a count of the retried and a table with each try's class and reason."""
    code = _code(jenkinsfile.read_text())
    problems = []
    post = _braces(code, code.index("\n  post {"))
    always = _braces(post, post.index("always {"))
    if "writeFile file: 'retried.tsv'" not in always:
        problems.append("the controller does not write the retried stages to retried.tsv")
    elif always.find("writeFile file: 'retried.tsv'") > always.find("ci/jenkins-report.sh"):
        problems.append("retried.tsv is written after the CI summary is built")
    if ("retried << r.stage + '\\t' + r.node + '\\t' + r.retry + '\\t' + r.error.replace('\\t', ' ') + '\\t' + r.cls +"
            not in always or "'\\t' + r.reason.replace('\\t', ' ') + '\\t' + r.attempt + '\\t' + (r.excluded ? 'excluded' : '')"
            not in always):
        problems.append("a retried.tsv line is not stage, failed node, retry node, error, class, reason, try, "
                        "excluded")
    if "for (int i = 0; i < failedTries.size(); i++)" not in always:
        problems.append("retried.tsv does not list every failed try")
    if "if (retriedStages) {" not in always or "addSummary(" not in _braces(always, always.index("if (retriedStages) {")):
        problems.append("the build page does not list the retried stages")
    if "currentBuild.description" not in always.split("if (retriedStages) {", 1)[-1]:
        problems.append("the build description does not name the retried stages")
    if re.search(r"if \(retriedStages\)[^}]*(?:currentBuild\.result|error\(|unstable\()", always, re.S):
        problems.append("a retried stage changes the build result")
    script = report_sh.read_text()
    for want in ("ci-summary/retried.tsv", 'tile retried "$retried"', "<h2>Retried stages</h2>"):
        if want not in script:
            problems.append(f"ci/jenkins-report.sh lacks {want!r}")
    return problems


def _failure_class():
    spec = importlib.util.spec_from_file_location("failure_class_for_exclusion", REPO / "ci" / "failure_class.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def node_fault_reason(jenkinsfile: Path, reason: str) -> bool | None:
    """What `nodeFaultReason(reason)` returns, evaluated from the Jenkinsfile's own text: its one return, a
    chain of `reason.startsWith('<prefix>')` joined by `||`. None for a shape this reader does not know."""
    body = " ".join(_method(_code(jenkinsfile.read_text()), "nodeFaultReason").split())
    if not re.fullmatch(r"return reason\.startsWith\('[^']*'\)(?: \|\| reason\.startsWith\('[^']*'\))*", body):
        return None
    return any(reason.startswith(prefix) for prefix in re.findall(r"startsWith\('([^']*)'\)", body))


def retry_agent_minutes(jenkinsfile: Path) -> int | None:
    """RETRY_AGENT_MINUTES as the Jenkinsfile sets it, None without the one `@Field` line."""
    m = re.search(r"@Field def RETRY_AGENT_MINUTES = (\d+)\n", _code(jenkinsfile.read_text()))
    return int(m.group(1)) if m else None


def placement_bounds(jenkinsfile: Path, asks: int, failed: str = "") -> list[int] | None:
    """The minutes each of a request's `asks` labels (nodeAsks) waits to be placed before onAgent moves on to
    the next, 0 for as long as the queue does: `placementBound(failedNode, i, asks)` evaluated from the
    Jenkinsfile's own text, its one return read exactly. None for a shape this reader does not know."""
    body = " ".join(_method(_code(jenkinsfile.read_text()), "placementBound").split())
    m = re.fullmatch(r"return (failedNode \|\| )?i < asks\.size\(\) - 1 \? RETRY_AGENT_MINUTES : 0", body)
    minutes = retry_agent_minutes(jenkinsfile)
    if not m or minutes is None:
        return None
    return [minutes if (m.group(1) and failed) or i < asks - 1 else 0 for i in range(asks)]


def check_a_request_is_placed_within_the_retry_minutes(code: str) -> list[str]:
    """Each ask of a try's node request is placed within its placement bound (placementBound) or withdrawn, and
    only then does onAgent ask for the next label: placedWithin bounds the placement alone (a watch beside the
    request, failFast, ending once a node is placed), never the body's run, and a node placed after the watch
    gave up is left at once (placedNode)."""
    problems = []
    other = _method(code, "onAgent")
    if "def place = placementBound(failedNode, i, asks)" not in other or "def placing = [node: '', late: false]" not in other:
        problems.append("onAgent does not bound each ask's placement by placementBound")
    if not re.search(r"catch \(err\) \{\s*if \(placing\.late\) \{\s*echo [^\n]*\n\s*\} else if \(bound <= 0", other):
        problems.append("onAgent does not move on to the next label when an ask was not placed within its bound")
    within = _method(code, "placedWithin")
    flat = " ".join(within.split())
    for want, why in (
            ("if (minutes <= 0) { ask() return }", "an unbounded ask is not the request as it is"),
            ("def deadline = System.currentTimeMillis() + minutes * 60000L", "the watch has no deadline of `minutes`"),
            ("parallel(failFast: true, request: { ask() }, placement: {", "the watch does not withdraw the request"),
            ("waitUntil(initialRecurrencePeriod: 15000, quiet: true) { placing.node || System.currentTimeMillis() >= deadline }",
             "the watch does not end once a node is placed or the deadline passed"),
            ("if (!placing.node) { placing.late = true error(", "the watch does not fail an ask no node was placed for")):
        if want not in flat:
            problems.append(f"placedWithin: {why} (lacks {want!r})")
    if "timeout(" in within or "timeoutMinutes(" in within:
        problems.append("placedWithin bounds the body's run, not the placement alone")
    placed = " ".join(_method(code, "placedNode").split())
    if not re.fullmatch(r"if \(placing\.late\) \{ error\([^)]*\) \} placing\.node = env\.NODE_NAME return placing\.node", placed):
        problems.append("placedNode does not leave a node placed after its placement bound ran out")
    return problems


def check_a_try_notes_its_node_before_the_login(jenkinsfile: Path) -> list[str]:
    """A try notes the node it was placed on (the placement watch's placing.node and the try's held.node) before
    anything else runs on that node: authNode runs its placed hook first, then the Docker Hub login around the
    body, and onAgent notes the node in that hook, not in the body. Read on the pipeline as it is (the login
    wrapper kept), since a note made inside the login is exactly what the normalised reading hides: a login that
    ran past the placement bound would withdraw a node already placed, and an agent lost during the login would
    leave the failed try with no node to exclude."""
    text = "\n".join(l for l in jenkinsfile.read_text().splitlines() if not l.strip().startswith("//"))
    problems = []
    if "\ndef authNode(" not in text:
        return ["the pipeline has no authNode, which notes a try's node before its Docker Hub login"]
    auth = " ".join(_method(text, "authNode").split())
    if auth != "node(label) { try { placed() withDockerAuth(body) } finally { cleanJobWorkspace() } }":
        problems.append(f"authNode does not run its placed hook on the node before the Docker Hub login: {auth!r}")
    other = " ".join(_method(text, "onAgent").split())
    if "authNode(asks[i], { placedOn = placedNode(placing) held.node = placedOn }) { body(label) }" not in other:
        problems.append("onAgent does not note the node it was placed on in authNode's placed hook, before the "
                        "Docker Hub login (a long login withdraws a placed node; a lost agent there names none)")
    return problems


def check_excluded_nodes_stay_out_of_the_build(jenkinsfile: Path, report_sh: Path) -> list[str]:
    """A node that fails ci/node-health or loses its agent joins the build's exclusion list (excludeNode, from
    recordFailedTry, on the reasons ci/failure_class.py gives those two failures), and every node request of a
    twoTries block (the first try's and the second's, onAgent) asks for the label without the excluded nodes
    first, then for the plain label (nodeAsks), once no node was placed within RETRY_AGENT_MINUTES
    (placementBound, placedWithin). A second try that fails on its node names that node too. The retried.tsv
    line, the CI summary and the build page name each excluded node and its reason."""
    code = _code(jenkinsfile.read_text())
    problems = []
    if "@Field def excludedNodes = []" not in code:
        problems.append("the build keeps no list of excluded nodes")
    exclude = " ".join(_method(code, "excludeNode").split())
    if not re.search(r"if \(!node \|\| !nodeFaultReason\(reason\)\) \{ return false \}", exclude) \
            or "excludedNodes << [node: node, stage: stage, reason: reason]" not in exclude \
            or "if (!excludedNodeNames().contains(node))" not in exclude:
        problems.append("excludeNode does not add a node that failed once, and only a node named by the reason")
    recorded = _method(code, "recordFailedTry")
    call = "entry.excluded = excludeNode(entry.node, o.name, failure.reason)"
    if call not in recorded or not recorded.index(call) < recorded.index("failedTries << entry"):
        problems.append("recordFailedTry does not put the node of a failed try on the exclusion list")
    names = " ".join(_method(code, "excludedNodeNames").split())
    if "names << excludedNodes[i].node" not in names:
        problems.append("excludedNodeNames does not list the excluded nodes")
    # What the Jenkinsfile treats as a node's fault, against what the classifier says for the two failures.
    fc = _failure_class()
    none = fc.read_junit([])
    health = fc.classify(status=75, junit=none, log="node-health: FAIL disk: full", error="script returned exit code 75")[1]
    lost = fc.classify(status=None, junit=none, log="", error="hudson.remoting.ChannelClosedException: Channel was closed")[1]
    outside = "agent-lost: the try failed outside its body, on its node or asking for one"
    unrunnable = "classifier-unavailable: the node could not run it (boom)"
    for what, reason, want in (("a failed health check", health, True), ("a lost agent", lost, True),
                               ("a try that failed outside its body", outside, True),
                               ("a node that could not run the classifier", unrunnable, True),
                               ("a classifier that printed no class", "classifier-unavailable: it printed no class ()", False),
                               ("a test failure", "test-failure: 1 test failed", False)):
        got = node_fault_reason(jenkinsfile, reason)
        if got is not want:
            problems.append(f"nodeFaultReason({what}: {reason!r}) is {got!r}, not {want!r}")
    if "'classifier-unavailable: the node could not run it (" not in _method(code, "classifyFailure"):
        problems.append("classifyFailure no longer words a node that cannot run the classifier as nodeFaultReason reads it")
    if not health.startswith("health-check-failed:") or not lost.startswith("agent-lost:"):
        problems.append(f"ci/failure_class.py words the two node faults as {health!r} and {lost!r}")
    # The first try's request carries the exclusions as the second's does: both go through onAgent.
    two = _method(code, "twoTries")
    if two.count("onAgent(") != 2:
        problems.append("a try of twoTries asks for its node outside onAgent, which carries the exclusions")
    for label, excluded, failed, want in (("L", ["n1", "n2"], "", ['L && !"n1" && !"n2"', "L"]),
                                          ("L", ["n1"], "n2", ['L && !"n1" && !"n2"', "L"]), ("L", [], "", ["L"])):
        got = node_asks(jenkinsfile, label, excluded, failed)
        if got != want:
            problems.append(f"nodeAsks({label!r}) with {excluded} excluded and {failed!r} failed asks for {got!r}, "
                            f"not {want!r} (the labels without the excluded nodes, then the plain label)")
    if "def nodes = excludedNodeNames()" not in _method(code, "nodeAsks"):
        problems.append("nodeAsks does not take the build's excluded nodes")
    minutes = retry_agent_minutes(jenkinsfile)
    for asks, failed, want in ((2, "", [minutes, 0]), (2, "n2", [minutes, minutes]), (1, "", [0]), (1, "n2", [minutes])):
        got = placement_bounds(jenkinsfile, asks, failed)
        if got != want:
            problems.append(f"placementBound with {asks} asks and {failed!r} failed gives {got!r} minutes, not {want!r} "
                            "(RETRY_AGENT_MINUTES for each ask before the plain label and each of a second try's)")
    problems += check_a_request_is_placed_within_the_retry_minutes(code)
    problems += check_a_try_notes_its_node_before_the_login(jenkinsfile)
    if "recordFailedTry(o, 2, held.node, failure," not in two:
        problems.append("a second try that fails on its node does not name it, so a lost agent there is not excluded")
    post = _braces(code, code.index("\n  post {"))
    always = _braces(post, post.index("always {"))
    if "if (excludedNodes) {" not in always or "Excluded from the rest of the build: " not in always \
            or "addSummary(" not in _braces(always, always.index("if (excludedNodes) {")):
        problems.append("the build page does not name the excluded nodes and why")
    script = report_sh.read_text()
    for want in ("<th>Excluded</th>", "$8 == \"excluded\"", "Excluded from the rest of the build"):
        if want not in script:
            problems.append(f"ci/jenkins-report.sh lacks {want!r}")
    return problems


def check_node_blocks_clean_their_workspace(jenkinsfile: Path) -> list[str]:
    """Every node block removes its job workspace when it ends: authNode runs its body and then, in `finally`,
    cleanJobWorkspace, which hands the workspace back (ci/jenkins-reap.sh with no container labels, so it reaps
    no container) and deletes it and its @tmp, never failing the build and never touching the per-agent caches
    beside it. The two declarative stage agents clean in their post cleanup; the Telegram message goes first in
    the build's own post cleanup, so the controller's workspace is the last removed."""
    text = "\n".join(l for l in jenkinsfile.read_text().splitlines() if not l.strip().startswith("//"))
    problems = []
    auth = " ".join(_method(text, "authNode").split())
    if auth != "node(label) { try { placed() withDockerAuth(body) } finally { cleanJobWorkspace() } }":
        problems.append(f"authNode does not clean the workspace in finally after its body: {auth!r}")
    clean = _method(text, "cleanJobWorkspace")
    for want in ("withEnv(['BUILD_TAG=', 'RALPHD_RUN_ID='])", "ci/jenkins-reap.sh", "deleteDir()",
                 "dir(pwd(tmp: true))", "catch (err)", "throw err", "echo 'workspace cleanup on '"):
        if want not in clean:
            problems.append(f"cleanJobWorkspace lacks {want!r}")
    if re.search(r"\berror\b|currentBuild\.result", clean):
        problems.append("a cleanup that cannot finish fails the build")
    if clean.find("ci/jenkins-reap.sh") > clean.find("deleteDir()"):
        problems.append("cleanJobWorkspace deletes before handing the workspace back from root-owned files")
    if re.search(r"cleanWs|\.ralphd-wheelhouse|\.ralphd-allure|docker (?:volume|system|image) (?:rm|prune)|rm -rf", clean):
        problems.append("cleanJobWorkspace reaches past the job workspace (a per-agent cache or docker state)")
    if re.search(r"\bnode\(", re.sub(r"\ndef authNode\(.*?\n\}\n", "\n", text, flags=re.S)):
        problems.append("a node block that is not authNode (its workspace would stay)")
    for stage in ("Arm64 image", "Risky paths"):
        body = _stage_body(text, stage)
        if not re.search(r"post \{\s*cleanup \{\s*script \{\s*cleanJobWorkspace\(\)", body):
            problems.append(f"the {stage} stage agent keeps its workspace (no cleanJobWorkspace in its post cleanup)")
    post = _braces(text, text.index("\n  post {"))
    cleanup = _braces(post, post.index("cleanup {"))
    if not re.search(r"authNode\(agentLabel\(\), \{\}\) \{", cleanup) or "notifyTelegram(" not in cleanup \
            or "deleteDir" in cleanup or "cleanJobWorkspace" in cleanup:
        problems.append("the build's post cleanup does not send Telegram on a node whose workspace authNode "
                        "removes after it")
    if "ALLURE_TOOL_CACHE=' + agentCacheDir('.ralphd-allure-tool-cache')" not in post:
        problems.append("the Allure CLI cache is kept inside the job workspace, removed each build")
    return problems


def shard_attempt_label(jenkinsfile: Path, attempt: int, fallback: str, own: str = "own-label") -> str | None:
    """What `shardAttemptLabel(shard, attempt)` returns when FALLBACK_AGENT_LABEL is `fallback` and the shard's own
    label is `own`, evaluated from the Jenkinsfile's own method text (its `if` condition and its two returns)."""
    method = _method(_code(jenkinsfile.read_text()), "shardAttemptLabel")
    m = re.fullmatch(r"\s*if \(([^\n{}]+)\) \{\s*return ([\w()]+)\s*\}\s*return ([\w()]+)\s*", method)
    if not m:
        return None
    cond, then, other = m.groups()
    names = {"fallbackLabel()": fallback, "shardLabel(shard)": own}
    expr = cond.replace("fallbackLabel()", "fallback").replace("&&", " and ").replace("||", " or ")
    if not re.fullmatch(r"[\w\s<>=!]+", expr):
        return None
    try:
        taken = eval(expr, {"__builtins__": {}}, {"attempt": attempt, "fallback": fallback})
    except Exception:
        return None
    return names.get(then if taken else other)


def check_fallback_label(jenkinsfile: Path) -> list[str]:
    """FALLBACK_AGENT_LABEL is a string parameter that is empty by default. A shard's first try asks for its
    own label. Its second try (after an infrastructure failure) asks for the fallback label when one is set and for its own
    label again when it is empty, both without the node the first try failed on (twoTries). Each try asks
    shardAttemptLabel with its own attempt number, inside twoTries' label closure."""
    code = _code(jenkinsfile.read_text())
    problems = []
    if "string(name: 'FALLBACK_AGENT_LABEL', defaultValue: ''" not in code:
        problems.append("FALLBACK_AGENT_LABEL is not a string parameter with an empty default")
    body = _method(code, "shardBranch")
    if _try_label(body) != "shardAttemptLabel(shard, attempt)":
        problems.append("a shard's tries do not ask shardAttemptLabel for their attempt's label")
    if "def label = o.label.call(attempt)" not in _method(code, "twoTries"):
        problems.append("twoTries does not ask the label closure again on every try")
    cases = [(1, "", "own-label"), (2, "", "own-label"), (1, "fb", "own-label"), (2, "fb", "fb"), (3, "fb", "fb")]
    for attempt, fallback, want in cases:
        got = shard_attempt_label(jenkinsfile, attempt, fallback)
        if got != want:
            problems.append(f"attempt {attempt} with FALLBACK_AGENT_LABEL {fallback!r} asks for {got!r}, not {want!r}")
    if "(params.FALLBACK_AGENT_LABEL ?: '').trim()" not in _method(code, "fallbackLabel"):
        problems.append("fallbackLabel() does not read FALLBACK_AGENT_LABEL")
    if "labels << fallbackLabel()" not in _method(code, "stageLabels"):
        problems.append("the fallback label's architecture is not prepared (stageLabels lacks it)")
    return problems


def check_shard_closure(jenkinsfile: Path) -> list[str]:
    """A shard closure checks out, checks the node's health (ci/node-health, before the reap that asks the
    daemon), hands back, cleans, runs its one shard under the bound, and stashes its results in `finally`."""
    code = _code(jenkinsfile.read_text())
    body = _method(code, "shardBranch")
    problems = []
    steps = ["checkout scm", "sh nodeHealthCommand(shard)", "sh 'ci/jenkins-reap.sh'", "sh 'git clean -ffdxq'",
             "sh shardCommand(shard)"]
    at = [body.find(s) for s in steps]
    for step, i in zip(steps, at):
        if i < 0:
            problems.append(f"a shard closure lacks {step!r}")
    if all(i >= 0 for i in at) and at != sorted(at):
        problems.append("a shard closure does not check out, check the node's health, hand back, clean and then run,"
                        " in that order")
    if "finally {" not in body or "stashLane(shard.id)" not in _braces(body, body.index("finally {")):
        problems.append("a shard closure does not stash its results in finally")
    if body.find("timeout(") > body.find("checkout scm") or body.find("timeout(") < 0:
        problems.append("a shard's bound does not cover its checkout")
    stash = _method(code, "stashLane")
    for want in ("junit-*.xml", ".coverage.*", "allure-results-*"):
        if want not in stash:
            problems.append(f"stashLane leaves {want} behind")
    if "shardResults[shard.id] = 'passed'" not in body:
        problems.append("a shard does not record that it passed")
    return problems


def check_per_shard_coverage_files(jenkinsfile: Path, tier_script: Path) -> list[str]:
    """Each shard's coverage data file is named by its own id, and the controller combines them."""
    arm = _tier_arm(tier_script.read_text(), "shard")
    problems = []
    if 'export COVERAGE_FILE="$PWD/.coverage.$id"' not in arm:
        problems.append("the shard arm does not give its coverage file a name unique to the shard")
    if "--cov=ralphd" not in arm:
        problems.append("the shard arm does not collect coverage")
    code = _code(jenkinsfile.read_text())
    if "ci/jenkins-coverage.sh" not in code:
        problems.append("the controller does not combine the shards' coverage files")
    combine = (REPO / "ci" / "jenkins-coverage.sh").read_text()
    if "coverage combine" not in combine:
        problems.append("ci/jenkins-coverage.sh does not combine")
    return problems


def check_f6_flags(tier_script: Path) -> list[str]:
    """F.6: the shard's pytest passes --max-worker-restart and a per-lane --timeout."""
    arm = _tier_arm(tier_script.read_text(), "shard")
    problems = []
    runs = [l for l in arm.splitlines() if "-m pytest" in l]
    if not runs:
        problems.append("the shard arm runs no pytest")
    for line in runs:
        if not re.search(r"--max-worker-restart[=\s]+\d+", line):
            problems.append("the shard's pytest lacks --max-worker-restart")
        if not re.search(r"--timeout[=\s]+\d+", line):
            problems.append("the shard's pytest lacks a per-lane --timeout")
    return problems


def _resolve_lane_sizing(lane_script: Path, env: Mapping[str, str]) -> dict[str, str] | str:
    """Run the lane script the way a shard stage does, in its dry-run mode (no git, no docker), and
    return what it resolved: the `docker run` options and the pytest-xdist worker count. A script that
    refuses the input returns its stderr."""
    run = subprocess.run(
        ["sh", str(lane_script), "unit-01", "30", "image:tag", "--shard-sizing", "--pids-limit=4096", "--",
         "ci/jenkins-tier.sh", "shard", "unit-01"],
        env={"PATH": os.environ["PATH"], "RALPHD_LANE_DRY_RUN": "1", **env},
        capture_output=True, text=True, timeout=30, check=False)
    if run.returncode != 0:
        return run.stderr
    out = dict(line.split(": ", 1) for line in run.stdout.splitlines() if ": " in line)
    return {"options": out.get("docker-options", ""), "workers": out.get("workers", "").strip()}


SMALL_NODE = {"SHARD_CPUS": "2", "SHARD_MEMORY": "2800m", "SHARD_WORKERS": "2"}  # 1.4 GB per worker


def check_shard_sizing_comes_from_per_shard_inputs(jenkinsfile: Path, lane_script: Path,
                                                   tier_script: Path) -> list[str]:
    """Steer 002 item 2: a shard's docker CPUs and memory and its xdist -n come from per-shard inputs
    (SHARD_CPUS, SHARD_MEMORY, SHARD_WORKERS), resolved by ci/jenkins-lane.sh. No literal CPU or memory
    number is on the Jenkinsfile's shard path, and with no input set the default dedicated agent gets
    4 CPUs, 12g and 4 workers. A small-node input (about 1.4 GB per worker) gives its own arguments."""
    code = _code(jenkinsfile.read_text())
    problems = []
    shard_path = _method(code, "shardCommand") + _method(code, "shardBranch")
    if re.search(r"--cpus=|--memory=", shard_path):
        problems.append("the Jenkinsfile's shard path writes a literal --cpus or --memory")
    if "--shard-sizing" not in _method(code, "shardCommand"):
        problems.append("the shard command does not ask the lane script for its sizing")
    for name in ("SHARD_CPUS", "SHARD_MEMORY", "SHARD_WORKERS"):
        if f"name: '{name}'" not in code:
            problems.append(f"the Jenkinsfile declares no {name} parameter")
        if f"'{name}=' + (params.{name} ?: '')" not in _method(code, "shardBranch"):
            problems.append(f"a shard stage does not hand {name} to its lane")
    if "-e SHARD_WORKERS" not in lane_script.read_text():
        problems.append("ci/jenkins-lane.sh does not pass SHARD_WORKERS into the container")
    arm = _tier_arm(tier_script.read_text(), "shard")
    if re.search(r"-n\s+\"?\d+", arm) or "SHARD_WORKERS" not in arm:
        problems.append("the shard's pytest -n is not read from SHARD_WORKERS")
    default = _resolve_lane_sizing(lane_script, {})
    if not isinstance(default, dict):
        problems.append(f"the default sizing is refused: {default.strip()}")
    else:
        if "--cpus=4 " not in default["options"] + " " or "--memory=12g" not in default["options"].split():
            problems.append(f"the default options are not --cpus=4 --memory=12g: {default['options']!r}")
        if default["workers"] != "4":
            problems.append(f"the default worker count is {default['workers']!r}, want 4")
    small = _resolve_lane_sizing(lane_script, SMALL_NODE)
    if not isinstance(small, dict):
        problems.append(f"the small-node sizing is refused: {small.strip()}")
    else:
        got = small["options"].split()
        if "--cpus=2" not in got or "--memory=2800m" not in got or "--pids-limit=4096" not in got:
            problems.append(f"the small-node options are not --cpus=2 --memory=2800m --pids-limit=4096: {small['options']!r}")
        if small["workers"] != "2":
            problems.append(f"the small-node worker count is {small['workers']!r}, want 2")
    for bad in ({"SHARD_CPUS": "0"}, {"SHARD_MEMORY": "12g --privileged"}, {"SHARD_WORKERS": "four"}):
        if isinstance(_resolve_lane_sizing(lane_script, bad), dict):
            problems.append(f"the lane script accepts {bad}")
    return problems


# Every way a stage could build an image (outside ImageSet) or reach an index.
IMAGE_BUILD = re.compile(r"docker\s+(buildx\s+|image\s+|builder\s+)?build\b|docker-compose\s+build|"
                         r"docker\s+compose\s+build|ralphctl\s+image\s+build|jenkins-image\.sh")
NETWORK_INSTALL = re.compile(r"pip\d?\s+(install|download|wheel)|-m\s+pip\b|npm\s+(install|i|ci)\b|"
                             r"apt(-get)?\s+install|uv\s+(pip|sync)|poetry\s+install")
TIER_ARMS = ("lint", "shard", "browser-gate", "extended")


def check_images_are_built_once_through_imageset(jenkinsfile: Path, tier_script: Path,
                                                 lane_script: Path, images_script: Path) -> list[str]:
    """Prepare builds every image through ImageSet (ci/jenkins-images.sh, python -m
    ralphd.testing.l2 images) and never with a docker build of its own, once per build on one
    node at a time (a single prepareImages() call, made holding no node, whose parts each take one node
    of the image label through onImageAgent and which waits on the images job between them), the lanes that run those images queue on the image label unless
    a registry is set, a shard stage or a lane builds none (no build command in the shard and lane
    closures, the tier arms or the lane script) and refuses an ImageSet build in the tests' own
    session (RALPHD_L2_NO_BUILD)."""
    code = _code(jenkinsfile.read_text())
    problems = []
    prepare = _stage_body(code, "Prepare")
    if "prepareImages()" not in prepare:
        problems.append("Prepare does not build the images (prepareImages)")
    calls = len(re.findall(r"(?<!def )\bprepareImages\(\)", code))
    if calls != 1:
        problems.append(f"prepareImages() is called {calls} times: the images are built more than once per build")
    # The image step may wait on the images job, whose stages need executors of the same labels: it runs
    # holding none (Prepare has no stage agent and calls it outside its node), takes a node of the image
    # label for each part (onImageAgent) and waits on the job between them, never inside one.
    if not re.search(r"\bagent none\b", prepare) or "prepareImages()" not in outside_nodes(prepare):
        problems.append("Prepare runs its image step holding a node (a stage agent or a node block)")
    once = _method(code, "onImageAgent")
    if (once.count("body()") != 1 or _try_label(once) != "imageAgentLabel()" or "return" in once
            or re.search(r"\bnode\(", once)):
        problems.append("onImageAgent does not run its part of the image step on one node of the image label")
    images = _method(code, "prepareImages")
    if re.search(r"\bnode\(|\btwoTries\(", images):
        problems.append("prepareImages takes a node other than through onImageAgent")
    if images.count("build job:") != outside_nodes(images).count("build job:"):
        problems.append("prepareImages waits on the images job holding a node")
    if "lane.image != 'py' && !imageRegistry()" not in _method(code, "laneLabel") or \
            "return imageAgentLabel()" not in _method(code, "laneLabel"):
        problems.append("a lane that runs a Prepare-built image does not queue on the image label without a registry")
    if _try_label(_method(code, "laneBranch")) != "laneLabel(lane)":
        problems.append("a lane's tries do not ask for laneLabel(lane)")
    if "return dockerAgentLabel()" not in _method(code, "imageAgentLabel"):
        problems.append("the images are not built on the docker agent label, where the docker shards run them")
    if "ci/jenkins-images.sh" not in _method(code, "runImages") or "runImages(" not in _method(code, "prepareImages"):
        problems.append("prepareImages does not run ci/jenkins-images.sh")
    if "ralphd.testing.l2 images" not in images_script.read_text():
        problems.append("ci/jenkins-images.sh does not build through ImageSet")
    for where, text in (("the Prepare stage", prepare), ("prepareImages", _method(code, "prepareImages")),
                        ("ci/jenkins-images.sh", "\n".join(
                            l for l in images_script.read_text().splitlines() if not l.startswith("#")))):
        m = IMAGE_BUILD.search(text)
        if m:
            problems.append(f"{where} builds an image outside ImageSet: {m.group(0)!r}")
    for method in ("shardBranch", "shardCommand", "laneBranch", "laneCommand", "imageExpr"):
        m = IMAGE_BUILD.search(_method(code, method))
        if m:
            problems.append(f"{method} builds an image: {m.group(0)!r}")
    script = tier_script.read_text()
    for arm in TIER_ARMS:
        m = IMAGE_BUILD.search(_tier_arm(script, arm))
        if m:
            problems.append(f"the {arm} tier arm builds an image: {m.group(0)!r}")
    lane = "\n".join(l for l in lane_script.read_text().splitlines() if not l.startswith("#"))
    m = IMAGE_BUILD.search(lane)
    if m:
        problems.append(f"ci/jenkins-lane.sh builds an image: {m.group(0)!r}")
    if "RALPHD_L2_NO_BUILD=1" not in lane:
        problems.append("ci/jenkins-lane.sh does not forbid an image build inside the lane")
    imageexpr = _method(code, "imageExpr")
    for want in ("$BROWSER_IMAGE", "$DOCKER_TIER_IMAGE"):
        if want not in imageexpr:
            problems.append(f"imageExpr does not take the lane image from {want}")
    return problems


def check_wheelhouse_is_delivered_per_architecture(jenkinsfile: Path, wheelhouse_sh: Path) -> list[str]:
    """Prepare makes one wheelhouse per architecture the configured stage labels run on and
    stashes each under that architecture's own name. A stage that does not find it cached takes
    the stash of its own architecture, and a node of an unprepared architecture fails: nothing
    in it builds, installs from an index, or unstashes a fixed name."""
    code = _code(jenkinsfile.read_text())
    script = wheelhouse_sh.read_text()
    problems = []
    prepare = _stage_body(code, "Prepare")
    if "prepareOtherWheelhouses(prepared)" not in prepare:
        problems.append("Prepare does not prepare the wheelhouses of the other stage labels")
    if "stash name: sh(returnStdout: true, script: 'ci/jenkins-wheelhouse.sh stash-name')" not in prepare:
        problems.append("Prepare stashes its wheelhouse under a name other than the architecture's")
    others = _method(code, "prepareOtherWheelhouses")
    for want in ("stageLabels()", "def label = labels[i]", "ci/jenkins-wheelhouse.sh arch", "if (!prepared[arch])",
                 "ci/jenkins-wheelhouse.sh build", "ci/jenkins-wheelhouse.sh stage",
                 "ci/jenkins-wheelhouse.sh stash-name", "ci/jenkins-wheelhouse.sh stash-includes"):
        if want not in others:
            problems.append(f"prepareOtherWheelhouses lacks {want!r}")
    # A node of another label that is never scheduled must not hold Prepare (and its node) forever:
    # the visit sits inside a bounded timeout, and its failure is an error that names the label.
    visit = _two_tries(others)
    bounded = (visit and visit["label"] == "label" and "boundFirst: true" in visit["args"]
               and "minutes: OTHER_WHEELHOUSE_MINUTES" in visit["args"]
               and re.match(r"\s*timeout\(time: OTHER_WHEELHOUSE_MINUTES, unit: 'MINUTES'\) \{", visit["body"]))
    bound = re.search(r"@Field def OTHER_WHEELHOUSE_MINUTES = (\d+)\n", code)
    if not bounded or not bound or not 0 < int(bound.group(1)) <= 30:
        problems.append("prepareOtherWheelhouses waits for a node of another label without a bound of 30 minutes or less")
    if not re.search(r"catch \(err\) \{\s*error\('Prepare could not prepare the wheelhouse of the stage label named ' \+ label", others):
        problems.append("prepareOtherWheelhouses does not fail naming the label whose wheelhouse it could not prepare")
    labels = _method(code, "stageLabels")
    for want in ("agentLabel()", "dockerAgentLabel()", "imageAgentLabel()", "laneLabel(lanes[i])",
                 "labels << fallbackLabel()",
                 "GATE_LANES", "extendedLabel()", "labels << params.ARM64_AGENT_LABEL.trim()"):
        if want not in labels:
            problems.append(f"stageLabels leaves out {want!r}")
    path = _method(code, "wheelhousePath")
    if "unstash sh(returnStdout: true, script: 'ci/jenkins-wheelhouse.sh stash-name')" not in path:
        problems.append("wheelhousePath unstashes a name other than its own architecture's")
    if "unstash 'wheelhouse'" in code:
        problems.append("a stage unstashes the architecture-less 'wheelhouse'")
    if "error(" not in path:
        problems.append("wheelhousePath does not fail on a node whose architecture was not prepared")
    for body, where in ((path, "wheelhousePath"), (others, "prepareOtherWheelhouses")):
        if re.search(r"pip |--index|--extra-index", body):
            problems.append(f"{where} reaches for an index")
    for command in ("arch", "stash-name", "stash-includes"):
        if f"\n  {command})" not in script:
            problems.append(f"ci/jenkins-wheelhouse.sh has no {command} command")
    if "rm -rf \"$ws/.wheelhouse-stash\"\n" in script:
        problems.append("stage wipes the other architectures' stash")
    if "$arch" not in script.split("  stash-name)", 1)[-1].split(";;", 1)[0]:
        problems.append("stash-name does not name the architecture")
    return problems


# Where a wheelhouse may be built (the one step that reaches an index): Prepare's own node and
# prepareOtherWheelhouses' node of each other stage label. Every other stage, lane and ci script
# locates the one Prepare made for its architecture.
WHEELHOUSE_BUILD = re.compile(r"jenkins-wheelhouse\.sh['\"]?\s+build|wheelhouse\.py\s+build")


def check_only_prepare_builds_a_wheelhouse(jenkinsfile: Path, ci_dir: Path) -> list[str]:
    """No stage, lane or ci script other than Prepare (its own node and prepareOtherWheelhouses)
    builds a wheelhouse: a shard, a lane or the Arm64 stage on a cold agent takes the one Prepare
    made for its architecture (wheelhousePath()) and fails without it, never reaching an index."""
    code = _code(jenkinsfile.read_text())
    problems = []
    rest = code.replace(_stage_body(code, "Prepare"), "").replace(_method(code, "prepareOtherWheelhouses"), "")
    for m in WHEELHOUSE_BUILD.finditer(rest):
        line = rest[:m.start()].count("\n") + 1
        problems.append(f"the Jenkinsfile builds a wheelhouse outside Prepare (line {line} of its code)")
    for script in sorted(ci_dir.glob("*.sh")):
        if script.name == "jenkins-wheelhouse.sh":
            continue
        body = "\n".join(l for l in script.read_text().splitlines() if not l.lstrip().startswith("#"))
        if WHEELHOUSE_BUILD.search(body):
            problems.append(f"ci/{script.name} builds a wheelhouse instead of locating Prepare's")
    return problems


def check_installs_come_from_the_offline_wheelhouse(jenkinsfile: Path, tier_script: Path,
                                                    lane_script: Path, venv_script: Path,
                                                    wheelhouse_py: Path) -> list[str]:
    """Prepare builds the wheelhouse once, a shard stage and a lane reach it at the cached path or
    through the stash and make their venv from it with no network: the tier arms call
    ci/jenkins-venv.sh and run no pip, the venv script installs from the wheelhouse alone, and
    every pip install of the wheelhouse module is `--no-index`."""
    code = _code(jenkinsfile.read_text())
    problems = []
    if "ci/jenkins-wheelhouse.sh build" not in _stage_body(code, "Prepare"):
        problems.append("Prepare does not build the wheelhouse")
    for method in ("shardBranch", "laneBranch"):
        body = _method(code, method)
        want = "withEnv(['WHEELHOUSE=' + wheelhousePath()])"
        if want not in body:
            problems.append(f"{method} gives its stage no wheelhouse")
        elif body.find(want) > body.find("sh shardCommand(shard)" if method == "shardBranch"
                                         else "sh laneCommand(lane)"):
            problems.append(f"{method} runs before it has a wheelhouse")
    path = _method(code, "wheelhousePath")
    if "unstash" not in path or "ci/jenkins-wheelhouse.sh locate" not in path:
        problems.append("wheelhousePath does not take the cached path or the stash")
    script = tier_script.read_text()
    for arm in TIER_ARMS:
        body = _tier_arm(script, arm)
        if "ci/jenkins-venv.sh" not in body:
            problems.append(f"the {arm} tier arm does not make its venv from the wheelhouse")
        m = NETWORK_INSTALL.search(body)
        if m:
            problems.append(f"the {arm} tier arm installs outside the wheelhouse: {m.group(0)!r}")
        if re.search(r"-m\s+venv", body):
            problems.append(f"the {arm} tier arm makes a venv of its own")
    venv = "\n".join(l for l in venv_script.read_text().splitlines() if not l.startswith("#"))
    if 'ci/wheelhouse.py install --wheelhouse "$WHEELHOUSE"' not in venv:
        problems.append("ci/jenkins-venv.sh does not install from $WHEELHOUSE")
    if NETWORK_INSTALL.search(venv):
        problems.append("ci/jenkins-venv.sh runs pip itself")
    lane = lane_script.read_text()
    if '-v "$WHEELHOUSE:$WHEELHOUSE:ro" -e WHEELHOUSE' not in lane:
        problems.append("ci/jenkins-lane.sh does not mount the wheelhouse read-only into the lane")
    py = wheelhouse_py.read_text()
    install = py[py.index("def install("):py.index("def main(")]
    pips = [l for l in install.splitlines() if '"pip", "install"' in l]
    if not pips:
        problems.append("ci/wheelhouse.py install runs no pip install")
    if 'offline = ["--no-index", "--find-links"' not in install:
        problems.append("ci/wheelhouse.py install does not disable the index")
    for line in pips:
        if "*offline" not in line:
            problems.append(f"a pip install of ci/wheelhouse.py is not offline: {line.strip()!r}")
    if re.search(r"--(extra-)?index-url|PIP_INDEX_URL", install):
        problems.append("ci/wheelhouse.py install names an index")
    return problems


EXTENDED_PLAN = REPO / "ci" / "extended-plan.json"


def selections(jenkinsfile: Path, tier_script: Path, plan: Mapping,
               extended_plan: Path = EXTENDED_PLAN) -> dict[str, str]:
    """name -> `-m` expression of everything the Jenkinsfile runs: the plan's selections (its
    shard stages), the extended plan's selections (ci/extended-plan.json, the complement of the gate)
    and the fixed gate lanes, read from the tier script's arm of the lane's id."""
    code = _code(jenkinsfile.read_text())
    out = {f"plan:{name}": sel["marker"] for name, sel in plan["selections"].items()}
    if PLAN_BRANCH not in _stage_body(code, "Gate"):
        out = {}                                  # the plan's shards are not run at all
    extended = json.loads(extended_plan.read_text(encoding="utf-8"))
    if "shardBranch(allExtendedShards[i])" in _stage_body(code, "Gate"):
        out.update({f"extended:{name}": sel["marker"] for name, sel in extended["selections"].items()})
    lists = re.findall(r"def GATE_LANES = \[(.*?)\n\]", code, re.S)
    script = tier_script.read_text()
    for lane_id in re.findall(r"id: '([a-z0-9-]+)'", "\n".join(lists)):
        m = re.search(r"-m pytest\b[^\n]*? -m (?:\"([^\"$]+)\"|(\w+)\s)", _tier_arm(script, lane_id))
        if m:
            out[f"lane:{lane_id}"] = m.group(1) or m.group(2)
    return out


def uncovered_nodes(chosen: Mapping[str, str], membership: Mapping[str, list[str]]) -> list[str]:
    """The collected nodes no selection picks. `membership` is node id -> its marker names."""
    exprs = [Expression.compile(e) for e in chosen.values()]
    return sorted(node for node, marks in membership.items()
                  if not any(e.evaluate(lambda name, **_: name in marks) for e in exprs))


def check_union_is_every_collected_node(jenkinsfile: Path, tier_script: Path, plan: Mapping,
                                        membership: Mapping[str, list[str]],
                                        extended_plan: Path = EXTENDED_PLAN) -> list[str]:
    chosen = selections(jenkinsfile, tier_script, plan, extended_plan)
    problems = [f"collected node {n} is selected by no lane" for n in uncovered_nodes(chosen, membership)]
    if not any(k.startswith("plan:") for k in chosen):
        problems.append("the plan's shards are not part of the gate")
    if not any(k.startswith("extended:") for k in chosen):
        problems.append("the extended plan's shards are not part of the gate")
    if "lane:browser-gate" not in chosen:
        problems.append("lane browser-gate selects nothing")
    return problems


# --- the real files ------------------------------------------------------------------------

@pytest.fixture(scope="module")
def plan():
    return json.loads(PLAN.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def membership():
    return tier_layers.collect_membership(REPO)


def test_the_shard_stages_are_generated_from_the_plan():
    assert check_shards_are_generated_from_the_plan(JENKINSFILE) == []


def test_every_shard_stage_and_gate_lane_is_bounded_to_thirty_minutes_or_less():
    assert check_stage_bounds(JENKINSFILE) == []


def test_agent_labels_come_from_parameters_that_default_to_the_dedicated_label():
    assert check_labels_come_from_parameters(JENKINSFILE) == []


def test_the_event_wait_scale_is_set_once_per_agent_class():
    assert check_wait_scale_is_per_agent_class(JENKINSFILE) == []


def test_only_the_l2_stages_take_a_per_resource_lock():
    assert check_locks(JENKINSFILE) == []


def test_every_node_block_runs_once_more_on_another_agent_on_any_failure_and_nothing_else_retries():
    assert check_one_retry_on_another_agent(JENKINSFILE) == []


def test_a_stage_that_passed_only_on_its_retry_is_reported_as_retried():
    assert check_retried_stages_are_reported(JENKINSFILE, REPORT_SH) == []


def node_asks(jenkinsfile: Path, label: str, excluded: list[str], failed: str = "") -> list[str] | None:
    """The labels `nodeAsks(label, failedNode)` returns while the build has excluded the given nodes, evaluated
    from the Jenkinsfile's own text (its exact shape): the label without the excluded nodes and the failed node,
    then the plain label when the two differ. None for a shape this reader does not know."""
    body = " ".join(_method(_code(jenkinsfile.read_text()), "nodeAsks").split())
    if body != ("def nodes = excludedNodeNames() if (failedNode && !nodes.contains(failedNode)) { nodes << failedNode } "
                "def asks = [otherAgentLabel(label, nodes)] if (asks[0] != label) { asks << label } return asks"):
        return None
    nodes = list(excluded) + ([failed] if failed and failed not in excluded else [])
    first = other_agent_label(jenkinsfile, label, nodes)
    return None if first is None else ([first] + ([label] if first != label else []))


def test_a_node_that_failed_health_or_lost_its_agent_stays_out_of_the_rest_of_the_build():
    """Excluded nodes `n1` and `n2` give `L && !"n1" && !"n2"`; a health failure and a lost agent both add the
    node to the list (the reasons ci/failure_class.py gives them), a second try's lost agent too; a label the
    exclusions leave nothing placed for within RETRY_AGENT_MINUTES (the placement alone, not the stage's bound)
    asks for plain `L` then; the retried.tsv row and the summary name the node and why."""
    assert other_agent_label(JENKINSFILE, "L", ["n1", "n2"]) == 'L && !"n1" && !"n2"'
    assert other_agent_label(JENKINSFILE, "a || b", ["n1", "n2"]) == '(a || b) && !"n1" && !"n2"'
    assert other_agent_label(JENKINSFILE, "L", []) == "L"
    classes = _failure_class()
    none = classes.read_junit([])
    health = classes.classify(status=75, junit=none, log="node-health: FAIL memory: 1 GB", error="exit code 75")
    lost = classes.classify(status=None, junit=none, log="", error="hudson.remoting.ChannelClosedException: closed")
    test = classes.classify(status=1, junit=none, log="", error="exit code 1")
    assert [node_fault_reason(JENKINSFILE, r[1]) for r in (health, lost, test)] == [True, True, False]
    code = _code(JENKINSFILE.read_text())
    assert "entry.excluded = excludeNode(entry.node, o.name, failure.reason)" in _method(code, "recordFailedTry")
    assert node_asks(JENKINSFILE, "L", ["n1", "n2"]) == ['L && !"n1" && !"n2"', "L"]
    assert node_asks(JENKINSFILE, "L", ["n1"], failed="n2") == ['L && !"n1" && !"n2"', "L"]
    assert node_asks(JENKINSFILE, "L", []) == ["L"]
    assert "recordFailedTry(o, 2, held.node, failure, firstErrorLine(err))" in _method(code, "twoTries")
    retry = retry_agent_minutes(JENKINSFILE)
    assert retry == 20
    # First try: the excluded label waits RETRY_AGENT_MINUTES to be placed, then plain L waits as the queue does;
    # a second try waits RETRY_AGENT_MINUTES for each.
    assert placement_bounds(JENKINSFILE, 2) == [retry, 0]
    assert placement_bounds(JENKINSFILE, 2, failed="n2") == [retry, retry]
    assert placement_bounds(JENKINSFILE, 1) == [0]
    assert check_a_request_is_placed_within_the_retry_minutes(code) == []
    # The try's node is noted before the Docker Hub login, so a lost agent during the login is excluded too.
    assert check_a_try_notes_its_node_before_the_login(JENKINSFILE) == []
    assert " ".join(_method(code, "firstTryBound").split()) == "return o.boundFirst ? o.minutes : 0"
    assert check_excluded_nodes_stay_out_of_the_build(JENKINSFILE, REPORT_SH) == []
    assert check_retried_stages_are_reported(JENKINSFILE, REPORT_SH) == []


EXCLUSION_PLANTS = [
    ("unbounded-first-try-moves-on-after-an-abort", "J", "if (bound <= 0 || placedOn ||", "if (placedOn ||"),
    ("first-try-with-exclusions-waits-unbounded", "J", "  return failedNode || i < asks.size() - 1 ? RETRY_AGENT_MINUTES : 0",
     "  return failedNode ? RETRY_AGENT_MINUTES : 0"),
    ("exclusions-wait-the-stage-bound-too", "J", "  return o.boundFirst ? o.minutes : 0",
     "  return o.boundFirst ? o.minutes : (excludedNodes ? RETRY_AGENT_MINUTES + o.minutes : 0)"),
    ("placement-bound-covers-the-run", "J",
     "  parallel(failFast: true, request: {\n    ask()\n  }, placement: {\n",
     "  timeout(time: minutes, unit: 'MINUTES') {\n    ask()\n  }\n  parallel(failFast: true, request: {\n  }, placement: {\n"),
    ("watch-never-withdraws-the-request", "J", "parallel(failFast: true, request:", "parallel(request:"),
    ("watch-without-a-deadline", "J", "      placing.node || System.currentTimeMillis() >= deadline\n", "      placing.node\n"),
    ("unplaced-ask-does-not-fail", "J", "      placing.late = true\n      error(", "      placing.late = true\n      echo("),
    ("unplaced-ask-not-moved-on", "J", "      if (placing.late) {\n        echo", "      if (false) {\n        echo"),
    ("late-node-runs-the-body", "J", "  if (placing.late) {\n    error(", "  if (false) {\n    error("),
    ("ask-bypasses-the-placement-watch", "J", "        placedWithin(place, placing) {\n", "        if (true) {\n"),
    ("second-try-forgets-its-node", "J", "recordFailedTry(o, 2, held.node,", "recordFailedTry(o, 2, '',"),
    ("exclusion-append-removed", "J", "  entry.excluded = excludeNode(entry.node, o.name, failure.reason)\n", ""),
    ("exclusion-not-added", "J", "    excludedNodes << [node: node, stage: stage, reason: reason]\n", ""),
    ("every-failure-excludes", "J", "if (!node || !nodeFaultReason(reason)) {", "if (!node) {"),
    ("health-failure-not-a-node-fault", "J", "reason.startsWith('health-check-failed:') ||", ""),
    ("lost-agent-not-a-node-fault", "J", "reason.startsWith('agent-lost:') ||", ""),
    ("requests-ignore-the-exclusions", "J", "  def nodes = excludedNodeNames()\n", "  def nodes = []\n"),
    ("first-try-bypasses-the-exclusions", "J", "        onAgent(o, label, '', firstTryBound(o), held, tried)",
     "        node(label) {\n          held.node = env.NODE_NAME\n          tried(label)\n        }"),
    ("no-plain-label-when-nothing-is-placeable", "J", "    asks << label\n", ""),
    ("failed-node-not-excluded-from-its-retry", "J", "  if (failedNode && !nodes.contains(failedNode)) {\n    nodes << failedNode\n  }\n", ""),
    ("row-without-the-excluded-column", "J", " + '\\t' + (r.excluded ? 'excluded' : '')", ""),
    ("build-page-without-the-excluded-nodes", "J", "if (excludedNodes) {\n              def kept = []", "if (false) {\n              def kept = []"),
    ("summary-without-the-excluded-column", "R", "<th>Excluded</th>", "<th>Other</th>"),
    ("summary-without-the-excluded-nodes", "R", 'Excluded from the rest of the build (it failed', 'Other (it failed'),
    # The node noted only after the Docker Hub login: inside the login, or in the body as before.
    ("login-before-the-node-is-noted", "J", "      placed()\n      withDockerAuth(body)\n",
     "      withDockerAuth {\n        placed()\n        body()\n      }\n"),
    ("node-noted-inside-the-login", "J",
     "          authNode(asks[i], {\n            placedOn = placedNode(placing)\n            held.node = placedOn\n          }) {\n",
     "          authNode(asks[i], {}) {\n            placedOn = placedNode(placing)\n            held.node = placedOn\n"),
]


def test_a_jenkinsfile_that_does_not_exclude_a_faulty_node_fails_the_guard(tmp_path):
    unseen = []
    for name, source, old, new in EXCLUSION_PLANTS:
        # On the pipeline as it is, its Docker Hub login kept: the order of the login and the node's note is checked.
        planted = _plant(tmp_path, JENKINSFILE if source == "J" else REPORT_SH, old, new, name=name, raw=True)
        jenkinsfile = planted if source == "J" else JENKINSFILE
        report = planted if source == "R" else REPORT_SH
        if not (check_excluded_nodes_stay_out_of_the_build(jenkinsfile, report)
                or check_retried_stages_are_reported(jenkinsfile, report)
                or check_one_retry_on_another_agent(jenkinsfile)):
            unseen.append(name)
    assert unseen == []


def test_every_node_block_removes_its_job_workspace_and_keeps_the_agent_caches():
    assert check_node_blocks_clean_their_workspace(JENKINSFILE) == []


RETRIED_PLANTS = [
    pytest.param("retried-not-written", "J", "writeFile file: 'retried.tsv'", "echo 'retried.tsv'", id="retried-not-written-J-writeFile file: 'retried.tsv'-echo 'retried.tsv'"),
    pytest.param("retried-line-without-the-error", "J", " + '\\t' + r.error.replace('\\t', ' ')", "", id="retried-line-without-the-error-J- + '\\t' + r.error.replace('\\t', ' ')-"),
    ("retried-line-without-the-class", "J", " + '\\t' + r.cls +\n", " +\n"),
    ("retried-lists-only-the-retried", "J", "for (int i = 0; i < failedTries.size(); i++)", "for (int i = 0; i < retriedStages.size(); i++)"),
    pytest.param("retried-not-on-the-build-page", "J", "addSummary(icon: 'symbol-warning-outline plugin-ionicons-api',",
     "echo(icon: 'symbol-warning-outline plugin-ionicons-api',", id="retried-not-on-the-build-page-J-addSummary(icon: 'symbol-warning-outline plugin-ionicons-api',-echo(icon: 'symbol-warning-outline plugin-ionicons-api',"),
    pytest.param("retried-fails-the-build", "J", "            if (retriedStages) {\n              def items = []\n",
     "            if (retriedStages) {\n              currentBuild.result = 'UNSTABLE'\n              def items = []\n", id='retried-fails-the-build-J-            if (retriedStages) {\n              def items = []\n-new3'),
    pytest.param("retried-not-in-the-summary", "R", '<h2>Retried stages</h2>', '<h2>Other</h2>', id='retried-not-in-the-summary-R-<h2>Retried stages</h2>-<h2>Other</h2>'),
    pytest.param("retried-not-counted", "R", 'tile retried "$retried"', 'tile other "$retried"', id='retried-not-counted-R-tile retried "$retried"-tile other "$retried"'),
]


@pytest.mark.parametrize("name,source,old,new", RETRIED_PLANTS)
def test_a_retried_stage_that_is_not_reported_fails(tmp_path, name, source, old, new):
    planted = _plant(tmp_path, JENKINSFILE if source == "J" else REPORT_SH, old, new, name=name)
    jenkinsfile = planted if source == "J" else JENKINSFILE
    report = planted if source == "R" else REPORT_SH
    assert check_retried_stages_are_reported(jenkinsfile, report), name


@pytest.mark.parametrize("name,old,new", [
    ("no-cleanup-after-the-body", "    } finally {\n      cleanJobWorkspace()\n    }\n", "    } finally {\n    }\n"),
    ("cleanup-reaps-the-build-containers", "withEnv(['BUILD_TAG=', 'RALPHD_RUN_ID='])", "withEnv([])"),
    ("cleanup-deletes-the-wheelhouse", "    deleteDir()\n    dir(pwd(tmp: true))",
     "    deleteDir()\n    sh 'rm -rf ../.ralphd-wheelhouse'\n    dir(pwd(tmp: true))"),
    ("cleanup-prunes-docker", "    deleteDir()\n    dir(pwd(tmp: true))",
     "    deleteDir()\n    sh 'docker volume prune -f'\n    dir(pwd(tmp: true))"),
    ("cleanup-fails-the-build", "    echo 'workspace cleanup on ' + env.NODE_NAME", "    error 'workspace cleanup on ' + env.NODE_NAME"),
    ("cleanup-swallows-an-abort", "      throw err  // an abort or a timeout, not a cleanup", "      echo 'abort'  // an abort or a timeout, not a cleanup"),
    ("risky-paths-keeps-its-workspace", "      post {\n        cleanup {\n          script {\n            cleanJobWorkspace()\n          }\n        }\n      }\n    }\n  }\n\n  post {",
     "    }\n  }\n\n  post {"),
    ("telegram-after-the-cleanup", "          def watched = env.BRANCH_NAME == 'main'",
     "          deleteDir()\n          def watched = env.BRANCH_NAME == 'main'"),
    ("allure-cache-in-the-workspace", "withEnv(['ALLURE_TOOL_CACHE=' + agentCacheDir('.ralphd-allure-tool-cache')])", "withEnv([])"),
    pytest.param("bare-node-keeps-its-workspace", "        authNode(agentLabel(), {}) {\n          checkout scm\n          catchError(",
     "        node(agentLabel()) {\n          checkout scm\n          catchError(", id='bare-node-keeps-its-workspace-        authNode(agentLabel()) {\n          checkout scm\n          catchError(-        node(agentLabel()) {\n          checkout scm\n          catchError('),
])
def test_a_node_block_that_keeps_its_workspace_fails(tmp_path, name, old, new):
    planted = _plant(tmp_path, JENKINSFILE, old, new, name=name, raw=True)  # authNode is what is checked
    assert check_node_blocks_clean_their_workspace(planted), name


def test_a_lost_agent_re_queues_a_shard_on_the_fallback_label_only_when_one_is_set():
    assert check_fallback_label(JENKINSFILE) == []


def test_a_shard_closure_checks_out_cleans_runs_and_stashes_in_finally():
    assert check_shard_closure(JENKINSFILE) == []


def test_each_shard_names_its_own_coverage_file_and_the_controller_combines_them():
    assert check_per_shard_coverage_files(JENKINSFILE, TIER_SCRIPT) == []


def test_the_shard_pytest_carries_the_f6_flags():
    assert check_f6_flags(TIER_SCRIPT) == []


def test_a_shard_is_sized_from_per_shard_inputs_and_the_defaults_keep_the_dedicated_agent_size():
    assert check_shard_sizing_comes_from_per_shard_inputs(JENKINSFILE, LANE_SCRIPT, TIER_SCRIPT) == []


def test_a_small_node_input_of_1400_mb_per_worker_resolves_to_its_own_docker_arguments_and_workers():
    got = _resolve_lane_sizing(LANE_SCRIPT, SMALL_NODE)
    assert isinstance(got, dict), got
    assert got["options"].split() == ["--cpus=2", "--memory=2800m", "--pids-limit=4096"]
    assert got["workers"] == "2"
    assert 2800 / int(got["workers"]) == 1400


def test_the_gate_and_the_full_matrix_select_every_collected_node(plan, membership):
    assert check_union_is_every_collected_node(JENKINSFILE, TIER_SCRIPT, plan, membership) == []


def test_the_six_install_variants_run_in_the_full_matrix(membership):
    """The two gate variants and the four others are `e2e` and not `browser`: the gate runs the first
    two and the extended plan the other four."""
    nodes = [n for n in membership if "install_variants" in n.split("::")[0]]
    assert {n.split("::")[0] for n in nodes} == {
        "tests/e2e/test_l2_install_variants_docker.py",
        "tests/e2e/test_l2_install_variants_matrix_docker.py"}
    assert all("e2e" in membership[n] and "browser" not in membership[n] for n in nodes)


def test_the_full_matrix_runs_only_when_extended_or_nightly():
    code = _code(JENKINSFILE.read_text())
    gate = _stage_body(code, "Gate")
    # Every extended shard is a stage of the gate's map; it runs only in the full matrix (outOfScope skips
    # it otherwise), and extendedShards, what the build runs, is the extended plan only then.
    assert EXTENDED_BRANCH in gate
    assert "outOfScope([allExtendedShards[i].id, allExtendedShards[i].selection, 'extended'], true)" in gate
    scope = _method(code, "outOfScope")
    assert "if (ext && env.CI_NIGHTLY != 'true') {" in scope
    assert "extendedShards = nightly ? full : []" in _stage_body(code, "Prepare")
    assert "env.CI_NIGHTLY = nightly ? 'true' : 'false'" in code
    assert "params.EXTENDED ||" in code


def test_the_gate_pytest_selections_are_the_plans_markers_and_the_browser_gate(plan):
    chosen = selections(JENKINSFILE, TIER_SCRIPT, plan)
    assert chosen == {
        "plan:unit": "unit", "plan:component": "component", "plan:e2e-gate": "e2e and gate",
        "extended:e2e-ext": "e2e and not gate and not browser", "extended:browser-ext": "browser and not gate",
        "lane:browser-gate": "e2e and browser and gate"}


# --- planted bad files ---------------------------------------------------------------------

def _plant(tmp_path: Path, source: Path, old: str, new: str, *, name: str = "planted", raw: bool = False) -> Path:
    text = source.read_text()
    if source.name == "Jenkinsfile" and not raw:
        text = _without_docker_auth(text)  # the anchors are the pipeline's structure, not its login wrapper
    assert old in text, f"{name}: anchor {old!r} not found in {source.name}"
    out = tmp_path / f"{name}-{source.name}"
    out.write_text(text.replace(old, new, 1))
    return out


HAND_WRITTEN_STAGE = ("          branches['component-99'] = { stage('component-99') { "
                      "node('x') { sh 'true' } } }\n          parallel branches\n")


@pytest.mark.parametrize("name,old,new", [
    ("hand-written-shard-stage", "          parallel branches\n", HAND_WRITTEN_STAGE),
    ("shard-stage-in-a-hand-written-loop",
     PLAN_BRANCH, "branches['unit-01'] = shardBranch(planShards[i])"),
    ("shards-not-from-the-plan", "script: 'ci/jenkins-plan.sh", "script: 'ci/jenkins-nothing.sh"),
])
def test_a_shard_stage_not_generated_from_the_plan_fails(tmp_path, name, old, new):
    planted = _plant(tmp_path, JENKINSFILE, old, new, name=name)
    assert check_shards_are_generated_from_the_plan(planted), name


@pytest.mark.parametrize("name,old,new", [
    ("shard-without-its-bound", "timeout(time: shardMinutes(shard), unit: 'MINUTES')", "timeout(time: 1000, unit: 'HOURS')"),
    ("shard-over-thirty-minutes", "def SHARD_MINUTES = 30", "def SHARD_MINUTES = 31"),
    ("lint-over-thirty-minutes", "[name: 'Lint', id: 'lint', minutes: 15", "[name: 'Lint', id: 'lint', minutes: 45"),
    ("lane-without-its-bound", "timeout(time: lane.minutes, unit: 'MINUTES')", "echo 'no bound'"),
])
def test_a_shard_stage_without_its_bound_or_over_thirty_minutes_fails(tmp_path, name, old, new):
    planted = _plant(tmp_path, JENKINSFILE, old, new, name=name)
    assert check_stage_bounds(planted), name


@pytest.mark.parametrize("name,old,new", [
    ("literal-shard-label", "label: { int attempt -> shardAttemptLabel(shard, attempt) }", "label: { int attempt -> 'ralphd-dedicated' }"),
    ("literal-lane-label", "label: { int attempt -> laneLabel(lane) }", 'label: { int attempt -> "ralphd-dedicated" }'),
    ("literal-prepare-label", "label: { int attempt -> agentLabel() }", "label: { int attempt -> 'ralphd-dedicated' }"),
    pytest.param("first-try-on-a-literal-label", "        node(asks[i], {\n", "        node('ralphd-dedicated', {\n", id="first-try-on-a-literal-label-          node(label) {\n-          node('ralphd-dedicated') {\n"),
    ("literal-agent-label", "agent { label agentLabel() }", "agent { label 'ralphd-dedicated' }"),
    ("no-docker-label-parameter", "string(name: 'DOCKER_AGENT_LABEL', defaultValue: ''", "string(name: 'OTHER', defaultValue: ''"),
    ("docker-shards-on-the-default-label", "shard.docker ? dockerAgentLabel() : agentLabel()", "agentLabel()"),
    ("parameter-default-hides-the-site-label", "string(name: 'AGENT_LABEL', defaultValue: ''", "string(name: 'AGENT_LABEL', defaultValue: 'ralphd-dedicated'"),
    ("site-label-before-the-parameter", "(params.AGENT_LABEL ?: env.RALPHD_CI_AGENT_LABEL ?: '')", "(env.RALPHD_CI_AGENT_LABEL ?: params.AGENT_LABEL ?: '')"),
    ("no-last-resort-label", "(params.AGENT_LABEL ?: env.RALPHD_CI_AGENT_LABEL ?: '').trim() ?: DEFAULT_AGENT_LABEL", "(params.AGENT_LABEL ?: env.RALPHD_CI_AGENT_LABEL ?: '').trim()"),
])
def test_a_literal_agent_label_in_a_node_fails(tmp_path, name, old, new):
    planted = _plant(tmp_path, JENKINSFILE, old, new, name=name)
    assert check_labels_come_from_parameters(planted), name


@pytest.mark.parametrize("name,old,new", [
    ("global-scale-back", "  environment {\n", "  environment {\n    RALPHD_TEST_WAIT_SCALE = '1'\n"),
    ("shard-without-the-scale", "'RALPHD_TEST_WAIT_SCALE=' + stageWaitScale(nodeLabel),", "'X=1',"),
    ("lane-without-the-scale", "'RALPHD_TEST_WAIT_SCALE=' + stageWaitScale(nodeLabel)]", "'X=1']"),
    ("lane-scale-from-the-wrong-label", "stageWaitScale(nodeLabel)]", "stageWaitScale(agentLabel())]"),
    # The rejected shape: the retry's node() takes the fallback label, its scale the first try's class.
    ("shard-scale-from-the-first-try-label", "stageWaitScale(nodeLabel),", "stageWaitScale(shardLabel(shard)),"),
    ("shard-scale-asks-for-another-attempt", "stageWaitScale(nodeLabel),", "stageWaitScale(shardAttemptLabel(shard, ++attempt)),"),
    ("shard-scale-from-the-agent-class", "stageWaitScale(nodeLabel),", "stageWaitScale(agentLabel()),"),
    ("shard-scale-from-the-first-try-always", "stageWaitScale(nodeLabel),", "stageWaitScale(shardAttemptLabel(shard, 1)),"),
    ("scale-ignores-the-fallback-class", "else if (fallback && fallbackLabel() && label == fallbackLabel())", "else if (false)"),
    ("no-fallback-class-parameter", "string(name: 'FALLBACK_AGENT_WAIT_SCALE', defaultValue: ''", "string(name: 'FALLBACK_AGENT_WAIT_SCALE', defaultValue: '2'"),
    ("no-agent-class-parameter", "string(name: 'AGENT_WAIT_SCALE', defaultValue: '1'", "string(name: 'AGENT_WAIT_SCALE', defaultValue: '2'"),
    ("scale-ignores-the-docker-class", "if (docker && label == dockerAgentLabel())", "if (false)"),
    ("scale-accepts-zero", "!(raw ==~ /0+(\\.0+)?/)", "true"),
    ("scale-accepts-any-text", "raw ==~ /\\d+(\\.\\d+)?/ &&", "raw &&"),
])
def test_an_event_wait_scale_not_set_per_agent_class_fails(tmp_path, name, old, new):
    planted = _plant(tmp_path, JENKINSFILE, old, new, name=name)
    assert check_wait_scale_is_per_agent_class(planted), name


@pytest.mark.parametrize("name,old,new", [
    ("global-lock-in-options", "    timeout(time: 420, unit: 'MINUTES')",
     "    lock('ralphd-ci')\n    timeout(time: 420, unit: 'MINUTES')"),
    ("lock-for-every-shard", "              if (needsL2Lock(shard)) {\n                lock(resource: 'ralphd-l2-' + env.NODE_NAME) {\n                  run()\n                }\n              } else {\n                run()\n              }",
     "              lock(resource: 'ralphd-l2-' + env.NODE_NAME) {\n                run()\n              }"),
    ("lock-not-per-resource", "lock(resource: 'ralphd-l2-' + env.NODE_NAME)", "lock(resource: 'ralphd-ci')"),
])
def test_the_global_lock_fails(tmp_path, name, old, new):
    planted = _plant(tmp_path, JENKINSFILE, old, new, name=name)
    assert check_locks(planted), name


def test_a_latency_sensitive_shard_never_shares_a_node_with_a_heavy_io_one():
    assert check_io_exclusion(JENKINSFILE) == []


@pytest.mark.parametrize("name,old,new", [
    ("slots-named-per-build", IO_SLOT_PREFIX, "def slot = 'ralphd-io-' + env.BUILD_TAG + '-'"),
    ("slots-one-constant", IO_SLOT_PREFIX, "def slot = 'ralphd-io-'"),
    ("heavy-io-serialised", IO_HEAVY_LOCK, "lock(resource: slot + 0) {"),
    ("heavy-io-takes-every-slot", IO_HEAVY_LOCK, "lock(resource: slot + 0, extra: rest) {"),
    ("latency-takes-one-slot", IO_LATENCY_LOCK, "lock(resource: slot + 0) {"),
    ("latency-misses-slots", "for (int i = 1; i < IO_SLOTS; i++) {", "for (int i = 1; i < 2; i++) {"),
    ("too-few-slots", "@Field def IO_SLOTS = 16", "@Field def IO_SLOTS = 2"),
    ("shard-skips-the-exclusion", "              run = { ioExclusion(shard, work) }\n", ""),
    ("io-class-dropped", "io: f[13], ", ""),
])
def test_an_io_exclusion_that_lets_a_browser_beside_a_docker_host_fails(tmp_path, name, old, new):
    planted = _plant(tmp_path, JENKINSFILE, old, new, name=name)
    assert check_io_exclusion(planted), name


@pytest.mark.parametrize("name,old,new", [
    ("lane-skips-the-exclusion", "              run = { ioExclusion(lane, work) }\n", ""),
    ("gate-docker-shard-unclassed", IO_GATE_DOCKER, "io: ''"),
    ("busy-never-takes-a-slot", IO_ONE_SLOT, "if (shard.io == 'heavy-io') {"),
    ("busy-everywhere", IO_ONE_SLOT, "if (shard.io == 'heavy-io' || shard.io == 'busy') {"),
    ("component-shard-unclassed", IO_GATE_DOCKER, "io: f[3] == 'true' ? 'heavy-io' : ''"),
    ("lint-unclassed", "first: true, l2: false, io: 'busy'", "first: true, l2: false, io: ''"),
    ("unreadable-label-skips-the-slot", "return (v == null || pos[0] != toks.size()) ? true : v",
     "return (v == null || pos[0] != toks.size()) ? false : v"),
    ("worker-test-ignores-the-node", IO_ON_WORKER, "return workers ? true : false"),
    ("browser-gate-unclassed", "first: false, l2: false, io: 'latency-sensitive'", "first: false, l2: false, io: ''"),
])
def test_a_gate_stage_outside_the_io_exclusion_fails(tmp_path, name, old, new):
    planted = _plant(tmp_path, JENKINSFILE, old, new, name=name)
    assert check_io_exclusion(planted), name


def test_the_gate_workers_widen_only_the_gate_stages():
    assert check_gate_workers(JENKINSFILE) == []


@pytest.mark.parametrize("name,old,new", [
    ("gate-shard-without-workers", "return (shard.ext || shard.docker) ? own : gateLabel(own)", "return own"),
    ("gate-placed-extended-on-workers", "return (shard.ext || shard.docker) ? own : gateLabel(own)",
     "return shard.docker ? own : gateLabel(own)"),
    ("docker-gate-shard-on-workers", "return (shard.ext || shard.docker) ? own : gateLabel(own)",
     "return shard.ext ? own : gateLabel(own)"),
    ("l2-lane-on-workers", "  if (lane.l2) {\n    return dockerAgentLabel()", "  if (lane.l2) {\n    return gateLabel(dockerAgentLabel())"),
    ("lane-without-workers", "return lane.image == 'py' ? gateLabel(agentLabel()) : agentLabel()", "return agentLabel()"),
    ("browser-gate-on-workers", "return lane.image == 'py' ? gateLabel(agentLabel()) : agentLabel()",
     "return gateLabel(agentLabel())"),
    ("image-node-on-workers", "    return imageAgentLabel()\n  }\n  return lane.image", "    return gateLabel(imageAgentLabel())\n  }\n  return lane.image"),
    ("workers-replace-own", "return workers ? '(' + own + ') || (' + workers + ')' : own", "return workers ?: own"),
    ("workers-not-visited", "    labels << gateWorkerLabel()\n", ""),
    ("worker-stage-keeps-the-label-scale", ": waitScaleFor(extendedLabel())", ": waitScaleFor(label)"),
    ("worker-scale-ignores-the-node", "if (workers && onGateWorker()) {", "if (workers) {"),
    ("worker-scale-only-for-gate-stages", "if (workers && onGateWorker()) {",
     "if (workers && label.endsWith(') || (' + workers + ')') && onGateWorker()) {"),
    ("worker-scale-unread", "(params.GATE_WORKER_WAIT_SCALE ?: env.RALPHD_CI_GATE_WORKER_WAIT_SCALE ?: '').trim()", "''"),
    ("stage-scale-unlogged", WAIT_SCALE_ECHO, "// unlogged"),
])
def test_gate_workers_that_leak_or_lack_a_wheelhouse_fail(tmp_path, name, old, new):
    planted = _plant(tmp_path, JENKINSFILE, old, new, name=name)
    assert check_gate_workers(planted), name


def test_the_shard_closure_holds_only_the_per_node_l2_lock():
    assert check_shard_closure_locks(JENKINSFILE) == []


_RUN_AND_LOCK = ("              if (needsL2Lock(shard)) {\n                lock(resource: 'ralphd-l2-' + env.NODE_NAME) {\n"
                 "                  run()\n                }\n              } else {\n                run()\n              }")


@pytest.mark.parametrize("name,old,new", [
    ("build-wide-lock-around-every-shard", _RUN_AND_LOCK,
     "              lock(resource: 'ralphd-build-' + env.BUILD_TAG) {\n" + _RUN_AND_LOCK + "\n              }"),
    ("constant-lock-around-every-shard", _RUN_AND_LOCK,
     "              lock('ralphd-gate') {\n" + _RUN_AND_LOCK + "\n              }"),
    ("l2-lock-renamed-build-wide", "lock(resource: 'ralphd-l2-' + env.NODE_NAME) {\n                  run()",
     "lock(resource: 'ralphd-l2-' + env.BUILD_TAG) {\n                  run()"),
    ("second-lock-with-a-constant-resource", "                try {\n                  timeout(time: shardMinutes(shard)",
     "                lock(resource: 'ralphd-checkout') { sh 'true' }\n                try {\n                  timeout(time: shardMinutes(shard)"),
    ("lock-by-label", "lock(resource: 'ralphd-l2-' + env.NODE_NAME) {\n                  run()",
     "lock(label: 'l2', quantity: 1) {\n                  run()"),
    ("no-lock-at-all-for-the-docker-shards", "lock(resource: 'ralphd-l2-' + env.NODE_NAME) {\n                  run()\n                }",
     "run()"),
])
def test_a_build_wide_or_constant_lock_in_a_shard_closure_fails(tmp_path, name, old, new):
    planted = _plant(tmp_path, JENKINSFILE, old, new, name=name)
    assert check_shard_closure_locks(planted), name


@pytest.mark.parametrize("name,old,new", [
    ("no-retry", "  retry(count: 2) {\n    attempt++", "  if (true) {\n    attempt++"),
    ("retry-only-on-a-lost-agent", RETRY, "retry(count: 2, conditions: [agent(), nonresumable()])"),
    ("retry-more-than-once", RETRY, "retry(count: 3)"),
    pytest.param("retry-on-the-same-node-allowed", "  def asks = [otherAgentLabel(label, nodes)]", "  def asks = [label]", id='retry-on-the-same-node-allowed-def asks = [otherAgentLabel(label, failedNode)]-def asks = [label]'),
    pytest.param("excluded-node-unquoted", "' + quotedLabelAtom(nodes[i])", "' + nodes[i]", id="excluded-node-unquoted-' + quotedLabelAtom(failedNode)-' + failedNode"),
    pytest.param("exclusion-binds-to-the-last-atom", "label ==~ /[A-Za-z0-9_.-]+/ ? label : '(' + label + ')'", "label", id="exclusion-binds-to-the-last-atom-return failedNode ? '(' + label + ') && !'-return failedNode ? '' + label + ' && !'"),
    ("quote-in-a-node-name-unescaped", ".replace('\"', '\\\\\"')", ""),
    pytest.param("second-try-waits-unbounded", "      timeoutMinutes(bound) {\n        placedWithin(place, placing) {",
     "      if (true) {\n        placedWithin(place, placing) {", id="second-try-waits-unbounded-      timeout(time: bound, unit: 'MINUTES') {\n        node(asks[i]) {-      if (true) {\n        node(asks[i]) {"),
    ("no-fallback-to-the-plain-label", "    asks << label\n", ""),
    pytest.param("no-node-found-passes-silently", "error(o.name + ': no node of ' + asks.join", "echo(o.name + ': no node of ' + asks.join", id="no-node-found-passes-silently-error(o.name + ': its second try found no node-echo(o.name + ': its second try found no node"),
    pytest.param("failure-on-the-retry-node-tried-again", "if (bound <= 0 || placedOn || System.currentTimeMillis()", "if (bound <= 0 || System.currentTimeMillis()", id='failure-on-the-retry-node-tried-again-if (placedOn || System.currentTimeMillis()-if (System.currentTimeMillis()'),
    pytest.param("retry-scale-from-the-exclusion", "            held.node = placedOn\n          }) {\n            body(label)",
     "            held.node = placedOn\n          }) {\n            body(asks[i])", id='retry-scale-from-the-exclusion-          placedOn = env.NODE_NAME\n          body(label)-          placedOn = env.NODE_NAME\n          body(asks[i])'),
    ("unscheduled-first-try-retried", "      if (!failedNode) {\n        error(", "      if (false) {\n        error("),
    ("pass-on-the-retry-not-recorded",
     "      retriedStages << [stage: o.name, failed: failedNode, node: passedOn, error: firstError]\n", ""),
    ("retry-unconditionally", "      if (firstTry.cls != 'infrastructure') {", "      if (false) {"),
    ("retry-unconditionally-after-a-test-failure", "        throw firstFailure\n", "        echo 'run it again'\n"),
    ("failed-try-not-classified", "def tried = { String l -> classifiedTry(o, l, body, failure) }", "def tried = { String l -> body(l) }"),
    ("failed-try-not-recorded", "  failedTries << entry\n", ""),
    ("class-not-in-the-record", "cls: failure.cls, reason: failure.reason]", "cls: '', reason: '']"),
    ("classifier-not-run", "python ci/failure_class.py", "python ci/other.py"),
    ("failed-second-try-not-recorded", "        recordFailedTry(o, 2, held.node, failure, firstErrorLine(err))\n", ""),
    ("retry-wait-above-30-minutes", "@Field def RETRY_AGENT_MINUTES = 20\n", "@Field def RETRY_AGENT_MINUTES = 600\n"),
    pytest.param("lane-node-outside-twotries",
     "twoTries(name: lane.name, kind: (lane.id == 'lint' ? 'lint' : 'shard'), minutes: lane.minutes, label: { int attempt -> laneLabel(lane) }) { String nodeLabel ->",
     "def nodeLabel = laneLabel(lane)\n      node(nodeLabel) {", id='lane-node-outside-twotries-old15-def nodeLabel = laneLabel(lane)\n      node(nodeLabel) {'),
    ("work-before-the-lane-node", "      twoTries(name: lane.name", "      sh 'ci/jenkins-reap.sh'\n      twoTries(name: lane.name"),
    ("work-after-the-shard-node", "        }\n      }\n    }\n  }\n}\n\n// A fixed lane",
     "        }\n        sh 'true'\n      }\n    }\n  }\n}\n\n// A fixed lane"),
    ("shard-stage-inside-the-node",
     "    stage(shard.id) {\n      catchError(buildResult: 'FAILURE', stageResult: 'FAILURE') {\n",
     "    catchError(buildResult: 'FAILURE', stageResult: 'FAILURE') {\n      stage(shard.id) {\n"),
    ("shard-body-unbounded", "timeout(time: shardMinutes(shard), unit: 'MINUTES') {", "if (true) {"),
    pytest.param("image-step-not-retried",
     "twoTries(name: 'Prepare images', kind: 'images', minutes: IMAGE_MINUTES, label: { int attempt -> imageAgentLabel() }) { String nodeLabel ->",
     "node(imageAgentLabel()) {", id='image-step-not-retried-old20-node(imageAgentLabel()) {'),
    pytest.param("prepare-node-not-retried",
     "twoTries(name: 'Prepare', kind: 'prepare', minutes: PREPARE_MINUTES, label: { int attempt -> agentLabel() }) { String nodeLabel ->",
     "node(agentLabel()) {", id='prepare-node-not-retried-old21-node(agentLabel()) {'),
    pytest.param("wheelhouse-visit-not-retried",
     "twoTries(name: 'Prepare wheelhouse (' + label + ')', kind: 'wheelhouse', minutes: OTHER_WHEELHOUSE_MINUTES, boundFirst: true,\n"
     "               label: { int attempt -> label }) { String nodeLabel ->", "node(label) {", id='wheelhouse-visit-not-retried-old22-node(label) {'),
    ("retried-stash-listed-twice", "  if (!stashNames.contains(name)) {\n    stashNames << name\n  }", "  stashNames << name"),
    ("prepare-retry-doubles-the-plan", "                  gate << [id: f[0]", "                  planShards << [id: f[0]"),
])
def test_a_retry_that_is_not_once_on_another_agent_fails(tmp_path, name, old, new):
    planted = _plant(tmp_path, JENKINSFILE, old, new, name=name)
    assert check_one_retry_on_another_agent(planted), name


@pytest.mark.parametrize("name,old,new", [
    ("fallback-ignored", "attempt > 1 && fallbackLabel()", "false"),
    ("retry-on-the-fallback-label-even-when-empty", "attempt > 1 && fallbackLabel()", "attempt > 1"),
    ("first-try-on-the-fallback-label", "attempt > 1 && fallbackLabel()", "fallbackLabel()"),
    ("shard-ignores-its-attempt", "label: { int attempt -> shardAttemptLabel(shard, attempt) }", "label: { int attempt -> shardLabel(shard) }"),
    ("label-asked-for-the-first-try-only", "o.label.call(attempt)", "o.label.call(1)"),
    ("no-fallback-parameter", "string(name: 'FALLBACK_AGENT_LABEL', defaultValue: ''",
     "string(name: 'FALLBACK_AGENT_LABEL', defaultValue: 'x'"),
    ("fallback-not-prepared", "    labels << fallbackLabel()\n", ""),
])
def test_a_fallback_label_that_is_ignored_or_used_when_empty_fails(tmp_path, name, old, new):
    planted = _plant(tmp_path, JENKINSFILE, old, new, name=name)
    assert check_fallback_label(planted), name


def test_a_retry_around_the_whole_gate_fails(tmp_path):
    planted = _plant(tmp_path, JENKINSFILE, "          parallel branches\n",
                     f"          {RETRY} {{\n            parallel branches\n          }}\n")
    assert check_one_retry_on_another_agent(planted)


@pytest.mark.parametrize("name,old,new", [
    ("no-max-worker-restart", " --max-worker-restart=2 --timeout=120 --durations=15 --alluredir=\"allure-results-$id\"",
     " --timeout=120 --durations=15 --alluredir=\"allure-results-$id\""),
    ("no-per-lane-timeout", " --timeout=120 --durations=15 --alluredir=\"allure-results-$id\"",
     " --durations=15 --alluredir=\"allure-results-$id\""),
])
def test_missing_f6_flags_fail(tmp_path, name, old, new):
    planted = _plant(tmp_path, TIER_SCRIPT, old, new, name=name)
    assert check_f6_flags(planted), name


@pytest.mark.parametrize("name,source,old,new", [
    ("jenkinsfile-hard-codes-cpus-and-memory", JENKINSFILE, "def opts = '--shard-sizing --pids-limit=4096'",
     "def opts = '--cpus=4 --memory=12g --pids-limit=4096'"),
    ("jenkinsfile-drops-the-cpus-parameter", JENKINSFILE, "string(name: 'SHARD_CPUS'", "string(name: 'SHARD_CPUZ'"),
    ("jenkinsfile-does-not-hand-the-workers-on", JENKINSFILE, "'SHARD_WORKERS=' + (params.SHARD_WORKERS ?: '')",
     "'SHARD_WORKERS='"),
    ("lane-script-hard-codes-the-docker-options", LANE_SCRIPT,
     'set -- "--cpus=$shard_cpus" "--memory=$shard_memory" "$@"',
     'set -- "--cpus=4" "--memory=12g" "$@"'),
    ("lane-script-ignores-the-cpus-input", LANE_SCRIPT, "shard_cpus=${SHARD_CPUS:-4}", "shard_cpus=4"),
    ("lane-script-default-memory-changes", LANE_SCRIPT, "shard_memory=${SHARD_MEMORY:-12g}",
     "shard_memory=${SHARD_MEMORY:-16g}"),
    ("lane-script-hard-codes-the-workers", LANE_SCRIPT, "shard_workers=${SHARD_WORKERS:-4}", "shard_workers=4"),
    ("lane-script-accepts-any-memory-string", LANE_SCRIPT, "    b|k|m|g) ;;\n    *) echo",
     "    *) ;;\n    *) echo"),
    ("lane-script-does-not-pass-the-workers-in", LANE_SCRIPT, "-e SHARD_COUNT -e SHARD_WORKERS", "-e SHARD_COUNT"),
    ("tier-script-hard-codes-n", TIER_SCRIPT, 'workers=(-n "${SHARD_WORKERS:-4}" --dist loadfile)',
     "workers=(-n 4 --dist loadfile)"),
])
def test_a_shard_sized_by_a_hard_coded_value_fails(tmp_path, name, source, old, new):
    planted = _plant(tmp_path, source, old, new, name=name)
    jenkinsfile = planted if source == JENKINSFILE else JENKINSFILE
    lane = planted if source == LANE_SCRIPT else LANE_SCRIPT
    tier = planted if source == TIER_SCRIPT else TIER_SCRIPT
    assert check_shard_sizing_comes_from_per_shard_inputs(jenkinsfile, lane, tier), name


# The node-health step of the shard closure, between its clean checkout and the lane (docs/ci.md "Node health").
HEALTH_STEP = (
    "                    // The health of the node first (ci/node-health, docs/ci.md \"Node health\"), before the reap\n"
    "                    // that asks the daemon: a daemon that does not answer, a full disk or memory, a throttled\n"
    "                    // dockerd fails this try now, with status 75.\n"
    "                    sh nodeHealthCommand(shard)\n"
)


@pytest.mark.parametrize("name,old,new", [
    ("no-checkout", "                    checkout scm\n", ""),
    ("no-clean", "                    sh 'git clean -ffdxq'\n", ""),
    ("no-handback", "                    sh 'ci/jenkins-reap.sh'\n                    sh 'git clean", "                    sh 'git clean"),
    ("clean-after-the-run", "                    sh 'git clean -ffdxq'\n                    withEnv(['WHEELHOUSE=' + wheelhousePath()]) {\n                      sh shardCommand(shard)\n                    }\n",
     "                    withEnv(['WHEELHOUSE=' + wheelhousePath()]) {\n                      sh shardCommand(shard)\n                    }\n                    sh 'git clean -ffdxq'\n"),
    ("no-health-check", HEALTH_STEP, ""),
    ("reap-before-the-health-check", HEALTH_STEP + "                    sh 'ci/jenkins-reap.sh'\n",
     "                    sh 'ci/jenkins-reap.sh'\n" + HEALTH_STEP),
    pytest.param("stash-not-in-finally", "                } finally {\n                  stashLane(shard.id)\n                }",
     "                } finally {\n                  echo 'done'\n                }\n                stashLane(shard.id)", id='stash-not-in-finally-                } finally {\n                  stashLane(shard.id)\n                }-new4'),
    pytest.param("bound-after-checkout", "                  timeout(time: shardMinutes(shard), unit: 'MINUTES') {\n                    checkout scm\n",
     "                  checkout scm\n                  timeout(time: shardMinutes(shard), unit: 'MINUTES') {\n", id='bound-after-checkout-old5-new5'),
    ("stash-drops-coverage", ".coverage.*,", ""),
    ("pass-not-recorded", "                  shardResults[shard.id] = 'passed'\n", ""),
])
def test_a_shard_closure_without_checkout_and_clean_fails(tmp_path, name, old, new):
    planted = _plant(tmp_path, JENKINSFILE, old, new, name=name)
    assert check_shard_closure(planted), name


@pytest.mark.parametrize("name,source,old,new", [
    ("shared-coverage-file", TIER_SCRIPT, 'COVERAGE_FILE="$PWD/.coverage.$id"', 'COVERAGE_FILE="$PWD/.coverage"'),
    ("no-coverage-collected", TIER_SCRIPT, " --cov=ralphd", ""),
    ("controller-skips-coverage", JENKINSFILE, "ci/jenkins-coverage.sh", "ci/jenkins-nothing.sh"),
])
def test_a_shared_coverage_file_name_fails(tmp_path, name, source, old, new):
    planted = _plant(tmp_path, source, old, new, name=name)
    if source is TIER_SCRIPT:
        assert check_per_shard_coverage_files(JENKINSFILE, planted), name
    else:
        assert check_per_shard_coverage_files(planted, TIER_SCRIPT), name


def test_the_images_are_built_once_in_prepare_through_imageset():
    assert check_images_are_built_once_through_imageset(
        JENKINSFILE, TIER_SCRIPT, LANE_SCRIPT, REPO / "ci" / "jenkins-images.sh") == []


def test_the_venvs_are_made_offline_from_the_wheelhouse():
    assert check_installs_come_from_the_offline_wheelhouse(
        JENKINSFILE, TIER_SCRIPT, LANE_SCRIPT, VENV_SCRIPT, WHEELHOUSE_PY) == []


IMAGES_SCRIPT = REPO / "ci" / "jenkins-images.sh"


def test_a_planted_prepare_that_builds_an_image_outside_imageset_fails(tmp_path):
    planted = _plant(tmp_path, JENKINSFILE, "          prepareImages()\n",
                     "          sh 'docker build -t planted ci/browser'\n          prepareImages()\n", name="prepare-builds")
    problems = check_images_are_built_once_through_imageset(planted, TIER_SCRIPT, LANE_SCRIPT, IMAGES_SCRIPT)
    assert any("Prepare stage builds an image outside ImageSet" in p for p in problems), problems
    planted = _plant(tmp_path, IMAGES_SCRIPT, 'docker_cli=$(command -v docker)\n',
                     'docker build -t planted ci/browser\ndocker_cli=$(command -v docker)\n',
                     name="images-script-builds")
    problems = check_images_are_built_once_through_imageset(JENKINSFILE, TIER_SCRIPT, LANE_SCRIPT, planted)
    assert any("outside ImageSet" in p for p in problems), problems


@pytest.mark.parametrize("name,old,new", [
    # The rejected shapes: the image step run twice, or holding a node while it may wait on the images job.
    ("prepare-builds-on-two-nodes", "          prepareImages()\n",
     "          prepareImages()\n          if (dockerAgentLabel() != agentLabel()) {\n"
     "            node(dockerAgentLabel()) {\n              checkout scm\n              prepareImages()\n"
     "            }\n          }\n"),
    ("image-step-inside-a-node", "          prepareImages()\n",
     "          node(agentLabel()) {\n            prepareImages()\n          }\n"),
    ("prepare-holds-a-stage-agent", "      agent none\n      steps {\n        script {\n          // A Prepare that fails",
     "      agent { label agentLabel() }\n      steps {\n        script {\n          // A Prepare that fails"),
    ("images-job-awaited-in-a-node", "  onImageAgent {\n    missing = missingImages(plats)\n    if (missing) {",
     "  onImageAgent {\n    build job: imagesJob(), wait: true\n    missing = missingImages(plats)\n    if (missing) {"),
    ("image-step-on-two-nodes-at-once", "      checkout scm\n      sh 'ci/jenkins-reap.sh'\n      sh 'git clean -ffdxq'\n      body()\n",
     "      checkout scm\n      sh 'ci/jenkins-reap.sh'\n      sh 'git clean -ffdxq'\n      node(agentLabel()) {\n        body()\n      }\n"),
    ("browser-lane-off-the-image-agent", "  if (lane.image != 'py' && !imageRegistry()) {\n    return imageAgentLabel()\n  }\n", ""),
    ("lane-label-bypassed", "label: { int attempt -> laneLabel(lane) }", "label: { int attempt -> agentLabel() }"),
])
def test_a_planted_prepare_that_builds_an_image_on_two_nodes_fails(tmp_path, name, old, new):
    planted = _plant(tmp_path, JENKINSFILE, old, new, name=name)
    assert check_images_are_built_once_through_imageset(planted, TIER_SCRIPT, LANE_SCRIPT, IMAGES_SCRIPT), name


@pytest.mark.parametrize("name,source,old,new", [
    ("shard-arm-builds", TIER_SCRIPT, '    scripts/run_bounded.sh 300 "venv build" -- ci/jenkins-venv.sh\n    export PATH',
     '    docker build -t planted ci/browser\n    scripts/run_bounded.sh 300 "venv build" -- ci/jenkins-venv.sh\n    export PATH'),
    ("shard-command-builds", JENKINSFILE, "  def image = imageExpr('py')\n",
     "  def image = imageExpr('py')\n  sh 'ci/jenkins-image.sh docker-tier'\n"),
    ("lane-script-builds", LANE_SCRIPT, 'docker run --rm --init', 'docker build -t planted .\ndocker run --rm --init'),
    ("lane-allows-a-build-in-the-session", LANE_SCRIPT, "-e RALPHD_L2_NO_BUILD=1 ", ""),
])
def test_a_planted_shard_stage_that_builds_an_image_fails(tmp_path, name, source, old, new):
    planted = _plant(tmp_path, source, old, new, name=name)
    files = {"jenkinsfile": JENKINSFILE, "tier": TIER_SCRIPT, "lane": LANE_SCRIPT}
    for key, original in (("jenkinsfile", JENKINSFILE), ("tier", TIER_SCRIPT), ("lane", LANE_SCRIPT)):
        if original == source:
            files[key] = planted
    assert check_images_are_built_once_through_imageset(
        files["jenkinsfile"], files["tier"], files["lane"], IMAGES_SCRIPT), name


@pytest.mark.parametrize("name,source,old,new", [
    ("shard-installs-from-an-index", TIER_SCRIPT,
     '    scripts/run_bounded.sh 300 "venv build" -- ci/jenkins-venv.sh\n    export PATH',
     '    python3 -m venv .venv\n    .venv/bin/python -m pip install -e ".[dev]"\n    export PATH'),
    ("lint-lane-installs-from-an-index", TIER_SCRIPT,
     '    scripts/run_bounded.sh 180 "lint venv build" -- ci/jenkins-venv.sh\n',
     '    .venv/bin/python -m pip install "ruff>=0.4" -e .\n'),
    ("browser-lane-installs-from-an-index", TIER_SCRIPT,
     '    scripts/run_bounded.sh 600 "venv build" -- ci/jenkins-venv.sh\n    export PATH',
     '    pip install -e ".[dev]"\n    export PATH'),
    ("venv-script-drops-the-wheelhouse", VENV_SCRIPT, '--wheelhouse "$WHEELHOUSE"', '--wheelhouse /nowhere'),
    ("wheelhouse-install-reaches-the-index", WHEELHOUSE_PY, 'offline = ["--no-index", "--find-links", str(wheelhouse), "--quiet"]',
     'offline = ["--find-links", str(wheelhouse), "--quiet"]'),
    ("project-install-reaches-the-index", WHEELHOUSE_PY, '_run([py, "-m", "pip", "install", *offline, "--no-deps"',
     '_run([py, "-m", "pip", "install", "--no-deps"'),
    ("shard-without-a-wheelhouse", JENKINSFILE, "withEnv(['WHEELHOUSE=' + wheelhousePath()]) {\n                      sh shardCommand(shard)",
     "withEnv(['WHEELHOUSE=']) {\n                      sh shardCommand(shard)"),
    ("lane-does-not-mount-it", LANE_SCRIPT, '-v "$WHEELHOUSE:$WHEELHOUSE:ro" -e WHEELHOUSE', '-e WHEELHOUSE'),
    ("prepare-does-not-build-it", JENKINSFILE, "lock').trim()\n                sh 'ci/jenkins-wheelhouse.sh build'\n", "lock').trim()\n"),
])
def test_a_planted_shard_stage_or_lane_that_installs_without_the_offline_wheelhouse_fails(
        tmp_path, name, source, old, new):
    planted = _plant(tmp_path, source, old, new, name=name)
    paths = {"jenkinsfile": JENKINSFILE, "tier": TIER_SCRIPT, "lane": LANE_SCRIPT,
             "venv": VENV_SCRIPT, "py": WHEELHOUSE_PY}
    for key, original in list(paths.items()):
        if original == source:
            paths[key] = planted
    assert check_installs_come_from_the_offline_wheelhouse(
        paths["jenkinsfile"], paths["tier"], paths["lane"], paths["venv"], paths["py"]), name


def test_the_wheelhouse_is_delivered_per_architecture():
    assert check_wheelhouse_is_delivered_per_architecture(JENKINSFILE, WHEELHOUSE_SH) == []


@pytest.mark.parametrize("name,source,old,new", [
    ("prepare-skips-the-other-labels", JENKINSFILE, "          prepareOtherWheelhouses(prepared)\n", ""),
    ("one-stash-for-every-architecture", JENKINSFILE,
     "stash name: sh(returnStdout: true, script: 'ci/jenkins-wheelhouse.sh stash-name').trim(),\n                      includes",
     "stash name: 'wheelhouse',\n                      includes"),
    ("other-labels-never-visited", JENKINSFILE, "label: { int attempt -> label }) {", "label: { int attempt -> agentLabel() }) {"),
    ("other-label-first-wait-unbounded", JENKINSFILE, "boundFirst: true,", "boundFirst: false,"),
    ("every-arch-assumed-prepared", JENKINSFILE, "      if (!prepared[arch]) {", "      if (true) {"),
    ("docker-label-not-a-stage-label", JENKINSFILE, "[agentLabel(), dockerAgentLabel(), imageAgentLabel()]", "[agentLabel()]"),
    ("arm64-label-not-a-stage-label", JENKINSFILE, "    labels << params.ARM64_AGENT_LABEL.trim()\n", ""),
    ("lane-labels-not-stage-labels", JENKINSFILE, "    labels << laneLabel(lanes[i])\n", ""),
    # Cases of the same rule the review finding did not list: a shard retried on the fallback
    # label (another architecture's pool) finds its wheelhouse, and a label whose node is never
    # scheduled fails Prepare by name instead of holding it with no wheelhouse delivered.
    ("fallback-label-not-a-stage-label", JENKINSFILE, "    labels << fallbackLabel()\n", ""),
    ("other-label-visit-unbounded", JENKINSFILE,
     "      timeout(time: OTHER_WHEELHOUSE_MINUTES, unit: 'MINUTES') {\n",
     "      if (true) {\n"),
    ("other-label-bound-above-30-minutes", JENKINSFILE,
     "@Field def OTHER_WHEELHOUSE_MINUTES = 30\n", "@Field def OTHER_WHEELHOUSE_MINUTES = 240\n"),
    ("other-label-failure-unnamed", JENKINSFILE,
     "      error('Prepare could not prepare the wheelhouse of the stage label named ' + label",
     "      echo('Prepare could not prepare the wheelhouse of the stage label named ' + label"),
    ("shard-unstashes-a-fixed-name", JENKINSFILE,
     "unstash sh(returnStdout: true, script: 'ci/jenkins-wheelhouse.sh stash-name').trim()", "unstash 'wheelhouse-amd64'"),
    ("unprepared-arch-passes-silently", JENKINSFILE, "      error('no ' + arch", "      echo('no ' + arch"),
    ("stage-wipes-the-other-stash", WHEELHOUSE_SH, "    mkdir -p \"$ws/.wheelhouse-stash\"\n    if",
     "    rm -rf \"$ws/.wheelhouse-stash\"\n    mkdir -p \"$ws/.wheelhouse-stash\"\n    if"),
    ("stash-name-ignores-the-arch", WHEELHOUSE_SH, 'echo "wheelhouse-$arch"', 'echo "wheelhouse"'),
    ("no-arch-command", WHEELHOUSE_SH, "\n  arch)\n", "\n  architecture)\n"),
])
def test_a_planted_wheelhouse_that_is_not_delivered_per_architecture_fails(tmp_path, name, source, old, new):
    planted = _plant(tmp_path, source, old, new, name=name)
    jenkinsfile = planted if source == JENKINSFILE else JENKINSFILE
    script = planted if source == WHEELHOUSE_SH else WHEELHOUSE_SH
    assert check_wheelhouse_is_delivered_per_architecture(jenkinsfile, script), name


def _ci_tree(tmp_path: Path, name: str, plant: tuple[str, str, str] | None = None) -> Path:
    """A copy of ci/*.sh, with one script's text replaced (plant = script name, old, new)."""
    out = tmp_path / f"{name}-ci"
    out.mkdir()
    for script in (REPO / "ci").glob("*.sh"):
        text = script.read_text()
        if plant and script.name == plant[0]:
            assert plant[1] in text, f"{name}: anchor {plant[1]!r} not found in {script.name}"
            text = text.replace(plant[1], plant[2], 1)
        (out / script.name).write_text(text)
    return out


def test_only_prepare_builds_a_wheelhouse():
    assert check_only_prepare_builds_a_wheelhouse(JENKINSFILE, REPO / "ci") == []


@pytest.mark.parametrize("name,script,old,new", [
    # The second review finding's own case: the Arm64 worker built its own on its agent.
    ("arm64-worker-builds-its-own", "jenkins-arm64-worker.sh", "refs=$(ci/jenkins-images.sh)",
     "ci/jenkins-wheelhouse.sh build >/dev/null\nrefs=$(ci/jenkins-images.sh)"),
    # Cases of the same rule the finding did not list.
    ("image-step-builds-its-own", "jenkins-images.sh", "wh=$(ci/jenkins-wheelhouse.sh locate)",
     "wh=$(ci/jenkins-wheelhouse.sh build)"),
    ("coverage-falls-back-to-a-build", "jenkins-coverage.sh",
     ': "${WHEELHOUSE:?the wheelhouse the controller installs coverage from}"',
     'WHEELHOUSE=${WHEELHOUSE:-$(ci/jenkins-wheelhouse.sh build)}'),
    ("tier-builds-in-the-lane", "jenkins-tier.sh", "set -euo pipefail\n",
     "set -euo pipefail\npython3 ci/wheelhouse.py build --root . --out /tmp/wh\n"),
])
def test_a_planted_ci_script_that_builds_its_own_wheelhouse_fails(tmp_path, name, script, old, new):
    problems = check_only_prepare_builds_a_wheelhouse(JENKINSFILE, _ci_tree(tmp_path, name, (script, old, new)))
    assert problems == [f"ci/{script} builds a wheelhouse instead of locating Prepare's"], name


@pytest.mark.parametrize("name,old,new", [
    ("shard-builds-on-a-cold-agent", "      error('no ' + arch",
     "      sh 'ci/jenkins-wheelhouse.sh build'\n      error('no ' + arch"),
    ("arm64-stage-builds-before-the-worker", "                sh 'ci/jenkins-arm64-worker.sh'\n",
     "                sh 'ci/jenkins-wheelhouse.sh build'\n                sh 'ci/jenkins-arm64-worker.sh'\n"),
    ("controller-builds-for-coverage", "          catchError(buildResult: 'UNSTABLE', stageResult: 'FAILURE') {\n            withEnv",
     "          sh 'ci/jenkins-wheelhouse.sh build'\n          catchError(buildResult: 'UNSTABLE', stageResult: 'FAILURE') {\n            withEnv"),
])
def test_a_planted_stage_that_builds_its_own_wheelhouse_fails(tmp_path, name, old, new):
    problems = check_only_prepare_builds_a_wheelhouse(_plant(tmp_path, JENKINSFILE, old, new, name=name), REPO / "ci")
    assert len(problems) == 1 and "builds a wheelhouse outside Prepare" in problems[0], (name, problems)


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
FAKE_BOUNDED = r"""#!/usr/bin/env bash
printf 'bounded %s\n' "$1" >> "$FAKE_CALL_LOG"
shift 2
[ "${1-}" = -- ] && shift
"$@"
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


# --- the lint lane runs the layout guard ------------------------------------------------------
# The lint tier is run (`ci/jenkins-tier.sh lint`) in a scratch tree: ruff is a stub that passes
# (or fails), the bound runs its command, and the python is the real one, so the real
# ci/check_layout.py and tests/tier_layers.py judge the planted tree. A misplaced test module or
# a layer marker that contradicts its directory must fail the lane although ruff passed, and a
# clean tree must pass.

LAYOUT_SCRIPT = REPO / "ci" / "check_layout.py"
# Distinct basenames: the lint lane's collect-only session imports them in one rootdir.
LAYOUT_OK = {"tests/unit/test_fine_unit.py": "import pytest\n\n\n@pytest.mark.unit\ndef test_a():\n    pass\n",
             "tests/component/engine/test_fine_component.py": "def test_b():\n    pass\n",
             "tests/e2e/test_fine_e2e.py": "import pytest\n\npytestmark = pytest.mark.e2e\n"}
LAYOUT_BAD = {
    # The review finding's own cases.
    "flat-test-module": {"tests/test_flat.py": "def test_a():\n    pass\n"},
    "contradictory-decorator": {"tests/unit/test_x.py": "import pytest\n\n\n@pytest.mark.e2e\ndef test_a():\n    pass\n"},
    # Cases of the same rule the finding did not list.
    "component-module-in-an-unknown-area": {"tests/component/nonsense/test_x.py": "def test_a():\n    pass\n"},
    "contradictory-pytestmark-below-e2e": {"tests/component/hub/test_x.py": "import pytest\n\npytestmark = pytest.mark.unit\n"},
    "contradictory-parametrize-mark": {"tests/e2e/test_x.py": (
        "import pytest\n\n\n@pytest.mark.parametrize('n', [pytest.param(1, marks=pytest.mark.component)])\n"
        "def test_a(n):\n    pass\n")},
    "test-module-in-a-first-party-directory": {"scripts/test_stray.py": "def test_a():\n    pass\n"},
    "test-module-under-a-tests-subdirectory-outside-the-layers": {"tests/flows/test_x.py": "def test_a():\n    pass\n"},
    # The second finding's case: the marker generator imported directly (`from pytest import mark`).
    "contradictory-decorator-through-an-imported-mark": {
        "tests/unit/test_x.py": "from pytest import mark\n\n\n@mark.e2e\ndef test_a():\n    pass\n"},
    # Cases of the same rule (whatever spelling reaches the marker) that finding did not list.
    "contradictory-pytestmark-through-mark-gen": {
        "tests/component/hub/test_x.py": "from _pytest.mark import MARK_GEN as G\n\npytestmark = [G.e2e]\n"},
    "contradictory-marker-through-getattr-on-a-bound-name": {
        "tests/e2e/test_x.py": "import pytest\n\nM = pytest.mark\nUNIT = getattr(M, 'un' + 'it')\n\n\n@UNIT\ndef test_a():\n    pass\n"},
    "contradictory-marker-added-at-run-time": {
        "tests/unit/test_x.py": "def test_a(request):\n    request.node.add_marker('component')\n"},
    "contradictory-marker-built-from-the-mark-class": {
        "tests/unit/test_x.py": ("from _pytest.mark.structures import Mark, MarkDecorator\n\n"
                                 "pytestmark = MarkDecorator(Mark('e2e', (), {}))\n")},
    # The third finding's case: a conftest applies the marker at collection through a bound
    # method alias. The source analysis does not follow it; the collect-only session (lint's
    # `ci/check_layout.py --collect`) reads the marker off the collected item. The test module
    # is named first because the lane names the item that carries the marker.
    "contradictory-marker-through-a-bound-add-marker-alias": {
        "tests/unit/verification/test_aliased_runtime_marker.py": "def test_marked_during_collection():\n    pass\n",
        "tests/unit/verification/conftest.py": (
            "def pytest_collection_modifyitems(items):\n    for item in items:\n"
            "        add_marker = item.add_marker\n        add_marker('e2e')\n")},
    # Cases of the same rule (a marker applied at collection, however it is reached) that the
    # finding did not list.
    "contradictory-marker-through-operator-methodcaller": {
        "tests/e2e/test_y.py": "def test_y():\n    pass\n",
        "tests/e2e/conftest.py": (
            "import operator\n\n\ndef pytest_itemcollected(item):\n"
            "    operator.methodcaller('add_marker', 'component')(item)\n")},
    "contradictory-marker-named-through-a-dict-lookup": {
        "tests/component/hub/test_y.py": "def test_y():\n    pass\n",
        "tests/component/hub/conftest.py": (
            "NAMES = {'far': 'e2e'}\n\n\ndef pytest_collection_modifyitems(items):\n"
            "    for item in items:\n        item.add_marker(NAMES['far'])\n")},
    "contradictory-marker-from-a-conftest-outside-the-layers": {
        "tests/component/hub/test_y.py": "def test_y():\n    pass\n",
        "tests/conftest.py": (
            "def pytest_collection_modifyitems(items):\n    for item in items:\n"
            "        if '/component/' in item.nodeid:\n            item.add_marker('unit')\n")},
    # Two more of the same rule: a bound method reached through functools.partial in the last
    # collection hook (pytest_collection_finish), and a Mark appended to the item's own_markers
    # without add_marker at all.
    "contradictory-marker-through-a-partial-in-collection-finish": {
        "tests/unit/test_z.py": "def test_z():\n    pass\n",
        "tests/unit/conftest.py": (
            "import functools\n\n\ndef pytest_collection_finish(session):\n"
            "    for item in session.items:\n        functools.partial(item.add_marker, 'e' + '2e')()\n")},
    "contradictory-marker-appended-to-own-markers": {
        "tests/e2e/test_z.py": "def test_z():\n    pass\n",
        "tests/e2e/conftest.py": (
            "import pytest\n\n\ndef pytest_itemcollected(item):\n"
            "    item.own_markers.append(getattr(pytest.mark, 'comp' + 'onent').mark)\n")},
}
# The cases only the collect-only session sees: the lane must name the item (`<module>::...`) and
# say it carries the marker at collection, not merely fail.
LAYOUT_BAD_AT_COLLECTION = {
    "contradictory-marker-through-a-bound-add-marker-alias",
    "contradictory-marker-through-operator-methodcaller",
    "contradictory-marker-named-through-a-dict-lookup",
    "contradictory-marker-from-a-conftest-outside-the-layers",
    "contradictory-marker-through-a-partial-in-collection-finish",
    "contradictory-marker-appended-to-own-markers",
}
FAKE_RUFF = "#!/usr/bin/env bash\necho \"ruff stub: ${FAKE_RUFF_STATUS:-0}\"\nexit \"${FAKE_RUFF_STATUS:-0}\"\n"
FAKE_VENV = "#!/usr/bin/env bash\nexit 0\n"
FAKE_PYTHON_REAL = '#!/usr/bin/env bash\nexec "$REAL_PYTHON" "$@"\n'


def run_lint_tier(tier_script: Path, root: Path, tree: Mapping[str, str], ruff_status: int = 0,
                  layout_script: Path = LAYOUT_SCRIPT) -> tuple[int, str]:
    """Run ``tier_script lint`` in a scratch checkout holding ``tree``; its exit status and the
    lane's combined output (and ruff-report.txt, which the CI summary shows)."""
    root.mkdir(parents=True)
    for rel, text in {"ci/jenkins-tier.sh": tier_script.read_text(),
                      "ci/check_layout.py": layout_script.read_text(),
                      "tests/tier_layers.py": (REPO / "tests" / "tier_layers.py").read_text(),
                      "tests/tier_dump.py": (REPO / "tests" / "tier_dump.py").read_text(),
                      "ci/jenkins-venv.sh": FAKE_VENV,
                      "scripts/run_bounded.sh": FAKE_BOUNDED.replace(
                          'printf \'bounded %s\\n\' "$1" >> "$FAKE_CALL_LOG"\n', ""),
                      ".venv/bin/ruff": FAKE_RUFF,
                      ".venv/bin/python": FAKE_PYTHON_REAL,
                      **tree}.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        if rel.startswith((".venv/", "scripts/")) or rel.endswith(".sh"):
            path.chmod(0o755)
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(root), "LC_ALL": "C",
           "FAKE_RUFF_STATUS": str(ruff_status), "REAL_PYTHON": sys.executable}
    done = subprocess.run(["bash", "ci/jenkins-tier.sh", "lint"], cwd=root, env=env,
                          capture_output=True, text=True, timeout=120)
    report = root / "ruff-report.txt"
    return done.returncode, done.stdout + done.stderr + (report.read_text() if report.exists() else "")


def check_lint_runs_the_layout_guard(tier_script: Path, root: Path, layout_script: Path = LAYOUT_SCRIPT,
                                     first_problem: bool = False) -> list[str]:
    """What is wrong with the lint lane `tier_script` runs: empty when it passes a clean tree and
    fails every LAYOUT_BAD tree (and ruff failing). With `first_problem` it returns at the first
    problem found (a planted lane needs only one), trying the collect-only cases first."""
    problems = []
    status, out = run_lint_tier(tier_script, root / "clean", LAYOUT_OK, layout_script=layout_script)
    if status != 0:
        problems.append(f"lint fails ({status}) on a tree whose tests are all placed correctly: {out[-400:]}")
    order = sorted(LAYOUT_BAD, key=lambda n: n not in LAYOUT_BAD_AT_COLLECTION)
    for name, tree in ((n, LAYOUT_BAD[n]) for n in order):
        if first_problem and problems:
            return problems
        status, out = run_lint_tier(tier_script, root / name, {**LAYOUT_OK, **tree}, layout_script=layout_script)
        if status == 0:
            problems.append(f"lint passes (ruff passing) on a tree with a layout problem: {name}")
        elif next(iter(tree)) not in out:
            problems.append(f"lint fails on {name} but does not name {next(iter(tree))}: {out[-400:]}")
        elif name in LAYOUT_BAD_AT_COLLECTION and not any(
                line.strip().startswith(f"{next(iter(tree))}::") and "marker at collection" in line
                for line in out.splitlines()):
            problems.append(f"lint fails on {name} but not because the item carries the marker: {out[-400:]}")
    if first_problem and problems:
        return problems
    status, out = run_lint_tier(tier_script, root / "ruff-fails", LAYOUT_OK, ruff_status=1, layout_script=layout_script)
    if status == 0:
        problems.append("lint passes although ruff failed")
    status, out = run_lint_tier(tier_script, root / "both-fail", {**LAYOUT_OK, **LAYOUT_BAD["flat-test-module"]},
                                ruff_status=1, layout_script=layout_script)
    if status == 0 or "tests/test_flat.py" not in out:
        problems.append("lint does not report the layout problem when ruff also fails")
    return problems


def test_the_lint_lane_runs_the_layout_guard_and_fails_on_a_layout_problem_when_ruff_passes(tmp_path):
    assert check_lint_runs_the_layout_guard(TIER_SCRIPT, tmp_path) == []


@pytest.mark.parametrize("name,old,new", [
    ("layout-guard-removed", '    scripts/run_bounded.sh 180 "layout guard" -- .venv/bin/python ci/check_layout.py 2>&1 | tee -a ruff-report.txt || status=1\n', ""),
    ("layout-guard-failure-swallowed", "ci/check_layout.py 2>&1 | tee -a ruff-report.txt || status=1", "ci/check_layout.py 2>&1 | tee -a ruff-report.txt || true"),
    ("layout-guard-replaced-by-an-echo", ".venv/bin/python ci/check_layout.py", "echo ci/check_layout.py"),
    ("layout-guard-points-at-nothing", "ci/check_layout.py 2>&1", "ci/no_such_layout.py 2>&1 || true; true 2>&1"),
    ("collected-layout-guard-removed", '    scripts/run_bounded.sh 180 "layout guard, collected markers" -- .venv/bin/python ci/check_layout.py --collect 2>&1 | tee -a ruff-report.txt || status=1\n', ""),
    ("collected-layout-guard-failure-swallowed", "ci/check_layout.py --collect 2>&1 | tee -a ruff-report.txt || status=1", "ci/check_layout.py --collect 2>&1 | tee -a ruff-report.txt || true"),
    ("exit-status-dropped", '    exit "$status"\n', "    exit 0\n"),
    ("exit-before-the-layout-guard", '    status=0\n', '    status=0\n    exit 0\n'),
    ("lint-arm-shadowed-by-an-empty-arm", "  lint)\n", "  lint|lint-layout)\n    ;;\n\n  lint)\n"),
])
def test_a_planted_lint_lane_that_stops_invoking_the_layout_guard_fails(tmp_path, name, old, new):
    planted = _plant(tmp_path, TIER_SCRIPT, old, new, name=name)
    assert check_lint_runs_the_layout_guard(planted, tmp_path / "run", first_problem=True), name


@pytest.mark.parametrize("name,old,new", [
    ("blind", "problems = collected_layer_contradictions(root) if collect else layout_problems(root)",
     "problems = []"),
    ("blind-to-collected-markers", "problems = collected_layer_contradictions(root) if collect",
     "problems = [] if collect"),
])
def test_a_layout_script_that_always_passes_fails_the_lint_check(tmp_path, name, old, new):
    planted = _plant(tmp_path, LAYOUT_SCRIPT, old, new, name=name)
    assert check_lint_runs_the_layout_guard(TIER_SCRIPT, tmp_path / "run", planted, first_problem=True)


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
