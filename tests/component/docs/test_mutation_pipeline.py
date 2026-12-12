"""The mutation pipeline (`ci/mutation.Jenkinsfile`, docs/ci.md "The mutation job", docs/testing.md
"Mutation testing"): the parameters it takes and validates before any node is asked for, the one fixed
stage list every build shows, and the contract between the planner's output and the pipeline's Prepare
stage. Nothing here runs a mutant, a node or Jenkins: the Jenkinsfile is read as text, the validation
and the planner are called in-process.
"""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
JENKINSFILE = REPO / "ci" / "mutation.Jenkinsfile"
LANE_SCRIPT = REPO / "ci" / "jenkins-mutation.sh"

STAGES = ["Validate", "Prepare", "Shards", "Merge"]
PARAMETERS = ["BRANCH", "SHA", "AREAS", "MODE", "SEED", "BASE", "BEFORE", "SHARD_MINUTES", "SLOWEST_NODE_FACTOR"]
AREA_TABLE = json.loads((REPO / "tests" / "data" / "layers" / "area-table.json").read_text())
AREAS = sorted(set(AREA_TABLE.values()))


def _load():
    spec = importlib.util.spec_from_file_location("mutation", REPO / "ci" / "mutation.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mutation = _load()

PARAMETER_ENV = ("AREAS", "MODE", "SEED", "BASE", "BEFORE", "SHA", "SHARD_MINUTES", "SLOWEST_NODE_FACTOR")


def _validate(monkeypatch, capsys, **given: str) -> tuple[int, str, str]:
    """`ci/mutation.py validate` with exactly `given` as the build parameters."""
    for name in PARAMETER_ENV:
        monkeypatch.delenv(name, raising=False)
    for name, value in given.items():
        monkeypatch.setenv(name, value)
    code = mutation.main(["validate", "--root", str(REPO)])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


# --- the parameter validation ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("given", "named"),
    [
        ({"AREAS": "nosuch", "MODE": "sample", "SEED": "1"}, "AREAS"),
        ({"AREAS": "spend,nosuch", "MODE": "sample", "SEED": "1"}, "AREAS"),
        ({"AREAS": "", "MODE": "sample", "SEED": "1"}, "AREAS"),
        ({"AREAS": "spend", "MODE": "diff", "BASE": ""}, "BASE"),
        ({"AREAS": "spend", "MODE": "diff"}, "BASE"),
        ({"AREAS": "spend", "MODE": "sample", "SEED": "1", "SHARD_MINUTES": "0"}, "SHARD_MINUTES"),
        ({"AREAS": "spend", "MODE": "sample", "SEED": "1", "SHARD_MINUTES": "-5"}, "SHARD_MINUTES"),
        ({"AREAS": "spend", "MODE": "sample", "SEED": "1", "SHARD_MINUTES": "soon"}, "SHARD_MINUTES"),
        ({"AREAS": "spend", "MODE": "weekly", "SEED": "1"}, "MODE"),
        ({"AREAS": "spend", "MODE": "sample", "SEED": ""}, "SEED"),
        ({"AREAS": "spend", "MODE": "sample", "SEED": "1", "BEFORE": "latest"}, "BEFORE"),
        ({"AREAS": "spend", "MODE": "sample", "SEED": "1", "BEFORE": "0"}, "BEFORE"),
        ({"AREAS": "spend", "MODE": "sample", "SEED": "1", "SHA": "main"}, "SHA"),
        ({"AREAS": "spend", "MODE": "diff", "BASE": "--output=x"}, "BASE"),
    ],
    ids=lambda v: "-".join(f"{k}={x}" for k, x in v.items()) if isinstance(v, dict) else v,
)
def test_a_parameter_the_pipeline_cannot_serve_fails_validation_naming_it(monkeypatch, capsys, given, named):
    code, out, err = _validate(monkeypatch, capsys, **given)
    assert code != 0, f"{given} was accepted"
    assert named in err, f"the refusal does not name {named}: {err!r}"
    assert out == "", "a refused request prints no resolved parameters"


def test_all_areas_in_sample_mode_with_a_seed_validates_and_resolves_every_area(monkeypatch, capsys):
    code, out, err = _validate(monkeypatch, capsys, AREAS="all", MODE="sample", SEED="1")
    assert (code, err) == (0, "")
    resolved = dict(line.split("=", 1) for line in out.splitlines())
    assert resolved["areas"].split(",") == AREAS
    assert resolved["mode"] == "sample"
    assert resolved["shard_minutes"] == "120", "the default shard target is 120 minutes"


