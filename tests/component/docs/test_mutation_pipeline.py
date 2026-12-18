"""The mutation pipeline (`ci/mutation.Jenkinsfile`, docs/ci.md "The mutation job", docs/testing.md
"Mutation testing"): the parameters it takes and validates before any node is asked for, the one fixed
stage list every build shows, and the contract between the planner's output and the pipeline's Prepare
stage. Nothing here runs a mutant, a node or Jenkins: the Jenkinsfile is read as text, the validation
and the planner are called in-process.
"""

from __future__ import annotations

import errno
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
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
    assert auth.startswith("def authNode(String label, Closure placed, Closure clean, Closure body) {")
    assert "onNode(placed, body, clean)" in auth
    on_node = code[code.index("def onNode("):]
    on_node = on_node[:on_node.index("\n}\n")]
    assert on_node.index("placed()") < on_node.index("reclaimWorkspace()") < on_node.index("checkoutNode()")
    shard_node = _function(code, "shardNode")
    assert "onNode(placed, body, clean)" in shard_node, "a shard's node is reclaimed and checked out the same way"
    two_tries = code[code.index("def twoTries("):]
    two_tries = two_tries[:two_tries.index("\n}\n")]
    assert "placeNode(o, label, { held1.node = env.NODE_NAME })" in two_tries
    other = code[code.index("def onOtherAgent("):]
    other = other[:other.index("\n}\n")]
    assert "authNode(ask, { placedOn = env.NODE_NAME; held.node = placedOn }, o.clean)" in other
    assert "shardNode(asks[i], { held.node = env.NODE_NAME }, { classifiedTry(o, label, body, failure) }, o.clean, bound, keepOut)" in other
    reclaim = code[code.index("def reclaimWorkspace("):]
    reclaim = reclaim[:reclaim.index("\n}\n")]
    assert 'if [ -n "$(ls -A)" ]' in reclaim, "a node new to this job has nothing to reclaim and pulls nothing"
    assert "chown -R" in reclaim and "chmod -R u+rwX /reap" in reclaim and "|| true" in reclaim
    assert "keptOutNode(agentLabel(), avoid, { held.node = env.NODE_NAME if (first != null) { first.retry = held.node } }, null, body) }" \
        in " ".join(_function(code, "keptOutBlock").split()), \
        "Validate's, Merge's and the record's block names its node before the checkout too"


def test_every_failed_try_is_recorded_with_its_class_and_a_refused_or_test_failure_is_not_run_again(
        tmp_path, monkeypatch, capsys):
    text = JENKINSFILE.read_text()
    code = _code_of(text)
    assert "endsWith('exit code 2')" in code
    two_tries = code[code.index("def twoTries("):]
    two_tries = two_tries[:two_tries.index("\n}\n")]
    assert "if (!runsAgain(err))" in two_tries
    assert "onOtherAgent(" in two_tries
    # the audit trail: every failed try, run again or not, is a line of retried.tsv with its class and reason
    assert audit_trail_problems(text) == []
    for name, old, new in [
        ("first try outside the recording helper", "    recordedTry(o, 1, held1, failure, null) {\n      placeNode(", "    {\n      placeNode("),
        ("second try outside the recording helper", "  def passedOn = recordedTry(o, 2, held, second, null) {\n", "  def passedOn = {\n"),
        ("the helper rethrows before it records", "    held.entry = recordFailedTry(o, attempt, held.node, failure, err)\n    throw err\n",
         "    throw err\n    held.entry = recordFailedTry(o, attempt, held.node, failure, err)\n"),
        ("the helper swallows the failure", "    held.entry = recordFailedTry(o, attempt, held.node, failure, err)\n    throw err\n",
         "    held.entry = recordFailedTry(o, attempt, held.node, failure, err)\n"),
        ("the helper records only a lost agent", "    held.entry = recordFailedTry(",
         "    if (!agentLost(err)) {\n      throw err\n    }\n    held.entry = recordFailedTry("),
        ("a block asks for its node beside the helper", "      keptOutBlock(name, avoid) {\n", "      keptOutNode(agentLabel(), avoid, {}, null) {\n"),
        ("a second recording path", "  failedTries << entry\n  return entry\n}\n",
         "  failedTries << entry\n  return entry\n}\n\ndef recordAside(err) {\n  recordFailedTry([name: 'x'], 1, '', [cls: '', reason: '', node: ''], err)\n}\n"),
        ("retry node not named", "  first.retry = passedOn\n", ""),
        ("failed tries not kept", "  failedTries << entry\n", ""),
        ("refusal given the classifier's class", "    failure.cls = 'refused'\n", ""),
        ("report only in Merge", "  post {\n    always {\n      script {\n        reportRetries()\n      }\n    }\n  }\n", ""),
        ("class column dropped", " + '\\t' + r.cls +\n", " +\n"),
        ("excluded column dropped", " + '\\t' + (r.excluded ? 'excluded' : '')", ""),
        ("file not archived", "        archiveArtifacts artifacts: 'retried.tsv', allowEmptyArchive: true\n", ""),
        ("excluded nodes not named", "    echo 'excluded from the rest of the build:\\n' + excluded.join('\\n')\n", ""),
    ]:
        assert old in text, name
        assert audit_trail_problems(text.replace(old, new, 1)) != [], name
    # the rows: what each kind of failed try leaves in retried.tsv, with the class and reason the classifier gives
    classes = _failure_classes()
    tries = [  # (stage, attempt, node, retry node, error, classifier case, excluded)
        ("hub-01", 1, "node-a", "node-b", "script returned exit code 75", "health", True),
        ("hub-02", 1, "node-c", "node-d", "Agent node-c was marked offline", "lost", True),
        ("hub-03", 1, "node-e", "", "script returned exit code 1", "test", False),
        ("hub-04", 1, "node-f", "node-g", "script returned exit code 75", "no-space", False),
        ("hub-04", 2, "node-g", "", "script returned exit code 1", "test", False),
    ]
    rows = tsv_rows(text, [dict(stage=t[0], attempt=str(t[1]), node=t[2], retry=t[3], error=t[4], cls=classes[t[5]][0],
                                reason=classes[t[5]][1], excluded=t[6]) for t in tries])
    assert [(r[0], r[1], r[2], r[4], r[6], r[7]) for r in rows] == [
        ("hub-01", "node-a", "node-b", "infrastructure", "1", "excluded"),
        ("hub-02", "node-c", "node-d", "infrastructure", "1", "excluded"),
        ("hub-03", "node-e", "", "test", "1", ""),
        ("hub-04", "node-f", "node-g", "infrastructure", "1", ""),
        ("hub-04", "node-g", "", "test", "2", "")]
    assert [r[5].split(":")[0] for r in rows] == ["health-check-failed", "agent-lost", "test-failure", "no-space", "test-failure"]
    # which failures establish their node's fault: the try Jenkins judged a lost agent (AGENT_LOST_MARK) and the
    # shard whose own ci/node-health step failed (HEALTH_FAULT_MARK) keep it out of the build; a full disk, a test
    # failure, a memory stall's exit 75 and an error whose text names a contact or an offline agent do not, whatever
    # reason the classifier read from them
    code = _code_of(text)
    errors = {"health": _field(code, "HEALTH_FAULT_MARK") + "ci/node-health found this node unhealthy (x)",
              "lost": _field(code, "AGENT_LOST_MARK") + "Jenkins lost the agent of the node under the block (x)",
              "test": "script returned exit code 1", "no-space": "script returned exit code 1",
              "disk": "script returned exit code 75", "memory stall": "script returned exit code 75",
              "contact": "Cannot contact artifact storage: upstream HTTP 502",
              "offline text": "Agent node-c was marked offline: Remote call on node-c failed"}
    assert {name: node_fault(text, error) for name, error in errors.items()} == {
        "health": True, "lost": True, "test": False, "no-space": False, "disk": False, "memory stall": False,
        "contact": False, "offline text": False}
    for name, reason in (("health", classes["health"][1]), ("lost", classes["lost"][1])):
        # the classifier's own reading of a node fault, on a try that established none, keeps nothing out
        assert not excluded_by_record(text, "script returned exit code 75", reason), name
    # a node Jenkins removed under a try (its interruption looks like an abort to the script): Jenkins' own agent()
    # condition judges it, and the try is an agent-lost infrastructure failure, excluded and run again, not `aborted`
    assert agent_loss_problems(text) == []
    for name, function, old, new in [
        ("shard request not judged", "shardNode", "        judgedAgentLoss {\n          node(ask) {", "        {\n          node(ask) {"),
        ("other requests not judged", "authNode", "    judgedAgentLoss {\n      node(label) {", "    {\n      node(label) {"),
        ("judged by the wrong condition", "judgedAgentLoss", "conditions: [agent()]", "conditions: [nonresumable()]"),
        ("block run twice", "judgedAgentLoss", "if (seen.passes == 1) {", "if (seen.passes >= 1) {"),
        ("judgement dropped", "judgedAgentLoss", "    error(AGENT_LOST_MARK + ", "    echo(AGENT_LOST_MARK + "),
        ("taken for an abort", "recordFailedTry", "  if (agentLost(err)) {", "  if (false) {"),
    ]:
        assert agent_loss_problems(_planted(text, function, old, new)) != [], name
    # a lost agent in a block outside twoTries (Validate, Merge, the post step's record) is a failed try as well:
    # recorded, its node excluded, the block run once more off that node; the record writes before it reports
    assert kept_out_block_problems(text) == []
    for name, function, old, new in [
        ("Merge's lost agent off the record", "keptOutBlock",
         "      recordedTry([name: name], attempt, held, [cls: 'failed', reason: BLOCK_FAILED_REASON, node: ''], {",
         "      withoutRecord([name: name], attempt, held, [cls: 'failed', reason: BLOCK_FAILED_REASON, node: ''], {"),
        ("second loss off the record", "keptOutBlock", "      if (!agentLost(err) || attempt == 2) {\n        throw err\n      }\n      first = held.entry\n",
         "      first = held.entry\n"),
        ("every failure taken for a lost agent", "keptOutBlock", "      if (!agentLost(err) || attempt == 2) {\n        throw err\n      }\n",
         "      if (attempt == 2) {\n        throw err\n      }\n"),
        ("a failure that is no lost agent judged before it is recorded", "recordedTry",
         "    held.entry = recordFailedTry(",
         "    if (!agentLost(err)) {\n      throw err\n    }\n    held.entry = recordFailedTry("),
        ("a failure that is no lost agent recorded as infrastructure", "keptOutBlock",
         "[cls: 'failed', reason: BLOCK_FAILED_REASON, node: '']", "[cls: '', reason: '', node: '']"),
        ("a failed block taken for its node's fault", "excludeNode", "if (!node || !fault) {", "if (!node) {"),
        ("pass node not named", "keptOutBlock", "            first.retry = held.node\n", ""),
        ("Merge keeps its first try's failed areas", "mergeAreas", "    failedAreas = []\n", ""),
        ("a list emptied with a method the script sandbox refuses", "mergeAreas", "    failedAreas = []\n", "    failedAreas.clear()\n"),
        ("written after the report", "reportRetries", "  def lines = retriedLines()\n  echo lines ?",
         "  def lines = []\n  echo lines ?"),
        ("the record not published again", "reportRetries", "      publishRecord('record-again', avoided)\n", ""),
        ("a short file judged by nothing", "reportRetries", "while (recordArchived != retriedLines() &&", "while (recordArchived == null &&"),
        # verify 7228: record-again archived the record's line, lost its agent in its cleanup, then failed with exit 1
        # on its retry node; one publication again left both of its own lines out while a fourth node was free
        ("the record published again only once", "reportRetries", "    while (recordArchived != retriedLines() && recordMayPublishAgain(avoided)) {",
         "    if (recordArchived != retriedLines() && recordMayPublishAgain(avoided)) {"),
        ("a failed record-again not kept out of the next", "recordFailedNodes", " || r.stage == 'record-again'", ""),
        ("the publications never end", "recordMayPublishAgain", "    if (!avoided.contains(now[i])) {", "    if (true) {"),
        ("the publications end after the first record-again", "recordMayPublishAgain", "  if (avoided == null) {\n    return true\n  }\n",
         "  if (avoided != null) {\n    return false\n  }\n"),
        ("an aborted record published again", "recordMayPublishAgain", "last.cls == 'aborted'", "last.cls == 'never'"),
        ("the archived lines not kept", "publishRecord", "        recordArchived = now\n", ""),
        ("published again on the node the record failed on", "recordFailedNodes", "(r.stage == 'record' || r.stage == 'record-again') && ", "false && "),
        ("avoided nodes not kept out", "keptOutNode", "      kept << avoid[i]\n", ""),
        ("avoided nodes excluded build-wide", "keptOutNode", "      kept << avoid[i]\n",
         "      excludeNode(avoid[i], 'record', 'agent-lost: avoided')\n"),
        ("the retry node named only after the pass", "keptOutBlock", "          if (first != null) {\n            first.retry = held.node\n          }\n", ""),
        ("a failed second try keeps the retry node", "keptOutBlock", "        if (first != null) {\n          first.retry = ''\n        }\n", ""),
        ("the retry node taken back after the record", "recordedTry", "    if (beforeRecord != null) {\n      beforeRecord.call()\n    }\n", ""),
    ]:
        assert kept_out_block_problems(_planted(text, function, old, new)) != [], name
    # an agent lost under a block's own cleanup is the same lost agent; an ordinary cleanup error is not a failure
    assert cleanup_problems(text) == []
    for name, function, old, new in [
        ("a lost agent swallowed by the job workspace cleanup", "cleanJobWorkspace", "    passOnAgentOrAbort(err)\n", ""),
        ("a lost agent swallowed by the shard cleanup", "cleanShard", "    passOnAgentOrAbort(err)\n", ""),
        ("a lost agent swallowed by the Docker Hub login", "withDockerAuth", "    passOnAgentOrAbort(err)\n", ""),
        ("a lost agent swallowed by the dependency-cache health check", "decideDepsCache", "      passOnAgentOrAbort(err)\n", ""),
        ("the condition copied, not asked", "agentTakes", "conditions: [agent()]", "conditions: [nonresumable()]"),
        ("the throwing closure run twice", "agentTakes", "if (seen.passes == 1) {", "if (seen.passes >= 1) {"),
        ("every failure taken for a lost agent", "agentTakes", "    return false\n", "    return true\n"),
        ("only the top-level failure asked about", "lostAgentIn", "    cause = cause.getCause()\n", "    cause = null\n"),
        ("the wrapping exception handed on", "lostAgentIn", "      return cause\n", "      return err\n"),
        ("a hand-kept class list", "passOnAgentOrAbort", "  def lost = lostAgentIn(err)\n",
         "  def lost = err.getClass().getSimpleName() == 'ChannelClosedException' ? err : null\n"),
        ("an abort of a helper swallowed", "passOnAgentOrAbort",
         "    throw err  // an abort or a timeout, not the helper's error\n", ""),
        ("an ordinary cleanup error fails the block", "cleanJobWorkspace", "    echo 'workspace cleanup on ' + env.NODE_NAME + ' did not finish (' + err + '); the build goes on'\n",
         "    throw err\n"),
        ("an ordinary shard cleanup error fails the block", "cleanShard",
         "    echo 'ralphd shard cleanup: ' + id + ' on ' + env.NODE_NAME + ': the cleanup did not run (' + firstErrorLine(err) + '); the build goes on'\n",
         "    throw err\n"),
        ("the cleanup not last", "onNode", "      cleanJobWorkspace()\n", ""),
    ]:
        assert cleanup_problems(_planted(text, function, old, new)) != [], name
    # only a node shown to be at fault is kept out; an abort under the classifier stays an abort
    assert fault_class_problems(text) == []
    fault_code = _code_of(text)
    outside = re.search(r"else if \(!failure\.cls\) \{\s*failure\.cls = 'infrastructure'\s*failure\.reason = '([^']+)'",
                        _function(fault_code, "recordFailedTry")).group(1)
    classes = _failure_classes()
    # what each fault leaves in the audit (class, reason's case, whether its node is kept out): a checkout the
    # upstream refused, a placement that failed, an ordinary error before the body and a classifier that could not
    # be launched or printed no class are infrastructure, run again, and keep their own reason; only a node Jenkins
    # lost and one that failed its health check are node faults
    lost_mark, health_mark = _field(fault_code, "AGENT_LOST_MARK"), _field(fault_code, "HEALTH_FAULT_MARK")
    outcomes = {  # the try's error message, the reason it is recorded with, whether its node is kept out
        "checkout refused by the upstream": ("git fetch failed: upstream returned HTTP 503", outside, False),
        "agent lost under the checkout or the classifier": (lost_mark + "x", classes["lost"][1], True),
        "health check failed": (health_mark + "x", classes["health"][1], True),
        "classifier could not run": ("script returned exit code 1", "classifier-unavailable: the node could not run it (x)", False),
        "classifier printed no class": ("script returned exit code 1", "classifier-unavailable: it printed no class ()", False),
        "disk full": ("script returned exit code 1", classes["no-space"][1], False),
        "test failure": ("script returned exit code 1", classes["test"][1], False),
    }
    for fault, (message, reason, kept) in outcomes.items():
        assert excluded_by_record(text, message, reason) is kept, fault
    assert outside.startswith("node-request-failed:")
    for name, function, old, new in [
        ("a checkout the upstream refused taken for a lost agent", "recordFailedTry",
         "failure.reason = 'node-request-failed: ", "failure.reason = 'agent-lost: "),
        ("a checkout the upstream refused taken for a node's fault", "recordFailedTry",
         "failure.reason = 'node-request-failed: ", "failure.reason = 'health-check-failed: "),
        ("an abort under the classifier taken for a node that could not run it", "classifyFailure",
         "    passOnAgentOrAbort(classifyErr)\n", ""),
        ("the classifier's failures judged after the node was blamed", "classifyFailure",
         "    passOnAgentOrAbort(classifyErr)\n    return [cls: 'infrastructure', reason: 'classifier-unavailable: the node could not run it ('",
         "    return [cls: 'infrastructure', reason: 'classifier-unavailable: the node could not run it ('"),
        ("an aborted try classified as a failure of its node", "classifiedTry",
         "err.getClass().getSimpleName() != 'FlowInterruptedException'", "true"),
        ("a lost agent under a helper judged after an abort", "passOnAgentOrAbort",
         "  def lost = lostAgentIn(err)\n  if (lost != null) {\n    throw lost  // the agent is gone, not the helper's error: judgedAgentLoss takes it from here\n  }\n", ""),
    ]:
        assert fault_class_problems(_planted(text, function, old, new)) != [], name
    # the full try and audit path, from the body's failure on node-a through classifyFailure, recordFailedTry, the
    # exclusion and retried.tsv to the build's next unrelated request (verify: a registry 503 while the classifier
    # was launched made ci/jenkins-step.sh exit 125, and the healthy node it ran on was kept out of the build)
    body = "hudson.AbortException: script returned exit code 1"
    paths = {
        "classifier image pull refused (exit 125)": (("threw", "hudson.AbortException: script returned exit code 125"),
                                                     "infrastructure", "classifier-unavailable:", False, True),
        "classifier step failed otherwise": (("threw", "java.io.IOException: Cannot run program \"docker\""),
                                             "infrastructure", "classifier-unavailable:", False, True),
        "classifier printed a registry error, no class": (("printed", "Error response from daemon: toomanyrequests"),
                                                          "infrastructure", "classifier-unavailable:", False, True),
        "image pull failed under the body": (("printed", "\t".join(classes["no-junit"])), "infrastructure", "no-junit:", False, True),
        "disk filled under the body": (("printed", "\t".join(classes["no-space"])), "infrastructure", "no-space:", False, True),
        "node failed its health check": (("printed", "\t".join(classes["health"])), "infrastructure", "health-check-failed:", True, True),
        "agent lost under the classifier": (("lost", "hudson.remoting.ChannelClosedException: Channel was closed"),
                                            "infrastructure", "agent-lost:", True, True),
        "abort under the classifier": (("aborted", ""), "aborted", "aborted-or-bound:", False, False),
        "test failure": (("printed", "\t".join(classes["test"])), "test", "test-failure:", False, False),
    }
    # verify (third attempt): an ordinary IOException naming a contact read as agent-lost by the classifier, and a
    # memory stall's exit 75 after a healthy node-health read as health-check-failed, each kept alpha out of the
    # build; only a node fault the try itself established (Jenkins' agent() judgement, the shard's own failed
    # ci/node-health step) may. With the classifier's text readings fed in unchanged, nothing is excluded, and the
    # reason says the fault is unconfirmed; with what ci/failure_class.py --node-judged prints, its own reason stays.
    unconfirmed = _field(fault_code, "UNCONFIRMED_FAULT").split(":")[0] + ":"
    stall = "mutation.py: infrastructure failure: memory stall: memory pressure `full avg10` stayed at or above 40"
    judged = {name: fc_judged(**args) for name, args in {
        "contact": dict(status=None, log="", error="java.io.IOException: Cannot contact artifact storage: upstream HTTP 502"),
        "stall": dict(status=75, log="node-health: healthy node, class heavy\n" + stall + "\n", error="script returned exit code 75"),
        "offline text": dict(status=1, log="", error="hudson.AbortException: Agent node-z was marked offline"),
        "bare 75": dict(status=75, log="", error="script returned exit code 75"),
    }.items()}
    assert [judged[n][1].split(":")[0] for n in ("contact", "stall", "offline text", "bare 75")] == [
        "no-junit", "shard-infrastructure", "no-junit", "no-junit"], judged
    errors = {"contact": "java.io.IOException: Cannot contact artifact storage: upstream HTTP 502",
              "stall": "hudson.AbortException: script returned exit code 75",
              "health step": health_mark + "ci/node-health found this node unhealthy (script returned exit code 75)"}
    paths.update({
        "IOException naming a contact, read as agent-lost": (("printed", "infrastructure\tagent-lost: Jenkins reported 'Cannot contact'"),
                                                             "infrastructure", unconfirmed, False, True, errors["contact"]),
        "IOException naming a contact, --node-judged": (("printed", "\t".join(judged["contact"])),
                                                        "infrastructure", "no-junit:", False, True, errors["contact"]),
        "memory stall after a healthy check, read as health": (("printed", "\t".join(classes["health"])),
                                                               "infrastructure", unconfirmed, False, True, errors["stall"]),
        "memory stall after a healthy check, --node-judged": (("printed", "\t".join(judged["stall"])),
                                                              "infrastructure", "shard-infrastructure:", False, True, errors["stall"]),
        "a step's error quoting an offline agent": (("printed", "infrastructure\tagent-lost: Jenkins reported 'was marked offline'"),
                                                    "infrastructure", unconfirmed, False, True, "hudson.AbortException: Agent node-z was marked offline"),
        "the shard's health step failed, classifier down": (("threw", "hudson.AbortException: script returned exit code 125"),
                                                             "infrastructure", "health-check-failed:", True, True, errors["health step"]),
    })
    paths["node failed its health check"] = paths["node failed its health check"][:5] + (errors["health step"],)
    for fault, (classifier, cls, case, kept, again, *raised) in paths.items():
        got = failed_try_audit(text, node="node-a", error=raised[0] if raised else body, classifier=classifier)
        assert (got["cls"], got["reason"].split(" ")[0], got["excluded"], got["runs_again"]) == (cls, case, kept, again), (fault, got)
        assert got["row"][1] == "node-a" and got["row"][4:7] == [cls, got["reason"], "1"], (fault, got["row"])
        assert got["row"][7] == ("excluded" if kept else ""), (fault, got["row"])
        assert got["next_request_takes_node"] is not kept, fault
    for name, function, old, new, path in [
        ("a classifier that could not run taken for its node's fault", "recordFailedTry",
         "failure.reason, nodeFault(err))", "failure.reason, true)", "classifier image pull refused (exit 125)"),
        ("every infrastructure reason taken for its node's fault", "excludeNode", "if (!node || !fault) {", "if (!node) {",
         "classifier image pull refused (exit 125)"),
        # verify (third attempt): the classifier's reason prefixes trusted for the node's fault
        ("a classifier's agent-lost reading taken for a lost agent", "recordFailedTry",
         ["    failure.reason = UNCONFIRMED_FAULT + failure.reason\n", "failure.reason, nodeFault(err))"],
         ["", "failure.reason, nodeFault(err) || namesNodeFault(failure.reason))"], "IOException naming a contact, read as agent-lost"),
        ("a classifier's health reading taken for a failed health check", "recordFailedTry",
         ["    failure.reason = UNCONFIRMED_FAULT + failure.reason\n", "failure.reason, nodeFault(err))"],
         ["", "failure.reason, nodeFault(err) || namesNodeFault(failure.reason))"], "memory stall after a healthy check, read as health"),
        ("any marked error taken for a failed health check", "healthFailed", "startsWith(HEALTH_FAULT_MARK)", "startsWith('')",
         "memory stall after a healthy check, --node-judged"),
    ]:
        classifier, *_, raised = paths[path]
        planted = text
        for was, now in zip(*((old, new) if isinstance(old, list) else ([old], [new]))):
            planted = _planted(planted, function, was, now)
        launched = failed_try_audit(planted, node="node-a",
                                    error=raised if isinstance(raised, str) else body, classifier=classifier)
        assert launched["excluded"] and launched["row"][7] == "excluded" and not launched["next_request_takes_node"], name
    # without the relabel, an unconfirmed classifier reading would stand in the audit as the node's fault
    relabelled = _planted(text, "recordFailedTry", "    failure.reason = UNCONFIRMED_FAULT + failure.reason\n", "")
    got = failed_try_audit(relabelled, node="node-a", error=errors["contact"],
                           classifier=paths["IOException naming a contact, read as agent-lost"][0])
    assert got["reason"].startswith("agent-lost:") and not got["excluded"], got
    # the shard's own health step: exit 75 is the node's finding, and nothing else of the step raises the mark
    assert health_check_step_problems(text) == []
    for name, function, old, new in [
        ("the health step's output not checked", "shardBranch", "        nodeHealthCheck(shard.peakDisk)\n", ""),
        ("any failed health step taken for an unhealthy node", "nodeHealthCheck", "  if (st == 75) {", "  if (st != 0) {"),
        ("the unhealthy node not marked", "nodeHealthCheck", "error(HEALTH_FAULT_MARK + ", "error("),
        ("the classifier left reading agent loss from text", "classifyFailure", " --node-judged", ""),
    ]:
        assert health_check_step_problems(_planted(text, function, old, new)) != [], name
    unhanded = _planted(text, "classifyFailure", "    passOnAgentOrAbort(classifyErr)\n", "")
    for classifier, case in ((("aborted", ""), "classifier-unavailable:"), (("lost", "Channel was closed"), "classifier-unavailable:")):
        got = failed_try_audit(unhanded, node="node-a", error=body, classifier=classifier)
        assert got["reason"].startswith(case) and got["runs_again"], (classifier, got)
    lost = {"stage": "hub-05", "attempt": "1", "node": "node-h", "retry": "node-i", "cls": "infrastructure",
            "error": "hudson.AbortException: ralphd agent-lost: Jenkins lost the agent of the node under the block "
                     "(org.jenkinsci.plugins.workflow.steps.FlowInterruptedException)",
            "reason": "agent-lost: Jenkins lost the agent of the node under the block "
                      "(org.jenkinsci.plugins.workflow.steps.FlowInterruptedException)"}
    lost["excluded"] = node_fault(text, lost["error"][len("hudson.AbortException: "):])
    assert [(r[1], r[2], r[4], r[5].split(":")[0], r[7]) for r in tsv_rows(text, [lost])] == [
        ("node-h", "node-i", "infrastructure", "agent-lost", "excluded")]

    # a clean pass that failed on its own test cases: a real shard command over it, the real classifier, this audit
    for number, (name, cases, reason_has, reason_lacks) in enumerate(CLEAN_PASS_CASES):
        check_a_failing_clean_pass_is_a_test_failure_with_its_cases_reason_whatever_its_assertions_quote(
            tmp_path / f"case-{number}", monkeypatch, capsys, name, cases, reason_has, reason_lacks)
    check_a_clean_pass_that_ran_out_of_disk_or_a_refused_request_stays_distinguishable_from_a_test_failure(
        tmp_path / "ends", monkeypatch, capsys)


