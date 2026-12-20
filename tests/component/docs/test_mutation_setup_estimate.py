"""The planner's per-shard setup estimate (docs/testing.md "Mutation testing"): a shard's setup, the clean pass
of its covering tests, is the tree's recorded gate seconds of those tests times one stated ratio, so the six
T2a areas plan at the default target. The trees are `tests/data/mutation_setup/seed1-trees.json`: the six
areas' seed-1 manifests and test maps in the shape Prepare leaves, reduced to what the planner reads (each
mutant's function and string-literal flag, which tests cover which function, each module's tests and recorded
seconds). Nothing here runs a mutant, a test or Jenkins.
"""

from __future__ import annotations

import importlib.util
import json
import math
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
TREES = REPO / "tests" / "data" / "mutation_setup" / "seed1-trees.json"
AREAS = ["judges", "spend", "hub", "install", "container", "distributed"]
# The seed the pipeline samples with when a build names none (ci/mutation.Jenkinsfile's SEED default), and the
# mutant count of each area's seed-1 sample at the pre-deletion source, as the generator wrote them in the
# Prepare of the spend and all-area runs. Stated here, not read from the trees, so a tree or a seed that drifts
# from them fails this module instead of being planned as if it were the baseline.
LIVE_SEED = "1"
BASELINE_MUTANTS = {"judges": 2607, "spend": 1951, "hub": 1486, "install": 945, "container": 1141,
                    "distributed": 2547}
BASELINE_SAMPLE_RULE = {"judges": "full", "spend": "full", "hub": "sample", "install": "full", "container": "full",
                        "distributed": "sample"}