@pytest.mark.parametrize(
    "given",
    [
        {"AREAS": "spend hub", "MODE": "sample", "SEED": "1"},
        {"AREAS": "spend,hub", "MODE": "sample", "SEED": "run-7"},
        {"AREAS": "judges", "MODE": "diff", "BASE": "origin/main", "SHARD_MINUTES": "45"},
        {"AREAS": "install", "MODE": "diff", "BASE": "e6734e8e8", "SHA": "9e5efcfa9", "BEFORE": "17"},
    ],
)
def test_the_documented_parameter_shapes_validate(monkeypatch, capsys, given):
    code, _out, err = _validate(monkeypatch, capsys, **given)
    assert (code, err) == (0, "")


def test_an_area_list_resolves_in_the_order_given(monkeypatch, capsys):
    _code, out, _err = _validate(monkeypatch, capsys, AREAS="hub, spend", MODE="sample", SEED="1")
    assert dict(line.split("=", 1) for line in out.splitlines())["areas"] == "hub,spend"


# --- the stage list --------------------------------------------------------------------------------


def _code_of(text: str) -> str:
    """The Jenkinsfile without its comment lines."""
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("//"))


def stage_names(text: str) -> list[str]:
    return re.findall(r"\bstage\('([^']+)'\)", _code_of(text))


def stage_problems(text: str) -> list[str]:
    """Why the stage list of a Jenkinsfile would vary with its parameters: a stage not declared directly
    in the pipeline's `stages` block (a stage inside an `if`, a helper, a loop or a `when`), a `when`
    condition on a stage, or a stage whose name is computed."""
    code = _code_of(text)
    problems = []
    if re.search(r"\bwhen\s*\{", code):
        problems.append("a `when` condition can skip a stage")
    if len(re.findall(r"\bstage\(", code)) != len(re.findall(r"\bstage\('[^']+'\)", code)):
        problems.append("a stage named by an expression")
    opened = code.find("stages {")
    if opened < 0:
        return problems + ["no `stages` block"]
    for match in re.finditer(r"\bstage\('([^']+)'\)", code):
        if match.start() < opened:
            problems.append(f"stage {match.group(1)!r} is declared outside the `stages` block")
            continue
        before = code[opened + len("stages {"):match.start()]
        depth = before.count("{") - before.count("}")
        if depth != 0:
            problems.append(f"stage {match.group(1)!r} is declared at brace depth {depth} of `stages`, "
                            "inside another block")
    return problems


def test_the_stage_names_are_one_fixed_list():
    assert stage_names(JENKINSFILE.read_text()) == STAGES


def test_no_stage_is_declared_inside_a_parameter_dependent_branch():
    assert stage_problems(JENKINSFILE.read_text()) == []


@pytest.mark.parametrize(
    ("planted", "expected"),
    [
        ("    if (params.MODE == 'diff') {\n      stage('Diff') {\n        steps { echo 'x' }\n      }\n    }\n",
         "inside another block"),
        ("    stage('Maybe') {\n      when { expression { params.BEFORE } }\n      steps { echo 'x' }\n    }\n",
         "`when`"),
        ("    stage('Area ' + params.AREAS) {\n      steps { echo 'x' }\n    }\n", "named by an expression"),
    ],
    ids=["stage-in-if", "stage-with-when", "computed-name"],
)
def test_the_stage_check_rejects_a_planted_parameter_dependent_stage(planted, expected):
    text = JENKINSFILE.read_text()
    anchor = "    stage('Merge') {"
    assert anchor in text
    problems = stage_problems(text.replace(anchor, planted + anchor, 1))
    assert any(expected in problem for problem in problems), problems


def test_shards_are_branches_of_one_parallel_step_not_stages():
    code = _code_of(JENKINSFILE.read_text())
    runner = code[code.index("def runShards()"):]
    runner = runner[:runner.index("\n}\n")]
    assert "parallel branches" in runner
    assert "stage(" not in runner, "a shard is a branch named by its id; a stage per shard varies with the plan"


# --- what the Jenkinsfile takes and does -----------------------------------------------------------


def test_the_jenkinsfile_declares_every_parameter_of_the_job():
    code = _code_of(JENKINSFILE.read_text())
    declared = re.findall(r"^\s*(?:string|choice|booleanParam)\(name: '([A-Z_]+)'", code, re.M)
    assert [p for p in PARAMETERS if p not in declared] == []


def test_the_shard_target_defaults_to_the_site_setting_then_120():
    code = _code_of(JENKINSFILE.read_text())
    setting = code[code.index("def shardMinutesSetting()"):]
    setting = setting[:setting.index("\n}\n")]
    assert "params.SHARD_MINUTES ?: env.RALPHD_CI_MUTATION_SHARD_MINUTES" in setting
    assert setting.rstrip().endswith("?: '120'")