def test_each_shard_branch_checks_its_node_for_the_plans_peak_disk_first_and_a_retry_names_the_reason():
    text = JENKINSFILE.read_text()
    code = _code_of(text)
    shard = code[code.index("def shardBranch("):]
    shard = shard[:shard.index("\n}\n")]
    # ci/node-health on the node, with the disk the plan says this shard holds at its peak, before the venv and the lane
    check = shard.index("nodeHealthCheck(shard.peakDisk)")
    assert check < shard.index("wheelhouse()") < shard.index("mutationLane(")
    health = _function(code, "nodeHealthCheck")
    assert "'NODE_EXTRA_DISK_GB=' + peakDisk" in health
    assert "ci/node-health heavy >.tries/node-health.log" in health  # its output is where the classifier reads it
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


def _shard_cap(code: str) -> int | None:
    """A fixed bound on how many shards of the build run at once, read from the code that places them: a
    comparison of the number of busy nodes with a number (`shardNodes.size() < 4`, a constant naming one), or
    branches started in batches (`collate(4)`). None when there is none: the fleet alone bounds it."""
    numbers = {m.group(1): int(m.group(2)) for m in re.finditer(r"@Field def (\w+) = (\d+)\b", code)}
    caps = []
    for name in ("runShards", "shardBranch", "shardNode", "freeShardLabel", "placeNode", "twoTries"):
        body = _function(code, name)
        found = [(op, value) for op, value in
                 re.findall(r"shardNodes\.size\(\)\s*(<=|<|>=|>)\s*(\w+)", body)] + \
                [("<", value) for value in re.findall(r"\.collate\((\w+)\)", body)]
        for op, value in found:
            if not value.isdigit() and value not in numbers:
                raise AssertionError(f"{name} bounds the shards running at once by {value!r}, which the fake "
                                     "queue cannot read")
            n = int(value) if value.isdigit() else numbers[value]
            caps.append(n + 1 if op in ("<=", ">") else n)
    return min(caps) if caps else None


def shard_placement_policy(text: str) -> dict:
    """What the Jenkinsfile makes a shard do about its node, as facts the fake queue runs."""
    code = _code_of(text)
    shard = _function(code, "shardBranch")
    label = re.search(r"label: \{ int attempt -> ([^}]*)\}", shard).group(1).strip()
    exclusive = "exclusive: true" in shard and "def placeNode(" in code and \
        re.search(r"if \(o\.exclusive\) \{\s*(?:if \(!)?shardNode\(", _function(code, "placeNode")) is not None
    options = re.search(r"\n  options \{([^}]*)\}", code)
    policy = {"label": label, "claims": False, "excludes_busy": False, "asks_again": False, "queued": True,
              "one_ask_at_a_time": False, "fenced": False, "cap": _shard_cap(code),
              "keeps_out": False, "fallback": False,
              # a newer build of the job queues, holding no executor, until the running one ends
              "one_build_at_a_time": bool(options) and "disableConcurrentBuilds()" in options.group(1)}
    if exclusive:
        place = _function(code, "shardNode")
        free = _function(code, "freeShardLabel")
        check = place.find("shardNodes.contains(env.NODE_NAME)")
        claim = place.find("shardNodes = shardNodes + [claim.node]")
        work = place.find("onNode(placed, body, clean)")
        release = place.find("shardNodes = shardNodes - [claim.node]")
        policy["claims"] = -1 < check < claim < work < release and "finally" in place[work:release]
        # the claim outlives the node block: it goes after the block's step has returned and the executor it held
        # is free again (executorReleased), in the finally that ends every request, placed or withdrawn
        opened = place.find("node(ask) {")
        closed = _closing(place, opened + len("node(ask) ")) if opened > -1 else -1
        ended = place.rfind("} finally {")
        fence = place.find("executorReleased()", max(ended, 0))
        policy["fenced"] = -1 < work < closed < ended < fence < release and \
            re.fullmatch(r"\s*sleep\(time: RELEASE_FENCE_SECONDS, unit: 'SECONDS'\)\s*",
                         _function(code, "executorReleased").split("{", 1)[1]) is not None
        policy["excludes_busy"] = "node(ask)" in place and "freeShardLabel(label, keepOut)" in place and \
            "shardNodes.size()" in free and "&& !' + quotedLabelAtom(shardNodes[i])" in free
        policy["asks_again"] = "failFast: true" in place and "shardNodeChanges != seen" in place and \
            "claim.replan = true" in place
        # a request takes its turn (the head of shardAskers) before it reads the busy nodes and asks, and gives
        # the turn up once it has claimed its node, before any work, or when it ends unplaced
        enter = place.find("shardAskers = shardAskers + [ticket]")
        turn = re.search(r"waitUntil\([^)]*\) \{\s*shardAskers\[0\] == ticket\s*\}", place)
        handed = place.find("shardAskers = shardAskers - [ticket]")
        last = place.rfind("shardAskers = shardAskers - [ticket]")
        policy["one_ask_at_a_time"] = turn is not None and -1 < enter < turn.start() < \
            place.find("freeShardLabel(label, keepOut)") and claim < handed < work and \
            -1 < ended < release < last and "}" not in place[release:last].replace("        shardNodeChanges++\n      }", "")
        if parallel_step_problems(place):
            # Jenkins refuses the step that places the shard: its node request never reaches the queue
            policy["queued"] = False
        # a node that failed its health check or lost its agent stays out of every later request of the build:
        # the request asks without the excluded nodes (read when it asks, so also after it waited its turn), leaves
        # an excluded node it was given, asks again when one is excluded (shardNodeChanges), and the first try
        # asks that way first; the plain label comes only once that was not placed within RETRY_AGENT_MINUTES
        first = _function(code, "placeNode")
        exclusion = _function(code, "excludeNode")
        asks_without = re.search(r"if \(!shardNode\(label, placed, body, o\.clean, 0, true\)\) \{", first)
        policy["keeps_out"] = bool(
            "def kept = keepOut ? excludedNodeNames() : []" in free and "quotedLabelAtom(kept[i])" in free
            and asks_without and "(keepOut && excludedNodeNames().contains(env.NODE_NAME))" in place
            and "shardNodeChanges++" in exclusion and "excludedNodes << [node: node, stage: stage, reason: reason]" in exclusion
            and "entry.excluded = excludeNode(entry.node, o.name, failure.reason, nodeFault(err))" in _function(code, "recordFailedTry")
            and "shardNodeChanges != seen" in place)
        policy["fallback"] = bool(
            asks_without and "shardNode(label, placed, body, o.clean, 0, false)" in first[asks_without.end():]
            and re.search(r"if \(keepOut && limit <= 0 && excludedNodes\) \{\s*limit = RETRY_AGENT_MINUTES", place))
    return policy


