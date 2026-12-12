"""The mutation shard planner (docs/testing.md "Mutation testing"): `ci/mutation.py plan` packs each
area's mutants into the fewest shards whose expected time fits SHARD_MINUTES, from
`ci/mutation-plan.json`, and `plan --from <build>` rewrites that file from an archived build. The
durations here are recorded fixtures: nothing runs a mutant or a test.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]


def _load():
    spec = importlib.util.spec_from_file_location("mutation", REPO / "ci" / "mutation.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mutation = _load()

TABLE = {"src/ralphd/": "engine", "src/ralphd/engine/pricing.py": "spend"}
UNIT_IMPORTS_PRICING = "from ralphd.engine import pricing\n\n\ndef test_x():\n    pass\n"
UNIT_IMPORTS_LOOP = "import ralphd.loop\n"


@pytest.fixture(autouse=True)
def _recorded_seconds_are_the_setup(monkeypatch):
    """These cases state their setups as the recorded seconds of the covering tests, to pin how the planner
    packs and splits. The ratio that turns recorded seconds into the setup estimate (`SETUP_CALIBRATION`) is
    pinned, and the six areas planned with it, in test_mutation_setup_estimate.py."""
    monkeypatch.setattr(mutation, "SETUP_CALIBRATION", 1.0)


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "tests" / "data" / "layers").mkdir(parents=True)
    (root / "tests" / "data" / "layers" / "area-table.json").write_text(json.dumps(TABLE))
    (root / "src" / "ralphd" / "engine").mkdir(parents=True)
    (root / "src" / "ralphd" / "engine" / "pricing.py").write_text("def cost():\n    return 1\n")
    (root / "src" / "ralphd" / "loop.py").write_text("def tick():\n    return 1\n")
    (root / "src" / "ralphd" / "__init__.py").write_text("")
    return root


def _plan_file(path: Path, **areas: dict) -> Path:
    path.write_text(json.dumps({"schema": 1, "areas": areas}))
    return path


def _shard_plan(path: Path, module_seconds: dict[str, float]) -> Path:
    """A shard plan recording `module_seconds`, module path -> seconds, as ci/shard-plan.json does."""
    path.write_text(json.dumps({"selections": {"unit": {"module_seconds": module_seconds}}}))
    return path


def _run(root, tmp_path, capsys, *args) -> dict:
    out = tmp_path / "plan-out.json"
    assert mutation.main(["plan", "--root", str(root), "--out", str(out), *args]) == 0
    return json.loads(out.read_text())


def _shards(result: dict, area: str) -> list[dict]:
    return [s for s in result["shards"] if s["area"] == area]


def _refused(root, tmp_path, capsys, *args) -> str:
    out = tmp_path / "refused-out.json"
    capsys.readouterr()
    assert mutation.main(["plan", "--root", str(root), "--out", str(out), *args]) == 2
    assert not out.exists(), "a refused budget writes no plan"
    return capsys.readouterr().err


@pytest.mark.parametrize("mutants, per_mutant, minutes, shards, floor, refused", [
    # (1) 10,000 mutants at 2 s: room for 3,300 per 7,200 s shard, so four shards of 2,500.
    #     Refused: a 1,200 s target leaves 600 s, no room for one 601 s mutant.
    (10_000, 2, 120, 4, None, (4, 601, 20)),
    # (2) 4,000 at 1 s in 3,600 s: two shards, split evenly, never a greedy 3,000 + 1,000.
    #     Refused: in 2,100 s the fewest shards that fit are three of about 1,333 s, under 3x setup.
    (4_000, 1, 60, 2, 3 * 600, (4_000, 1, 35)),
    # (3) 500 at 1 s: a small area is one shard.
    #     Refused: 1,100 s does not fit 900 s, and a split would be under 3x setup.
    (500, 1, 120, 1, None, (500, 1, 15)),
])
def test_an_area_takes_the_fewest_shards_that_fit_and_splits_evenly(
        tmp_path, capsys, mutants, per_mutant, minutes, shards, floor, refused):
    root = _root(tmp_path)

    def plan_file(per):
        return _plan_file(tmp_path / "plan.json", spend={
            "setup_seconds": 600, "seconds_per_mutant": per, "peak_rss_gb": 1.5})

    def check(planned, total, per, target):
        assert sum(s["count"] for s in planned) == total
        assert [s["start"] for s in planned] == [sum(s["count"] for s in planned[:i])
                                                 for i in range(len(planned))]
        assert all(s["expected_seconds"] <= target * 60 for s in planned)
        assert all(s["expected_seconds"] == 600 + s["count"] * per for s in planned)
        if len(planned) > 1:
            assert all(s["mutant_seconds"] >= 3 * 600 for s in planned), planned

    plan = plan_file(per_mutant)
    result = _run(root, tmp_path, capsys, "--plan", str(plan), "--count", f"spend={mutants}",
                  "--shard-minutes", str(minutes))
    planned = _shards(result, "spend")
    assert len(planned) == shards
    check(planned, mutants, per_mutant, minutes)
    if floor is not None:
        assert all(s["mutant_seconds"] >= floor for s in planned), planned
    assert [s["id"] for s in planned] == [f"spend-{i:02d}" for i in range(1, shards + 1)]

    # A budget that cannot hold both rules is refused, never planned with a shard over the target,
    # an empty shard or a mutant phase under 3x setup; the least target it names does hold.
    bad_mutants, bad_per, bad_minutes = refused
    plan = plan_file(bad_per)
    err = _refused(root, tmp_path, capsys, "--plan", str(plan), "--count", f"spend={bad_mutants}",
                   "--shard-minutes", str(bad_minutes))
    least = float(err.rsplit("the least target that holds is ", 1)[1].split()[0])
    assert least > bad_minutes
    result = _run(root, tmp_path, capsys, "--plan", str(plan), "--count", f"spend={bad_mutants}",
                  "--shard-minutes", str(least))
    check(_shards(result, "spend"), bad_mutants, bad_per, least)


def test_an_area_with_no_plan_entry_takes_its_setup_from_the_covering_tests_and_a_2_5_gb_child(
        tmp_path, capsys):
    root = _root(tmp_path)
    for rel, text in {"tests/unit/test_price.py": UNIT_IMPORTS_PRICING,
                      "tests/unit/test_loop.py": UNIT_IMPORTS_LOOP,
                      "tests/component/spend/test_caps.py": "",
                      "tests/component/engine/test_run.py": ""}.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    seconds = {"tests/unit/test_price.py": 30.5, "tests/unit/test_loop.py": 99.0,
               "tests/component/spend/test_caps.py": 12.25, "tests/component/engine/test_run.py": 500.0}
    shard_plan = tmp_path / "shard-plan.json"
    shard_plan.write_text(json.dumps({"selections": {
        "unit": {"module_seconds": {k: v for k, v in seconds.items() if "unit" in k}},
        "component": {"module_seconds": {k: v for k, v in seconds.items() if "component" in k}}}}))
    plan = _plan_file(tmp_path / "plan.json", engine={
        "setup_seconds": 5, "seconds_per_mutant": 1, "peak_rss_gb": 1})

    result = _run(root, tmp_path, capsys, "--plan", str(plan), "--shard-plan", str(shard_plan),
                  "--count", "spend=100", "--count", "engine=100", "--shard-minutes", "60")
    spend, engine = result["areas"]["spend"], result["areas"]["engine"]
    assert spend["setup_seconds"] == 30.5 + 12.25
    assert spend["setup_source"] == "fallback"
    assert spend["peak_rss_gb"] == 2.5 and spend["peak_rss_source"] == "fallback"
    assert spend["seconds_per_mutant_source"] == "fallback"
    assert [s["setup_seconds"] for s in _shards(result, "spend")] == [round(30.5 + 12.25, 1)]
    # An area with an entry uses it, whatever the shard plan says of its tests.
    assert (engine["setup_seconds"], engine["setup_source"]) == (5, "plan")
    assert (engine["peak_rss_gb"], engine["peak_rss_source"]) == (1, "plan")
    # the peak disk each shard holds: the plan's figure, else the stated fallback, and on every shard of the area
    assert (spend["peak_disk_gb"], spend["peak_disk_source"]) == (mutation.FALLBACK_PEAK_DISK_GB, "fallback")
    assert {s["peak_disk_gb"] for s in _shards(result, "spend")} == {mutation.FALLBACK_PEAK_DISK_GB}


def test_plan_from_an_archived_build_writes_the_areas_recorded_measurements(tmp_path, capsys):
    root = _root(tmp_path)
    build = tmp_path / "build-7"
    (build / "mutation").mkdir(parents=True)
    (build / "mutation" / "spend.json").write_text(json.dumps({
        "score": 75.0, "n": 8,
        "measured": {"setup_seconds": 412.0, "seconds_per_mutant": 1.75, "peak_child_rss_gb": 3.25,
                     "peak_disk_gb": 2.01}}))
    (build / "mutation" / "unmeasured.json").write_text(json.dumps({"score": 1.0}))
    plan = _plan_file(tmp_path / "plan.json",
                      engine={"setup_seconds": 9, "seconds_per_mutant": 1, "peak_rss_gb": 1},
                      spend={"setup_seconds": 1, "seconds_per_mutant": 1, "peak_rss_gb": 1})

    assert mutation.main(["plan", "--root", str(root), "--plan", str(plan), "--from", str(build)]) == 0
    written = json.loads(plan.read_text())
    # the disk peak the plan states is the measured one with headroom, rounded up: 2.01 x 1.5 = 3.015 -> 3.1
    assert written["areas"]["spend"] == {
        "setup_seconds": 412.0, "seconds_per_mutant": 1.75, "peak_rss_gb": 3.25, "peak_disk_gb": 3.1}
    assert written["areas"]["engine"]["setup_seconds"] == 9, "an area the build did not measure stays"
    # The rewritten file is what the planner then reads.
    result = _run(root, tmp_path, capsys, "--plan", str(plan), "--count", "spend=100")
    assert result["areas"]["spend"]["setup_source"] == "plan"
    assert result["areas"]["spend"]["setup_seconds"] == 412.0
    assert (result["areas"]["spend"]["peak_disk_gb"], result["areas"]["spend"]["peak_disk_source"]) == (3.1, "plan")

    (build / "mutation" / "spend.json").write_text(json.dumps({"measured": {"setup_seconds": 1}}))
    assert mutation.main(["plan", "--root", str(root), "--plan", str(plan), "--from", str(build)]) == 2
    assert json.loads(plan.read_text()) == written, "a result that lacks a value leaves the file alone"


def _shard_result(area: str, start: int, disk: float | None) -> dict:
    measured = {"setup_seconds": 100.0, "seconds_per_mutant": 2.0, "peak_child_rss_gb": 1.5}
    if disk is not None:
        measured["peak_disk_gb"] = disk
    return {"schema": 1, "area": area, "start": start, "count": 1, "max_children": 2, "per_test_bound": 20.0,
            "measured": measured,
            "mutants": [{"id": f"ralphd.engine.pricing.x_cost__mutmut_{start + 1}", "file": "f.py",
                         "line": 1, "outcome": "killed"}]}


@pytest.mark.parametrize("shard_disks, area_peak, stated, plan_has, effective, source", [
    # a measured archive: the biggest shard peak survives merge, plan --from states 1.5x rounded up to 0.1
    ([1.43, 0.9], 1.43, 2.2, 5.7, 2.2, "plan"),          # 1.43 x 1.5 = 2.145 -> 2.2, replacing the plan's 5.7
    ([0.9, 1.43, None], 1.43, 2.2, None, 2.2, "plan"),   # a shard without a peak does not hide the others'
    ([0.0], 0.0, 0.1, 5.7, 0.1, "plan"),                 # a shard that rounds to no bytes: never a budget of nothing
    ([2.0], 2.0, 3.0, 1.0, 3.0, "plan"),                 # exact multiple: 3.0, not 3.1
    # exact tenths that binary floating point puts just above the boundary (x 1.5 x 10 = n.000...04): not n + 0.1
    ([1.4, None, 1.6], 1.6, 2.4, 5.7, 2.4, "plan"),      # 2.4, not 2.5
    ([0.2], 0.2, 0.3, None, 0.3, "plan"),                # 0.3, not 0.4
    ([0.8, 3.2], 3.2, 4.8, 1.0, 4.8, "plan"),            # 4.8, not 4.9
    ([5.4], 5.4, 8.1, 5.7, 8.1, "plan"),                 # 8.1, not 8.2
    # a legacy archive: no shard measured a peak, the plan keeps its figure, other fields still refresh
    ([None, None], None, None, 5.7, 5.7, "plan"),
    ([None], None, None, None, mutation.FALLBACK_PEAK_DISK_GB, "fallback"),
])
def test_the_disk_peak_goes_from_shard_results_through_merge_and_plan_from_to_the_shard_plan(
        tmp_path, capsys, shard_disks, area_peak, stated, plan_has, effective, source):
    root = _root(tmp_path)
    merged = mutation.merge_results([_shard_result("spend", i * 10, d) for i, d in enumerate(shard_disks)])
    # (archived) the area result keeps the biggest measured peak, and has none when no shard measured one
    assert merged["measured"].get("peak_disk_gb") == area_peak
    build = tmp_path / "build"
    (build / "mutation").mkdir(parents=True)
    (build / "mutation" / "spend.json").write_text(json.dumps(merged))
    old = {"setup_seconds": 1, "seconds_per_mutant": 1, "peak_rss_gb": 1}
    if plan_has is not None:
        old["peak_disk_gb"] = plan_has
    plan = _plan_file(tmp_path / "plan.json", spend=old)

    assert mutation.main(["plan", "--root", str(root), "--plan", str(plan), "--from", str(build)]) == 0
    entry = json.loads(plan.read_text())["areas"]["spend"]
    # (persisted) the measured fields are refreshed either way; the disk peak is stated or preserved
    assert (entry["setup_seconds"], entry["seconds_per_mutant"], entry["peak_rss_gb"]) == (100.0, 2.0, 1.5)
    assert entry.get("peak_disk_gb") == (stated if stated is not None else plan_has)
    # (effective) the planner's shard lines carry the figure the shard is checked against
    result = _run(root, tmp_path, capsys, "--plan", str(plan), "--count", "spend=10")
    assert (result["areas"]["spend"]["peak_disk_gb"], result["areas"]["spend"]["peak_disk_source"]) == (effective, source)
    assert {s["peak_disk_gb"] for s in _shards(result, "spend")} == {effective}


def test_the_checked_in_plan_file_is_a_schema_1_plan_the_planner_reads():
    plan = mutation.read_plan(REPO / mutation.PLAN_FILE)
    assert plan["schema"] == 1
    for entry in plan["areas"].values():
        # every figure of an entry is optional (an area with no entry takes the stated fallbacks)
        assert set(entry) <= {"setup_seconds", "seconds_per_mutant", "peak_rss_gb", "peak_disk_gb"}


# Two files of one area, each function covered by its own tests (disjoint sets); one string-literal mutant.
CAPS, LEDGER = "ralphd.engine.pricing.x_cap", "ralphd.engine.pricing_ledger.x_post"
OWN_TESTS = {CAPS: ["tests/unit/test_caps.py::test_a", "tests/unit/test_caps.py::test_b"],
             LEDGER: ["tests/component/spend/test_ledger.py::test_c"]}
OWN_SECONDS = {"tests/unit/test_caps.py::test_a": 100.0, "tests/unit/test_caps.py::test_b": 200.0,
               "tests/component/spend/test_ledger.py::test_c": 300.0}


def _mapped_area(root: Path, tmp_path: Path) -> tuple[Path, list[str]]:
    """A generated and mapped `spend` (the manifest and the test map the Prepare stage leaves), written by
    hand: 5 mutants of caps.py (one string-literal-only) and 4 of the ledger, their tests disjoint."""
    (root / "src" / "ralphd" / "engine" / "pricing_ledger.py").write_text("def post():\n    return 1\n")
    table = dict(TABLE, **{"src/ralphd/engine/pricing_ledger.py": "spend"})
    (root / "tests" / "data" / "layers" / "area-table.json").write_text(json.dumps(table))
    mutants = [{"id": f"{CAPS}__mutmut_{i}", "file": "src/ralphd/engine/pricing.py", "function": "x_cap",
                "line": 2, "string_literal": i == 3} for i in range(1, 6)]
    mutants += [{"id": f"{LEDGER}__mutmut_{i}", "file": "src/ralphd/engine/pricing_ledger.py",
                 "function": "x_post", "line": 2, "string_literal": False} for i in range(1, 5)]
    manifests = tmp_path / "mutation"
    (manifests / "spend" / "mutants").mkdir(parents=True)
    (manifests / "spend" / "manifest.json").write_text(json.dumps({"area": "spend", "mutants": mutants}))
    (manifests / "spend" / "mutants" / "mutmut-stats.json").write_text(json.dumps({
        "tests_by_mangled_function_name": OWN_TESTS, "duration_by_test": OWN_SECONDS,
        "stats_time": sum(OWN_SECONDS.values())}))
    # what the area-wide setup would charge every shard: the covering modules' recorded seconds, 600 s in all
    for rel, text in {"tests/unit/test_caps.py": UNIT_IMPORTS_PRICING, "tests/component/spend/test_ledger.py": ""}.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    shard_plan = tmp_path / "shard-plan.json"
    shard_plan.write_text(json.dumps({"selections": {
        "unit": {"module_seconds": {"tests/unit/test_caps.py": 300.0}},
        "component": {"module_seconds": {"tests/component/spend/test_ledger.py": 300.0}}}}))
    return manifests, [m["id"] for m in mutants]


def test_a_mapped_area_charges_each_shard_the_setup_of_its_own_covering_tests_and_keeps_the_sample(
        tmp_path, capsys):
    root = _root(tmp_path)
    manifests, ids = _mapped_area(root, tmp_path)
    manifest_bytes = (manifests / "spend" / "manifest.json").read_bytes()
    plan = _plan_file(tmp_path / "plan.json", spend={"seconds_per_mutant": 250, "peak_rss_gb": 1})
    common = ("--plan", str(plan), "--shard-plan", str(tmp_path / "shard-plan.json"),
              "--manifests", str(manifests), "--areas", "spend")

    # 30 min: each file's shard is its own 300 s of tests plus 4 runnable mutants x 250 s = 1,300 s; one shard
    # of the whole area would be 600 + 8 x 250 = 2,600 s, over the target.
    split = _run(root, tmp_path, capsys, *common, "--shard-minutes", "30")
    shards = _shards(split, "spend")
    assert [(s["start"], s["count"], s["runnable"]) for s in shards] == [(0, 5, 4), (5, 4, 4)]
    # each shard's setup is the seconds of ITS OWN covering tests (caps: 100 + 200; ledger: 300), never the
    # area's 600 that an area-wide setup would charge each of them
    assert [s["setup_seconds"] for s in shards] == [300.0, 300.0]
    assert [s["covering_tests"] for s in shards] == [2, 1]
    assert [s["expected_seconds"] for s in shards] == [1300.0, 1300.0]
    assert all(s["mutant_seconds"] >= 3 * s["setup_seconds"] for s in shards)
    area = split["areas"]["spend"]
    assert (area["setup_seconds"], area["setup_source"]) == (600.0, "covering tests")

    # The unsplit plan (60 min: one shard) and the split one run the same sampled ids in the manifest's own
    # order, and planning leaves the manifest as it was: no id, no area and no order changes.
    whole = _shards(_run(root, tmp_path, capsys, *common, "--shard-minutes", "60"), "spend")
    assert [(s["start"], s["count"], s["setup_seconds"]) for s in whole] == [(0, 9, 600.0)]

    def slices(planned):
        return [i for s in planned for i in ids[s["start"]:s["start"] + s["count"]]]

    assert slices(shards) == slices(whole) == ids
    assert (manifests / "spend" / "manifest.json").read_bytes() == manifest_bytes

    # A target no shard fits (one mutant alone is its 300 s of tests plus 250 s) is refused with the least
    # target that holds, and that target plans.
    err = _refused(root, tmp_path, capsys, *common, "--shard-minutes", "5")
    assert "its own covering tests" in err
    least = float(err.rsplit("the least target that holds is ", 1)[1].split()[0])
    assert least > 5
    held = _shards(_run(root, tmp_path, capsys, *common, "--shard-minutes", str(least)), "spend")
    assert all(s["expected_seconds"] <= least * 60 for s in held)
    assert slices(held) == ids


HEAVY, LIGHT = "ralphd.engine.pricing.x_heavy", "ralphd.engine.pricing_ledger.x_light"
HEAVY_TESTS = ["tests/unit/test_caps.py::test_slow_a", "tests/unit/test_caps.py::test_slow_b"]
LIGHT_TESTS = ["tests/component/spend/test_ledger.py::test_quick"]


LONG_SECONDS = {"tests/unit/test_caps.py": 600.0, "tests/component/spend/test_ledger.py": 60.0}


def _long_tested_area(root: Path, tmp_path: Path) -> tuple[Path, list[str]]:
    """A mapped `spend` whose mutants' covering tests are recorded as long: 60 mutants of a function whose two
    tests take 300 s each and 60 of one whose test takes 60 s, plus a string-literal-only mutant and one no test
    covers (neither is run, so neither is in the estimate). The seconds are the tree's own: the modules' recorded
    seconds in the shard plan (`LONG_SECONDS`, written to `tmp_path / "shard-plan.json"`) over their tests. The
    test-map figure is a survivor's run per mutant, its tests plus RUN_OVERHEAD_SECONDS, over six children:
    (60 x (600 + 30) + 60 x (60 + 30)) / 120 / 6 = 60 s."""
    (root / "src" / "ralphd" / "engine" / "pricing_ledger.py").write_text("def light():\n    return 1\n")
    mutants = [{"id": f"{HEAVY}__mutmut_{i}", "string_literal": False} for i in range(1, 61)]
    mutants.append({"id": f"{HEAVY}__mutmut_61", "string_literal": True})
    mutants += [{"id": f"{LIGHT}__mutmut_{i}", "string_literal": False} for i in range(1, 61)]
    mutants.append({"id": "ralphd.engine.pricing.x_never__mutmut_1", "string_literal": False})
    manifests = tmp_path / "mutation"
    (manifests / "spend" / "mutants").mkdir(parents=True)
    (manifests / "spend" / "manifest.json").write_text(json.dumps({"area": "spend", "mutants": mutants}))
    # the seconds Prepare's coverage run timed on its node: the planner never reads them
    (manifests / "spend" / "mutants" / "mutmut-stats.json").write_text(json.dumps({
        "tests_by_mangled_function_name": {HEAVY: HEAVY_TESTS, LIGHT: LIGHT_TESTS},
        "duration_by_test": {HEAVY_TESTS[0]: 111.0, HEAVY_TESTS[1]: 222.0, LIGHT_TESTS[0]: 3.0}}))
    _shard_plan(tmp_path / "shard-plan.json", LONG_SECONDS)
    return manifests, [m["id"] for m in mutants]


def test_a_mapped_area_without_a_measured_rate_is_charged_its_covering_tests_recorded_seconds_and_splits(
        tmp_path, capsys):
    # PRD A.3: an area with no entry uses the covering tests' durations, the tree's recorded ones. One shard of
    # this area would be its 660 s of tests plus 120 runnable mutants x 60 s = 7,860 s, over 120 min, so it
    # splits in two; at the flat 2 s a mutant it would be 660 + 240 s, one shard.
    root = _root(tmp_path)
    manifests, ids = _long_tested_area(root, tmp_path)
    manifest_bytes = (manifests / "spend" / "manifest.json").read_bytes()
    plan = _plan_file(tmp_path / "plan.json", spend={"peak_rss_gb": 1})  # an entry with no seconds_per_mutant
    common = ("--plan", str(plan), "--shard-plan", str(tmp_path / "shard-plan.json"),
              "--manifests", str(manifests), "--areas", "spend")

    result = _run(root, tmp_path, capsys, *common, "--shard-minutes", "120")
    area = result["areas"]["spend"]
    expected = (60 * (600 + mutation.RUN_OVERHEAD_SECONDS) + 60 * (60 + mutation.RUN_OVERHEAD_SECONDS)) / 120 / 6
    assert (area["seconds_per_mutant"], area["seconds_per_mutant_source"]) == (expected, "covering tests")
    assert expected == 60.0 and area["seconds_per_mutant"] != mutation.FALLBACK_SECONDS_PER_MUTANT
    assert (area["setup_seconds"], area["setup_source"]) == (660.0, "covering tests")
    shards = _shards(result, "spend")
    assert len(shards) == 2, shards
    for shard in shards:
        assert shard["mutant_seconds"] == shard["runnable"] * 60.0
        assert shard["expected_seconds"] <= 120 * 60
        assert shard["mutant_seconds"] >= 3 * shard["setup_seconds"]
    assert sum(s["runnable"] for s in shards) == 120

    # The split plan runs the manifest's own ids in its own order, and planning leaves the manifest as it was.
    assert [i for s in shards for i in ids[s["start"]:s["start"] + s["count"]]] == ids
    assert (manifests / "spend" / "manifest.json").read_bytes() == manifest_bytes

    # Longer covering tests make a dearer mutant: with the heavy function's module recorded at 900 s (450 s a
    # test) the figure rises by 60 x 300 / 120 / 6 = 25 s, and each shard is charged it.
    _shard_plan(tmp_path / "shard-plan.json", dict(LONG_SECONDS, **{"tests/unit/test_caps.py": 900.0}))
    longer = _run(root, tmp_path, capsys, *common, "--shard-minutes", "120")
    assert longer["areas"]["spend"]["seconds_per_mutant"] == 85.0
    assert [s["mutant_seconds"] for s in _shards(longer, "spend")] == [
        s["runnable"] * 85.0 for s in _shards(longer, "spend")]


def _junit(path: Path, nodes: list[str]) -> None:
    """A junit file of the map's coverage run naming `nodes` (module path, then `::` and the test)."""
    cases = "".join(
        f'<testcase classname="{n.split("::")[0][:-3].replace("/", ".")}" name="{n.split("::")[1]}" time="9.5"/>'
        for n in nodes)
    path.write_text(f'<testsuites><testsuite name="pytest">{cases}</testsuite></testsuites>')