def test_the_mutation_class_label_is_its_own_setting_else_the_heavy_label():
    code = _code_of(JENKINSFILE.read_text())
    mutation_label = code[code.index("def mutationLabel()"):]
    mutation_label = mutation_label[:mutation_label.index("\n}\n")]
    assert "env.RALPHD_CI_MUTATION_LABEL" in mutation_label
    assert mutation_label.rstrip().endswith("?: heavyLabel()")
    heavy = code[code.index("def heavyLabel()"):]
    assert "env.RALPHD_CI_HEAVY_LABEL" in heavy[:heavy.index("\n}\n")]


def test_every_node_block_of_the_shards_runs_through_two_tries_on_the_mutation_class():
    code = _code_of(JENKINSFILE.read_text())
    shard = code[code.index("def shardBranch("):]
    shard = shard[:shard.index("\n}\n")]
    assert "twoTries(name: shard.id" in shard
    assert "label: { int attempt -> mutationLabel() }" in shard
    prepare = code[code.index("def prepareAreas()"):]
    prepare = prepare[:prepare.index("\n}\n")]
    assert "label: { int attempt -> mutationLabel() }" in prepare
    assert code.count("node(") == 2, "every node block goes through authNode or shardNode, whose retry twoTries owns"
    assert "exclusive: true" in shard, "a shard holds its node alone"


def test_a_try_names_its_node_before_the_checkout_and_a_stale_workspace_is_reclaimed_first():
    """A clone that fails on a node (a workspace an earlier build left unremovable) is an infrastructure
    fault of that node: the try already names it (`placed`, before anything else on the node), so the second
    try runs on another node instead of the build stopping with 'no node'."""
    code = _code_of(JENKINSFILE.read_text())
    auth = code[code.index("def authNode("):]
    auth = auth[:auth.index("\n}\n")]
    assert auth.startswith("def authNode(String label, Closure placed, Closure body) {")
    assert "onNode(placed, body)" in auth
    on_node = code[code.index("def onNode("):]
    on_node = on_node[:on_node.index("\n}\n")]
    assert on_node.index("placed()") < on_node.index("reclaimWorkspace()") < on_node.index("checkoutNode()")
    shard_node = _function(code, "shardNode")
    assert "onNode(placed, body)" in shard_node, "a shard's node is reclaimed and checked out the same way"
    two_tries = code[code.index("def twoTries("):]
    two_tries = two_tries[:two_tries.index("\n}\n")]
    assert "placeNode(o, label, { failedNode = env.NODE_NAME })" in two_tries
    other = code[code.index("def onOtherAgent("):]
    other = other[:other.index("\n}\n")]
    assert "authNode(asks[i], { placedOn = env.NODE_NAME })" in other
    assert "shardNode(asks[i], {}, { body(label) }, bound)" in other
    reclaim = code[code.index("def reclaimWorkspace("):]
    reclaim = reclaim[:reclaim.index("\n}\n")]
    assert 'if [ -n "$(ls -A)" ]' in reclaim, "a node new to this job has nothing to reclaim and pulls nothing"
    assert "chown -R" in reclaim and "chmod -R u+rwX /reap" in reclaim and "|| true" in reclaim
    assert 'authNode(agentLabel(), {}) {' in code


def test_a_refused_request_is_not_run_again_but_a_failed_node_block_is():
    code = _code_of(JENKINSFILE.read_text())
    assert "endsWith('exit code 2')" in code
    two_tries = code[code.index("def twoTries("):]
    two_tries = two_tries[:two_tries.index("\n}\n")]
    assert "if (!runsAgain(err))" in two_tries
    assert "onOtherAgent(" in two_tries


def test_each_shard_branch_checks_its_node_for_the_plans_peak_disk_first_and_a_retry_names_the_reason():
    text = JENKINSFILE.read_text()
    code = _code_of(text)
    shard = code[code.index("def shardBranch("):]
    shard = shard[:shard.index("\n}\n")]
    # ci/node-health on the node, with the disk the plan says this shard holds at its peak, before the venv and the lane
    assert "'NODE_EXTRA_DISK_GB=' + shard.peakDisk" in shard
    check = shard.index("ci/node-health heavy >.tries/node-health.log")  # its output is where the classifier reads it
    assert check < shard.index("wheelhouse()") < shard.index("mutationLane(")
    assert stage_names(text) == STAGES, "the check is a step inside a shard branch, not a stage"
    # a failed try is classified on its node (ci/failure_class.py), and the retry line names the node and the reason
    two_tries = code[code.index("def twoTries("):]
    two_tries = two_tries[:two_tries.index("\n}\n")]
    assert "classifiedTry(o, label, body, failure)" in two_tries
    assert "failure.cls + ': ' + failure.reason" in two_tries
    assert "echo 'ralphd retry: ' + o.name + ' failed on ' + (failedNode ?: 'no node') + ' (' + firstError + ')'" in two_tries
    assert "failure.cls == 'test'" in two_tries, "a test failure is never run again"
    assert "ci/failure_class.py" in code and '".tries/*.log"' in code