# The class label in the fake fleet: every node carries it, its own name, and whatever else the site gives it.
CLASS_LABEL = "mutation-class"


def jenkins_label(groovy: str) -> str:
    """The label expression a shard's `label:` closure asks for, with the class label as CLASS_LABEL: the
    closure is mutationLabel() and string literals joined by `+`; anything else the fake queue cannot serve."""
    parts = []
    for token in re.findall(r"mutationLabel\(\)|'[^']*'|\+|\S+", groovy):
        if token == "mutationLabel()":
            parts.append(CLASS_LABEL)
        elif token.startswith("'"):
            parts.append(token[1:-1])
        elif token != "+":
            raise AssertionError(f"the fake queue serves only the class label or an expression over it, "
                                 f"not {groovy!r}")
    return "".join(parts)


def label_matches(expression: str, labels: set[str]) -> bool:
    """Jenkins' label expression (`&&`, `||`, `!`, parentheses, bare or quoted atoms) over one node's labels."""
    python = []
    for token in re.findall(r'"(?:[^"\\]|\\.)*"|&&|\|\||!|\(|\)|[^\s&|!()"]+', expression):
        if token in ("&&", "||", "!"):
            python.append({"&&": " and ", "||": " or ", "!": " not "}[token])
        elif token in "()":
            python.append(token)
        else:
            atom = token[1:-1].replace('\\"', '"').replace("\\\\", "\\") if token.startswith('"') else token
            python.append(repr(atom in labels))
    return bool(eval("".join(python)))  # only True, False, and, or, not and parentheses


def _fleet(nodes: dict) -> dict[str, tuple[int, set[str]]]:
    """Each node: its executors and its labels (the class label, its own name, and any it is given)."""
    out = {}
    for name, spec in nodes.items():
        executors, extra = (spec, ()) if isinstance(spec, int) else spec
        out[name] = (executors, {CLASS_LABEL, name, *extra})
    return out


def simulate_builds(policy: dict, nodes: dict, builds: list[list[int]],
                    faults: dict[str, int] | None = None) -> tuple[list, dict[str, int], list[str]]:
    """The fake queue: (shard, node, start, end) of each shard of each build run under `policy`, the minute
    each shard was queued, and every moment a build held two executors of one node. `nodes` maps each node of
    the class, in the load balancer's order of preference, to its executor count, or to (executors, extra
    labels); `builds` is each build's shards' run times, every build triggered at minute 0. A build that may not
    run beside another (`one_build_at_a_time`) queues its shards when the build before it has ended. A request
    waits while no node its label names has a free executor. The queue places the waiting requests in passes, as
    Jenkins' queue maintenance does: every request in the queue during a pass asks with the busy nodes it read
    before the pass, unless the build lets one request ask at a time (`one_ask_at_a_time`), when each reads them
    after the one before it claimed its node. A placed request takes an executor of its node first; one placed
    on a node already running a shard of its build that it claims holds a second executor of that node, leaves
    it at once and asks again. When a shard's block ends, Jenkins frees its executor after the block's step has
    returned (ExecutorStepExecution.finish, on its timer pool): a build that drops its claim on the node when the
    block ends lets the queue place a waiting request in between, on that node's other executor; one that keeps
    the claim until the executor is free (`fenced`) does not. A waiting request asks again only when the policy
    says so; otherwise it keeps the label it first asked for. With a `cap`, a build places no shard while that
    many of its shards run. `faults` maps a shard (of the first build) to the minutes after which its first try
    fails on the node it was placed on, a node fault (a lost agent, a failed health check): the node leaves the
    build's claim at once, and the shard asks again (its second try) without that node. A build that keeps a
    faulty node out (`keeps_out`) asks no later request, of any shard, for it; only when nothing of the build
    runs and the exclusions left no node placeable does it ask for the plain label (`fallback`: the request
    withdrawn after RETRY_AGENT_MINUTES), and without that fallback such a request waits forever."""
    assert policy["queued"], "the step that places a shard fails before its node request is queued"
    label = jenkins_label(policy["label"])
    fleet = _fleet(nodes)
    eligible = [n for n, (_, labels) in fleet.items() if label_matches(label, labels)]
    busy: dict[str, int] = {n: 0 for n in fleet}  # executors in use, by every build
    held: list[dict[str, list[str]]] = [{n: [] for n in fleet} for _ in builds]  # per build: node -> its holders
    shard_on: list[dict[str, str]] = [{} for _ in builds]  # per build: node -> its shard claiming it
    single = len(builds) == 1
    names = [[f"s{i:02d}" if single else f"b{b}-s{i:02d}" for i in range(len(m))] for b, m in enumerate(builds)]
    waiting: list[list] = []
    queued: dict[str, int] = {}
    left = [len(m) for m in builds]
    started = [False] * len(builds)
    running: list[tuple[int, str, str, int, bool]] = []
    faulty: set[str] = set()  # the nodes of the first build that failed under a shard
    tried: set[str] = set()
    runs, now, twice = [], 0, []

    def start_builds() -> None:
        for b, minutes in enumerate(builds):
            if started[b] or (policy["one_build_at_a_time"] and b and left[b - 1]):
                continue
            started[b] = True
            for i, length in enumerate(minutes):
                waiting.append([b, names[b][i], length, set(shard_on[b]), set()])
                queued[names[b][i]] = now

    def take(b: int, node: str, shard: str) -> None:
        """An executor of `node` for a request of build `b`; two of the build's at once are recorded."""
        if held[b][node]:
            twice.append(f"build {b} held two executors of {node} at minute {now} ({held[b][node][0]} held one "
                         f"when {shard} was placed)")
        busy[node] += 1
        held[b][node].append(shard)

    def give_back(b: int, node: str, shard: str) -> None:
        busy[node] -= 1
        held[b][node].remove(shard)

    def place() -> None:
        progressed, left_now = True, set()
        while progressed:
            progressed = False
            read = [set(on) for on in shard_on]  # the busy nodes as every queued request read them
            for item in list(waiting):
                b, shard, length, excluded, avoid = item
                if policy["cap"] is not None and len(shard_on[b]) >= policy["cap"]:
                    continue
                if policy["excludes_busy"] and policy["asks_again"]:
                    excluded = set(shard_on[b]) if policy["one_ask_at_a_time"] else read[b]
                elif not policy["excludes_busy"]:
                    excluded = set()
                out = set(avoid) | (faulty if policy["keeps_out"] and b == 0 else set())
                free = [n for n in eligible if n not in excluded | out and busy[n] < fleet[n][0]]
                if not free and out and policy["fallback"] and not shard_on[b]:
                    free = [n for n in eligible if n not in excluded and busy[n] < fleet[n][0]]
                if not free:
                    continue
                node = free[0]
                if policy["claims"] and node in shard_on[b]:
                    if (shard, node) in left_now:
                        continue  # given the same node again this minute: it waits
                    left_now.add((shard, node))
                    # the executor is the build's before the request sees the node is taken; it leaves at once
                    take(b, node, shard)
                    give_back(b, node, shard)
                    progressed = True
                    continue
                take(b, node, shard)
                shard_on[b][node] = shard
                fails = b == 0 and shard in (faults or {}) and shard not in tried
                tried.add(shard)
                ends = now + (faults[shard] if fails else length)
                running.append((ends, shard, node, b, fails))
                runs.append([shard, node, now, ends])
                waiting.remove(item)
                progressed = True

    start_builds()
    while waiting or running:
        place()
        if not running:
            raise AssertionError(f"shards {[w[1] for w in waiting]} wait forever")
        running.sort()
        now, shard, node, b, failed = running.pop(0)
        if failed:
            faulty.add(node)
            # the second try: the same shard asks again, not for the node its first try failed on
            waiting.append([b, shard, builds[b][int(shard[-2:]) if single else int(shard.split("-s")[1])], set(shard_on[b]), {node}])
        else:
            left[b] -= 1
        if not policy["fenced"] and shard_on[b].get(node) == shard:
            del shard_on[b][node]  # the claim goes as the block ends, while Jenkins still holds its executor
            place()
        give_back(b, node, shard)
        if shard_on[b].get(node) == shard:
            del shard_on[b][node]
        start_builds()
    return [tuple(r) for r in runs], queued, twice


def simulate_shards(policy: dict, nodes: dict, minutes: list[int]) -> list[tuple[str, str, int, int]]:
    """One build's shards through the fake queue (simulate_builds)."""
    return simulate_builds(policy, nodes, [minutes])[0]


def placement_problems(runs, nodes: dict, queued: dict[str, int] | None = None) -> list[str]:
    """Two shards on one node at once (of one build or of two), or a shard waiting while a node of the class
    runs none. A shard waits from the minute it was queued (`queued`; every shard of one build: minute 0)."""
    problems = []
    for a in runs:
        for b in runs:
            if a < b and a[1] == b[1] and a[2] < b[3] and b[2] < a[3]:
                problems.append(f"{a[0]} and {b[0]} both run on {a[1]} from minute {max(a[2], b[2])}")
    for shard, _, start, _ in runs:
        for minute in range((queued or {}).get(shard, 0), start):
            idle = [n for n in nodes if not any(r[1] == n and r[2] <= minute < r[3] for r in runs)]
            if idle:
                problems.append(f"{shard} waited until minute {start} while a node of the class was free "
                                f"({idle[0]} at minute {minute})")
                break
    return problems


BUILD_22_NODES = {"node-a": 2, "node-b": 2}  # two nodes of the class, 2 executors each, node-a preferred
FLEET = {"node-a": 2, "node-b": 2, "node-c": 2, "node-d": 2}
# seven nodes of the class, 2 executors each, of two memory sizes (labels the site may give besides the class's)
FLEET_7 = {"node-a": (2, {"mem-8g"}), "node-b": (2, {"mem-12g"}), "node-c": (2, {"mem-8g"}),
           "node-d": (2, {"mem-12g"}), "node-e": (2, {"mem-8g"}), "node-f": (2, {"mem-8g"}),
           "node-g": (2, {"mem-12g"})}
SHARD_MINUTES_12 = [30, 50, 70, 90, 20, 40, 60, 10, 80, 45, 35, 25]


def _failure_classes() -> dict[str, tuple[str, str]]:
    """The class and reason ci/failure_class.py gives each kind of failed try (its own `classify`)."""
    spec = importlib.util.spec_from_file_location("failure_class_for_pipeline", REPO / "ci" / "failure_class.py")
    fc = importlib.util.module_from_spec(spec)
    sys.modules["failure_class_for_pipeline"] = fc
    spec.loader.exec_module(fc)
    none = fc.Junit(files=0, unreadable=0, cases=0, failed=0, messages=())
    ran = fc.Junit(files=1, unreadable=0, cases=5, failed=0, messages=())
    failed = fc.Junit(files=1, unreadable=0, cases=5, failed=1, messages=("assert 1 == 2",))
    tries = {
        "health": dict(status=75, junit=none, log="node-health: FAIL docker did not answer\n", error="script returned exit code 75"),
        "lost": dict(status=1, junit=none, log="", error="Agent node-c was marked offline: Connection was broken"),
        "test": dict(status=1, junit=failed, log="1 failed", error="script returned exit code 1"),
        "no-space": dict(status=1, junit=none, log="OSError: [Errno 28] No space left on device\n", error="script returned exit code 1"),
        "disk": dict(status=75, junit=none, log="mutation.py: infrastructure failure: disk budget exceeded: 1 GB free\n", error="script returned exit code 75"),
        "tests-ran": dict(status=1, junit=ran, log="", error="script returned exit code 1"),
        "no-junit": dict(status=1, junit=none, log="boom", error="script returned exit code 1"),
    }
    found = {name: fc.classify(**args) for name, args in tries.items()}
    assert found["health"][1].startswith("health-check-failed:") and found["lost"][1].startswith("agent-lost:")
    assert found["test"][0] == "test" and found["no-space"][1].startswith("no-space:")
    assert found["disk"][1].startswith("disk-budget-exceeded:")
    return found


def _field(code: str, name: str) -> str:
    """The value of a string @Field of the Jenkinsfile."""
    return re.search(rf"@Field def {name} = '([^']*)'", code).group(1)


def _err_predicate(code: str, name: str, message: str) -> bool:
    """Whether the Jenkinsfile's one-line predicate `name(err)` holds for a failure whose getMessage() is `message`:
    its body must be `return ('' + err.getMessage()).startsWith(<a string @Field>)` (agentLost, healthFailed) or a
    disjunction of such predicates (nodeFault)."""
    body = " ".join(_function(code, name).split())
    marked = re.fullmatch(rf"def {name}\(err\) \{{ return \('' \+ err\.getMessage\(\)\)\.startsWith\((\w+|'[^']*')\)", body)
    if marked:
        head = marked.group(1)
        return message.startswith(head[1:-1] if head.startswith("'") else _field(code, head))
    either = re.fullmatch(rf"def {name}\(err\) \{{ return (\w+\(err\)(?: \|\| \w+\(err\))*)", body)
    assert either, f"{name} is neither a marked-error test nor a disjunction of them: {body}"
    return any(_err_predicate(code, call[:-len("(err)")], message) for call in either.group(1).split(" || "))


def node_fault(text: str, message: str) -> bool:
    """Whether the Jenkinsfile's `nodeFault` takes a failed try whose error's message is `message` for a fault of
    its node, read from its own text: Jenkins' judgement of a lost agent (AGENT_LOST_MARK) and the shard's own
    failed health step (HEALTH_FAULT_MARK) are the facts it may test, never a classifier's reason."""
    return _err_predicate(_code_of(text), "nodeFault", message)


def excluded_by_record(text: str, message: str, reason: str) -> bool:
    """Whether recordFailedTry's call of excludeNode keeps the try's node out: its fault argument, a disjunction of
    nodeFault/agentLost/healthFailed(err), namesNodeFault(failure.reason) and `true`, evaluated for the try's error
    `message` and recorded `reason`, then excludeNode's own guard."""
    code = _code_of(text)
    call = re.search(r"entry\.excluded = excludeNode\(entry\.node, o\.name, failure\.reason, (.*)\)\n",
                     _function(code, "recordFailedTry"))
    assert call, "recordFailedTry does not hand excludeNode whether the try established its node's fault"
    cases = re.findall(r"'([^']+)'", re.search(r"@Field def NODE_FAULT_CASES = \[([^\]]*)\]", code).group(1))
    fault = False
    for term in call.group(1).split(" || "):
        if term == "true":
            fault = True
        elif term == "namesNodeFault(failure.reason)":
            fault = fault or any(reason.startswith(case) for case in cases)
        else:
            assert re.fullmatch(r"\w+\(err\)", term), term
            fault = fault or _err_predicate(code, term[:-len("(err)")], message)
    guard = re.search(r"if \((.*?)\) \{ return false \}", " ".join(_function(code, "excludeNode").split())).group(1)
    assert guard in ("!node || !fault", "!node"), guard
    return guard == "!node" or fault


