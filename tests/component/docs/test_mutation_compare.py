"""`ci/mutation.py compare` (docs/testing.md "Mutation testing"): the paired check of one area's
result at two shas. The area files are recorded fixtures built through `merge_results`; no mutant is
run.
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

FILE = "src/ralphd/engine/pricing.py"
N = 400


def _id(i: int, function: str = "x_cost") -> str:
    return f"ralphd.engine.pricing.{function}__mutmut_{i:04d}"


def _area(outcomes: list[str], function_of=lambda i: "x_cost") -> dict:
    """One area result, merged from one shard whose mutant i has outcomes[i]."""
    shard = {"schema": 1, "area": "spend", "start": 0, "count": len(outcomes),
             "mutants": [{"id": _id(i, function_of(i)), "file": FILE, "line": 10 + i, "outcome": o}
                         for i, o in enumerate(outcomes)]}
    return mutation.merge_results([shard])


def _outcomes(killed: int, n: int = N, *, kill_from: int = 0) -> list[str]:
    """`killed` kills, taken from index `kill_from` upwards (wrapping), then survivors."""
    out = ["survived"] * n
    for k in range(killed):
        out[(kill_from + k) % n] = "killed"
    return out


@pytest.fixture
def run(tmp_path, capsys):
    def go(before: dict, after: dict, *extra: str):
        paths = {}
        for name, data in (("before", before), ("after", after)):
            paths[name] = tmp_path / f"{name}.json"
            paths[name].write_text(json.dumps(data))
        code = mutation.main(["compare", *extra, str(paths["before"]), str(paths["after"])])
        captured = capsys.readouterr()
        return code, captured.out, captured.err, json.loads(paths["after"].read_text())
    return go


def test_the_fixture_before_run_has_the_threshold_the_formula_gives():
    before = _area(_outcomes(320))
    assert (before["score"], before["n"], before["threshold_pp"]) == (80.0, N, 5.54)


def test_a_drop_inside_the_before_threshold_passes_and_one_outside_fails(run):
    before = _area(_outcomes(320))
    code, out, _, written = run(before, _area(_outcomes(298)))
    assert code == 0
    assert "before 80.0 (320/400) after 74.5 (298/400) threshold 5.54 pp verdict pass" in out
    assert written["comparison"]["verdict"] == "pass"
    assert (written["comparison"]["threshold_pp"], written["comparison"]["n"]) == (5.54, N)

    code, out, _, written = run(before, _area(_outcomes(296)))
    assert code != 0
    assert "after 74.0 (296/400) threshold 5.54 pp verdict fail" in out
    assert written["comparison"]["verdict"] == "fail"


def test_the_threshold_used_is_the_before_files_recorded_one_never_recomputed(run):
    before = _area(_outcomes(320))
    before["threshold_pp"] = 7.0  # as the before run recorded it
    assert run(before, _area(_outcomes(296)))[0] == 0  # a 6.0 pp drop is inside 7.0
    before["threshold_pp"] = 5.0
    assert run(before, _area(_outcomes(298)))[0] != 0  # a 5.5 pp drop is outside 5.0
    del before["threshold_pp"]
    code, _, err, _ = run(before, _area(_outcomes(320)))
    assert code == 2 and "threshold_pp" in err


def test_a_drop_of_exactly_the_threshold_passes_and_the_floor_is_one_point(run):
    before = _area(_outcomes(320))
    before["threshold_pp"] = 6.0
    assert run(before, _area(_outcomes(296)))[0] == 0
    small = _area(["killed"] * 990 + ["survived"] * 10)  # the formula gives under 1 pp here
    assert small["threshold_pp"] == mutation.THRESHOLD_FLOOR_PP == 1.0
    assert run(small, _area(["killed"] * 981 + ["survived"] * 19))[0] == 0  # a 0.9 pp drop is inside
    assert run(small, _area(["killed"] * 979 + ["survived"] * 21))[0] != 0  # a 1.1 pp drop is outside


def test_a_replaced_mutant_id_is_refused_naming_the_first_differing_id(run):
    before = _area(_outcomes(320))
    after = _area(_outcomes(298))
    # The first and a later id of the after file are replaced; the first in sorted order is named.
    after["mutants"][0]["id"] = "ralphd.engine.pricing.x_cost__mutmut_9990"
    after["mutants"][7]["id"] = "ralphd.engine.pricing.x_cost__mutmut_9991"
    code, out, err, written = run(before, after)
    assert code == 2
    assert _id(0) in err and "differ" in err
    assert "comparison" not in written and "verdict" not in out


def test_the_lost_kills_of_a_passing_area_are_exactly_those_killed_before_and_surviving_after(run):
    before_outcomes = _outcomes(320)
    after_outcomes = list(before_outcomes)
    lost = list(range(0, 50, 2))  # 25 kills lost
    for i in lost:
        after_outcomes[i] = "survived"
    gained = [i for i, o in enumerate(before_outcomes) if o == "survived"][:3]
    for i in gained:
        after_outcomes[i] = "killed"
    assert after_outcomes.count("killed") == 298
    code, out, _, written = run(_area(before_outcomes), _area(after_outcomes))
    assert code == 0
    expected = {_id(i): (FILE, 10 + i) for i in range(N)
                if before_outcomes[i] == "killed" and after_outcomes[i] == "survived"}
    assert len(expected) == 25
    listed = {m["id"]: (m["file"], m["line"]) for m in written["comparison"]["lost_kills"]}
    assert listed == expected
    for mutant_id, (file, line) in expected.items():
        assert f"lost kill {mutant_id} {file}:{line}" in out
    assert out.count("lost kill ") == len(expected)  # none of the 3 gained kills, no other mutant


def test_a_mutant_killed_before_and_a_timeout_after_leaves_the_pair_and_is_no_lost_kill(run):
    before = _area(_outcomes(320))
    after_outcomes = _outcomes(320)
    after_outcomes[0] = "timeout"  # mutant 0 is killed before
    assert before["mutants"][0]["outcome"] == "killed"
    code, out, _, written = run(before, _area(after_outcomes))
    c = written["comparison"]
    assert code == 0
    assert (c["n"], c["timeout"], c["lost_kills"]) == (399, 1, [])
    assert (c["before"]["killed"], c["after"]["killed"]) == (319, 319)
    assert "paired n=399, 1 timeout" in out
    # a timeout before leaves the pair the same way
    code, _, _, written = run(_area(after_outcomes), before)
    assert (written["comparison"]["n"], written["comparison"]["timeout"]) == (399, 1)


def test_a_mutant_killed_before_that_no_test_covers_after_is_reported_though_not_scored(run):
    after_outcomes = _outcomes(320)
    after_outcomes[0] = "uncovered"
    code, out, _, written = run(_area(_outcomes(320)), _area(after_outcomes))
    c = written["comparison"]
    assert (c["n"], c["uncovered"], c["lost_kills"]) == (399, 1, [])
    assert [m["id"] for m in c["lost_to_uncovered"]] == [_id(0)]
    assert f"no test covers it now: {_id(0)}" in out


def _two_functions(i: int) -> str:
    return "x_f" if i < 300 else "x_g"


def _changed_pair(g_before: str, g_after: str, **extra):
    """f (300 mutants, 240 killed in both) and g (100 mutants) with g's outcomes as given."""
    f = _outcomes(240, 300)
    before = _area(f + [g_before] * 100, _two_functions)
    after = _area(f + [g_after] * 100, _two_functions)
    return before, after