def test_the_pipeline_plans_merges_and_archives_with_the_tools():
    code = _code_of(JENKINSFILE.read_text())
    lane = LANE_SCRIPT.read_text()
    assert "ci/mutation.py validate" in code
    assert "ci/mutation.py plan" in lane and "--lines" in lane
    assert "ci/mutation.py shard" in lane
    assert "ci/mutation.py finalize --manifest" in code, "merge and, with BEFORE, compare"
    assert "--out mutation/' + area + '.json'" in code, "one mutation/<area>.json per area"
    assert "archiveArtifacts artifacts: 'mutation/*.json" in code


def test_the_mutation_pipeline_is_not_part_of_the_gate_or_the_extended_matrix():
    gate = (REPO / "Jenkinsfile").read_text()
    assert "mutation.Jenkinsfile" not in gate and "ci/mutation.py" not in gate
    for plan in ("ci/shard-plan.json", "ci/extended-plan.json"):
        assert "mutation.Jenkinsfile" not in (REPO / plan).read_text()
        assert "ci/mutation.py" not in (REPO / plan).read_text()


# --- the planner's output is what Prepare reads ----------------------------------------------------

# The line shape ci/mutation.Jenkinsfile's readPlanLines accepts, as its regular expressions say.
PLAN_LINE = [r"[a-z0-9][a-z0-9-]*", r"[a-z][a-z0-9_]*", r"[0-9]+", r"[0-9]+", r"[0-9.e+]+", r"[0-9.e+]+"]


def test_the_jenkinsfile_reads_the_planner_line_shape_it_documents():
    code = _code_of(JENKINSFILE.read_text())
    reader = code[code.index("def readPlanLines("):]
    reader = reader[:reader.index("\n}\n")]
    for pattern in PLAN_LINE:
        assert "==~ /" + pattern + "/" in reader


def test_each_plan_line_is_one_shard_in_the_shape_prepare_reads(tmp_path, capsys):
    out = tmp_path / "plan.json"
    code = mutation.main(["plan", "--areas", "spend,hub,docs", "--count", "spend=900", "--count", "hub=5000",
                          "--count", "docs=0", "--manifests", str(tmp_path), "--shard-minutes", "120",
                          "--out", str(out), "--lines"])
    lines = capsys.readouterr().out.splitlines()
    assert code == 0
    plan = json.loads(out.read_text())
    assert len(lines) == len(plan["shards"]) > 1
    for line, shard in zip(lines, plan["shards"], strict=True):
        fields = line.split("\t")
        assert len(fields) == len(PLAN_LINE)
        for field, pattern in zip(fields, PLAN_LINE, strict=True):
            assert re.fullmatch(pattern, field), (field, pattern)
        assert fields[:4] == [shard["id"], shard["area"], str(shard["start"]), str(shard["count"])]
        assert float(fields[5]) == shard["peak_disk_gb"] > 0, "the line's last field is the shard's peak disk"
    assert {line.split("\t")[1] for line in lines} == {"spend", "hub"}, "an area with no mutant has no shard"


def test_the_lane_script_is_valid_shell_and_takes_the_two_steps():
    import subprocess

    assert subprocess.run(["bash", "-n", str(LANE_SCRIPT)], capture_output=True).returncode == 0
    text = LANE_SCRIPT.read_text()
    for step in ("prepare)", "shard)"):
        assert step in text


def test_both_steps_run_with_the_lane_venv_first_on_path():
    # The tests start ralphd-engine and ralphctl by name; the gate's tier script puts .venv/bin on PATH
    # for them, and a step that did not would hang each such test until the per-test bound kills its worker.
    text = LANE_SCRIPT.read_text()
    export = text.find('export PATH="$PWD/.venv/bin:$PATH"')
    assert export != -1
    assert export < text.find('case "$step" in'), "the PATH is set before either step runs"