def failed_try_audit(text: str, *, node: str, error: str, classifier: tuple[str, str], later: str = CLASS_LABEL) -> dict:
    """One failed first try of a twoTries block on `node`, walked through the Jenkinsfile's own text from the body's
    failure to the audit and to the build's next, unrelated node request. The body failed with Jenkins' `error`;
    classifiedTry hands it to classifyFailure on the node, whose classifier step either printed a line
    (`("printed", line)`) or threw (`("threw", message)` for a failed step, such as ci/jenkins-step.sh's exit 125
    when the classifier image cannot be pulled; `("lost", message)` for an agent lost under it; `("aborted", "")` for
    an abort or a bound under it). classifyFailure's catch is evaluated from its text (passOnAgentOrAbort first hands
    on a lost agent, which judgedAgentLoss words with AGENT_LOST_MARK, and an abort), recordFailedTry's if/else
    chain from its text, the exclusion from recordFailedTry's excludeNode call (nodeFault), the retried.tsv row from retriedLines, and the next
    request's label from keptOutNode and labelWithout. Returns the class, the reason, whether the node was
    excluded, whether the block runs again, the row, and whether the next request can still be given `node`."""
    code = _code_of(text)
    kind, said = classifier
    classify = _function(code, "classifyFailure")
    caught = classify[classify.index("} catch (classifyErr) {"):]
    handed = caught.find("passOnAgentOrAbort(classifyErr)")
    unavailable = re.search(r"return \[cls: '(\w+)', reason: '([^']*)' \+ firstErrorLine\(classifyErr\) \+ '\)'\]", caught)
    assert unavailable, "classifyFailure's catch returns no class and reason"
    failure = {"cls": "", "reason": "", "node": node}
    err = {"kind": "error", "message": error}
    if kind == "printed":
        cls, _, reason = said.partition("\t")
        assert "if (cls == 'infrastructure' || cls == 'test') {" in classify
        if cls in ("infrastructure", "test") and reason:
            failure.update(cls=cls, reason=reason)
        else:
            none = re.search(r"return \[cls: '(\w+)', reason: '([^']*)' \+ firstErrorLine\(out\) \+ '\)'\]", classify)
            failure.update(cls=none.group(1), reason=none.group(2) + said.splitlines()[0][:200] + ")")
    elif kind in ("lost", "aborted") and -1 < handed < unavailable.start():
        # handed on: the lost agent ends the block in judgedAgentLoss, the abort ends the try
        mark = re.search(r"@Field def AGENT_LOST_MARK = '([^']+)'", code).group(1)
        lost = re.search(r"error\(AGENT_LOST_MARK \+ '([^']*)' \+ seen\.error \+ '\)'\)", _function(code, "judgedAgentLoss"))
        err = ({"kind": "error", "message": mark + lost.group(1) + said + ")"} if kind == "lost" else
               {"kind": "aborted", "message": "org.jenkinsci.plugins.workflow.steps.FlowInterruptedException"})
        failure = {"cls": "", "reason": "", "node": ""}
    else:
        failure.update(cls=unavailable.group(1), reason=unavailable.group(2) + (said or "interrupted") + ")")
    record = _function(code, "recordFailedTry")
    branches = re.findall(r"(?:if|else if) \((.*?)\) \{\s*failure\.cls = '(\w+)'\s*failure\.reason = ([^\n]*)\n", record)
    assert branches, "recordFailedTry classes no failed try"
    runs_again = err["kind"] != "aborted" and not err["message"].endswith("exit code 2")
    holds = {"agentLost(err)": lambda: err["message"].startswith(re.search(r"AGENT_LOST_MARK = '([^']+)'", code).group(1)),
             "healthFailed(err)": lambda: _err_predicate(code, "healthFailed", err["message"]),
             "err.getClass().getSimpleName() == 'FlowInterruptedException'": lambda: err["kind"] == "aborted",
             "!runsAgain(err)": lambda: not runs_again, "!failure.cls": lambda: not failure["cls"]}
    for condition, cls, reason in branches:
        if holds[condition]():
            literal = re.fullmatch(r"'([^']*)'", reason)
            if literal:
                failure.update(cls=cls, reason=literal.group(1))
            elif condition == "healthFailed(err)":
                assert reason == "'health-check-failed: ' + (failure.reason.startsWith('health-check-failed: ') ?", reason
                said_health = failure["reason"].startswith("health-check-failed: ")
                failure.update(cls=cls, reason="health-check-failed: " + (
                    failure["reason"][len("health-check-failed: "):] if said_health
                    else err["message"][len(_field(code, "HEALTH_FAULT_MARK")):]))
            else:
                assert reason == "'agent-lost: ' + ('' + err.getMessage()).substring(AGENT_LOST_MARK.length())", reason
                mark = re.search(r"AGENT_LOST_MARK = '([^']+)'", code).group(1)
                failure.update(cls=cls, reason="agent-lost: " + err["message"][len(mark):])
            break
    # a classifier's reason that names a node's fault the try did not establish is recorded as unconfirmed
    relabel = re.search(r"if \(!nodeFault\(err\) && namesNodeFault\(failure\.reason\)\) \{\s*"
                        r"failure\.reason = UNCONFIRMED_FAULT \+ failure\.reason\s*\}", record)
    cases = re.findall(r"'([^']+)'", re.search(r"@Field def NODE_FAULT_CASES = \[([^\]]*)\]", code).group(1))
    if relabel and not node_fault(text, err["message"]) and any(failure["reason"].startswith(c) for c in cases):
        failure["reason"] = _field(code, "UNCONFIRMED_FAULT") + failure["reason"]
    entry = {"stage": "hub-03", "attempt": "1", "node": failure["node"] or node, "retry": "", "error": err["message"],
             "cls": failure["cls"], "reason": failure["reason"]}
    entry["excluded"] = bool(entry["node"]) and excluded_by_record(text, err["message"], entry["reason"])
    excluded = [entry["node"]] if entry["excluded"] else []
    kept = " ".join(_function(code, "keptOutNode").split())
    assert "{ def kept = excludedNodeNames()" in kept and "if (kept) { def ask = labelWithout(label, kept)" in kept
    assert "ask = '(' + ask + ') && !' + quotedLabelAtom(nodes[i])" in _function(code, "labelWithout")
    ask = later
    for name in excluded:
        ask = f'({ask}) && !"{name}"'
    report = retry_report(text, [entry], [{"node": entry["node"], "stage": entry["stage"], "reason": entry["reason"]}]
                          if entry["excluded"] else [])
    return {"cls": entry["cls"], "reason": entry["reason"], "excluded": entry["excluded"],
            "runs_again": runs_again and entry["cls"] != "test", "row": tsv_rows(text, [entry])[0],
            "next_request_takes_node": label_matches(ask, {node, later}), "log": report["log"],
            "summary": report["summary"]}


def tsv_rows(text: str, tries: list[dict]) -> list[list[str]]:
    """retried.tsv's rows for `tries` (each: stage, attempt, node, retry, error, cls, reason, excluded), by
    evaluating the line expression of the Jenkinsfile's `retriedLines` (the Groovy concatenation, with each
    `r.<field>` read from the try and `(r.excluded ? 'excluded' : '')` as a conditional)."""
    body = _function(_code_of(text), "retriedLines")
    expression = " ".join(re.search(r"lines << (.*?)\n  \}", body, re.S).group(1).split())
    expression = re.sub(r"\(r\.excluded \? 'excluded' : ''\)", "('excluded' if r['excluded'] else '')", expression)
    expression = re.sub(r"\br\.(\w+)", r"r['\1']", expression)
    rows = []
    for r in tries:
        line = eval(expression, {"r": r})  # only string concatenation and replace over the fields
        rows.append(line.split("\t"))
    return rows


def _groovy_strings(expression: str) -> str:
    """A Groovy string expression of reportRetries in Python: `x.join('s')` as `'s'.join(x)`, `(x ? a : '')` and
    `x ? a : b` as Python's conditional, `xs[i].f` as the entry's field, htmlText(...) as html_text(...)."""
    expression = " ".join(expression.split())
    expression = re.sub(r"excludedNodes\[i\]\.(\w+)", r"e['\1']", expression)
    expression = re.sub(r"\b(\w+)\.join\(('(?:[^'\\]|\\.)*')\)", r"\2.join(\1)", expression)
    expression = re.sub(r"\((\w+) \? (.*) : ''\)", r"((\2) if \1 else '')", expression)
    expression = re.sub(r"^(\w+) \? (.*) : ('[^']*')$", r"(\2) if \1 else \3", expression)
    return expression.replace("htmlText(", "html_text(")


def retry_report(text: str, tries: list[dict], excluded: list[dict]) -> dict:
    """What the Jenkinsfile's reportRetries prints to the build's log for `tries` (its `failed tries` echo) and puts
    on the build page (its addSummary text), with `excluded` its excludedNodes entries (node, stage, reason): its own
    expressions evaluated over retriedLines' lines (tsv_rows) and htmlText's own replace chain. The page is given
    nothing (None) when no try failed."""
    code = _code_of(text)
    report = _function(code, "reportRetries")
    chain = re.search(r"return (s(?:\.replace\('[^']*', '[^']*'\))+)", _function(code, "htmlText")).group(1)

    def html_text(s: str) -> str:
        return eval(chain, {"s": s})  # only str.replace over the text

    lines = ["\t".join(row) for row in tsv_rows(text, tries)]
    names = [_groovy_strings(m) for m in re.findall(r"excluded << \((.*?)\)\n", report)]
    assert len(names) == 1, "reportRetries names no excluded node"
    shown = [eval(names[0], {"e": e}) for e in excluded]
    log = re.search(r"echo (lines \? .*? : '[^']*')\n", report)
    page = re.search(r"addSummary\(icon: '[^']*',\s*text: (.*?)\)\n", report, re.S)
    assert log and page, "reportRetries prints no failed tries to the log or the build page"
    assert "if (lines) {" in report[:page.start()], "the build page is not given the failed tries only when there are any"
    scope = {"lines": lines, "excluded": shown, "html_text": html_text}
    return {"log": eval(_groovy_strings(log.group(1)), scope),
            "summary": eval(_groovy_strings(page.group(1)), scope) if lines else None}


def audit_trail_problems(text: str) -> list[str]:
    """Why a failed try of the mutation pipeline could be missing from retried.tsv or the build's report."""
    code = _code_of(text)
    problems = []
    two = " ".join(_function(code, "twoTries").split())
    tried = two.find("recordedTry(o, 1, held1, failure, null) { placeNode(o, label, { held1.node = env.NODE_NAME }) {")
    first = two.find("first = held1.entry")
    again = two.find("if (!runsAgain(err))")
    judged = two.find("failure.cls == 'test'")
    if not -1 < tried < first < again < judged:
        problems.append("a failed first try is not recorded before it is judged: a refused request, an abort or a "
                        "test failure, which are not run again, would leave no line")
    if "recordedTry(o, 2, held, second, null) { onOtherAgent(o, o.label.call(2), failedNode, body, held, second) }" not in two:
        problems.append("a failed second try is not recorded with its node and class")
    problems += recorded_try_problems(text)
    if "first.retry = passedOn" not in two:
        problems.append("the first try's line does not name the node the block passed on")
    record = " ".join(_function(code, "recordFailedTry").split())
    for want in ("failure.cls = 'aborted'", "failure.cls = 'refused'", "failure.cls = 'infrastructure'", "failedTries << entry",
                 "entry.excluded = excludeNode(entry.node, o.name, failure.reason, nodeFault(err))", "cls: failure.cls, reason: failure.reason",
                 "node: failure.node ?: node"):
        if want not in record:
            problems.append(f"recordFailedTry lacks {want!r}")
    lines = " ".join(_function(code, "retriedLines").split())
    columns = ("r.stage + '\\t' + r.node + '\\t' + r.retry + '\\t' + r.error.replace('\\t', ' ') + '\\t' + r.cls + "
               "'\\t' + r.reason.replace('\\t', ' ') + '\\t' + r.attempt + '\\t' + (r.excluded ? 'excluded' : '')")
    if columns not in lines or "for (int i = 0; i < failedTries.size(); i++)" not in lines:
        problems.append("retriedLines is not one line per failed try: stage, node, retry node, error, class, reason, try, excluded")
    report = " ".join(_function(code, "reportRetries").split())
    publish = " ".join(_function(code, "publishRecord").split())
    if "writeFile file: 'retried.tsv'" not in publish or "archiveArtifacts artifacts: 'retried.tsv'" not in publish or \
            "publishRecord('record', [])" not in report:
        problems.append("reportRetries does not write and archive retried.tsv")
    for want in ("echo 'excluded from the rest of the build:", "currentBuild.description", "addSummary(", "Excluded from the rest of the build: "):
        if want not in report:
            problems.append(f"the report does not name the excluded nodes and why ({want!r} missing)")
    if not re.search(r"post \{\s*always \{\s*script \{\s*reportRetries\(\)", code):
        problems.append("the failed tries are reported only when a stage runs them: a build that fails in Shards is on no record")
    merge = text[text.index("stage('Merge')"):]
    if "reportRetries" in merge.split("post {")[0]:
        problems.append("the Merge stage reports the failed tries: a build that ends before it records none")
    return problems


def recorded_try_problems(text: str) -> list[str]:
    """Why a failed try of a node block could leave no line: every try runs through one helper, recordedTry, which
    puts whatever the try failed with on the record (recordFailedTry, which also excludes the node when the reason
    names it) before the error goes on. recordFailedTry is called nowhere else; the two retry policies (twoTries,
    keptOutBlock) make their node requests only inside it; and no other function of the pipeline asks for a node
    except through them and the request machinery they call."""
    code = _code_of(text)
    problems = []
    helper = " ".join(_function(code, "recordedTry").split())
    catch = helper.find("} catch (err) {")
    recorded = helper.find("held.entry = recordFailedTry(o, attempt, held.node, failure, err) throw err }")
    if not -1 < helper.find("try { return request.call()") < catch < recorded or "throw err" in helper[catch:recorded]:
        problems.append("recordedTry does not record every failure of the try before its error goes on")
    defs = _defs(code)
    calls = sorted(name for name, body in defs.items() if name not in ("recordedTry", "recordFailedTry")
                   and re.search(r"\brecordFailedTry\(", body))
    if calls:
        problems.append(f"a failed try is recorded beside recordedTry, in {calls}")
    takes = {name for name, body in defs.items() if re.search(r"\bnode\(", body)}
    grown = True
    while grown:
        grown = False
        for name, body in defs.items():
            if name not in takes and any(re.search(rf"\b{t}\(", body) for t in takes):
                takes.add(name)
                grown = True
    machinery = {"authNode", "shardNode", "placeNode", "keptOutNode", "nodeWithin", "onOtherAgent"}
    policies = {"twoTries", "keptOutBlock"}
    for name in sorted(takes - machinery - policies):
        body = defs[name]
        direct = sorted(m for m in machinery if re.search(rf"\b{m}\(", body))
        if direct:
            problems.append(f"{name} asks for a node through {direct}, outside the tries recordedTry records")
    for name in sorted(policies):
        body = defs[name]
        for m in machinery:
            for call in re.finditer(rf"\b{m}\(", body):
                inside = [s for s in re.finditer(r"recordedTry\(", body) if s.start() < call.start() and
                          _closing(body, body.index("{", _closing(body, s.end() - 1) + 1)) > call.start()]
                if not inside:
                    problems.append(f"{name} calls {m} outside recordedTry: a failure there is on no record")
    return problems


def agent_loss_problems(text: str) -> list[str]:
    """Why a try whose node Jenkins removed (or whose agent went offline) could pass for an abort: Jenkins sends
    such a block an interruption (FlowInterruptedException carrying RemovedNodeCause) whose cause a sandboxed
    script cannot read, so every node request runs inside judgedAgentLoss, where the retry step's own agent()
    condition judges it; the step's second pass never runs the block again and fails it with AGENT_LOST_MARK,
    which recordFailedTry takes for an `agent-lost` infrastructure failure of the node: excluded, run again."""
    code = _code_of(text)
    problems = []
    judged = " ".join(_function(code, "judgedAgentLoss").split())
    if "retry(count: 2, conditions: [agent()]) {" not in judged:
        problems.append("the lost agent is not judged by Jenkins' own agent() condition of the retry step")
    once = judged.find("if (seen.passes == 1) {")
    if not -1 < once < judged.find("body()") or "seen.error = firstErrorLine(err)" not in judged:
        problems.append("the retry step's second pass runs the block again, or the first error is not kept")
    if "if (seen.passes > 1) { error(AGENT_LOST_MARK + " not in judged:
        problems.append("a block Jenkins judged a lost agent does not fail with AGENT_LOST_MARK")
    if not re.search(r"@Field def AGENT_LOST_MARK = '[^']+'", code) or \
            "startsWith(AGENT_LOST_MARK)" not in _function(code, "agentLost"):
        problems.append("agentLost does not recognise judgedAgentLoss's failure")
    for function in ("authNode", "shardNode"):
        body = _function(code, function)
        wrapper = body.find("judgedAgentLoss {")
        request = body.find("node(label) {" if function == "authNode" else "node(ask) {")
        if not -1 < wrapper < request < _closing(body, wrapper + len("judgedAgentLoss ")):
            problems.append(f"{function}'s node request is not inside judgedAgentLoss: its lost agent passes for an abort")
    record = _function(code, "recordFailedTry")
    lost = re.search(r"if \(agentLost\(err\)\) \{\s*failure\.cls = 'infrastructure'\s*failure\.reason = 'agent-lost: '", record)
    if not lost or lost.start() > record.find("FlowInterruptedException"):
        problems.append("recordFailedTry does not take a lost agent for an agent-lost infrastructure failure first")
    elif not node_fault(text, _field(code, "AGENT_LOST_MARK") + "Jenkins lost the agent of the node under the block (x)"):
        problems.append("an agent-lost reason does not exclude its node")
    # the failure is the error step's (not an interruption) and does not end in exit status 2: it runs again
    if "FlowInterruptedException" not in _function(code, "runsAgain") or \
            not re.search(r"error\(AGENT_LOST_MARK \+ [^\n]*'\)'\)", judged):
        problems.append("a lost agent is not run again on another node")
    return problems


def fc_judged(**args) -> tuple[str, str]:
    """ci/failure_class.py's class and reason for a failed shard try with no junit, as the mutation pipeline runs
    it (--node-judged)."""
    spec = importlib.util.spec_from_file_location("failure_class_judged", REPO / "ci" / "failure_class.py")
    fc = importlib.util.module_from_spec(spec)
    sys.modules["failure_class_judged"] = fc
    spec.loader.exec_module(fc)
    return fc.classify(junit=fc.Junit(files=0, unreadable=0, cases=0, failed=0, messages=()), node_judged=True, **args)