def _load():
    spec = importlib.util.spec_from_file_location("mutation", REPO / "ci" / "mutation.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mutation = _load()


def _expand(tmp_path: Path) -> tuple[Path, Path, Path]:
    """(root, manifests, shard plan): a scratch repository whose area table is the real one, the six areas'
    manifests and test maps under `manifests/<area>/`, a junit file per area, and a shard plan recording each
    module's seconds. A test is `<module>::t<k>`; its module's recorded seconds are shared over its tests."""
    data = json.loads(TREES.read_text(encoding="utf-8"))
    root, manifests = tmp_path / "repo", tmp_path / "manifests"
    (root / "tests" / "data" / "layers").mkdir(parents=True)
    (root / "tests" / "data" / "layers" / "area-table.json").write_bytes(
        (REPO / "tests" / "data" / "layers" / "area-table.json").read_bytes())
    modules = data["modules"]
    for path, _, _ in modules:
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text("")
    shard_plan = tmp_path / "shard-plan.json"
    shard_plan.write_text(json.dumps({"selections": {"unit": {"module_seconds": {
        path: seconds for path, _, seconds in modules if seconds is not None}}}}))
    for area, tree in data["areas"].items():
        out = manifests / area
        (out / "mutants").mkdir(parents=True)
        functions = tree["functions"]
        counts: dict[str, int] = {}
        mutants = []
        for function, literal in tree["mutants"]:
            name = functions[function]
            counts[name] = counts.get(name, 0) + 1
            mutants.append({"id": f"{name}__mutmut_{counts[name]}", "string_literal": bool(literal)})
        (out / "manifest.json").write_text(json.dumps({"area": area, "mutants": mutants}))
        by_function, used = {}, set()
        for name, covering in zip(functions, tree["covering"]):
            if covering < 0:
                continue
            tests = [f"{modules[m][0]}::t{k}" for m, low, high in tree["sets"][covering]
                     for k in range(low, high + 1)]
            by_function[name] = tests
            used.update(m for m, _, _ in tree["sets"][covering])
        (out / "mutants" / "mutmut-stats.json").write_text(json.dumps(
            {"tests_by_mangled_function_name": by_function, "duration_by_test": {}}))
        cases = "".join(
            f'<testcase classname="{modules[m][0][:-3].replace("/", ".")}" name="t{k}" time="1"/>'
            for m in sorted(used) for k in range(modules[m][1]))
        (out / "junit.xml").write_text(f'<testsuites><testsuite name="pytest">{cases}</testsuite></testsuites>')
    return root, manifests, shard_plan


def _plan(root: Path, manifests: Path, shard_plan: Path, tmp_path: Path, areas: str, *extra: str):
    out = tmp_path / "plan-out.json"
    out.unlink(missing_ok=True)
    code = mutation.main(["plan", "--root", str(root), "--manifests", str(manifests), "--shard-plan",
                          str(shard_plan), "--plan", str(REPO / "ci" / "mutation-plan.json"), "--areas", areas,
                          "--out", str(out), *extra])
    return code, (json.loads(out.read_text()) if out.exists() else None)


@pytest.fixture(scope="module")
def trees(tmp_path_factory):
    return _expand(tmp_path_factory.mktemp("trees"))


def test_the_six_t2a_areas_plan_at_the_default_target_each_shard_within_it(trees, tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("SHARD_MINUTES", raising=False)
    monkeypatch.delenv("SLOWEST_NODE_FACTOR", raising=False)
    root, manifests, shard_plan = trees
    code, result = _plan(root, manifests, shard_plan, tmp_path, ",".join(AREAS))
    assert code == 0, capsys.readouterr().err
    assert result["shard_minutes"] == 120
    assert set(result["areas"]) == set(AREAS)
    for shard in result["shards"]:
        assert shard["expected_seconds"] <= 120 * 60 + 0.1, shard
    for area, entry in result["areas"].items():  # the sample is the baseline's, whole and in order
        assert entry["mutants"] == BASELINE_MUTANTS[area], area
        shards = [s for s in result["shards"] if s["area"] == area]
        assert [s["start"] for s in shards] == [0] + [s["start"] + s["count"] for s in shards[:-1]]
        assert sum(s["count"] for s in shards) == entry["mutants"]


def test_container_is_refused_at_the_default_target_by_the_uncalibrated_estimate(trees, tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("SHARD_MINUTES", raising=False)
    monkeypatch.delenv("SLOWEST_NODE_FACTOR", raising=False)
    root, manifests, shard_plan = trees
    code, result = _plan(root, manifests, shard_plan, tmp_path, "container")
    assert code == 0, capsys.readouterr().err
    assert len([s for s in result["shards"] if s["area"] == "container"]) >= 2
    monkeypatch.setattr(mutation, "SETUP_CALIBRATION", 1.0)  # the estimate before calibration
    capsys.readouterr()
    code, result = _plan(root, manifests, shard_plan, tmp_path, "container")
    assert code == 2 and result is None, "a refused budget writes no plan"
    err = capsys.readouterr().err
    least = float(err.rsplit("the least target that holds is ", 1)[1].split()[0])
    assert least > 120, err


# Each shard measured by the spend runs (the whole-area shard, then the three slices of the 1,951-mutant sample
# the pair and the sample run cut): (first mutant, count, the clean pass the shard measured, in seconds).
MEASURED_SHARDS = [
    (0, 1951, 1029),
    (0, 651, 1739), (651, 650, 531), (1301, 650, 185),
    (0, 651, 960), (651, 650, 530), (1301, 650, 172),
    (0, 651, 959), (651, 650, 510), (1301, 650, 160),
]


def _spend_tree(trees):
    root, manifests, shard_plan = trees
    plan = json.loads(shard_plan.read_text())
    found = mutation.mapped_trees(manifests, ["spend"], root, plan)
    mutants, stats = found["spend"]
    return mutants, stats


def _raw_seconds(mutants, stats, start, count) -> float:
    """The recorded seconds of the covering tests of one slice: the figure the estimate is a ratio of."""
    _, covering = mutation.shard_tests(mutants[start:start + count], stats["tests_by_mangled_function_name"])
    return sum(stats["duration_by_test"][t] for t in covering)


@pytest.mark.parametrize("start, count, measured", MEASURED_SHARDS)
def test_the_setup_estimate_of_each_measured_shard_is_not_below_its_measured_clean_pass(trees, start, count, measured):
    mutants, stats = _spend_tree(trees)
    shard = mutation._own_shards(mutants[start:start + count], stats["tests_by_mangled_function_name"],
                                 stats["duration_by_test"], 9.13, [0])[0]
    assert shard["count"] == count
    assert shard["setup_seconds"] >= measured, shard


def test_the_setup_ratio_is_the_largest_measured_over_estimated_ratio_of_those_shards(trees):
    mutants, stats = _spend_tree(trees)
    ratios = [measured / _raw_seconds(mutants, stats, start, count) for start, count, measured in MEASURED_SHARDS]
    assert mutation.SETUP_CALIBRATION == math.ceil(max(ratios) * 1000) / 1000
    assert max(ratios) <= mutation.SETUP_CALIBRATION < min(ratios) * 2, "one ratio, from the largest shard"


def test_the_estimate_scales_the_setup_only_never_the_mutant_phase(trees, monkeypatch):
    mutants, stats = _spend_tree(trees)
    args = (mutants, stats["tests_by_mangled_function_name"], stats["duration_by_test"], 9.13, [0])
    calibrated = mutation._own_shards(*args)[0]
    monkeypatch.setattr(mutation, "SETUP_CALIBRATION", 1.0)
    raw = mutation._own_shards(*args)[0]
    assert calibrated["setup_seconds"] == pytest.approx(raw["setup_seconds"] * 0.882, abs=0.1)
    for key in ("runnable", "covering_tests", "mutant_seconds"):
        assert calibrated[key] == raw[key], key


def test_the_plan_constants_the_calibration_leaves_alone_are_pinned():
    """The target, the 3x setup rule, the slowest-node default, the sample rule and the shard bound (twice the
    target plus half an hour) are what they were: the estimate is the only thing the setup calibration moves."""
    assert mutation.DEFAULT_SHARD_MINUTES == 120
    assert mutation.SETUP_MULTIPLE == 3
    assert mutation.DEFAULT_SLOWEST_FACTOR == 1.0
    assert (mutation.FULL_LIMIT, mutation.SAMPLE_FRACTION) == (3000, 0.2)
    assert mutation.SETUP_CALIBRATION == 0.882
    text = (REPO / "ci" / "mutation.Jenkinsfile").read_text(encoding="utf-8")
    assert "Double.parseDouble(env.MUTATION_SHARD_MINUTES) * 2) + 30" in text


def test_the_live_seed_is_the_baseline_seed_and_reaches_the_sampler():
    """The SEED a build runs with when it names none is 1, the seed of the trees, and the shard runner hands
    that parameter to the sampler unchanged."""
    text = (REPO / "ci" / "mutation.Jenkinsfile").read_text(encoding="utf-8")
    defaults = re.findall(r"string\(name: 'SEED', defaultValue: '([^']*)'", text)
    assert defaults == [LIVE_SEED], defaults
    assert "'SEED=' + (params.SEED ?: '').trim()" in text
    assert "'MUTATION_SEED=' + (params.SEED ?: '').trim()" in text
    runner = (REPO / "ci" / "jenkins-mutation.sh").read_text(encoding="utf-8")
    assert 'selection=(--sample "${MUTATION_SEED:?MODE=sample has no SEED}")' in runner
    data = json.loads(TREES.read_text(encoding="utf-8"))
    assert {area: str(tree["seed"]) for area, tree in data["areas"].items()} == dict.fromkeys(AREAS, LIVE_SEED)


def test_the_planned_trees_hold_the_baseline_mutant_counts_under_the_sample_rule():
    """Each area's tree is its seed-1 sample as the baseline generator wrote it: the same count, and the same
    branch of the sample rule (every mutant of an area of at most 3,000; a seeded 20 % of each file of a larger
    one), so the planner sees exactly the baseline's work."""
    data = json.loads(TREES.read_text(encoding="utf-8"))
    assert {area: len(tree["mutants"]) for area, tree in data["areas"].items()} == BASELINE_MUTANTS
    assert {area: tree["mode"] for area, tree in data["areas"].items()} == BASELINE_SAMPLE_RULE
    assert sum(BASELINE_MUTANTS.values()) == 10677


def test_an_area_without_a_map_or_a_plan_entry_is_set_up_at_the_same_ratio(tmp_path):
    """The fallback setup, the recorded seconds of the area's covering modules, is the same estimate."""
    (tmp_path / "tests" / "data" / "layers").mkdir(parents=True)
    (tmp_path / "tests" / "data" / "layers" / "area-table.json").write_text(
        json.dumps({"src/ralphd/": "engine", "src/ralphd/engine/pricing.py": "spend"}))
    (tmp_path / "tests" / "component" / "spend").mkdir(parents=True)
    (tmp_path / "tests" / "component" / "spend" / "test_caps.py").write_text("")
    shard_plan = {"selections": {"component": {"module_seconds": {"tests/component/spend/test_caps.py": 1000.0}}}}
    timing = mutation.area_timing(tmp_path, "spend", {"areas": {}}, shard_plan)
    assert (timing.setup_seconds, timing.setup_source) == (round(1000.0 * mutation.SETUP_CALIBRATION, 3), "fallback")
    assert timing.setup_seconds < 1000.0


# --- the recorded seconds of a module a shard plan splits across shards (C.2 rollout, stage 1) ------

BIG = "tests/component/spend/test_big.py"


def test_recorded_module_seconds_keeps_the_aggregate_of_a_split_module():
    split = {"selections": {"component": {
        "module_seconds": {BIG: 300.0, "tests/component/spend/test_a.py": 5.0},
        "node_seconds": {f"{BIG}::test_one": 100.0, f"{BIG}::test_two[a-1]": 200.0},
        "shards": [{"id": "component-01", "modules": [], "nodes": [f"{BIG}::test_one"]},
                   {"id": "component-02", "modules": ["tests/component/spend/test_a.py"],
                    "nodes": [f"{BIG}::test_two[a-1]"]}]}}}
    assert mutation.recorded_module_seconds(split) == {BIG: 300.0, "tests/component/spend/test_a.py": 5.0}


def test_recorded_module_seconds_sums_the_nodes_of_a_split_module_the_aggregate_lacks():
    split = {"selections": {
        "unit": {"module_seconds": {"tests/unit/test_u.py": 2.0}},
        "component": {
            "module_seconds": {"tests/component/spend/test_a.py": 5.0},
            "node_seconds": {f"{BIG}::test_one": 100.0, f"{BIG}::test_two[a-1]": 200.5},
            "shards": [{"id": "component-01", "modules": [], "nodes": [f"{BIG}::test_one"]},
                       {"id": "component-02", "modules": [], "nodes": [f"{BIG}::test_two[a-1]"]}]}}}
    assert mutation.recorded_module_seconds(split) == {
        "tests/unit/test_u.py": 2.0, "tests/component/spend/test_a.py": 5.0, BIG: 300.5}


def test_recorded_module_seconds_of_an_old_whole_module_plan_is_unchanged():
    old = {"selections": {"unit": {"module_seconds": {"tests/unit/test_u.py": 2.0}},
                          "component": {"module_seconds": {BIG: 300.0}}}}
    assert mutation.recorded_module_seconds(old) == {"tests/unit/test_u.py": 2.0, BIG: 300.0}
    assert mutation.recorded_module_seconds({}) == {}


def test_a_split_module_sets_the_fallback_setup_of_its_area_as_its_aggregate_does(tmp_path):
    (tmp_path / "tests" / "data" / "layers").mkdir(parents=True)
    (tmp_path / "tests" / "data" / "layers" / "area-table.json").write_text(
        json.dumps({"src/ralphd/": "engine", "src/ralphd/engine/pricing.py": "spend"}))
    (tmp_path / "tests" / "component" / "spend").mkdir(parents=True)
    (tmp_path / "tests" / "component" / "spend" / "test_big.py").write_text("")
    whole = {"selections": {"component": {"module_seconds": {BIG: 1000.0}}}}
    split = {"selections": {"component": {"node_seconds": {f"{BIG}::test_one": 400.0,
                                                           f"{BIG}::test_two": 600.0}}}}
    expected = mutation.area_timing(tmp_path, "spend", {"areas": {}}, whole)
    got = mutation.area_timing(tmp_path, "spend", {"areas": {}}, split)
    assert (got.setup_seconds, got.setup_source) == (expected.setup_seconds, "fallback")
    assert got.setup_seconds > 0