def test_the_prepare_lane_gets_its_extra_time_from_the_wait_scale_not_from_a_longer_test_bound():
    # The traced coverage run is slower than the gate's shards, and a test that overran 120 s there would
    # lose its pytest worker and the map with it. The wait scale is the sanctioned way to give a slow agent
    # more time (docs/testing.md); the per-test bound the run is given stays the gate's.
    code = _code_of(JENKINSFILE.read_text())
    scale = re.search(r"def PREPARE_WAIT_SCALE = '([0-9.]+)'", code)
    assert scale and float(scale.group(1)) > 1
    assert not lane_wait_scale_problems(JENKINSFILE.read_text(), "prepareAreas", "PREPARE_WAIT_SCALE")
    assert "-e RALPHD_TEST_WAIT_SCALE" in (REPO / "ci" / "jenkins-lane.sh").read_text(), "the lane passes it on"
    argv = " ".join(mutation.coverage_command(REPO, Path("j.xml")))
    assert "--timeout=120" in argv
    # Every shard lane runs at its own wait scale too, its clean pass and its mutants alike: build 30's hub shards
    # stopped at the clean pass on the hub tests' 60 s waits (`ralphctl ui never printed its port`), on every
    # node of the class. The scale is set around the shard's lane, so the clean pass and each mutant run inherit it.
    shard_scale = re.search(r"def SHARD_WAIT_SCALE = '([0-9.]+)'", code)
    assert shard_scale and float(shard_scale.group(1)) > 1, "a shard stage runs without a wait scale"
    text = JENKINSFILE.read_text()
    assert not lane_wait_scale_problems(text, "shardBranch", "SHARD_WAIT_SCALE")
    # The check reads the block structure, not the order of the text: a scaled block that closes before the
    # lane starts, a lane outside every scaled block, a scale dropped from the stage and a lane step that
    # sets the variable again each leave a lane unscaled, and each is rejected.
    scaled = "withEnv(['WHEELHOUSE=' + wheelhouse(), 'RALPHD_TEST_WAIT_SCALE=' + SHARD_WAIT_SCALE]) {"
    assert text.count(scaled) == 1
    planted = {
        "closed before the lane": text.replace(
            scaled, scaled.replace(" {", " { echo 'scaled' }\n        withEnv(['WHEELHOUSE=' + wheelhouse()]) {")),
        "dropped": text.replace(scaled, "withEnv(['WHEELHOUSE=' + wheelhouse()]) {"),
        "a second lane outside it": text.replace(
            "        sh 'mkdir -p mutation-shards && cp",
            "        mutationLane('mutation-again', shardBound(), '', 'shard')\n        sh 'mkdir -p mutation-shards && cp"),
        "reset by the lane step": text.replace(
            "  withEnv(['MUTATION_SEED=' + (params.SEED ?: '').trim(),",
            "  withEnv(['RALPHD_TEST_WAIT_SCALE=1', 'MUTATION_SEED=' + (params.SEED ?: '').trim(),"),
    }
    for how, variant in planted.items():
        assert variant != text, how
        assert lane_wait_scale_problems(variant, "shardBranch", "SHARD_WAIT_SCALE"), how
    assert lane_wait_scale_problems(planted["reset by the lane step"], "prepareAreas", "PREPARE_WAIT_SCALE")
    run = mutation.pytest_command(["t"], per_test_timeout=30)
    assert "--timeout=30" in run, "the mutants' own bound is the computed one; the scale multiplies it, never replaces it"


# --- where the shards run: one shard per node, on the whole class ---------------------------------------
#
# The placement is read from the Jenkinsfile as a policy (what a shard asks Jenkins for, whether it claims its
# node, and whether a waiting request is asked again when a node is released), and a fake Jenkins queue runs
# that policy: nodes with executors, a load balancer that prefers the same node (as Jenkins' consistent hash
# did in build 22, which put two of its three shards on one node), and shards that take fixed times.


def _function(code: str, name: str) -> str:
    body = code[code.index(f"def {name}("):]
    return body[:body.index("\n}\n")]


# --- the parallel step's argument shape -------------------------------------------------------------
# Jenkins builds the `parallel` step from its named arguments (workflow-cps ParallelStep.DescriptorImpl
# .newInstance): every argument must be a closure, a branch named by its key, except `failFast`, which must be
# a boolean. Anything else (`closures: [...]`, a map of branches under a key) throws IllegalArgumentException
# when the step starts, before any branch runs: a node request inside it is never queued.


def lane_wait_scale_problems(text: str, function: str, scale: str) -> list[str]:
    """Each lane (`mutationLane(...)`) that `function` starts, and that is not inside a `withEnv` block whose
    list sets `'RALPHD_TEST_WAIT_SCALE=' + <scale>`: the block's closure must open before the call and close
    after it. The lane step itself must not set the variable again, or every lane runs at that value."""
    code = _code_of(text)
    body = _function(code, function)
    wanted = f"'RALPHD_TEST_WAIT_SCALE=' + {scale}"
    blocks = []
    for found in re.finditer(r"\bwithEnv\(", body):
        opened = found.end() - 1
        closed = _closing(body, opened)
        if wanted in body[opened:closed]:
            brace = body.index("{", closed)
            assert not body[closed + 1:brace].strip(), f"withEnv(...) in {function} is not followed by its block"
            blocks.append((brace, _closing(body, brace)))
    lanes = [found.start() for found in re.finditer(r"\bmutationLane\(", body)]
    problems = [] if lanes else [f"{function} starts no lane"]
    problems += [f"{function}: the lane at {at} runs outside every block that sets {wanted}"
                 for at in lanes if not any(start < at < end for start, end in blocks)]
    if "RALPHD_TEST_WAIT_SCALE" in _function(code, "mutationLane"):
        problems.append("mutationLane sets RALPHD_TEST_WAIT_SCALE itself, over the stage's scale")
    return problems