def test_a_changed_function_is_scored_apart_and_flipping_its_outcomes_leaves_the_verdict_unchanged(tmp_path, capsys):
    diff_outcomes = ["killed"] * 60 + ["survived"] * 40
    flipped = ["killed"] * 30 + ["survived"] * 70

    def diff_result(outcomes):
        return {"schema": 1, "area": "spend", "mode": "diff", "mutants": [
            {"id": _id(300 + i, "x_g"), "file": FILE, "line": 400 + i, "outcome": o}
            for i, o in enumerate(outcomes)]}

    results = []
    for g_before, g_after, g_diff in (("killed", "survived", diff_outcomes),
                                      ("survived", "killed", flipped)):
        before, after = _changed_pair(g_before, g_after)
        paths = {name: tmp_path / f"{name}-{g_before}.json" for name in ("before", "after", "diff")}
        paths["before"].write_text(json.dumps(before))
        paths["after"].write_text(json.dumps(after))
        paths["diff"].write_text(json.dumps(diff_result(g_diff)))
        code = mutation.main(["compare", "--diff", str(paths["diff"]),
                              str(paths["before"]), str(paths["after"])])
        out = capsys.readouterr().out
        results.append((code, json.loads(paths["after"].read_text())["comparison"], out))
    for code, c, out in results:
        assert code == 0
        assert (c["n"], c["before"]["killed"], c["after"]["killed"], c["verdict"]) == (300, 240, 240, "pass")
        assert (c["before"]["score"], c["after"]["score"]) == (80.0, 80.0)
        assert c["lost_kills"] == []  # g's flipped kill is not a lost kill
        assert c["changed"]["functions"] == ["ralphd.engine.pricing.x_g"]
        assert c["changed"]["mode"] == "diff"
        assert "ralphd.engine.pricing.x_g" not in " ".join(m["id"] for m in c["lost_kills"])
    first, second = results[0][1]["changed"], results[1][1]["changed"]
    assert (first["n"], first["killed"], first["score"]) == (100, 60, 60.0)
    assert (second["n"], second["killed"], second["score"]) == (100, 30, 30.0)
    assert "changed functions (1, diff mode): score 60.0 over n=100" in results[0][2]
    # the section lists every one of the changed function's mutants, by id, file, line and
    # outcome (the diff result's), in the written file and in the printed output alike
    for (_, c, out), g_diff in zip(results, (diff_outcomes, flipped)):
        expected = [{"id": _id(300 + i, "x_g"), "file": FILE, "line": 400 + i, "outcome": o}
                    for i, o in enumerate(g_diff)]
        assert c["changed"]["mutants"] == expected
        listed = [line.split()[2:] for line in out.splitlines()
                  if line.startswith("  changed-function mutant ")]
        assert listed == [[m["id"], f"{FILE}:{m['line']}", m["outcome"]] for m in expected]