def health_check_step_problems(text: str) -> list[str]:
    """Why a shard's node could be kept out for a health check it did not fail: each shard branch checks its node
    through nodeHealthCheck before anything else, which fails the try with HEALTH_FAULT_MARK only for the script's
    own finding (exit status 75) and an ordinary error for any other failed status; and the classifier is told the
    pipeline judges its node's faults (--node-judged), so neither error text nor exit 75 alone reads as one."""
    code = _code_of(text)
    problems = []
    shard = _function(code, "shardBranch")
    check = shard.find("nodeHealthCheck(shard.peakDisk)")
    if not -1 < shard.find("timeout(time: shardBound()") < check < shard.find("unstash 'mutation-tree-'"):
        problems.append("a shard branch does not check its node (nodeHealthCheck) before it unstashes and runs")
    step = " ".join(_function(code, "nodeHealthCheck").split())
    if not re.search(r"st = sh\(returnStatus: true, script: '[^']*ci/node-health heavy >\.tries/node-health\.log", step):
        problems.append("nodeHealthCheck does not run ci/node-health with its status and its log kept in .tries")
    marked = re.findall(r"if \(st (==|!=) (\d+)\) \{ error\((HEALTH_FAULT_MARK \+ )?'", step)
    if marked[:1] != [("==", "75", "HEALTH_FAULT_MARK + ")] or ("!=", "0", "") not in marked:
        problems.append("nodeHealthCheck does not mark exit status 75 alone as the node's fault, every other failed "
                        "status as an ordinary error")
    if " --node-judged " not in _function(code, "classifyFailure"):
        problems.append("the classifier is not told the pipeline judges its node's faults (--node-judged)")
    return problems


def fault_class_problems(text: str) -> list[str]:
    """Why a try could be classed, or its node kept out of the build, for something that is not its node's fault.
    Only a node shown to be at fault joins the exclusion list (nodeFault, on the try's error, never its reason):
    one whose agent Jenkins confirmed lost (judgedAgentLoss) or one whose own ci/node-health step failed. A classifier that could not be launched or
    printed no class (`classifier-unavailable`) is infrastructure and run again, but excludes no node.
    A try that failed outside its body without Jenkins judging its agent lost (a checkout the upstream refused, a
    placement) is `infrastructure`, run again, and keeps its own class and reason, but its node stays in the
    build's later requests. The classifier is not the try's body: an abort or a bound that ran out under it
    stays the abort of the try (recorded as `aborted`, never run again, no node excluded), and a lost agent under
    it is the lost agent of the block (passOnAgentOrAbort), not a node that could not run the classifier."""
    code = _code_of(text)
    problems = []
    record = _function(code, "recordFailedTry")
    outside = re.search(r"else if \(!failure\.cls\) \{\s*failure\.cls = 'infrastructure'\s*failure\.reason = '([^']+)'", record)
    if not outside:
        problems.append("recordFailedTry does not class a try that failed outside its body as infrastructure")
    else:
        if excluded_by_record(text, "git fetch failed: upstream returned HTTP 503", outside.group(1)):
            problems.append(f"a try that failed outside its body ({outside.group(1)!r}) keeps its node out of the build, "
                            "though nothing shows the node at fault")
        if outside.group(1).startswith(("agent-lost:", "health-check-failed:")):
            problems.append("a try that failed outside its body is recorded as a node fault (a lost agent, a failed "
                            "health check) it did not establish")
    for reason in ("classifier-unavailable: the node could not run it (x)", "classifier-unavailable: it printed no class ()",
                   "agent-lost: Jenkins reported 'Cannot contact'", "health-check-failed: ci/node-health failed this node (exit status 75)"):
        if excluded_by_record(text, "script returned exit code 75", reason):
            problems.append(f"a classifier that could not run ({reason!r}) keeps its node out of the build, though "
                            "nothing shows the node at fault (its image pull can fail upstream)")
    classify = _function(code, "classifyFailure")
    caught = classify.find("} catch (classifyErr) {")
    handed = classify.find("passOnAgentOrAbort(classifyErr)", caught)
    unavailable = classify.find("'classifier-unavailable: the node could not run it (", caught)
    if not -1 < caught < handed < unavailable:
        problems.append("classifyFailure takes a lost agent or an abort under the classifier for a node that could not "
                        "run it: passOnAgentOrAbort(classifyErr) must come first in its catch")
    tried = _function(code, "classifiedTry")
    if "err.getClass().getSimpleName() != 'FlowInterruptedException'" not in tried:
        problems.append("classifiedTry classifies an abort or a bound that ran out as a failure of the node")
    handing = " ".join(_function(code, "passOnAgentOrAbort").split())
    if not -1 < handing.find("lostAgentIn(err)") < handing.find("FlowInterruptedException") or "throw err" not in handing:
        problems.append("passOnAgentOrAbort does not hand on a lost agent first and an abort or a bound second")
    return problems


def kept_out_block_problems(text: str) -> list[str]:
    """Why a node block outside twoTries (Validate, Merge, the post step's record) whose agent Jenkins lost could
    leave its node in the build or its failure off the record: keptOutBlock takes judgedAgentLoss's failure for a
    failed try (recordFailedTry, which classes it agent-lost and excludes the node), runs the block once more
    outside the exclusions and names that node in the first try's line, and records a second loss too. Any other
    failure of either try is recorded as well (class `failed`, `refused` or `aborted`, no exclusion, no rerun)
    before its error goes on unchanged. The record writes retried.tsv before it reports, so its own loss is in both,
    and publishes it once more, off the nodes it failed on (for that request alone: no node joins the build's
    exclusions), whenever the file it archived is not the record of every failed try: a try of the record that
    failed after its archive (its cleanup losing the agent) or before it (the archive failing). The second try of a
    block names its node in the first try's line from the moment it holds it, and takes it back if it fails."""
    code = _code_of(text)
    problems = []
    kept = " ".join(_function(code, "keptOutBlock").split())
    loop = kept.find("for (int attempt = 1; attempt <= 2; attempt++) {")
    recorded = kept.find("recordedTry([name: name], attempt, held, [cls: 'failed', reason: BLOCK_FAILED_REASON, node: ''], {")
    request = kept.find("keptOutNode(agentLabel(), avoid, {")
    judged = kept.find("if (!agentLost(err) || attempt == 2) { throw err } first = held.entry")
    catch = kept.find("} catch (err) {")
    if not -1 < loop < recorded < request < catch < judged or "throw err" in kept[catch:judged]:
        problems.append("keptOutBlock does not record every failed try, of either attempt and whatever failed it, before "
                        "it judges whether to run the block again (only a lost agent, on the first attempt, is)")
    if not re.search(r"@Field def BLOCK_FAILED_REASON = 'block-failed: [^']+'", code) or \
            not node_fault(text, _field(code, "AGENT_LOST_MARK") + "x") or \
            excluded_by_record(text, "script returned exit code 1", "block-failed: the block failed on its node"):
        problems.append("a failed try of a block outside twoTries that is no lost agent is not classed `failed`, "
                        "or excludes its node")
    if "first = held.entry" not in kept or "first.retry = held.node" not in kept or \
            "retriedStages << [stage: name, failed: first.node, node: held.node" not in kept:
        problems.append("keptOutBlock does not name the node a block passed on after it lost its agent")
    if "    failedAreas = []\n" not in _function(code, "mergeAreas").split("keptOutBlock('Merge', []) {", 1)[-1]:
        problems.append("a Merge run again after a lost agent keeps the areas its first try failed")
    if re.search(r"\.clear\(\)", code):
        # the script sandbox refuses Collection.clear: build 55 lost its Merge to it after every shard had passed
        problems.append("the pipeline calls Collection.clear, which Jenkins' script sandbox refuses")
    report = " ".join(_function(code, "reportRetries").split())
    publish = " ".join(_function(code, "publishRecord").split())
    first, again, republish, lines = (report.find(s) for s in (
        "publishRecord('record', [])",
        "while (recordArchived != retriedLines() && recordMayPublishAgain(avoided)) { avoided = recordFailedNodes()",
        "publishRecord('record-again', avoided)", "def lines = retriedLines()"))
    if not -1 < first < lines or report.find("addSummary(") < lines or \
            "keptOutBlock(name, avoid) { def now = retriedLines() writeFile file: 'retried.tsv'" not in publish:
        problems.append("the record reports before it writes retried.tsv: its own lost agent is on neither")
    if not -1 < first < again < republish < lines or "recordArchived = now }" not in publish or \
            "@Field def recordArchived = null" not in code:
        problems.append("a try of the record that failed after (or before) the file it archived leaves that file short "
                        "of it: the record is not published again when the archived lines are not every failed try's")
    failed_nodes = " ".join(_function(code, "recordFailedNodes").split())
    if "if ((r.stage == 'record' || r.stage == 'record-again') && r.node && !nodes.contains(r.node)) { nodes << r.node }" \
            not in failed_nodes:
        problems.append("the record published again does not keep out every node a publication of the record failed on")
    again_rule = " ".join(_function(code, "recordMayPublishAgain").split())
    aborted = again_rule.find("if (last != null && (last.stage == 'record' || last.stage == 'record-again') && "
                              "last.cls == 'aborted') { return false }")
    first_time = again_rule.find("if (avoided == null) { return true }")
    grew = again_rule.find("def now = recordFailedNodes() for (int i = 0; i < now.size(); i++) { "
                           "if (!avoided.contains(now[i])) { return true } }")
    if not -1 < aborted < first_time < grew or not again_rule.endswith("return false"):
        problems.append("a record-again that failed in turn leaves the archived file short of its own failed tries "
                        "while a node it never failed on is left, or the publications do not end: the record is "
                        "published again only while the last one failed on a node none before it kept out, and "
                        "never after an abort")
    request = " ".join(_function(code, "keptOutNode").split())
    if "for (int i = 0; i < avoid.size(); i++) { if (avoid[i] && !kept.contains(avoid[i])) { kept << avoid[i] } }" \
            not in request or "excludeNode(" in request:
        problems.append("a request's own avoided nodes are not kept out of it, or join the build's exclusions")
    named = kept.find("held.node = env.NODE_NAME if (first != null) { first.retry = held.node } }")
    taken_back = kept.find("node: ''], { if (first != null) { first.retry = '' } }) {")
    helper = " ".join(_function(code, "recordedTry").split())
    if not -1 < taken_back < named < catch or \
            not -1 < helper.find("beforeRecord.call()") < helper.find("held.entry = recordFailedTry("):
        problems.append("the second try does not name its node in the first try's line before its body runs (the "
                        "record's own file lacks it), or a failed second try keeps it there")
    if "if (failedTries || planShards) {" not in report:
        problems.append("a build that failed a try before it planned a shard writes no retried.tsv")
    problems += recorded_try_problems(text)
    return problems


def cleanup_problems(text: str) -> list[str]:
    """Why an agent lost under a helper of a node block that logs its own errors could pass for that helper's
    error, or an ordinary error of it could fail a block or exclude a node. cleanJobWorkspace and cleanShard end
    every block on its node, and the Docker Hub login and the dependency-cache health check run inside it: an
    error of their own is logged and the build goes on, but a lost agent is the failure of the block
    (passOnAgentOrAbort), where judgedAgentLoss takes it for a lost agent (recorded, node excluded, run again) as it
    does one raised in the body. What a lost agent is, is Jenkins' own retry condition agent()'s to say (agentTakes
    asks it, of the failure and of each of its causes: lostAgentIn), never a copied list of exception classes: an
    agent gone offline, a closed channel, an end of stream, a removed node, a missing node context. An abort or a
    timeout of the helper goes on too, as before."""
    code = _code_of(text)
    problems = []
    takes = " ".join(_function(code, "agentTakes").split())
    if "retry(count: 2, conditions: [agent()]) { seen.passes++ if (seen.passes == 1) { throw t } }" not in takes or \
            "} catch (ignored) { return false }" not in takes or not takes.endswith("return seen.passes > 1"):
        problems.append("agentTakes does not ask Jenkins' agent() condition (a closure that throws the failure once, "
                        "run a second time only when the condition took it)")
    lost_in = " ".join(_function(code, "lostAgentIn").split())
    if "if (agentTakes(cause)) { return cause }" not in lost_in or "cause = cause.getCause()" not in lost_in \
            or not lost_in.endswith("return null"):
        problems.append("lostAgentIn does not ask agent() of the failure and each of its causes, or returns something "
                        "that is not the throwable the condition took")
    pass_on = " ".join(_function(code, "passOnAgentOrAbort").split())
    lost_at = pass_on.find("def lost = lostAgentIn(err) if (lost != null) { throw lost")
    abort_at = pass_on.find("if (err.getClass().getSimpleName() == 'FlowInterruptedException') { throw err")
    if not -1 < lost_at < abort_at:
        problems.append("passOnAgentOrAbort does not hand on a lost agent first, then an abort or a timeout")
    copied = re.findall(r"getSimpleName\(\) == '(\w+)'", code)
    if set(copied) - {"FlowInterruptedException"}:
        problems.append(f"a lost agent is judged by a copied class list ({sorted(set(copied))}), not by agent()")
    for function in ("cleanJobWorkspace", "cleanShard", "withDockerAuth", "decideDepsCache"):
        body = " ".join(_function(code, function).split())
        catch = body.find("} catch (err) {")
        if catch < 0:
            problems.append(f"{function} has no catch: an ordinary error of it would fail the block")
            continue
        handler = body[catch:]
        passed_on = handler.find("passOnAgentOrAbort(err)")
        logged = handler.find("echo '")
        if not -1 < passed_on < logged:
            problems.append(f"{function} swallows a lost agent (or an abort): the lost agent is on no record and its "
                            "node stays in the build")
        if logged < 0 or "throw err" in handler[logged:]:
            problems.append(f"{function} fails the block for an ordinary error of its own")
    on_node = " ".join(_function(code, "onNode").split())
    if not re.search(r"finally \{ try \{ if \(clean != null\) \{ clean\.call\(\) \} \} finally \{ cleanJobWorkspace\(\) \} \}", on_node):
        problems.append("a block's cleanup does not run last, in onNode's finally, whatever ended the block")
    return problems


def kept_out_request_problems(text: str) -> list[str]:
    """Why a node request that is not a shard's (Validate, Prepare, Merge, the post step's record) could be placed
    on a node the build excluded: each goes through keptOutNode, which asks for its label without the excluded
    nodes, read when it asks, withdraws that request when nothing was placed within RETRY_AGENT_MINUTES
    (nodeWithin) and only then asks for the plain label."""
    code = _code_of(text)
    problems = []
    for function, call in (("validateParameters", "keptOutBlock('Validate', []) {"), ("mergeAreas", "keptOutBlock('Merge', []) {"),
                           ("publishRecord", "keptOutBlock(name, avoid) {"), ("reportRetries", "publishRecord('record', [])")):
        if call not in _function(code, function):
            problems.append(f"{function} asks for its node without the excluded nodes")
    if "keptOutNode(agentLabel(), avoid, { held.node = env.NODE_NAME if (first != null) { first.retry = held.node } }, null, body)" \
            not in " ".join(_function(code, "keptOutBlock").split()):
        problems.append("keptOutBlock asks for its node without the excluded nodes")
    callers = {name for name, body in _defs(code).items() if re.search(r"\bkeptOutNode\(", body) and name != "keptOutNode"}
    if callers != {"placeNode", "keptOutBlock"}:
        problems.append(f"keptOutNode is asked for directly by {sorted(callers - {'placeNode', 'keptOutBlock'})}: "
                        "a lost agent there is on no record and excludes no node")
    if "keptOutNode(label, [], placed, o.clean, body)" not in _function(code, "placeNode"):
        problems.append("Prepare's first try asks for its node without the excluded nodes")
    callers = {name for name, body in _defs(code).items() if re.search(r"\bauthNode\(", body) and name != "authNode"}
    if callers != {"keptOutNode", "nodeWithin", "onOtherAgent"}:
        problems.append(f"authNode is asked for directly by {sorted(callers - {'keptOutNode', 'nodeWithin', 'onOtherAgent'})}")
    kept = " ".join(_function(code, "keptOutNode").split())
    order = [kept.find(s) for s in ("def kept = excludedNodeNames()", "if (kept) {", "def ask = labelWithout(label, kept)",
                                    "if (nodeWithin(ask, RETRY_AGENT_MINUTES, placed, clean, body)) { return }",
                                    "authNode(label, placed, clean, body)")]
    if not all(-1 < a < b for a, b in zip(order, order[1:])) or order[0] < 0:
        problems.append("keptOutNode does not ask without the excluded nodes first and the plain label only after the bound")
    within = " ".join(_function(code, "nodeWithin").split())
    for want in ("parallel(failFast: true, place: {", "if (claim.expired) { error(", "claim.node = env.NODE_NAME placed.call()",
                 "System.currentTimeMillis() - started > minutes * 60000L", "claim.expired = true error(",
                 "if (claim.node || !claim.expired) { throw err }", "return claim.node"):
        if want not in within:
            problems.append(f"nodeWithin does not withdraw an unplaced request after its bound ({want!r} missing)")
    return problems


def kept_out_problems(runs: list, faults: dict[str, int]) -> list[str]:
    """A request placed on a node after a shard's first try failed on it (a node fault): the build keeps that
    node out of every later request, whichever shard asks."""
    problems = []
    for shard in faults:
        first = next(r for r in runs if r[0] == shard)
        for other in runs:
            if other is not first and other[1] == first[1] and other[2] >= first[3]:
                problems.append(f"{other[0]} was placed on {first[1]} at minute {other[2]}, after {shard} failed "
                                f"there at minute {first[3]}")
    return problems