def _past_string(code: str, at: int) -> int:
    """The index just past the quoted string that starts at `at`."""
    end = at + 1
    while code[end] != code[at]:
        end += 2 if code[end] == "\\" else 1
    return end + 1


def _closing(code: str, opened: int) -> int:
    """The index of the bracket that closes the one at `opened`, skipping quoted strings."""
    pairs = {"(": ")", "[": "]", "{": "}"}
    stack, i = [], opened
    while i < len(code):
        char = code[i]
        if char in "'\"":
            i = _past_string(code, i)
            continue
        if char in pairs:
            stack.append(pairs[char])
        elif char in ")]}":
            assert stack and stack.pop() == char, f"unbalanced {char!r} at {i}"
            if not stack:
                return i
        i += 1
    raise AssertionError(f"the bracket at {opened} is never closed")


def _top_level_arguments(inner: str) -> list[str]:
    """`inner` split at its commas outside any bracket or string."""
    parts, depth, start, i = [], 0, 0, 0
    while i < len(inner):
        char = inner[i]
        if char in "'\"":
            i = _past_string(inner, i)
            continue
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == "," and depth == 0:
            parts.append(inner[start:i].strip())
            start = i + 1
        i += 1
    parts.append(inner[start:].strip())
    return [part for part in parts if part]


def parallel_step_problems(text: str) -> list[str]:
    """Each `parallel` step call of a Jenkinsfile that Jenkins would refuse: an argument that is neither a
    closure named by its key nor `failFast` with a boolean. `parallel <map variable>` and the declarative
    `parallel { ... }` section are left alone."""
    code = _code_of(text)
    problems = []
    for match in re.finditer(r"\bparallel\b\s*(\S)", code):
        if match.group(1) == "{":
            continue  # the declarative `parallel { stage(...) }` section, not the step
        if match.group(1) != "(":
            rest = code[match.start(1):].split("\n", 1)[0].strip()
            if not re.fullmatch(r"[A-Za-z_]\w*", rest):
                problems.append(f"parallel {rest}: not a single map of branches")
            continue
        opened = match.start(1)
        arguments = _top_level_arguments(code[opened + 1:_closing(code, opened)])
        if len(arguments) == 1 and re.fullmatch(r"[A-Za-z_]\w*", arguments[0]):
            continue  # parallel(branches): one map of named closures
        for argument in arguments:
            named = re.match(r"(\w+|'[^']*')\s*:\s*(.*)\Z", argument, re.DOTALL)
            if not named:
                problems.append(f"parallel(... {argument[:40]!r} ...): an argument with no branch name")
                continue
            key, value = named.group(1).strip("'"), named.group(2).strip()
            if key == "failFast":
                if value not in ("true", "false"):
                    problems.append(f"parallel(failFast: {value[:40]}): failFast must be a boolean")
            elif not (value.startswith("{") and _closing(value, 0) == len(value) - 1):
                problems.append(f"parallel({key}: {value[:40]} ...): {key} is not a closure, so Jenkins "
                                "refuses the step (expected a closure or failFast)")
    return problems


def shard_placement_policy(text: str) -> dict:
    """What the Jenkinsfile makes a shard do about its node, as facts the fake queue runs."""
    code = _code_of(text)
    shard = _function(code, "shardBranch")
    label = re.search(r"label: \{ int attempt -> ([^}]*)\}", shard).group(1).strip()
    exclusive = "exclusive: true" in shard and "def placeNode(" in code and \
        re.search(r"if \(o\.exclusive\) \{\s*shardNode\(", _function(code, "placeNode")) is not None
    policy = {"label": label, "claims": False, "excludes_busy": False, "asks_again": False, "queued": True}
    if exclusive:
        place = _function(code, "shardNode")
        free = _function(code, "freeShardLabel")
        check = place.find("shardNodes.contains(env.NODE_NAME)")
        claim = place.find("shardNodes = shardNodes + [claim.node]")
        work = place.find("onNode(placed, body)")
        release = place.find("shardNodes = shardNodes - [claim.node]")
        policy["claims"] = -1 < check < claim < work < release and "finally" in place[work:release]
        policy["excludes_busy"] = "node(ask)" in place and "freeShardLabel(label)" in place and \
            "shardNodes.size()" in free and "&& !' + quotedLabelAtom(shardNodes[i])" in free
        policy["asks_again"] = "failFast: true" in place and "shardNodeChanges != seen" in place and \
            "claim.replan = true" in place
        if parallel_step_problems(place):
            # Jenkins refuses the step that places the shard: its node request never reaches the queue
            policy["queued"] = False
    return policy


