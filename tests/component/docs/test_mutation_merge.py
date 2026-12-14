"""`ci/mutation.py merge` (docs/testing.md "Mutation testing"): shard results of one area become one
scored `mutation/<area>.json` -- score, n, the uncovered and timeout counts, the threshold and every
mutant once. The shard results are recorded fixtures; no mutant is run except the one test that
feeds a recorded pytest-timeout failure through the shard runtime.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]


def _load():
    spec = importlib.util.spec_from_file_location("mutation", REPO / "ci" / "mutation.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mutation = _load()

FILE = "src/ralphd/engine/pricing.py"


def _shard(area: str, start: int, outcomes: list[str]) -> dict:
    return {"schema": 1, "area": area, "start": start, "count": len(outcomes), "max_children": 3,
            "per_test_bound": 20.0,
            "measured": {"setup_seconds": 10.0 + start, "seconds_per_mutant": 2.0 + start,
                         "peak_child_rss_gb": 1.0 + start / 10},
            "mutants": [{"id": f"ralphd.engine.pricing.x_cost__mutmut_{start + i}", "file": FILE,
                         "line": start + i, "outcome": o} for i, o in enumerate(outcomes, 1)]}


FIRST = ["killed"] * 4 + ["survived", "string-literal", "string-literal", "uncovered", "timeout"]
SECOND = ["killed", "killed", "survived", "string-literal", "uncovered"]


def _fixture_shards() -> list[dict]:
    return [_shard("spend", 0, FIRST), _shard("spend", 100, SECOND)]


def test_two_shards_merge_to_the_scored_area_result():
    merged = mutation.merge_results(_fixture_shards())
    assert (merged["killed"], merged["survived"], merged["string_literal"]) == (6, 2, 3)
    assert (merged["score"], merged["n"], merged["uncovered"], merged["timeout"]) == (75.0, 8, 2, 1)
    assert merged["threshold_pp"] == mutation.threshold_pp(6, 8) == 42.44
    assert merged["measured"] == {"setup_seconds": 110.0, "seconds_per_mutant": round((2.0 * 9 + 102.0 * 5) / 14, 3),
                                  "peak_child_rss_gb": 11.0}


def test_the_command_writes_mutation_area_json(tmp_path, monkeypatch, capsys):
    paths = []
    for i, shard in enumerate(_fixture_shards()):
        paths.append(tmp_path / f"shard-{i}.json")
        paths[-1].write_text(json.dumps(shard))
    monkeypatch.chdir(tmp_path)
    assert mutation.main(["merge", *map(str, paths)]) == 0
    written = json.loads((tmp_path / "mutation" / "spend.json").read_text())
    assert (written["score"], written["n"], written["uncovered"], written["timeout"]) == (75.0, 8, 2, 1)
    assert "score 75.0 over n=8" in capsys.readouterr().out


def test_a_mutant_that_failed_by_the_per_test_bound_merges_as_a_timeout_not_a_kill(tmp_path):
    import pytest_timeout
    failure = f"FAILED tests/unit/test_p.py::test_a - Failed: {pytest_timeout.PYTEST_FAILURE_MESSAGE % 20.0}\n"
    out = tmp_path / "area"
    (out / "mutants").mkdir(parents=True)
    ids = [f"ralphd.engine.pricing.x_cost__mutmut_{i}" for i in (1, 2)]
    (out / "manifest.json").write_text(json.dumps({"area": "spend", "mutants": [
        {"id": i, "file": FILE, "line": 1} for i in ids]}))
    (out / "mutants" / "mutmut-stats.json").write_text(json.dumps({
        "tests_by_mangled_function_name": {"ralphd.engine.pricing.x_cost": ["tests/unit/test_p.py::test_a"]}}))
    printed = {ids[0]: failure, ids[1]: "FAILED tests/unit/test_p.py::test_a - AssertionError\n"}

    def runner(root, tree, mutant_id, tests, **kwargs):
        text = printed[mutant_id]
        return mutation.run_mutant(root, tree, mutant_id, tests, command=lambda t: [
            sys.executable, "-c", f"import sys; sys.stdout.write({text!r}); sys.exit(1)"])

    shard = mutation.run_shard(
        tmp_path, out, 0, 2, timing=mutation.AreaTiming(1.0, 1.0, 2.0, "plan", "plan", "plan"),
        memory=(8 * 2**30, "MemAvailable"), watchdog=mutation.StallWatchdog(tmp_path / "absent", log=lambda _: None),
        clean=lambda root, tree, tests, junit, *, stop: (1.0, {"tests/unit/test_p.py::test_a": 1.0}),
        runner=runner, peak_gb=lambda: 1.0,
        # the node's free disk is not what this test measures: the watch sees room, whatever node runs it
        disk=mutation.DiskWatchdog(out, budget=6 * 2**30, floor=5 * 2**30, used=lambda: 0,
                                   free=lambda: 100 * 2**30))
    merged = mutation.merge_results([shard])
    outcomes = {m["id"]: m["outcome"] for m in merged["mutants"]}
    assert outcomes == {ids[0]: "timeout", ids[1]: "killed"}
    assert (merged["timeout"], merged["killed"], merged["n"], merged["score"]) == (1, 1, 1, 100.0)


@pytest.mark.parametrize(("score", "n", "pp"), [(80.0, 400, 5.54), (50.0, 100, 13.86), (90.0, 100_000, 1.0)])
def test_the_threshold_is_the_formula_in_points_floored_at_one(score, n, pp):
    killed = round(score * n / 100)
    shard = _shard("spend", 0, ["killed"] * killed + ["survived"] * (n - killed))
    merged = mutation.merge_results([shard])
    assert merged["score"] == score and merged["n"] == n
    assert merged["threshold_pp"] == pp


def test_the_threshold_comes_from_the_exact_counts_and_the_floor_case_is_a_quarter_point_unfloored():
    assert round(100 * 1.96 * (2 * 0.9 * 0.1 / 100_000) ** 0.5, 2) == 0.26
    # 65 of 107: the score shows 60.75, but p = 65/107 = 0.607476... gives 13.0851 pp -> 13.09. The
    # rounded score would give 13.08 and call a same-id drop of 14 kills (13.0841 pp) a regression
    # the exact formula does not.
    merged = mutation.merge_results([_shard("spend", 0, ["killed"] * 65 + ["survived"] * 42)])
    assert (merged["score"], merged["n"], merged["threshold_pp"]) == (60.75, 107, 13.09)
    assert 100 * 14 / 107 < merged["threshold_pp"]


def test_every_id_of_every_shard_is_in_the_merged_file_exactly_once():
    shards = _fixture_shards()
    merged = mutation.merge_results(shards)
    ids = [m["id"] for m in merged["mutants"]]
    assert sorted(ids) == sorted(m["id"] for s in shards for m in s["mutants"])
    assert len(ids) == len(set(ids)) == 14
    assert {m["id"]: m["outcome"] for m in merged["mutants"]}[
        "ralphd.engine.pricing.x_cost__mutmut_9"] == "timeout"


def test_a_repeated_id_two_areas_or_a_missing_manifest_mutant_is_refused():
    shards = _fixture_shards()
    with pytest.raises(mutation.GenerateError, match="in shards 0 and 1"):
        mutation.merge_results([shards[0], shards[0]])
    with pytest.raises(mutation.GenerateError, match="not one area"):
        mutation.merge_results([shards[0], _shard("judges", 100, SECOND)])
    manifest = {"area": "spend", "mutants": [{"id": "ralphd.engine.pricing.x_cost__mutmut_999"}]}
    with pytest.raises(mutation.GenerateError, match="in no shard"):
        mutation.merge_results(shards, manifest)
    with pytest.raises(mutation.GenerateError, match="outcome"):
        mutation.merge_results([_shard("spend", 0, ["aborted"])])


def test_a_merged_result_feeds_plan_from(tmp_path):
    (tmp_path / "mutation").mkdir()
    (tmp_path / "mutation" / "spend.json").write_text(json.dumps(mutation.merge_results(_fixture_shards())))
    found = mutation.archived_measurements(tmp_path)
    assert found["spend"]["setup_seconds"] == 110.0 and found["spend"]["peak_rss_gb"] == 11.0