def _without_exclusive(text: str) -> str:
    """The shard branches as 1ea5db90d had them: twoTries without `exclusive`, so every try is authNode."""
    return text.replace("exclusive: true, ", "")


def _planted(text: str, function: str, old: str, new: str) -> str:
    """`text` with `old` replaced by `new` once, inside `function`."""
    at = text.index(f"def {function}(")
    assert old in text[at:], (function, old)
    return text[:at] + text[at:].replace(old, new, 1)


def _defs(code: str) -> dict[str, str]:
    return {name: _function(code, name) for name in re.findall(r"^def (\w+)\(", code, re.MULTILINE)}


def second_node_problems(text: str) -> list[str]:
    """A node block of the build that asks for a second node while it holds one: the work each node block
    runs (Validate's and Merge's authNode bodies, Prepare's and a shard's twoTries bodies, a shard's cleanup)
    reaches, through the Jenkinsfile's own functions, a function that takes a node."""
    code = _code_of(text)
    defs = _defs(code)
    takes = {name for name, body in defs.items() if re.search(r"\bnode\(", body)}
    grown = True
    while grown:
        grown = False
        for name, body in defs.items():
            if name not in takes and any(re.search(rf"\b{t}\(", body) for t in takes):
                takes.add(name)
                grown = True
    on_node = {"validateParameters": "keptOutBlock('Validate', []) {", "mergeAreas": "keptOutBlock('Merge', []) {",
               "prepareAreas": "String nodeLabel ->", "shardBranch": "String nodeLabel ->"}
    problems = []
    for function, opening in on_node.items():
        body = defs[function]
        assert opening in body, (function, opening)
        work = body[body.index(opening) + len(opening):]
        if function == "shardBranch":
            work += re.search(r"clean: \{([^}]*)\}", body).group(1) if "clean: {" in body else ""
        seen, todo = set(), set(re.findall(r"\b(\w+)\(", work)) & set(defs)
        while todo:
            name = todo.pop()
            if name in takes:
                problems.append(f"{function}'s node block reaches {name}, which takes a second node")
                continue
            seen.add(name)
            todo |= (set(re.findall(r"\b(\w+)\(", defs[name])) & set(defs)) - seen
    return problems


def test_no_node_runs_two_shards_at_once_and_a_faulty_node_stays_out_of_every_later_request():
    text = JENKINSFILE.read_text()
    policy = shard_placement_policy(text)
    assert policy == {"label": "mutationLabel()", "claims": True, "excludes_busy": True, "asks_again": True,
                      "queued": True, "one_ask_at_a_time": True, "fenced": True, "cap": None,
                      "keeps_out": True, "fallback": True, "one_build_at_a_time": True}
    # a build never holds a second executor of a node: one request asks at a time, after the one before claimed
    for fleet, minutes in [(BUILD_22_NODES, [67, 116, 210]), (FLEET, SHARD_MINUTES_12), (FLEET_7, SHARD_MINUTES_12)]:
        assert simulate_builds(policy, fleet, [minutes])[2] == []
    # every request queued at once, each with the busy nodes it read before: the next one is placed on the node
    # the first just claimed, takes its second executor, and only then leaves (build 33's mutation@2 workspaces)
    at_once = _planted(text, "shardNode",
                       "      waitUntil(initialRecurrencePeriod: 1000, quiet: true) {\n        shardAskers[0] == ticket\n      }\n", "")
    assert shard_placement_policy(at_once)["one_ask_at_a_time"] is False
    for fleet in (FLEET_7, FLEET):
        twice = simulate_builds(shard_placement_policy(at_once), fleet, [SHARD_MINUTES_12])[2]
        assert any(p.startswith("build 0 held two executors of node-a at minute 0") for p in twice), twice
    # the claim dropped inside the node block, as the block ends (e4cef6798): Jenkins frees the executor after the
    # block's step has returned, and the waiting request is given that node's other executor in between
    early = _planted(text, "shardNode", "          onNode(placed, body, clean)\n",
                     "          try {\n            onNode(placed, body, clean)\n          } finally {\n"
                     "            shardNodes = shardNodes - [claim.node]\n            shardNodeChanges++\n          }\n")
    early = _planted(early, "shardNode", "      if (claim.node) {\n        shardNodes = shardNodes - [claim.node]\n"
                     "        shardNodeChanges++\n      }\n", "")
    assert shard_placement_policy(early)["fenced"] is False
    no_fence = _planted(text, "executorReleased", "  sleep(time: RELEASE_FENCE_SECONDS, unit: 'SECONDS')\n", "")
    assert shard_placement_policy(no_fence)["fenced"] is False
    for planted in (early, no_fence):
        for fleet in (FLEET_7, FLEET, BUILD_22_NODES):
            twice = simulate_builds(shard_placement_policy(planted), fleet, [SHARD_MINUTES_12])[2]
            assert any(p.startswith("build 0 held two executors of ") for p in twice), (fleet, twice)
    # every other node block of the build (Validate, Prepare, Merge, a retry) ends with the same fence, so the
    # first shard is not given Prepare's node while its executor is still held
    code = _code_of(text)
    auth = _function(code, "authNode")
    assert re.search(r"try \{\s*judgedAgentLoss \{\s*node\(label\) \{\s*onNode\(placed, body, clean\)\s*\}\s*\}\s*"
                     r"\} finally \{\s*executorReleased\(\)\s*\}", auth), auth
    assert re.findall(r"\bnode\(\w+\)", code) == ["node(label)", "node(ask)"], "every node request is one of the two"
    # build 22: three shards on two nodes of two executors each
    runs = simulate_shards(policy, BUILD_22_NODES, [67, 116, 210])
    assert placement_problems(runs, BUILD_22_NODES) == []
    assert sorted(r[1] for r in runs[:2]) == ["node-a", "node-b"]
    assert runs[2][2] == 67, "the third shard waits for the first node to be released, then starts there"
    # the 1ea5db90d shape puts two shards on the preferred node at minute 0
    old = simulate_shards(shard_placement_policy(_without_exclusive(text)), BUILD_22_NODES, [67, 116, 210])
    assert any("both run on node-a from minute 0" in p for p in placement_problems(old, BUILD_22_NODES))
    # two builds triggered together: the newer one queues until the running one ends, so no node holds a shard
    # of each; with the option removed, both builds' first shards land on the preferred node at minute 0
    for fleet in (FLEET_7, FLEET):
        runs, queued, twice = simulate_builds(policy, fleet, [SHARD_MINUTES_12, SHARD_MINUTES_12[:5]])
        assert twice == []
        assert placement_problems(runs, fleet, queued) == []
        assert min(queued[r[0]] for r in runs if r[0].startswith("b1-")) == max(r[3] for r in runs if r[0].startswith("b0-"))
    assert text.count("    disableConcurrentBuilds()\n") == 1
    concurrent = text.replace("    disableConcurrentBuilds()\n", "")
    assert shard_placement_policy(concurrent)["one_build_at_a_time"] is False
    runs, queued, _ = simulate_builds(shard_placement_policy(concurrent), FLEET_7, [SHARD_MINUTES_12, [40, 40]])
    assert any("b0-s00 and b1-s00 both run on node-a from minute 0" in p
               for p in placement_problems(runs, FLEET_7, queued))
    # the cross-build rule takes nothing another project's job takes, and no node block asks for a second node
    code = _code_of(text)
    assert not re.search(r"\block\(|lockable|resource:", code)
    assert second_node_problems(text) == []
    for function, anchor in [("shardBranch", "        unstash 'mutation-tree-' + shard.area\n"),
                             ("mergeAreas", "      unstash 'mutation-plan'\n"),
                             ("prepareAreas", "      def made = '.lanes/' + lane + '/src/mutation'\n")]:
        nested = _planted(text, function, anchor, anchor + "        authNode(agentLabel(), {}, null) { echo 'x' }\n")
        assert any(f"{function}'s node block reaches authNode" in p for p in second_node_problems(nested)), function


    # a node that fails its health check or loses its agent under a shard stays out of every later request of the
    # build, of the shard that failed (its second try) and of every other shard that asks after the failure: the
    # node s01 failed on at minute 5 takes no other shard, though it is the free one
    faults = {"s01": 5}
    minutes = [60, 60, 60, 60, 30, 30, 30, 30]
    runs = simulate_builds(policy, FLEET, [minutes], faults)[0]
    assert kept_out_problems(runs, faults) == []
    assert {r[0] for r in runs} == {f"s{i:02d}" for i in range(8)}
    tries = [r for r in runs if r[0] == "s01"]
    assert len(tries) == 2 and tries[1][1] != tries[0][1], "the second try is on another node"
    for name, old, new in [
        ("no exclusion in the request", "  def kept = keepOut ? excludedNodeNames() : []\n", "  def kept = []\n"),
        ("first ask not without the excluded nodes", "if (!shardNode(label, placed, body, o.clean, 0, true)) {",
         "if (!shardNode(label, placed, body, o.clean, 0, false)) {"),
        ("node never excluded", "  entry.excluded = excludeNode(entry.node, o.name, failure.reason, nodeFault(err))\n", "  entry.excluded = false\n"),
        ("waiting requests not told", "    shardNodeChanges++\n    echo 'ralphd: node ' + node", "    echo 'ralphd: node ' + node"),
        ("an excluded node kept when given", " ||\n                (keepOut && excludedNodeNames().contains(env.NODE_NAME))", ""),
    ]:
        planted = text.replace(old, new, 1)
        assert planted != text, name
        assert shard_placement_policy(planted)["keeps_out"] is False, name
    unkept = text.replace("  def kept = keepOut ? excludedNodeNames() : []\n", "  def kept = []\n", 1)
    placed_again = kept_out_problems(simulate_builds(shard_placement_policy(unkept), FLEET, [minutes], faults)[0], faults)
    assert any(p.startswith("s04 was placed on node-b at minute 5, after s01 failed there at minute 5")
               for p in placed_again), placed_again
    # two nodes of the class, both failed: the exclusions leave nothing to place, and the request asks for the plain
    # label (once nothing of the build runs), so every shard still runs; without that fallback it waits for ever
    two_faults = {"s00": 5, "s01": 6}
    runs = simulate_builds(policy, BUILD_22_NODES, [[40, 40, 40]], two_faults)[0]
    assert {r[0] for r in runs} == {"s00", "s01", "s02"} and len([r for r in runs if r[0] == "s02"]) == 1
    assert [r for r in runs if r[0] == "s02"][0][2] == 6, "placed on the plain label as soon as nothing of the build runs"
    # the build's other node requests keep the excluded nodes out too: Validate, Prepare's first try, Merge and the
    # post step's record, each through keptOutNode, with the same bounded fallback to the plain label
    assert kept_out_request_problems(text) == []
    for name, function, old, new in [
        ("Merge on the bare label", "mergeAreas", "keptOutBlock('Merge', []) {", "authNode(agentLabel(), {}, null) {"),
        ("the record on the bare label", "publishRecord", "keptOutBlock(name, avoid) {", "authNode(agentLabel(), {}, null) {"),
        ("the record published off the build", "reportRetries", "    publishRecord('record', [])\n", "    authNode(agentLabel(), {}, null) {}\n"),
        ("Merge kept out but off the record", "mergeAreas", "keptOutBlock('Merge', []) {", "keptOutNode(agentLabel(), {}, null) {"),
        ("Validate kept out but off the record", "validateParameters", "keptOutBlock('Validate', []) {",
         "keptOutNode(agentLabel(), {}, null) {"),
        ("Prepare on the bare label", "placeNode", "    keptOutNode(label, [], placed, o.clean, body)\n", "    authNode(label, placed, o.clean, body)\n"),
        ("exclusions not read", "keptOutNode", "  def kept = excludedNodeNames()\n", "  def kept = []\n"),
        ("no fallback", "keptOutNode", "    if (nodeWithin(ask, RETRY_AGENT_MINUTES, placed, clean, body)) {\n      return\n    }\n",
         "    nodeWithin(ask, 0, placed, clean, body)\n    return\n"),
        ("never withdrawn", "nodeWithin", "    if (claim.node || !claim.expired) {", "    if (true) {"),
    ]:
        assert kept_out_request_problems(_planted(text, function, old, new)) != [], name
    unbounded = _planted(text, "placeNode", "      shardNode(label, placed, body, o.clean, 0, false)\n", "")
    assert shard_placement_policy(unbounded)["fallback"] is False
    with pytest.raises(AssertionError, match="wait forever"):
        simulate_builds(shard_placement_policy(unbounded), BUILD_22_NODES, [[40, 40, 40]], two_faults)


def test_shards_use_every_free_node_of_the_live_class_seven_or_four_and_a_waiting_shard_takes_any_released_one():
    text = JENKINSFILE.read_text()
    policy = shard_placement_policy(text)
    for fleet in (FLEET_7, FLEET):
        runs = simulate_shards(policy, fleet, SHARD_MINUTES_12)
        assert placement_problems(runs, fleet) == []
        assert {r[1] for r in runs if r[2] == 0} == set(fleet), "every node of the class starts a shard at once"
        assert len({r[1] for r in runs}) == len(fleet)
    # a request that keeps the label it first asked for (no asking again) waits for one particular node set
    # while another node is free: the check rejects it
    stale = dict(policy, asks_again=False)
    stale_runs = simulate_shards(stale, FLEET, [30, 50, 70, 90, 20, 40, 60, 10, 80])
    assert any("while a node of the class was free" in p for p in placement_problems(stale_runs, FLEET))
    # the shard branches without `exclusive`: two shards on the preferred node of the seven at minute 0
    old = simulate_shards(shard_placement_policy(_without_exclusive(text)), FLEET_7, SHARD_MINUTES_12)
    assert any("both run on node-a from minute 0" in p for p in placement_problems(old, FLEET_7))
    # a fixed bound on the shards running at once, below the fleet's size, leaves nodes idle while shards wait
    capped = [
        _planted(text, "shardNode", "  def waited = 0L\n", "  def waited = 0L\n  waitUntil(quiet: true) { shardNodes.size() < 4 }\n"),
        _planted(text, "runShards", "  if (branches) {\n    parallel branches\n  }",
                 "  for (ids in branches.keySet().toList().collate(4)) {\n    parallel branches.subMap(ids)\n  }"),
    ]
    for planted in capped:
        capped_policy = shard_placement_policy(planted)
        assert capped_policy["cap"] == 4
        capped_runs = simulate_shards(capped_policy, FLEET_7, SHARD_MINUTES_12)
        assert any("while a node of the class was free (node-e at minute 0)" in p
                   for p in placement_problems(capped_runs, FLEET_7))


def test_a_shard_label_narrowed_by_a_memory_label_or_to_named_nodes_is_rejected():
    text = JENKINSFILE.read_text()
    for planted, idle in [
        ("label: { int attempt -> mutationLabel() + ' && mem-12g' }", "node-a"),
        ("label: { int attempt -> mutationLabel() + ' && (node-a || node-b)' }", "node-c"),
        ("label: { int attempt -> '(' + mutationLabel() + ') && node-a' }", "node-b"),
    ]:
        narrowed = _planted(text, "shardBranch", "label: { int attempt -> mutationLabel() }", planted)
        policy = shard_placement_policy(narrowed)
        assert policy["label"] != "mutationLabel()"
        runs = simulate_shards(policy, FLEET_7, SHARD_MINUTES_12)
        assert any(f"while a node of the class was free ({idle} at minute 0)" in p
                   for p in placement_problems(runs, FLEET_7)), planted
    with pytest.raises(AssertionError, match="only the class label or an expression over it"):
        simulate_shards(dict(shard_placement_policy(text), label="siteLabel()"), FLEET_7, [10])


# --- what a shard leaves on its node ------------------------------------------------------------------

def shard_try_paths(text: str) -> dict[str, list[str]]:
    """The steps one try of a shard takes on its node, in order, when it passes, when its lane fails and when
    its checkout fails: onNode's checkout, the shard body's lane, stash and any cleanup in it, the
    classification of a failed try (classifiedTry's catch), and the cleanup the shard branch hands to twoTries,
    wherever it runs: in onNode's `finally` around the checkout and the body, given to every node request of the
    shard (its first try and its second), or in classifiedTry's `finally` around the body alone."""
    code = _code_of(text)
    shard = _function(code, "shardBranch")
    body = shard[shard.index("String nodeLabel ->"):]
    marks = [(m.start(), "lane") for m in re.finditer(r"mutationLane\(", body)] + \
        [(m.start(), "stash") for m in re.finditer(r"stash name: 'mutation-shard-'", body)] + \
        [(m.start(), "clean") for m in re.finditer(r"cleanShard\(|jenkins-shard-clean", body)]
    steps = [step for _, step in sorted(marks)]
    handed = "clean: { cleanShard(shard.id) }" in shard
    tried = _function(code, "classifiedTry")
    caught = tried.find("} catch (err) {")
    classifies = caught > -1 and "classifyFailure(err)" in tried[caught:]
    around_body = handed and "} finally {" in tried[caught:] and "o.clean.call()" in tried[caught:]
    on = _function(code, "onNode")
    opened, checkout, ran = on.find("try {"), on.find("checkoutNode()"), on.find("withDockerAuth(body)")
    finished = on.find("} finally {")
    other = _function(code, "onOtherAgent")
    around_node = handed and -1 < opened < checkout < ran < finished < on.find("clean.call()") and \
        "shardNode(label, placed, body, o.clean, 0, true)" in _function(code, "placeNode") and \
        "keptOutNode(label, [], placed, o.clean, body)" in _function(code, "placeNode") and \
        "authNode(label, placed, clean, body)" in _function(code, "keptOutNode") and \
        "}, clean, body)" in _function(code, "nodeWithin") and \
        "{ classifiedTry(o, label, body, failure) }, o.clean, bound, keepOut)" in other and \
        "authNode(ask, { placedOn = env.NODE_NAME; held.node = placedOn }, o.clean) {" in other
    after = (["clean"] if around_body else []) + (["clean"] if around_node else [])
    failed = steps[:steps.index("lane") + 1] if "lane" in steps else steps
    return {"passed": steps + after, "failed": failed + (["classify"] if classifies else []) + after,
            "checkout": ["checkout"] + (["clean"] if around_node else [])}