def simulate_shards(policy: dict, nodes: dict[str, int], minutes: list[int]) -> list[tuple[str, str, int, int]]:
    """The fake queue: (shard, node, start, end) of each shard run under `policy`. `nodes` maps each node of
    the class, in the load balancer's order of preference, to its executor count; `minutes` is each shard's
    run time. A request waits while no node it names has a free executor; one placed on a node already running
    a shard of the build that it claims leaves it at once. A waiting request asks again only when the policy
    says so; otherwise it keeps the label it first asked for."""
    assert policy["label"] == "mutationLabel()", "the fake queue serves only the class label"
    assert policy["queued"], "the step that places a shard fails before its node request is queued"
    busy: dict[str, int] = {n: 0 for n in nodes}  # executors in use
    shard_on: dict[str, str] = {}  # node -> the shard of the build running there
    waiting = [(f"s{i:02d}", m, set(shard_on)) for i, m in enumerate(minutes)]
    running: list[tuple[int, str, str]] = []
    runs, now = [], 0
    while waiting or running:
        progressed = True
        while progressed:
            progressed = False
            for index, (shard, length, excluded) in enumerate(waiting):
                if policy["excludes_busy"] and policy["asks_again"]:
                    excluded = set(shard_on)
                elif not policy["excludes_busy"]:
                    excluded = set()
                free = [n for n in nodes if n not in excluded and busy[n] < nodes[n]]
                if not free:
                    continue
                node = free[0]
                if policy["claims"] and node in shard_on:
                    continue  # it leaves the node at once and asks again
                busy[node] += 1
                shard_on[node] = shard
                running.append((now + length, shard, node))
                runs.append([shard, node, now, now + length])
                del waiting[index]
                progressed = True
                break
        if not running:
            raise AssertionError(f"shards {[w[0] for w in waiting]} wait forever")
        running.sort()
        now, shard, node = running.pop(0)
        busy[node] -= 1
        if shard_on.get(node) == shard:
            del shard_on[node]
    return [tuple(r) for r in runs]


def placement_problems(runs, nodes: dict[str, int]) -> list[str]:
    """Two shards on one node at once, or a shard waiting while a node of the class runs none."""
    problems = []
    for a in runs:
        for b in runs:
            if a < b and a[1] == b[1] and a[2] < b[3] and b[2] < a[3]:
                problems.append(f"{a[0]} and {b[0]} both run on {a[1]} from minute {max(a[2], b[2])}")
    # every shard is queued at minute 0, so a shard that starts at minute t waited through [0, t)
    for shard, _, start, _ in runs:
        for minute in range(start):
            idle = [n for n in nodes if not any(r[1] == n and r[2] <= minute < r[3] for r in runs)]
            if idle:
                problems.append(f"{shard} waited until minute {start} while a node of the class was free "
                                f"({idle[0]} at minute {minute})")
                break
    return problems


BUILD_22_NODES = {"node-a": 2, "node-b": 2}  # two nodes of the class, 2 executors each, node-a preferred
FLEET = {"node-a": 2, "node-b": 2, "node-c": 2, "node-d": 2}


def _without_exclusive(text: str) -> str:
    """The shard branches as 1ea5db90d had them: twoTries without `exclusive`, so every try is authNode."""
    return text.replace("exclusive: true, ", "")


def test_no_node_runs_two_shards_of_a_build_at_once_and_build_22s_layout_is_rejected():
    policy = shard_placement_policy(JENKINSFILE.read_text())
    assert policy == {"label": "mutationLabel()", "claims": True, "excludes_busy": True, "asks_again": True,
                      "queued": True}
    # build 22: three shards on two nodes of two executors each
    runs = simulate_shards(policy, BUILD_22_NODES, [67, 116, 210])
    assert placement_problems(runs, BUILD_22_NODES) == []
    assert sorted(r[1] for r in runs[:2]) == ["node-a", "node-b"]
    assert runs[2][2] == 67, "the third shard waits for the first node to be released, then starts there"
    # the 1ea5db90d shape puts two shards on the preferred node at minute 0
    old = simulate_shards(shard_placement_policy(_without_exclusive(JENKINSFILE.read_text())),
                          BUILD_22_NODES, [67, 116, 210])
    assert any("both run on node-a from minute 0" in p for p in placement_problems(old, BUILD_22_NODES))