def test_a_changed_function_whose_ids_exist_on_one_side_only_does_not_refuse_the_pair(tmp_path, capsys):
    """A function's mutant indexes shift when its body changes, so its ids may differ."""
    f = _outcomes(240, 300)
    before = _area(f + ["killed"] * 100, _two_functions)
    after = _area(f + ["survived"] * 90, lambda i: "x_f" if i < 300 else "x_g")
    paths = {name: tmp_path / f"{name}.json" for name in ("before", "after")}
    paths["before"].write_text(json.dumps(before))
    paths["after"].write_text(json.dumps({**after, "changed_functions": ["ralphd.engine.pricing.x_g"]}))
    assert mutation.main(["compare", str(paths["before"]), str(paths["after"])]) == 0
    c = json.loads(paths["after"].read_text())["comparison"]
    assert (c["n"], c["changed"]["mode"], c["changed"]["n"], c["changed"]["score"]) == (300, "after", 90, 0.0)
    assert [m["id"] for m in c["changed"]["mutants"]] == [_id(300 + i, "x_g") for i in range(90)]
    assert {m["outcome"] for m in c["changed"]["mutants"]} == {"survived"}
    assert c["lost_kills"] == []


def test_an_area_mismatch_and_an_empty_pair_are_handled(run):
    other = _area(_outcomes(320))
    other["area"] = "hub"
    assert run(_area(_outcomes(320)), other)[0] == 2
    before = _area(_outcomes(320))
    all_timeouts = _area(["timeout"] * N)
    code, out, _, written = run(before, all_timeouts)
    assert code == 1 and written["comparison"]["n"] == 0 and written["comparison"]["timeout"] == N
    assert "the drop cannot be measured, so the area fails" in out
