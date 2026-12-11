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
PARAMETERS = ["BRANCH", "SHA", "AREAS", "MODE", "SEED", "BASE", "BEFORE", "SHARD_MINUTES"]
AREA_TABLE = json.loads((REPO / "tests" / "data" / "layers" / "area-table.json").read_text())
AREAS = sorted(set(AREA_TABLE.values()))


def _load():
    spec = importlib.util.spec_from_file_location("mutation", REPO / "ci" / "mutation.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mutation = _load()

PARAMETER_ENV = ("AREAS", "MODE", "SEED", "BASE", "BEFORE", "SHA", "SHARD_MINUTES")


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
    assert code.count("node(") == 1, "every node block goes through authNode, whose retry twoTries owns"


def test_a_try_names_its_node_before_the_checkout_and_a_stale_workspace_is_reclaimed_first():
    """A clone that fails on a node (a workspace an earlier build left unremovable) is an infrastructure
    fault of that node: the try already names it (`placed`, before anything else on the node), so the second
    try runs on another node instead of the build stopping with 'no node'."""
    code = _code_of(JENKINSFILE.read_text())
    auth = code[code.index("def authNode("):]
    auth = auth[:auth.index("\n}\n")]
    assert auth.startswith("def authNode(String label, Closure placed, Closure body) {")
    assert auth.index("placed()") < auth.index("reclaimWorkspace()") < auth.index("checkoutNode()")
    two_tries = code[code.index("def twoTries("):]
    two_tries = two_tries[:two_tries.index("\n}\n")]
    assert "authNode(label, { failedNode = env.NODE_NAME })" in two_tries
    other = code[code.index("def onOtherAgent("):]
    other = other[:other.index("\n}\n")]
    assert "authNode(asks[i], { placedOn = env.NODE_NAME })" in other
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
    prepare = code[code.index("def prepareAreas()"):]
    assert "'RALPHD_TEST_WAIT_SCALE=' + PREPARE_WAIT_SCALE" in prepare.split("mutationLane(lane, PREPARE_MINUTES", 1)[0]
    assert "-e RALPHD_TEST_WAIT_SCALE" in (REPO / "ci" / "jenkins-lane.sh").read_text(), "the lane passes it on"
    argv = " ".join(mutation.coverage_command(REPO, Path("j.xml")))
    assert "--timeout=120" in argv