def test_shards_use_every_free_node_of_the_class_and_a_waiting_shard_takes_any_released_one():
    policy = shard_placement_policy(JENKINSFILE.read_text())
    runs = simulate_shards(policy, FLEET, [30, 50, 70, 90, 20, 40, 60, 10, 80])
    assert placement_problems(runs, FLEET) == []
    assert {r[1] for r in runs if r[2] == 0} == set(FLEET), "four shards start at once, one on each node"
    # a request that keeps the label it first asked for (no asking again) waits for one particular node set
    # while another node is free: the check rejects it
    stale = dict(policy, asks_again=False)
    stale_runs = simulate_shards(stale, FLEET, [30, 50, 70, 90, 20, 40, 60, 10, 80])
    assert any("while a node of the class was free" in p for p in placement_problems(stale_runs, FLEET))


@pytest.mark.parametrize("planted", [
    "label: { int attempt -> mutationLabel() + ' && (node-a || node-b)' }",
    "label: { int attempt -> '(' + mutationLabel() + ') && node-a' }",
])
def test_a_shard_label_narrowed_to_named_nodes_is_rejected(planted):
    text = JENKINSFILE.read_text()
    shard_at = text.index("def shardBranch(")
    narrowed = text[:shard_at] + text[shard_at:].replace("label: { int attempt -> mutationLabel() }", planted, 1)
    policy = shard_placement_policy(narrowed)
    assert policy["label"] != "mutationLabel()"
    with pytest.raises(AssertionError, match="only the class label"):
        simulate_shards(policy, FLEET, [10])


def test_the_wait_for_a_node_counts_against_neither_the_shard_bound_nor_the_placement_bound():
    code = _code_of(JENKINSFILE.read_text())
    shard = _function(code, "shardBranch")
    # the shard's own bound starts inside the node block, after the claim
    assert shard.index("twoTries(") < shard.index("timeout(time: shardBound()")
    place = _function(code, "shardNode")
    assert "def counts = shardNodes.isEmpty()" in place
    assert "limitMinutes > 0 && counts &&" in place, "the placement clock runs only while no own shard is excluded"
    assert "if (counts) {\n      waited +=" in place
    other = _function(code, "onOtherAgent")
    exclusive = other[other.index("if (o.exclusive) {"):other.index("continue")]
    assert "timeout(" not in exclusive, "a shard's second try puts no bound around its wait for a node"
    assert "def bound = RETRY_AGENT_MINUTES + o.minutes" in other


def test_the_slowest_node_factor_is_a_setting_passed_to_the_planner():
    code = _code_of(JENKINSFILE.read_text())
    setting = _function(code, "slowestFactorSetting")
    assert "params.SLOWEST_NODE_FACTOR ?: env.RALPHD_CI_MUTATION_SLOWEST_FACTOR" in setting
    assert setting.rstrip().endswith("?: '1'")
    assert "'SLOWEST_NODE_FACTOR=' + slowestFactorSetting()" in code
    assert "env.MUTATION_SLOWEST_NODE_FACTOR = resolved.slowest_node_factor" in code
    assert '--slowest-node-factor "${MUTATION_SLOWEST_NODE_FACTOR:-1}"' in LANE_SCRIPT.read_text()


SHAPE_6FF4DAD82 = "parallel(failFast: true, closures: [\n  place: {\n    node(ask) { }\n  },\n  watch: {\n  }\n])"


def test_every_parallel_step_call_passes_only_named_closures_and_a_boolean_fail_fast():
    for path in (JENKINSFILE, REPO / "Jenkinsfile", REPO / "ci" / "images.Jenkinsfile"):
        assert parallel_step_problems(path.read_text()) == [], path.name
    place = _function(_code_of(JENKINSFILE.read_text()), "shardNode")
    assert "parallel(failFast: true, place: {" in place and "}, watch: {" in place
    # the shape Jenkins refused (the branches under a `closures:` key), as 6ff4dad82 wrote it, and other misses
    for planted, named in [(SHAPE_6FF4DAD82, "closures is not a closure"),
                           ("parallel(failFast: 'yes', a: { })", "failFast must be a boolean"),
                           ("parallel(a: { }, b: branchMap)", "b is not a closure")]:
        assert any(named in problem for problem in parallel_step_problems(planted)), planted
    refused = JENKINSFILE.read_text().replace(
        "parallel(failFast: true, place: {", "parallel(failFast: true, closures: [place: {", 1).replace(
        "      })\n    } catch (err) {", "      }])\n    } catch (err) {", 1)
    assert parallel_step_problems(refused) != []
    with pytest.raises(AssertionError, match="before its node request is queued"):
        simulate_shards(shard_placement_policy(refused), BUILD_22_NODES, [67, 116, 210])