def test_the_same_tree_and_parameters_plan_the_same_shards_whichever_node_ran_prepare(tmp_path, capsys):
    # Prepare's coverage run times the tests on whichever node of the class it landed on: one node is 1.2x or
    # 2.4x another, and a busy one is uneven. The plan is the tree's: each covering test is charged its module's
    # recorded seconds (the shard plan) over the module's tests in that run's junit, a count, so the map's own
    # seconds move no shard. On 1ea5db90d-f9ec2e64d they sized the area: 13 shards at 1x, 15 at 1.2x, refused at
    # 2.4x for the same seed-1 judges manifest.
    root = _root(tmp_path)
    manifests, ids = _long_tested_area(root, tmp_path)
    for rel in ("tests/unit/test_caps.py", "tests/component/spend/test_ledger.py"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("")
    plan = _plan_file(tmp_path / "plan.json", spend={"peak_rss_gb": 1})
    common = ("--plan", str(plan), "--shard-plan", str(tmp_path / "shard-plan.json"), "--manifests",
              str(manifests), "--areas", "spend", "--shard-minutes", "120", "--slowest-node-factor", "2")
    stats_file = manifests / "spend" / "mutants" / "mutmut-stats.json"
    stats = json.loads(stats_file.read_text())
    timed = stats["duration_by_test"]
    seen = []
    for node in ({t: s * 1.2 for t, s in timed.items()}, {t: s * 2.4 for t, s in timed.items()},
                 {HEAVY_TESTS[0]: 1.0, HEAVY_TESTS[1]: 5000.0, LIGHT_TESTS[0]: 700.0}, {}):
        stats_file.write_text(json.dumps(dict(stats, duration_by_test=node)))
        result = _run(root, tmp_path, capsys, *common)
        assert result["areas"]["spend"]["seconds_per_mutant"] == 120.0  # 60 s at the slowest node's 2x
        seen.append(result)
    assert all(result == seen[0] for result in seen), "the plan moved with the seconds Prepare's node timed"
    # at 2x: 7,200 s holds 38 heavy mutants (1,200 s of setup + 38 x 120 s), then a mixed shard and the light rest
    assert [(s["start"], s["count"]) for s in _shards(seen[0], "spend")] == [(0, 38), (38, 38), (76, 46)]
    assert [i for s in _shards(seen[0], "spend") for i in ids[s["start"]:s["start"] + s["count"]]] == ids

    # The module's tests are counted in the map run's junit: test_caps.py ran four tests there, two of them
    # covering, so each is charged 600 / 4 = 150 s, not the 300 s an even share over the map's two would give.
    # The junit's own seconds, like the map's, are not read.
    _junit(manifests / "spend" / "junit.xml",
           HEAVY_TESTS + ["tests/unit/test_caps.py::test_other_a", "tests/unit/test_caps.py::test_other_b"]
           + LIGHT_TESTS)
    counted = _run(root, tmp_path, capsys, *common)
    expected = (60 * (300 + mutation.RUN_OVERHEAD_SECONDS) + 60 * (60 + mutation.RUN_OVERHEAD_SECONDS)) / 120 / 6
    assert counted["areas"]["spend"]["seconds_per_mutant"] == round(2 * expected, 3)
    assert counted["areas"]["spend"]["setup_seconds"] == 2 * (300 + 60)
    assert mutation.recorded_test_seconds(
        {"tests_by_mangled_function_name": {HEAVY: ["tests/unit/test_new.py::test_n"]}}, LONG_SECONDS, {}) == {
        "tests/unit/test_new.py::test_n": mutation.UNRECORDED_TEST_SECONDS}


def test_a_plan_entrys_measured_seconds_per_mutant_overrides_the_test_maps_figure(tmp_path, capsys):
    root = _root(tmp_path)
    manifests, _ = _long_tested_area(root, tmp_path)
    plan = _plan_file(tmp_path / "plan.json", spend={"seconds_per_mutant": 2.5, "peak_rss_gb": 1})
    result = _run(root, tmp_path, capsys, "--plan", str(plan), "--shard-plan", str(tmp_path / "absent.json"),
                  "--manifests", str(manifests), "--areas", "spend", "--shard-minutes", "120")
    area = result["areas"]["spend"]
    assert (area["seconds_per_mutant"], area["seconds_per_mutant_source"]) == (2.5, "plan")
    # 660 s of tests plus 120 runnable mutants x 2.5 s: one shard
    assert [(s["count"], s["mutant_seconds"]) for s in _shards(result, "spend")] == [(122, 300.0)]


def test_an_area_with_measured_setup_and_rate_is_planned_from_them_whatever_its_test_map_measured(
        tmp_path, capsys):
    # Prepare's map is one coverage-traced run on whichever node it landed on: its seconds were 2-3x a shard's
    # own clean pass, so the same area planned or was refused by node. An entry that states the area's measured
    # setup (1,000 s) and seconds per mutant (60 s) sizes it alone: its 122 mutants do not fit one 7,200 s
    # shard (1,000 + 122 x 60), so they are two of 61, whether the map's tests ran 1x, 10x or 100x as long.
    root = _root(tmp_path)
    manifests, _ = _long_tested_area(root, tmp_path)
    plan = _plan_file(tmp_path / "plan.json", spend={"setup_seconds": 1000, "seconds_per_mutant": 60,
                                                     "peak_rss_gb": 1})
    common = ("--plan", str(plan), "--shard-plan", str(tmp_path / "absent.json"),
              "--manifests", str(manifests), "--areas", "spend", "--shard-minutes", "120")
    stats_file = manifests / "spend" / "mutants" / "mutmut-stats.json"
    stats = json.loads(stats_file.read_text())
    seen = []
    for scale in (1, 10, 100):
        scaled = dict(stats, duration_by_test={t: s * scale for t, s in stats["duration_by_test"].items()})
        stats_file.write_text(json.dumps(scaled))
        result = _run(root, tmp_path, capsys, *common)
        area = result["areas"]["spend"]
        assert (area["setup_seconds"], area["setup_source"]) == (1000.0, "plan")
        assert (area["seconds_per_mutant"], area["seconds_per_mutant_source"]) == (60.0, "plan")
        seen.append([(s["start"], s["count"], s["expected_seconds"]) for s in _shards(result, "spend")])
    assert seen[0] == seen[1] == seen[2]
    assert [(start, count) for start, count, _ in seen[0]] == [(0, 61), (61, 61)]
    assert all(expected == 1000 + 61 * 60 for _, _, expected in seen[0])


def _brute_fewest(mutants: list[dict], stats: dict, per: float, limit: float) -> float:
    """The fewest contiguous shards of `mutants` that hold at `limit`, by trying every cut: each shard is charged
    its own covering tests (`shard_tests`) plus its runnable mutants times `per`, fits `limit`, and, when there
    are several, runs a mutant phase of at least 3x its setup. Infinity when no split holds."""
    by_function, seconds = stats["tests_by_mangled_function_name"], stats["duration_by_test"]

    def cost(start: int, end: int) -> tuple[float, float]:
        runnable, covering = mutation.shard_tests(mutants[start:end], by_function)
        return sum(seconds[t] for t in covering), len(runnable) * per

    setup, phase = cost(0, len(mutants))
    if setup + phase <= limit + 1e-6:
        return 1
    fewest = {len(mutants): 0}
    for start in range(len(mutants) - 1, -1, -1):
        options = [1 + fewest[end] for end in range(start + 1, len(mutants) + 1)
                   for setup, phase in [cost(start, end)]
                   if setup + phase <= limit + 1e-6 and phase >= 3 * setup - 1e-6]
        fewest[start] = min(options, default=float("inf"))
    return fewest[0]


def test_a_mapped_area_takes_a_split_that_holds_even_when_the_most_even_split_breaks_the_3x_rule(
        tmp_path, capsys):
    # 12 mutants at 600 s: nine of caps.py (its one test, 1,800 s) and three of the ledger (600 s). One shard is
    # 2,400 + 7,200 s, over 120 min. The most even two-way split, 6 or 7 caps mutants first, runs a mutant phase
    # under 3x its 1,800 s setup; the split after the ninth holds both rules: 1,800 + 5,400 s and 600 + 1,800 s.
    root = _root(tmp_path)
    (root / "src" / "ralphd" / "engine" / "pricing_ledger.py").write_text("def post():\n    return 1\n")
    mutants = [{"id": f"{CAPS}__mutmut_{i}", "string_literal": False} for i in range(1, 10)]
    mutants += [{"id": f"{LEDGER}__mutmut_{i}", "string_literal": False} for i in range(1, 4)]
    manifests = tmp_path / "mutation"
    (manifests / "spend" / "mutants").mkdir(parents=True)
    (manifests / "spend" / "manifest.json").write_text(json.dumps({"area": "spend", "mutants": mutants}))
    stats = {"tests_by_mangled_function_name": {CAPS: ["tests/unit/test_caps.py::test_a"],
                                                LEDGER: ["tests/unit/test_ledger.py::test_c"]},
             "duration_by_test": {"tests/unit/test_caps.py::test_a": 1800.0,
                                  "tests/unit/test_ledger.py::test_c": 600.0}}
    (manifests / "spend" / "mutants" / "mutmut-stats.json").write_text(json.dumps(stats))
    plan = _plan_file(tmp_path / "plan.json", spend={"seconds_per_mutant": 600, "peak_rss_gb": 1})
    # the tests are charged their modules' recorded seconds (one test each), the figures of the map above
    shard_plan = _shard_plan(tmp_path / "shard-plan.json", {"tests/unit/test_caps.py": 1800.0,
                                                            "tests/unit/test_ledger.py": 600.0})
    common = ("--plan", str(plan), "--shard-plan", str(shard_plan),
              "--manifests", str(manifests), "--areas", "spend")

    shards = _shards(_run(root, tmp_path, capsys, *common, "--shard-minutes", "120"), "spend")
    assert [(s["start"], s["count"]) for s in shards] == [(0, 9), (9, 3)]
    assert [(s["setup_seconds"], s["mutant_seconds"]) for s in shards] == [(1800.0, 5400.0), (600.0, 1800.0)]

    # Under 120 min no split holds (any shard with a caps mutant needs all nine to reach 3x its setup), and the
    # least target the refusal names is the one that does hold, not a higher one.
    err = _refused(root, tmp_path, capsys, *common, "--shard-minutes", "100")
    assert "the least target that holds is 120 min" in err, err


def test_the_mapped_planner_finds_the_fewest_shards_any_split_allows_and_refuses_only_when_none_holds():
    """A seeded sweep of small mapped areas (functions with overlapping covering tests, string-literal and
    uncovered mutants, manifests in and out of function order), each planned against every contiguous split of
    its manifest: the planner takes the fewest shards any split allows, each holds both rules, the slices are
    the manifest in order, and a refusal comes only when no split holds, naming a least target that plans
    while a tenth of a minute less does not."""
    import random

    rng, refused = random.Random(41), 0
    for case in range(1500):
        tests = [f"tests/unit/test_t.py::test_{k}" for k in range(rng.randint(1, 6))]
        seconds = {t: float(rng.choice([10, 50, 100, 300, 600, 1200])) for t in tests}
        by_function = {f"ralphd.x.x_f{k}": rng.sample(tests, rng.randint(1, len(tests)))
                       for k in range(rng.randint(1, 5))}
        mutants = [{"id": f"{rng.choice([*by_function, 'ralphd.x.x_never'])}__mutmut_{k}",
                    "string_literal": rng.random() < 0.1} for k in range(rng.randint(1, 14))]
        if rng.random() < 0.7:
            mutants.sort(key=lambda m: mutation.function_of(m["id"]))
        per, limit = float(rng.choice([50, 100, 300, 600])), float(rng.choice([600, 1200, 2400, 3600, 7200]))
        stats = {"tests_by_mangled_function_name": by_function, "duration_by_test": seconds}
        fewest = _brute_fewest(mutants, stats, per, limit)
        try:
            shards = mutation.pack_own_shards(mutants, stats, per, limit)
        except mutation.GenerateError as error:
            assert fewest == float("inf"), (case, fewest, str(error))
            least = float(str(error).rsplit("the least target that holds is ", 1)[1].split()[0])
            assert _brute_fewest(mutants, stats, per, least * 60) < float("inf"), (case, least)
            assert _brute_fewest(mutants, stats, per, (least - 0.1) * 60) == float("inf"), (case, least)
            mutation.pack_own_shards(mutants, stats, per, least * 60)
            refused += 1
            continue
        assert len(shards) == fewest, (case, fewest, shards)
        assert [s["start"] for s in shards] == [0] + [s["start"] + s["count"] for s in shards[:-1]]
        assert sum(s["count"] for s in shards) == len(mutants)
        for shard in shards:
            assert shard["expected_seconds"] <= limit + 0.1, (case, shard)
            assert len(shards) == 1 or shard["mutant_seconds"] >= 3 * shard["setup_seconds"] - 0.1, (case, shard)
    assert 0 < refused < 1500, "the sweep reaches both outcomes"


def test_every_shard_fits_the_target_at_the_slowest_nodes_rate_not_only_the_fastest(tmp_path, capsys, monkeypatch):
    # The plan entry's figures are those of the node they were measured on. A class whose slowest node runs a
    # shard 2.4x as long (SLOWEST_NODE_FACTOR) is planned at that rate: 3,000 mutants at 300 s setup and 2 s
    # each are one 6,300 s shard at the measured rate, 15,120 s on the slowest node, past the 7,200 s target;
    # charged 2.4x they are three shards of 720 + 1,000 x 4.8 = 5,520 s, each within the target there.
    root = _root(tmp_path)
    plan = _plan_file(tmp_path / "plan.json", spend={"setup_seconds": 300, "seconds_per_mutant": 2,
                                                     "peak_rss_gb": 1})
    common = ("--plan", str(plan), "--count", "spend=3000", "--shard-minutes", "120")
    monkeypatch.delenv("SLOWEST_NODE_FACTOR", raising=False)
    measured = _shards(_run(root, tmp_path, capsys, *common), "spend")
    assert [(s["count"], s["expected_seconds"]) for s in measured] == [(3000, 6300.0)]
    assert 2.4 * measured[0]["expected_seconds"] > 7200, "the measured-rate plan overruns on the slowest node"

    result = _run(root, tmp_path, capsys, *common, "--slowest-node-factor", "2.4")
    slowest = _shards(result, "spend")
    assert result["slowest_node_factor"] == 2.4
    assert [(s["start"], s["count"]) for s in slowest] == [(0, 1000), (1000, 1000), (2000, 1000)]
    assert all(s["expected_seconds"] == pytest.approx(2.4 * (300 + 1000 * 2)) for s in slowest)
    assert all(s["expected_seconds"] <= 7200 for s in slowest)
    assert all(s["mutant_seconds"] >= 3 * 2.4 * 300 for s in slowest), "the 3x setup rule holds at that rate"
    area = result["areas"]["spend"]
    assert (area["setup_seconds"], area["seconds_per_mutant"]) == (720.0, 4.8)

    # the setting reaches the planner from the environment the pipeline passes, and is never under 1
    monkeypatch.setenv("SLOWEST_NODE_FACTOR", "2.4")
    assert [s["count"] for s in _shards(_run(root, tmp_path, capsys, *common), "spend")] == [1000] * 3
    for bad in ("0.5", "fast", "nan"):
        with pytest.raises(mutation.GenerateError, match="SLOWEST_NODE_FACTOR"):
            mutation.slowest_factor(bad)
    assert mutation.slowest_factor("") == mutation.DEFAULT_SLOWEST_FACTOR == 1.0


def test_a_mapped_area_planned_for_the_slowest_node_keeps_its_ids_sample_and_area(tmp_path, capsys):
    root = _root(tmp_path)
    manifests, ids = _mapped_area(root, tmp_path)
    manifest_bytes = (manifests / "spend" / "manifest.json").read_bytes()
    plan = _plan_file(tmp_path / "plan.json", spend={"seconds_per_mutant": 250, "peak_rss_gb": 1})
    common = ("--plan", str(plan), "--shard-plan", str(tmp_path / "shard-plan.json"),
              "--manifests", str(manifests), "--areas", "spend", "--shard-minutes", "45")
    # at the measured rate one 2,600 s shard fits 45 min; at 2x each file's shard is (300 + 4 x 250) x 2 = 2,600 s
    whole = _shards(_run(root, tmp_path, capsys, *common), "spend")
    split = _shards(_run(root, tmp_path, capsys, *common, "--slowest-node-factor", "2"), "spend")
    assert [(s["start"], s["count"]) for s in whole] == [(0, 9)]
    assert [(s["start"], s["count"], s["setup_seconds"]) for s in split] == [(0, 5, 600.0), (5, 4, 600.0)]
    assert all(s["expected_seconds"] <= 45 * 60 for s in split)
    assert {s["area"] for s in split} == {"spend"}

    def slices(planned):
        return [i for s in planned for i in ids[s["start"]:s["start"] + s["count"]]]

    assert slices(split) == slices(whole) == ids
    assert (manifests / "spend" / "manifest.json").read_bytes() == manifest_bytes