def test_every_try_of_a_shard_cleans_its_node_after_the_stash_and_leaves_nothing(tmp_path):
    text = JENKINSFILE.read_text()
    code = _code_of(text)
    # the order: the stash, then the cleanup; a failed try: the classifier reads .tries, then the cleanup
    # and a try whose checkout failed or was interrupted cleans up too
    paths = shard_try_paths(text)
    assert paths == {"passed": ["lane", "stash", "clean"], "failed": ["lane", "classify", "clean"],
                     "checkout": ["checkout", "clean"]}
    assert "classifiedTry(o, label, body, failure)" in _function(code, "twoTries")
    assert _function(code, "onOtherAgent").count("classifiedTry(o, label, body, failure)") == 2, \
        "the second try, on another node, cleans up the same way"
    removed = text.replace("clean: { cleanShard(shard.id) },", "")
    early = _planted(removed, "shardBranch", "        stash name: 'mutation-shard-'",
                     "        cleanShard(shard.id)\n        stash name: 'mutation-shard-'")
    no_finally = _planted(text, "onNode", "  } finally {\n    try {\n      if (clean != null) {\n        clean.call()\n      }\n"
                          "    } finally {\n      cleanJobWorkspace()\n    }\n  }",
                          "    if (clean != null) {\n      clean.call()\n    }\n  } finally {\n    cleanJobWorkspace()\n  }")
    # e4cef6798's shape: the cleanup in classifiedTry's finally, around the body alone, not the checkout
    around_body = _planted(_planted(no_finally, "onNode", "    if (clean != null) {\n      clean.call()\n    }\n", ""),
                           "classifiedTry", "    throw err\n  }\n",
                           "    throw err\n  } finally {\n    if (o.clean != null) {\n      o.clean.call()\n    }\n  }\n")
    assert shard_try_paths(removed) == {"passed": ["lane", "stash"], "failed": ["lane", "classify"],
                                        "checkout": ["checkout"]}
    assert shard_try_paths(early)["passed"] == ["lane", "clean", "stash"]
    assert shard_try_paths(no_finally)["failed"] == ["lane", "classify"]
    assert shard_try_paths(around_body) == {"passed": ["lane", "stash", "clean"], "failed": ["lane", "classify", "clean"],
                                            "checkout": ["checkout"]}
    # a node with no checkout still has the cleanup's scripts: Prepare stashes them, cleanShard unstashes them
    clean = _function(code, "cleanShard")
    shipped = re.search(r"stash name: 'mutation-clean', includes: '([^']+)'", _function(code, "prepareAreas")).group(1)
    assert "dir(scripts) {\n      unstash 'mutation-clean'\n    }" in clean and "'SHARD_CLEAN=' + scripts" in clean

    # the commands: cleanShard's environment and sh step, run on a scratch workspace shaped like a finished
    # shard's, with the scripts it calls copied from ci/ now and a docker that only answers and records
    suffix = re.search(r"'BUILD_TAG=' \+ env\.BUILD_TAG \+ '([^']+)' \+ id", clean).group(1)
    assert re.search(r"'RALPHD_RUN_ID=' \+ env\.BUILD_TAG\.toLowerCase\(\)[^\n]*\+ '" + re.escape(suffix) + r"' \+ id", clean)
    command = re.search(r"sh '([^']+)' \+ id", clean).group(1)
    shard_id, area, tag = "hub-03", "hub", "jenkins-ralphd-mutation-40"
    ws = tmp_path / "agent@site" / "mutation"  # an @ in a parent is not a workspace suffix
    ws.mkdir(parents=True)  # no checkout: the scripts come from the stash, unpacked in the node's temp directory
    unstashed = tmp_path / "agent@site" / "mutation@tmp" / "ralphd-shard-clean"
    for script in re.split(r",\s*", shipped):
        (unstashed / script).parent.mkdir(parents=True, exist_ok=True)
        (unstashed / script).write_bytes((REPO / script).read_bytes())
    tree = ws / ".lanes" / f"mutation-{shard_id}" / "src" / "mutation" / area
    for path, data in [(tree / "src" / "ralphd" / "ui_server.py", "x = 1\n"),
                       (tree / "src" / "ralphd" / "__pycache__" / "ui_server.cpython-312.pyc", "pyc"),
                       (ws / ".lanes" / f"mutation-{shard_id}" / "src" / "mutation" / "shards" / f"{shard_id}.json", "{}"),
                       (ws / "mutation-prep" / area / "manifest.json", "{}"),
                       (ws / "mutation-prep" / area / "src" / "ralphd" / "__pycache__" / "hub.cpython-312.pyc", "pyc"),
                       (ws / "mutation-prep" / "plan.json", "{}"),
                       (ws / "mutation-shards" / f"{shard_id}.json", "{}"),
                       (ws / ".tries" / f"mutation-{shard_id}.log", "log"),
                       (ws / ".tries" / "node-health.log", "ok"),
                       (ws / "kept.txt", "the checkout's own")]:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data)
    # lanes a build Jenkins killed outright left in other allocations of this job on the node (no running
    # container mounts them): the cleanup removes them too, a sibling's emptied .lanes with them
    earlier = tmp_path / "agent@site" / "mutation@2" / ".lanes" / "mutation-judges-01"
    earlier.mkdir(parents=True)
    killed_lane = tmp_path / "agent@site" / "mutation@19" / ".lanes" / "mutation-container-06"
    (killed_lane / "src" / "mutation" / "container").mkdir(parents=True)
    (killed_lane / "src" / "mutation" / "container" / "manifest.json").write_text("{}")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "docker.log"
    # a docker holding the lane's container and its tier's volume (files under $FAKE_DOCKER_STATE) that lists by
    # label and removes them; FAKE_DOCKER_REFUSES names what its rm refuses (exit 1, the object stays)
    state = tmp_path / "docker-state"
    (bin_dir / "docker").write_text(
        '#!/bin/sh\necho "$*" >>"$FAKE_DOCKER_LOG"\ns=$FAKE_DOCKER_STATE\n'
        'case "$*" in\n'
        '  "ps -aq --filter label=ralphd.ci=$LANE_TAG") [ ! -e "$s/c-lane" ] || echo c-lane ;;\n'
        '  "volume ls -q --filter label=ralphd.run=$LANE_RUN") [ ! -e "$s/v-tier" ] || echo v-tier ;;\n'
        '  "rm -f c-lane"|"volume rm -f v-tier")\n'
        '    case " $FAKE_DOCKER_REFUSES " in *" ${*##* } "*) echo "refused" >&2; exit 1 ;; esac\n'
        '    rm -f "$s/${*##* }" ;;\n'
        '  "ps -q --filter volume=$FAKE_DOCKER_MOUNTED") echo c-running ;;\n'
        '  "run --rm --user 0:0 -v "*/.lanes/*":/reap "*) m=${6%:/reap}; chmod -R u+rwX "$m" ;;\n'
        'esac\nexit 0\n')
    (bin_dir / "docker").chmod(0o755)
    lane_tag, lane_run = tag + suffix + shard_id, tag + suffix + shard_id
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path), "WORKSPACE": str(ws), "NODE_NAME": "node-c",
           "SHARD_CLEAN": str(unstashed),
           "PY_IMAGE": "python:fake", "BUILD_TAG": lane_tag, "RALPHD_RUN_ID": lane_run,
           "FAKE_DOCKER_LOG": str(log), "LANE_TAG": lane_tag, "LANE_RUN": lane_run,
           "FAKE_DOCKER_STATE": str(state), "FAKE_DOCKER_REFUSES": "", "FAKE_DOCKER_MOUNTED": "/nowhere"}

    def docker_holds(*names: str) -> None:
        state.mkdir(exist_ok=True)
        for name in names:
            (state / name).write_text("")

    docker_holds("c-lane", "v-tier")
    result = subprocess.run(["sh", "-c", command + shard_id], cwd=ws, env=env, capture_output=True, text=True,
                            timeout=60)
    assert result.returncode == 0, result.stderr
    assert sorted(p.name for p in ws.iterdir()) == ["kept.txt"], "the shard's lane, trees, result and logs"
    assert not list(tmp_path.joinpath("agent@site").rglob("*.pyc")) and not list(ws.rglob("__pycache__"))
    calls = log.read_text().splitlines()
    assert "rm -f c-lane" in calls and "volume rm -f v-tier" in calls, calls
    assert not list(state.iterdir()), "the lane's container and its tier's volume are gone"
    assert any(c.startswith(f"run --rm --user 0:0 -v {ws}:/reap ") for c in calls), "handed back as root first"
    line = result.stdout.strip().splitlines()[-1]
    match = re.fullmatch(rf"ralphd shard cleanup: {shard_id} on node-c: [0-9]+\.[0-9]G free on the workspace's "
                         rf"file system; left: none; removed earlier lanes: (.+)", line)
    assert match and set(match.group(1).split()) == {str(earlier), str(killed_lane)}, line
    assert not (tmp_path / "agent@site" / "mutation@2" / ".lanes").exists()
    assert not (tmp_path / "agent@site" / "mutation@19" / ".lanes").exists()
    # the same rule from the other side: a try in an @<n> allocation removes what a killed build left in the
    # job's base workspace (a lane and Prepare's) and a lane the agent cannot remove until a root container of
    # PY_IMAGE hands it back; a lane a running container still mounts is kept, named under left:
    sibling = tmp_path / "agent@site" / "mutation@3"
    sibling.mkdir()
    base_lanes = [ws / ".lanes" / "mutation-spend-02", ws / ".lanes" / "mutation-prepare"]
    locked = tmp_path / "agent@site" / "mutation@7" / ".lanes" / "mutation-hub-01"
    mounted = tmp_path / "agent@site" / "mutation@8" / ".lanes" / "mutation-install-01"
    for lane_dir in base_lanes + [locked, mounted]:
        (lane_dir / "src").mkdir(parents=True)
        (lane_dir / "src" / "x.py").write_text("x = 1\n")
    locked.chmod(0o500)
    log.write_text("")
    try:
        other = subprocess.run(["sh", "-c", command + shard_id], cwd=sibling,
                               env=dict(env, WORKSPACE=str(sibling), FAKE_DOCKER_MOUNTED=str(mounted)),
                               capture_output=True, text=True, timeout=60)
    finally:
        if locked.exists():
            locked.chmod(0o700)
    assert other.returncode == 0, other.stderr
    last = other.stdout.strip().splitlines()[-1]
    assert f"; left: {mounted}; removed earlier lanes: " in last, last
    assert set(last.split("; removed earlier lanes: ")[1].split()) == {str(p) for p in base_lanes + [locked]}, last
    assert not any(p.exists() for p in base_lanes + [locked]) and not (ws / ".lanes").exists()
    assert (mounted / "src" / "x.py").exists(), "a mounted lane is some running lane's: kept"
    if os.geteuid() != 0:
        assert f"run --rm --user 0:0 -v {locked}:/reap python:fake sh -c" in " ".join(log.read_text().splitlines())
    shutil.rmtree(mounted.parent.parent)
    # every earlier leftover gone: the line says none; a path it cannot remove is named, and still exit 0
    (ws / ".tries").mkdir()
    (ws / ".tries" / "x.log").write_text("log")
    (ws / ".tries").chmod(0o500)
    try:
        again = subprocess.run(["sh", "-c", command + shard_id], cwd=ws, env=env, capture_output=True, text=True,
                               timeout=60)
    finally:
        (ws / ".tries").chmod(0o700)
    assert again.returncode == 0
    last = again.stdout.strip().splitlines()[-1]
    assert "; left: none" in last
    if os.geteuid() != 0:
        assert last.endswith("; could not remove: .tries"), last
    # a docker that refuses to remove the lane's container (and so its volume): both named, still exit 0
    docker_holds("c-lane", "v-tier")
    refused = subprocess.run(["sh", "-c", command + shard_id], cwd=ws, env=dict(env, FAKE_DOCKER_REFUSES="c-lane v-tier"),
                             capture_output=True, text=True, timeout=60)
    assert refused.returncode == 0
    assert sorted(p.name for p in state.iterdir()) == ["c-lane", "v-tier"]
    assert refused.stdout.strip().splitlines()[-1].endswith(
        f"; left: none; could not remove: containers(ralphd.ci={lane_tag}) volumes(ralphd.run={lane_run})"), refused.stdout
    assert "could not remove every container labelled ralphd.ci=" in subprocess.run(
        ["sh", str(unstashed / "ci" / "jenkins-reap.sh")], cwd=ws, env=dict(env, FAKE_DOCKER_REFUSES="c-lane"),
        capture_output=True,
        text=True, timeout=60).stderr, "the reaper says what it could not remove"

    # every lane's containers go by the lane's own labels when its step ends, however it ended: cleanJobWorkspace
    # reaps with the labels cleared (it removes no container), so an abort Jenkins has to force (the lane's own
    # trap cut short) would leave the Prepare lane's container, or any lane's, running on the node otherwise
    assert "withEnv(['BUILD_TAG=', 'RALPHD_RUN_ID='])" in _function(code, "cleanJobWorkspace")

    def lane_reap(source: str) -> str | None:
        lane = _function(_code_of(source), "mutationLane")
        labels = lane.find("'BUILD_TAG=' + env.BUILD_TAG + '-' + lane")
        opened, ran, closed = lane.find("try {"), lane.find("sh 'ci/jenkins-lane.sh '"), lane.find("} finally {")
        if not -1 < labels < opened < ran < closed or "'RALPHD_RUN_ID=' + env.BUILD_TAG.toLowerCase()" not in lane:
            return None
        reaped = re.match(r"\s*(?://[^\n]*\n\s*)*sh '([^']+)'", lane[closed + len("} finally {"):])
        return reaped.group(1) if reaped else None

    # the shape before: the lane's sh step alone, with nothing around it
    bare = _planted(text, "mutationLane", "    try {\n      sh 'ci/jenkins-lane.sh '", "    {\n      sh 'ci/jenkins-lane.sh '")
    assert lane_reap(_planted(bare, "mutationLane", "    } finally {\n", "    }\n    if (false) {\n")) is None
    reap_command = lane_reap(text)
    assert reap_command, "mutationLane's finally reaps the lane by its labels"
    checkout = tmp_path / "prepare-node" / "mutation"
    (checkout / "ci").mkdir(parents=True)
    (checkout / "ci" / "jenkins-reap.sh").write_bytes((REPO / "ci" / "jenkins-reap.sh").read_bytes())
    (checkout / "ci" / "jenkins-reap.sh").chmod(0o755)
    prepare_tag = tag + "-mutation-prepare"
    for lane_name, lane_tag_now in [("mutation-prepare", prepare_tag), ("mutation-" + shard_id, tag + suffix + shard_id)]:
        log.write_text("")
        docker_holds("c-lane", "v-tier")
        reaped = subprocess.run(["sh", "-c", reap_command], cwd=checkout,
                                env=dict(env, WORKSPACE=str(checkout), BUILD_TAG=lane_tag_now, RALPHD_RUN_ID=lane_tag_now,
                                         LANE_TAG=lane_tag_now, LANE_RUN=lane_tag_now),
                                capture_output=True, text=True, timeout=60)
        assert reaped.returncode == 0, reaped.stderr
        assert "rm -f c-lane" in log.read_text().splitlines(), (lane_name, log.read_text())
        assert not (state / "c-lane").exists(), lane_name
    log.write_text("")
    docker_holds("c-lane")
    cleared = subprocess.run(["sh", "-c", "[ ! -x ci/jenkins-reap.sh ] || ci/jenkins-reap.sh || true"], cwd=checkout,
                             env=dict(env, WORKSPACE=str(checkout), BUILD_TAG="", RALPHD_RUN_ID="", LANE_TAG=prepare_tag),
                             capture_output=True, text=True, timeout=60)
    assert cleared.returncode == 0 and (state / "c-lane").exists(), "cleared labels remove nothing: the finally is needed"

    # a build Jenkins killed outright ran no cleanup: the next shard on the node removes that build's lane
    # containers (by the name ci/jenkins-lane.sh gives them) and names them, never this build's own nor another job's
    assert "'MUTATION_BUILD_TAG=' + env.BUILD_TAG" in clean
    lane_name_of = re.search(r'name="ralphd-ci-\$tag-\$lane"', (REPO / "ci" / "jenkins-lane.sh").read_text())
    assert lane_name_of, "the lane container's name the cleanup matches"
    killed = [f"ralphd-ci-jenkins-ralphd-mutation-36-mutation-{n}-mutation-{n}" for n in ("hub-03", "prepare")]
    kept_names = [f"ralphd-ci-{tag}-mutation-judges-01-mutation-judges-01",  # this build's own (40)
                  "ralphd-ci-jenkins-ralphd-mutation-400-mutation-hub-01-mutation-hub-01",  # build 400: earlier, removed
                  "ralphd-ci-jenkins-ralphd-mutation-extra-3-mutation-hub-01-mutation-hub-01",  # another job
                  "ralphd-ci-jenkins-ralphd-ci-main-7-fast-fast"]
    names_dir = tmp_path / "names"
    names_dir.mkdir()
    (bin_dir / "docker").write_text(
        '#!/bin/sh\necho "$*" >>"$FAKE_DOCKER_LOG"\nd=$FAKE_DOCKER_NAMES\n'
        'case "$1 $2 $3" in\n'
        '  "ps -a --filter")\n'
        '    p=${4#name=}\n'
        '    case $p in\n'
        '      ^*) n=${p#^}; n=${n%\\$}; [ ! -e "$d/$n" ] || echo "$n" ;;\n'
        '      *) for f in "$d"/*; do [ -e "$f" ] || continue; case ${f##*/} in *"$p"*) echo "${f##*/}" ;; esac; done ;;\n'
        '    esac ;;\n'
        '  "ps -aq --filter")\n'
        '    n=${4#name=^}; n=${n%\\$}; [ ! -e "$d/$n" ] || echo "id-$n" ;;\n'
        '  "rm -f "*)\n'
        '    case " $FAKE_DOCKER_REFUSES " in *" $3 "*) exit 1 ;; esac\n'
        '    rm -f "$d/$3" ;;\n'
        'esac\nexit 0\n')
    for name in killed + kept_names:
        (names_dir / name).write_text("")
    swept_env = dict(env, MUTATION_BUILD_TAG=tag, FAKE_DOCKER_NAMES=str(names_dir), FAKE_DOCKER_REFUSES="")
    swept = subprocess.run(["sh", "-c", command + shard_id], cwd=ws, env=swept_env, capture_output=True, text=True,
                           timeout=60)
    assert swept.returncode == 0, swept.stderr
    removed = sorted(p.name for p in names_dir.iterdir())
    assert removed == sorted(kept_names[:1] + kept_names[2:]), removed
    line = swept.stdout.strip().splitlines()[-1]
    assert "; removed earlier builds' containers: " in line, line
    assert set(line.split("; removed earlier builds' containers: ")[1].split()) == set(killed + kept_names[1:2]), line
    # one it cannot remove is named; without the build's tag (an older Jenkinsfile) it touches no container at all
    (names_dir / killed[0]).write_text("")
    refusing = subprocess.run(["sh", "-c", command + shard_id], cwd=ws,
                              env=dict(swept_env, FAKE_DOCKER_REFUSES=killed[0]), capture_output=True, text=True,
                              timeout=60)
    assert refusing.returncode == 0
    assert refusing.stdout.strip().endswith(f"could not remove: container({killed[0]})"), refusing.stdout
    untagged = subprocess.run(["sh", "-c", command + shard_id], cwd=ws, env=dict(swept_env, MUTATION_BUILD_TAG=""),
                              capture_output=True, text=True, timeout=60)
    assert untagged.returncode == 0 and (names_dir / killed[0]).exists()
    assert "removed earlier builds'" not in untagged.stdout


def test_the_wait_for_a_node_counts_against_neither_the_shard_bound_nor_the_placement_bound():
    code = _code_of(JENKINSFILE.read_text())
    shard = _function(code, "shardBranch")
    # the shard's own bound starts inside the node block, after the claim
    assert shard.index("twoTries(") < shard.index("timeout(time: shardBound()")
    place = _function(code, "shardNode")
    assert "      counts = shardNodes.isEmpty()\n      started = System.currentTimeMillis()" in place
    assert place.index("shardAskers[0] == ticket") < place.index("started = System.currentTimeMillis()"), \
        "the wait for its turn to ask is a wait for the build's own shards"
    assert "limit > 0 && counts &&" in place, "the placement clock runs only while no own shard is excluded"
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


# --- a failing clean pass, from the shard to retried.tsv -----------------------------------------------------------

_REAL_CLEAN_PASS = mutation.clean_pass
_PYTEST_TEXT = "def test_a():\n>       assert 1 == 2\nE       assert 1 == 2\n"


def _case(name: str, kind: str, message: str, text: str = _PYTEST_TEXT) -> str:
    from xml.sax.saxutils import escape, quoteattr
    return (f'<testcase classname="tests.unit.test_fixture" name="{name}" time="0.01">'
            f"<{kind} message={quoteattr(message)}>{escape(text)}</{kind}></testcase>")


def _diagnostic(words: str, program: str = "tar: manifest: Cannot write") -> tuple[str, str]:
    """A failed case whose assertion message quotes a program's diagnostic: pytest's message attribute holds the
    whole message, so the quoted line stands alone in it (the message's later lines)."""
    message = f"AssertionError: unexpected stderr:\n{program}: {words}\nassert 1 == 2"
    text = ("def test_a():\n>       assert 1 == 2, \"unexpected stderr:\\n...\"\n"
            f"E       AssertionError: unexpected stderr:\nE         {program}: {words}\nE       assert 1 == 2\n")
    return message, text


def _raised(number: int | None, words: str | None = None) -> str:
    """One line of the evidence file the clean pass's pytest plugin writes: a failure whose exception is an OSError
    with errno `number` (None: not an OSError) and the C library's words for it unless `words` says its own."""
    exc = {"type": "builtins.OSError" if number else "builtins.AssertionError", "errno": number,
           "strerror": (words or os.strerror(number)) if number else None}
    return json.dumps({"node": "tests/unit/test_fixture.py::test_a", "when": "call", "exceptions": [exc]})


def _failing_clean_pass(tmp_path: Path, monkeypatch, capsys, cases: list[str], *, output: str = "F\n",
                        code: int = 1, evidence: list[str] | None = None) -> tuple[int, Path]:
    """The shard command of ci/mutation.py (`main(["shard", ...])`) over a lane's tree whose clean pass is a real
    process that writes `cases` as its junit, prints `output` and exits `code`: the status the lane exits with,
    and the node's workspace, where the lane's log (.tries) and its tree (.lanes/<lane>/src) are, as on the node."""
    ws = tmp_path / "ws"
    out = ws / ".lanes" / "mutation-spend-01" / "src" / "mutation" / "spend"
    (out / "mutants").mkdir(parents=True)
    mutants = [{"id": f"ralphd.engine.pricing.x_cost__mutmut_{i}", "file": "src/ralphd/engine/pricing.py",
                "function": "x_cost", "line": i, "string_literal": False} for i in range(1, 4)]
    (out / "manifest.json").write_text(json.dumps({"area": "spend", "mutants": mutants}))
    (out / "mutants" / "mutmut-stats.json").write_text(json.dumps({
        "tests_by_mangled_function_name": {"ralphd.engine.pricing.x_cost": ["tests/unit/test_p.py::test_a"]},
        "duration_by_test": {}, "stats_time": 0}))
    xml = f'<?xml version="1.0"?><testsuites><testsuite name="pytest">{"".join(cases)}</testsuite></testsuites>'
    real = _REAL_CLEAN_PASS

    def clean_pass(root, tree, tests, junit, **kwargs):
        proof = "" if evidence is None else (
            f"open({str(mutation.evidence_path(junit))!r}, 'w').write({''.join(line + chr(10) for line in evidence)!r}); ")
        script = (f"import sys; {proof}open({str(junit)!r}, 'w').write({xml!r}); "
                  f"sys.stdout.write({output!r}); sys.exit({code})")
        return real(root, tree, tests, junit, **{**kwargs, "command": lambda t: [sys.executable, "-c", script]})

    monkeypatch.setattr(mutation, "clean_pass", clean_pass)
    monkeypatch.setattr(mutation, "shard_memory", lambda: (8 * 2**30, "MemAvailable"))
    monkeypatch.setattr(mutation.shutil, "disk_usage", lambda path: type("Usage", (), {"free": 500 * 2**30})())
    capsys.readouterr()
    status = mutation.main(["shard", "--root", str(REPO), "--out", str(out), "--start", "0", "--count", "3",
                            "--result", str(out.parent / "shards" / "result.json")])
    seen = capsys.readouterr()
    (ws / ".tries").mkdir()
    (ws / ".tries" / "mutation-spend-01.log").write_text(seen.out + seen.err)
    return status, ws


def _classifier_line(text: str, ws: Path, status: int, monkeypatch, capsys) -> str:
    """What the Jenkinsfile's classifyFailure prints for a shard that failed with `status` on the node `ws`: its
    arguments are the ones the function's own text builds (the status, the junit only for CLEAN_PASS_FAILED_STATUS),
    and the classifier is ci/failure_class.py's own `main`, in the node's workspace."""
    code = _code_of(text)
    body = " ".join(_function(code, "classifyFailure").split())
    argv = ["--status", str(status)]
    given = re.search(r"if \(status == CLEAN_PASS_FAILED_STATUS\) \{ args \+= ' --junit \"' \+ CLEAN_PASS_JUNIT \+ '\"' \}", body)
    if given and str(status) == _field(code, "CLEAN_PASS_FAILED_STATUS"):
        argv += ["--junit", _field(code, "CLEAN_PASS_JUNIT")]
    (ws / ".tries" / "error.txt").write_text(f"hudson.AbortException: script returned exit code {status}")
    argv += ["--node-judged", "--error-file", ".tries/error.txt", "--log", ".tries/*.log"]
    assert "--node-judged --error-file .tries/error.txt --log \".tries/*.log\"" in body
    spec = importlib.util.spec_from_file_location("failure_class_for_clean_pass", REPO / "ci" / "failure_class.py")
    fc = importlib.util.module_from_spec(spec)
    sys.modules["failure_class_for_clean_pass"] = fc
    spec.loader.exec_module(fc)
    monkeypatch.chdir(ws)
    capsys.readouterr()
    assert fc.main(argv) == 0
    return capsys.readouterr().out.strip().splitlines()[-1]


NO_SPACE_WORDS, EIO_WORDS, ROFS_WORDS = "No space left on device", "Input/output error", "Read-only file system"


CLEAN_PASS_CASES = [
    # the review's own two: a plain assertion, and one whose multi-line message quotes a disk diagnostic
    ("a plain assertion", [_case("test_plain", "failure", "assert 1 == 2")], ["test_plain - assert 1 == 2"], []),
    ("an assertion quoting a full disk", [_case("test_quotes", "failure", *_diagnostic(NO_SPACE_WORDS))],
     ["test_quotes - AssertionError: unexpected stderr:"], ["tar: manifest"]),
    # the same rule, other words, other element, several cases
    ("an assertion quoting an I/O error", [_case("test_eio", "failure", *_diagnostic(EIO_WORDS, "dd: error writing 'x'"))],
     ["test_eio - AssertionError"], ["dd: error"]),
    ("a fixture error quoting a read-only file system", [_case("test_setup", "error", *_diagnostic(ROFS_WORDS, "touch: f"))],
     ["test_setup - AssertionError"], ["touch: f"]),
    ("five failures, three of them named", [_case(f"test_n{i}", "failure", *_diagnostic(NO_SPACE_WORDS)) for i in range(5)],
     ["5 of 5 test cases failed (", "test_n0 - ", "test_n2 - ", "; and 2 more)"], ["test_n3"]),
]


def check_a_failing_clean_pass_is_a_test_failure_with_its_cases_reason_whatever_its_assertions_quote(
        tmp_path, monkeypatch, capsys, name, cases, reason_has, reason_lacks):
    """Verify (review of cure-02-01-4): a shard whose clean pass had failed test cases exited 2 (taken for a refused
    request) or, when an assertion quoted a disk diagnostic, 75 (taken for the node's full disk, run again on
    another node). It exits CLEAN_PASS_FAILED_EXIT with the failed cases in its junit; the classifier reads them
    from it, the record keeps `test` with what they said, and the node stays in the build."""
    text = JENKINSFILE.read_text()
    status, ws = _failing_clean_pass(tmp_path, monkeypatch, capsys, cases)
    assert status == mutation.CLEAN_PASS_FAILED_EXIT not in (2, mutation.INFRASTRUCTURE_EXIT), name
    # the junit as XML (`junit_failures`): every case is a failed case with its own text, and none is the machine's
    read, failed = mutation.junit_failures(ws / ".lanes/mutation-spend-01/src/mutation/spend/clean-junit.xml", REPO)
    assert (read, len(failed)) == (len(cases), len(cases)), name
    assert all(mutation.environment_error(f"{case.first_line}\n{case.text}") is None for case in failed), name
    line = _classifier_line(text, ws, status, monkeypatch, capsys)
    got = failed_try_audit(text, node="node-a", error=f"hudson.AbortException: script returned exit code {status}",
                           classifier=("printed", line))
    assert (got["cls"], got["excluded"], got["runs_again"]) == ("test", False, False), (name, got)
    assert got["reason"].startswith("test-failure: ") and all(piece in got["reason"] for piece in reason_has), (name, got)
    assert not any(piece in got["reason"] for piece in reason_lacks), (name, got)
    assert got["row"][1:3] == ["node-a", ""] and got["row"][4:] == ["test", got["reason"], "1", ""], (name, got["row"])
    assert got["next_request_takes_node"], name
    assert "\n" not in got["reason"] and "\t" not in got["reason"]
    # the pipeline gives the classifier the junit for that status alone, and without it the try is not a test failure
    planted = _planted(text, "classifyFailure",
                       "    if (status == CLEAN_PASS_FAILED_STATUS) {\n      args += ' --junit \"' + CLEAN_PASS_JUNIT + '\"'\n    }\n", "")
    line = _classifier_line(planted, ws, status, monkeypatch, capsys)
    audit = failed_try_audit(planted, node="node-a", error=f"hudson.AbortException: script returned exit code {status}",
                             classifier=("printed", line))
    assert (audit["cls"], audit["runs_again"]) != ("test", False), (name, audit)


def check_a_clean_pass_that_ran_out_of_disk_or_a_refused_request_stays_distinguishable_from_a_test_failure(
        tmp_path, monkeypatch, capsys):
    text = JENKINSFILE.read_text()
    raised = f"E   OSError: [Errno 28] {NO_SPACE_WORDS}: '/tmp/pytest-of-agent/x'\n"
    # a failed case that raised the machine's own ENOSPC: the node's, status 75, infrastructure, run again
    case = _case("test_writes", "failure", f"OSError: [Errno 28] {NO_SPACE_WORDS}: '/tmp/x'",
                 "def test_writes():\n>       write()\n" + raised)
    status, ws = _failing_clean_pass(tmp_path / "disk", monkeypatch, capsys, [case], output=raised,
                                     evidence=[_raised(errno.ENOSPC)])
    assert status == mutation.INFRASTRUCTURE_EXIT
    line = _classifier_line(text, ws, status, monkeypatch, capsys)
    got = failed_try_audit(text, node="node-a", error=f"hudson.AbortException: script returned exit code {status}",
                           classifier=("printed", line))
    assert (got["cls"], got["reason"].split(":")[0], got["runs_again"]) == ("infrastructure", "no-space", True), got
    # one case that raised it is enough, among cases that only quote it
    quoting = _case("test_quotes", "failure", *_diagnostic(NO_SPACE_WORDS))
    status, ws = _failing_clean_pass(tmp_path / "mixed", monkeypatch, capsys, [quoting, case], output="F\n",
                                     evidence=[_raised(None), _raised(errno.ENOSPC)])
    assert status == mutation.INFRASTRUCTURE_EXIT
    # the words of a failed case's report are not the machine's: the same junit and report without an OSError
    # among the failures' exceptions (a test's fake OSError has words of its own) is a test failure, not the node's
    for name, lines in {"only assertions": [_raised(None), _raised(None)],
                        "a fake OSError with words of its own": [_raised(errno.ENOSPC, "no room, says the test")],
                        "an OSError of another errno": [_raised(errno.ENOENT)]}.items():
        status, ws = _failing_clean_pass(tmp_path / name, monkeypatch, capsys, [quoting, case], output="F\n",
                                         evidence=lines)
        assert status == mutation.CLEAN_PASS_FAILED_EXIT, name
    # a clean pass that failed with no failed case in its junit is a refused request (2), never a test failure
    status, ws = _failing_clean_pass(tmp_path / "refused", monkeypatch, capsys, [], output="usage: pytest ...\n", code=4)
    assert status == 2
    line = _classifier_line(text, ws, status, monkeypatch, capsys)
    got = failed_try_audit(text, node="node-a", error=f"hudson.AbortException: script returned exit code {status}",
                           classifier=("printed", line))
    assert (got["cls"], got["reason"].split(":")[0], got["runs_again"], got["excluded"]) == ("refused", "request-refused", False, False), got
