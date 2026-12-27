"""The shard plan (PRD E.3, C.2): ci/shard_plan.py derives the shard count from a target
duration of recorded test time, an explicit count overrides it, a module is cut whole except that
a target packs a module above it by node, and the
shard guard compares the checked-in plan with `pytest --collect-only`. The durations are the
checked-in junit fixture tests/data/shard-plan/junit-fixture.xml (a build's archived junit in
miniature); nothing here starts a pytest of its own except the shared collection session of
tests/tier_layers.py."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from tests import tier_layers


REPO = Path(__file__).resolve().parents[3]
FIXTURE = REPO / "tests" / "data" / "shard-plan" / "junit-fixture.xml"
PREFIX = "tests/component/fixture/"


def _load():
    spec = importlib.util.spec_from_file_location("shard_plan", REPO / "ci" / "shard_plan.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sp = _load()


def _load_extended():
    spec = importlib.util.spec_from_file_location("extended_plan_classes",
                                                  REPO / "ci" / "extended_plan.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ep = _load_extended()


@pytest.fixture(scope="module")
def recorded():
    """The fixture's per-node seconds, with the module set derived from its class names."""
    import xml.etree.ElementTree as ET
    mods = set()
    for case in ET.parse(FIXTURE).iter("testcase"):
        parts = case.get("classname").split(".")
        mods.add("/".join(parts[:4]) + ".py")
    durations, unmatched = sp.read_junit([FIXTURE], mods)
    assert unmatched == 0
    return durations


@pytest.fixture(scope="module")
def module_seconds(recorded):
    out: dict[str, float] = {}
    for node, seconds in recorded.items():
        out[sp.module_of(node)] = out.get(sp.module_of(node), 0.0) + seconds
    return out


def modules_of(shards):
    return [m for shard in shards for m, _ in shard]


# --- the durations ---------------------------------------------------------------------------

def test_durations_are_read_per_node_including_class_and_parametrized_nodes(recorded):
    assert recorded[f"{PREFIX}test_slow_flow.py::TestFlow::test_one"] == 150.0
    assert recorded[f"{PREFIX}test_parametrized.py::test_case[3-x/y]"] == 6.0
    assert recorded[f"{PREFIX}test_big_scenarios.py::test_a"] == 260.0


def test_a_record_no_collected_module_explains_is_counted_not_guessed(tmp_path):
    xml = tmp_path / "j.xml"
    xml.write_text('<testsuites><testsuite><testcase classname="tests.gone.test_x" name="t" '
                   'time="3" /><testcase classname="tests.a.test_y" name="t" time="2" />'
                   "</testsuite></testsuites>")
    durations, unmatched = sp.read_junit([tmp_path], {"tests/a/test_y.py"})
    assert durations == {"tests/a/test_y.py::t": 2.0}
    assert unmatched == 1


def test_a_builds_junit_artifacts_are_fetched_from_its_listing(tmp_path):
    served = {
        "http://ci/job/b/7/api/json?tree=artifacts[relativePath]": json.dumps({"artifacts": [
            {"relativePath": "junit/junit-fast.xml"}, {"relativePath": "ci-summary/index.html"},
            {"relativePath": "junit/junit-docker.xml"}]}).encode(),
        "http://ci/job/b/7/artifact/junit/junit-fast.xml": b"<fast/>",
        "http://ci/job/b/7/artifact/junit/junit-docker.xml": b"<docker/>",
    }
    got = sp.fetch_build_junit("http://ci/job/b/7/", tmp_path, fetch=served.__getitem__)
    assert sorted(p.name for p in got) == ["junit__junit-docker.xml", "junit__junit-fast.xml"]
    assert (tmp_path / "junit__junit-fast.xml").read_bytes() == b"<fast/>"


def test_a_build_with_no_junit_artifact_is_refused(tmp_path):
    with pytest.raises(sp.PlanError, match="no junit"):
        sp.fetch_build_junit("http://ci/b/1", tmp_path,
                             fetch=lambda url: json.dumps({"artifacts": []}).encode())


# --- the count follows the target ------------------------------------------------------------

TARGETS = [1500, 600, 300, 200, 120, 60]


def test_a_smaller_target_gives_more_shards(module_seconds):
    counts = [len(sp.cut(module_seconds, target=t, count=None)) for t in TARGETS]
    assert counts == sorted(counts), counts
    assert counts[0] < counts[-1] and len(set(counts)) >= 4, counts


def test_the_default_target_is_four_minutes_of_recorded_time():
    assert sp.DEFAULT_TARGET_SECONDS == 240
    assert sp.resolve_limits(None, None, {}) == (240, None)


@pytest.mark.parametrize("count", [1, 2, 5, 9])
def test_an_explicit_count_overrides_the_target(module_seconds, count):
    shards = sp.cut(module_seconds, target=60, count=count)
    assert len(shards) == count


def test_an_explicit_count_beyond_the_modules_is_clipped_to_whole_modules(module_seconds):
    shards = sp.cut(module_seconds, target=None, count=10_000)
    assert len(shards) == len(module_seconds)
    assert all(len(shard) == 1 for shard in shards)


def test_an_explicit_count_gives_that_many_shards_when_modules_recorded_zero_seconds(module_seconds):
    """A junit record of 0.000 s is valid: zero-second modules must still fill the shards one
    module apiece instead of piling into one shard and leaving another empty."""
    seconds = dict(module_seconds)
    zeros = sorted(seconds)[:3]
    for module in zeros:
        seconds[module] = 0.0
    for count in range(1, len(seconds) + 1):
        shards = sp.cut(seconds, target=60, count=count)
        assert len(shards) == count, (count, len(shards))
        assert all(shard for shard in shards)
        assert sorted(modules_of(shards)) == sorted(seconds)
    per_module = sp.cut(seconds, target=None, count=len(seconds))
    assert all(len(shard) == 1 for shard in per_module)


def test_an_explicit_count_over_all_zero_second_modules_gives_that_many_shards():
    seconds = {f"tests/unit/test_z{i}.py": 0.0 for i in range(6)}
    for count in range(1, 7):
        shards = sp.cut(seconds, target=None, count=count)
        assert len(shards) == count
        assert sorted(len(s) for s in shards)[-1] - sorted(len(s) for s in shards)[0] <= 1


def test_flag_beats_environment_and_count_beats_target():
    env = {"SHARD_TARGET_SECONDS": "100", "SHARD_COUNT": "7"}
    assert sp.resolve_limits(None, None, env) == (None, 7)
    assert sp.resolve_limits(None, 3, env) == (None, 3)
    assert sp.resolve_limits(50, None, {"SHARD_TARGET_SECONDS": "100"}) == (50, None)
    assert sp.resolve_limits(None, None, {"SHARD_TARGET_SECONDS": "100"}) == (100, None)
    assert sp.resolve_limits(None, None, {"SHARD_COUNT": "", "SHARD_TARGET_SECONDS": " "}) == (240, None)


@pytest.mark.parametrize("env", [{"SHARD_COUNT": "0"}, {"SHARD_COUNT": "2.5"},
                                 {"SHARD_COUNT": "x"}, {"SHARD_TARGET_SECONDS": "-1"},
                                 {"SHARD_TARGET_SECONDS": "nan"}])
def test_a_bad_parameter_is_refused(env):
    with pytest.raises(sp.PlanError):
        sp.resolve_limits(None, None, env)


# --- whole modules, bounded shards -----------------------------------------------------------

@pytest.mark.parametrize("target", TARGETS)
def test_no_module_is_split_and_none_is_lost(module_seconds, target):
    shards = sp.cut(module_seconds, target=target, count=None)
    placed = modules_of(shards)
    assert sorted(placed) == sorted(module_seconds)
    assert len(placed) == len(set(placed))


@pytest.mark.parametrize("target", TARGETS)
def test_no_shard_exceeds_the_target_unless_it_is_one_module_longer_than_it(module_seconds, target):
    for shard in sp.cut(module_seconds, target=target, count=None):
        seconds = sum(t for _, t in shard)
        assert seconds <= target or (len(shard) == 1 and shard[0][1] > target), (target, shard)


def test_a_module_longer_than_the_target_is_a_shard_of_its_own(module_seconds):
    shards = sp.cut(module_seconds, target=240, count=None)
    long_modules = {m for m, s in module_seconds.items() if s > 240}
    assert long_modules == {f"{PREFIX}test_big_scenarios.py", f"{PREFIX}test_slow_flow.py"}
    assert {tuple(m for m, _ in s) for s in shards if len(s) == 1} >= {(m,) for m in long_modules}


def test_the_shards_are_balanced_not_one_full_and_one_crumb(module_seconds):
    shards = sp.cut(module_seconds, target=300, count=None)
    loads = sorted(sum(t for _, t in s) for s in shards if len(s) > 1)
    assert loads and loads[-1] - loads[0] < 40, loads


def test_the_cut_is_deterministic(module_seconds):
    a = sp.cut(module_seconds, target=200, count=None)
    b = sp.cut(dict(reversed(list(module_seconds.items()))), target=200, count=None)
    assert a == b


def test_an_inseparable_group_shares_a_shard_and_the_guard_names_a_plan_that_splits_it():
    seconds = {"tests/e2e/a.py": 50.0, "tests/e2e/b.py": 50.0, "tests/e2e/c.py": 50.0}
    group = [{"modules": ["tests/e2e/a.py", "tests/e2e/b.py"], "reason": "one stack"}]
    shards = sp.cut(seconds, target=60, count=None, together=group)
    homes = {m: i for i, s in enumerate(shards) for m, _ in s}
    assert homes["tests/e2e/a.py"] == homes["tests/e2e/b.py"] != homes["tests/e2e/c.py"]
    plan = sp.build_plan({n: [] for n in sp.SELECTIONS}, {}, target=60, count=None)
    plan["selections"]["e2e-gate"]["inseparable"] = group
    plan["selections"]["e2e-gate"]["shards"] = [
        {"id": "e2e-gate-1", "recorded_seconds": 1, "modules": ["tests/e2e/a.py"]},
        {"id": "e2e-gate-2", "recorded_seconds": 1, "modules": ["tests/e2e/b.py"]}]
    nodes = {n: [] for n in sp.SELECTIONS}
    nodes["e2e-gate"] = ["tests/e2e/a.py::t", "tests/e2e/b.py::t"]
    assert any("must share a shard (one stack)" in p for p in sp.plan_problems(plan, nodes))


# --- the plan's shape ------------------------------------------------------------------------

def collected_selections():
    return sp.select_nodes(tier_layers.collect_membership(REPO))


def checked_in_plan():
    return json.loads((REPO / "ci" / "shard-plan.json").read_text(encoding="utf-8"))


def test_the_plan_shards_the_three_selections_and_marks_the_gate_shards_for_docker():
    sels = checked_in_plan()["selections"]
    assert {n: s["marker"] for n, s in sels.items()} == {
        "unit": "unit", "component": "component", "e2e-gate": "e2e and gate"}
    assert sels["e2e-gate"]["needs_docker_label"] is True
    assert sels["e2e-gate"]["label_parameter"] == "DOCKER_AGENT_LABEL"
    assert sels["unit"]["needs_docker_label"] is sels["component"]["needs_docker_label"] is False
    assert all(s["shards"] for s in sels.values())


def test_the_plan_names_what_the_l2_harness_cannot_run_apart_with_its_reason():
    plan = checked_in_plan()
    for group in plan["selections"]["e2e-gate"]["inseparable"]:
        assert group["modules"] and group["reason"].strip()
    assert plan["selections"]["e2e-gate"]["inseparable"] == sp.INSEPARABLE["e2e-gate"]
    assert "own pytest session" in plan["e2e_gate_inseparable"]


def test_the_plan_records_the_target_and_no_fixed_count():
    generated = checked_in_plan()["generated_with"]
    assert generated["target_seconds"] == sp.DEFAULT_TARGET_SECONDS
    assert generated["count_override"] is None


def test_a_plan_built_from_the_fixture_passes_its_own_guard(recorded):
    nodes = {n: [] for n in sp.SELECTIONS}
    nodes["component"] = sorted(recorded)
    # 300, not 200: since C.2 a single node above the target fails the guard, and the fixture's
    # biggest node records 260 s (test_a_single_node_above_the_target_fails_the_guard_naming_it).
    plan = sp.build_plan(nodes, recorded, target=300, count=None)
    assert sp.plan_problems(plan, nodes) == []
    assert plan["selections"]["unit"]["shards"] == []


# --- the shard guard -------------------------------------------------------------------------

def test_every_collected_node_of_the_three_selections_is_in_exactly_one_shard():
    problems = sp.plan_problems(checked_in_plan(), collected_selections())
    assert problems == [], "regenerate with `ci/shard_plan.py --build-url <build url>`:\n" + "\n".join(problems[:20])


def test_a_planted_collected_node_in_no_shard_fails_the_guard():
    nodes = collected_selections()
    planted = "tests/component/docs/test_planted_into_no_shard.py::test_never_planned"
    nodes["component"] = [*nodes["component"], planted]
    problems = sp.plan_problems(checked_in_plan(), nodes)
    assert problems == [f"component: collected node {planted} is in no shard"]


def test_a_planted_node_in_two_shards_fails_the_guard():
    plan = checked_in_plan()
    first, second = plan["selections"]["component"]["shards"][:2]
    twice = first["modules"][0]
    second["modules"] = sorted([*second["modules"], twice])
    nodes = collected_selections()
    in_two = [n for n in nodes["component"] if sp.module_of(n) == twice]
    problems = sp.plan_problems(plan, nodes)
    assert problems and len(problems) == len(in_two)
    assert all(f"is in 2 shards ({first['id']}, {second['id']})" in p for p in problems)


def test_a_module_that_collects_nothing_any_more_fails_the_guard():
    plan = checked_in_plan()
    plan["selections"]["unit"]["shards"][0]["modules"].append("tests/unit/test_gone.py")
    problems = sp.plan_problems(plan, collected_selections())
    assert len(problems) == 1 and "tests/unit/test_gone.py" in problems[0]


def test_the_guard_runs_from_the_command_line_against_a_collection(tmp_path, monkeypatch, capsys):
    membership = {"tests/unit/test_a.py::t": ["unit"],
                  "tests/component/x/test_b.py::t": ["component"],
                  "tests/e2e/test_c.py::t": ["e2e", "gate", "docker"],
                  "tests/e2e/test_d.py::t": ["e2e", "docker"]}
    monkeypatch.setattr(sp, "collect_markers", lambda: membership)
    out = tmp_path / "plan.json"
    xml = tmp_path / "j.xml"
    xml.write_text('<testsuites><testsuite><testcase classname="tests.unit.test_a" name="t" '
                   'time="9" /><testcase classname="tests.e2e.test_c" name="t" time="9" />'
                   "</testsuite></testsuites>")
    monkeypatch.setenv("SHARD_COUNT", "1")
    assert sp.main(["--junit", str(xml), "--out", str(out)]) == 0
    plan = json.loads(out.read_text())
    assert plan["generated_with"]["count_override"] == 1
    assert plan["selections"]["e2e-gate"]["shards"][0]["modules"] == ["tests/e2e/test_c.py"]
    assert sp.main(["--check", "--out", str(out)]) == 0
    plan["selections"]["unit"]["shards"][0]["modules"] = []
    out.write_text(json.dumps(plan))
    assert sp.main(["--check", "--out", str(out)]) == 1
    assert "tests/unit/test_a.py::t is in no shard" in capsys.readouterr().err


# --- what the Jenkinsfile and the tier script read (--emit, --shard, the re-cut) ------------------

def test_the_plan_holds_the_recorded_seconds_of_every_module_it_cuts():
    for name, sel in checked_in_plan()["selections"].items():
        # a module cut by node (C.2) is planned through its nodes, `shard_modules` names both
        planned = sorted({m for shard in sel["shards"] for m in sp.shard_modules(shard)})
        assert planned == sorted(sel["module_seconds"]), name
        total = sum(sel["module_seconds"].values())
        assert abs(total - sum(s["recorded_seconds"] for s in sel["shards"])) < 0.1 * len(sel["shards"]) + 0.5


def test_an_environment_that_asks_for_nothing_or_the_plans_own_cut_leaves_the_plan_as_it_is():
    plan = checked_in_plan()
    assert sp.resolve_plan(plan, {}) == plan
    assert sp.resolve_plan(plan, {"SHARD_TARGET_SECONDS": "", "SHARD_COUNT": " "}) == plan
    assert sp.resolve_plan(plan, {"SHARD_TARGET_SECONDS": str(sp.DEFAULT_TARGET_SECONDS)}) == plan


def test_a_smaller_target_in_the_environment_re_cuts_the_plan_into_more_shards():
    plan = checked_in_plan()
    cut = sp.resolve_plan(plan, {"SHARD_TARGET_SECONDS": "60"})
    before = len(plan["selections"]["component"]["shards"])
    assert len(cut["selections"]["component"]["shards"]) > before
    assert cut["generated_with"]["target_seconds"] == 60.0
    for name, sel in cut["selections"].items():
        planned = sorted({m for shard in sel["shards"] for m in sp.shard_modules(shard)})
        assert planned == sorted(plan["selections"][name]["module_seconds"]), name


def test_an_explicit_count_in_the_environment_beats_the_target_and_gives_that_many_shards():
    cut = sp.resolve_plan(checked_in_plan(), {"SHARD_COUNT": "3", "SHARD_TARGET_SECONDS": "60"})
    assert [len(s["shards"]) for s in cut["selections"].values()] == [3, 3, 3]
    assert cut["generated_with"]["count_override"] == 3


def test_a_re_cut_of_a_plan_without_module_seconds_is_refused():
    plan = checked_in_plan()
    del plan["selections"]["unit"]["module_seconds"]
    with pytest.raises(sp.PlanError, match="module_seconds"):
        sp.resolve_plan(plan, {"SHARD_COUNT": "2"})


def test_emit_names_one_line_per_shard_with_its_label_parameter_and_docker_flag():
    plan = checked_in_plan()
    lines = [line.split("\t") for line in sp.emit_lines(plan)]
    ids = [shard["id"] for sel in plan["selections"].values() for shard in sel["shards"]]
    assert [l[0] for l in lines] == ids
    assert {l[2] for l in lines if l[1] == "e2e-gate"} == {"DOCKER_AGENT_LABEL"}
    assert {l[3] for l in lines if l[1] == "e2e-gate"} == {"true"}
    assert {l[2] for l in lines if l[1] in ("unit", "component")} == {"AGENT_LABEL"}
    assert {l[3] for l in lines if l[1] != "e2e-gate"} == {"false"}
    assert all(len(l) == 6 for l in lines)
    classes = {shard["id"]: shard["class"] for sel in plan["selections"].values() for shard in sel["shards"]}
    assert all(l[5] == classes[l[0]] for l in lines)


def test_a_shard_spec_is_the_marker_the_docker_flag_and_its_modules():
    plan = checked_in_plan()
    shard = plan["selections"]["e2e-gate"]["shards"][0]
    assert sp.shard_spec(plan, shard["id"]) == [
        "marker=e2e and gate", "docker=true", *shard["modules"], *shard.get("nodes", [])]
    unit = plan["selections"]["unit"]["shards"][0]
    assert sp.shard_spec(plan, unit["id"])[:2] == ["marker=unit", "docker=false"]
    with pytest.raises(sp.PlanError, match="no shard"):
        sp.shard_spec(plan, "unit-99")


def test_the_command_line_prints_the_stage_list_and_a_shards_spec(capsys, monkeypatch):
    monkeypatch.delenv("SHARD_COUNT", raising=False)
    monkeypatch.delenv("SHARD_TARGET_SECONDS", raising=False)
    assert sp.main(["--emit"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out == sp.emit_lines(checked_in_plan())
    assert sp.main(["--shard", "e2e-gate-01"]) == 0
    assert capsys.readouterr().out.splitlines()[:2] == ["marker=e2e and gate", "docker=true"]
    assert sp.main(["--shard", "nope-01"]) == 2
    monkeypatch.setenv("SHARD_COUNT", "2")
    assert sp.main(["--emit"]) == 0
    assert len(capsys.readouterr().out.splitlines()) == 6


# --- the class of every shard and lane (PRD C.1) -------------------------------------------------

EXTENDED_PLAN = REPO / "ci" / "extended-plan.json"
# One module per selection, each a different kind of worker's work: the classes come from the
# selection and the recorded peaks, never from the module's name.
CLASS_MEMBERSHIP = {"tests/unit/test_a.py::t": ["unit"],
                    "tests/component/x/test_b.py::t": ["component"],
                    "tests/e2e/test_c.py::t": ["e2e", "gate", "docker"]}


def class_fixture_plan(module_peaks=None):
    nodes = sp.select_nodes(CLASS_MEMBERSHIP)
    return sp.build_plan(nodes, {n: 5.0 for ns in nodes.values() for n in ns},
                         target=240, count=None, module_peaks=module_peaks)


def run_check_cli(planner, monkeypatch, membership, plan_path, flag):
    # `--check` guards the plan the environment resolves to: a build's own target is not this test's
    monkeypatch.delenv("SHARD_COUNT", raising=False)
    monkeypatch.delenv("SHARD_TARGET_SECONDS", raising=False)
    monkeypatch.setattr(sp, "collect_markers", lambda: membership)
    if planner is ep:
        monkeypatch.setattr(ep.sp, "collect_markers", lambda: membership)
    return planner.main(["--check", flag, str(plan_path)])


def test_both_checked_in_plan_files_pass_each_planners_check(monkeypatch, capsys):
    membership = tier_layers.collect_membership(REPO)
    assert run_check_cli(sp, monkeypatch, membership, REPO / "ci" / "shard-plan.json", "--out") == 0
    assert run_check_cli(ep, monkeypatch, membership, EXTENDED_PLAN, "--plan") == 0
    capsys.readouterr()


def test_every_shard_and_lane_of_the_checked_in_plans_has_a_class():
    gate = checked_in_plan()
    extended = json.loads(EXTENDED_PLAN.read_text(encoding="utf-8"))
    for plan in (gate, extended):
        assert plan["light_budget"] == sp.LIGHT_BUDGET
        for name, sel in plan["selections"].items():
            assert sel["class"] in sp.CLASSES, name
            assert all(shard["class"] in sp.CLASSES for shard in sel["shards"]), name
    assert {n: s["class"] for n, s in gate["selections"].items()} == {
        "unit": "light", "component": "light", "e2e-gate": "docker"}
    assert {n: s["class"] for n, s in extended["selections"].items()} == {
        "e2e-ext": "docker", "browser-ext": "light"}
    assert {lane: v["class"] for lane, v in gate["lanes"].items()}["lint"] == "light"


def test_check_exits_non_zero_on_a_plan_with_one_shards_class_removed(
        tmp_path, monkeypatch, capsys):
    membership = tier_layers.collect_membership(REPO)
    plan = checked_in_plan()
    victim = plan["selections"]["component"]["shards"][0]
    del victim["class"]
    path = tmp_path / "gate.json"
    path.write_text(json.dumps(plan))
    assert run_check_cli(sp, monkeypatch, membership, path, "--out") == 1
    assert f"component: shard {victim['id']} has no class" in capsys.readouterr().err

    extended = json.loads(EXTENDED_PLAN.read_text(encoding="utf-8"))
    victim = extended["selections"]["e2e-ext"]["shards"][0]
    del victim["class"]
    path = tmp_path / "extended.json"
    path.write_text(json.dumps(extended))
    assert run_check_cli(ep, monkeypatch, membership, path, "--plan") == 1
    assert f"e2e-ext: shard {victim['id']} has no class" in capsys.readouterr().out


def test_check_exits_non_zero_on_a_unit_shard_below_the_light_budget_classed_heavy(
        tmp_path, monkeypatch, capsys):
    plan = class_fixture_plan()
    shard = plan["selections"]["unit"]["shards"][0]
    assert "peak_memory_mb" not in shard and "peak_cpus" not in shard
    shard["class"] = "heavy"
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan))
    assert run_check_cli(sp, monkeypatch, CLASS_MEMBERSHIP, path, "--out") == 1
    assert (f"unit: shard {shard['id']} has class 'heavy', want 'light': its recorded peaks are "
            "within the light budget") in capsys.readouterr().err


def test_a_shard_over_the_light_budget_that_is_not_heavy_fails_the_check():
    peaks = {"tests/component/x/test_b.py": {"cpus": sp.LIGHT_BUDGET["cpus"] + 1}}
    plan = class_fixture_plan(peaks)
    shard = plan["selections"]["component"]["shards"][0]
    assert shard["class"] == "heavy"
    shard["class"] = "light"
    problems = sp.plan_problems(plan, sp.select_nodes(CLASS_MEMBERSHIP))
    assert problems == [f"component: shard {shard['id']} has class 'light', want 'heavy': "
                        "its recorded peaks are above the light budget"]


def test_a_fixture_e2e_gate_shard_is_classed_docker():
    plan = class_fixture_plan()
    assert plan["selections"]["e2e-gate"]["class"] == "docker"
    assert [s["class"] for s in plan["selections"]["e2e-gate"]["shards"]] == ["docker"]
    assert [s["class"] for s in plan["selections"]["unit"]["shards"]] == ["light"]
    assert [s["class"] for s in plan["selections"]["component"]["shards"]] == ["light"]
    assert sp.plan_problems(plan, sp.select_nodes(CLASS_MEMBERSHIP)) == []


def test_a_fixture_shard_whose_recorded_peak_memory_is_above_the_light_budget_is_classed_heavy():
    over = sp.LIGHT_BUDGET["memory_mb"] + 1
    peaks = {"tests/unit/test_a.py": {"memory_mb": over, "cpus": 1},
             "tests/component/x/test_b.py": {"memory_mb": sp.LIGHT_BUDGET["memory_mb"],
                                              "cpus": sp.LIGHT_BUDGET["cpus"]}}
    plan = class_fixture_plan(peaks)
    unit = plan["selections"]["unit"]["shards"][0]
    assert unit["class"] == "heavy" and unit["peak_memory_mb"] == over
    # the budget itself is within it: only a peak above it makes a shard heavy
    assert plan["selections"]["component"]["shards"][0]["class"] == "light"
    assert sp.plan_problems(plan, sp.select_nodes(CLASS_MEMBERSHIP)) == []


# A hair above the budget: a peak is compared exactly as recorded, never rounded into the budget.
JUST_OVER = {"memory_mb": sp.LIGHT_BUDGET["memory_mb"] + 0.01, "cpus": sp.LIGHT_BUDGET["cpus"] + 0.01}


def test_a_peak_a_fraction_above_the_light_budget_makes_a_gate_shard_heavy_through_the_cli(
        tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sp, "collect_markers", lambda: CLASS_MEMBERSHIP)
    monkeypatch.setenv("SHARD_COUNT", "1")
    xml = tmp_path / "j.xml"
    xml.write_text('<testsuites><testsuite><testcase classname="tests.unit.test_a" name="t" '
                   'time="9" /></testsuite></testsuites>')
    peaks = tmp_path / "peaks.json"
    peaks.write_text(json.dumps({"tests/unit/test_a.py": {"memory_mb": JUST_OVER["memory_mb"]},
                                 "tests/component/x/test_b.py": {"cpus": JUST_OVER["cpus"]}}))
    out = tmp_path / "plan.json"
    assert sp.main(["--junit", str(xml), "--peaks", str(peaks), "--out", str(out)]) == 0
    plan = json.loads(out.read_text())
    unit = plan["selections"]["unit"]["shards"][0]
    component = plan["selections"]["component"]["shards"][0]
    assert unit["peak_memory_mb"] == JUST_OVER["memory_mb"] and unit["class"] == "heavy"
    assert component["peak_cpus"] == JUST_OVER["cpus"] and component["class"] == "heavy"
    assert sp.main(["--check", "--out", str(out)]) == 0
    unit["class"] = "light"
    out.write_text(json.dumps(plan))
    assert sp.main(["--check", "--out", str(out)]) == 1
    assert (f"unit: shard {unit['id']} has class 'light', want 'heavy': its recorded peaks are "
            "above the light budget") in capsys.readouterr().err


def test_a_peak_a_fraction_above_the_light_budget_makes_an_extended_shard_heavy_through_the_cli(
        tmp_path, monkeypatch, capsys):
    membership = tier_layers.collect_membership(REPO)
    monkeypatch.setattr(ep.sp, "collect_markers", lambda: membership)
    extended = json.loads(EXTENDED_PLAN.read_text(encoding="utf-8"))
    browser = extended["selections"]["browser-ext"]["shards"][0]["modules"][0]
    docker = extended["selections"]["e2e-ext"]["shards"][0]["modules"][0]
    peaks = tmp_path / "peaks.json"
    peaks.write_text(json.dumps({browser: {"memory_mb": JUST_OVER["memory_mb"]},
                                 docker: {"cpus": JUST_OVER["cpus"]}}))
    plan_path = tmp_path / "extended.json"
    plan_path.write_text(EXTENDED_PLAN.read_text(encoding="utf-8"))
    assert ep.main(["--plan", str(plan_path), "--out", str(plan_path),
                    "--peaks", str(peaks)]) == 0
    plan = json.loads(plan_path.read_text())

    def shard_of(name, module):
        return next(s for s in plan["selections"][name]["shards"] if module in s["modules"])

    assert shard_of("browser-ext", browser)["peak_memory_mb"] == JUST_OVER["memory_mb"]
    assert shard_of("browser-ext", browser)["class"] == "heavy"
    assert shard_of("e2e-ext", docker)["peak_cpus"] == JUST_OVER["cpus"]
    assert shard_of("e2e-ext", docker)["class"] == "heavy"
    assert ep.main(["--check", "--plan", str(plan_path)]) == 0
    shard_of("browser-ext", browser)["class"] = "light"
    plan_path.write_text(json.dumps(plan))
    assert ep.main(["--check", "--plan", str(plan_path)]) == 1
    assert (f"browser-ext: shard {shard_of('browser-ext', browser)['id']} has class 'light', "
            "want 'heavy': its recorded peaks are above the light budget") in capsys.readouterr().out


def test_a_shards_recorded_peaks_are_the_largest_of_its_modules_and_survive_a_re_cut():
    peaks = {"tests/unit/test_a.py": {"memory_mb": 9000.0}}
    plan = class_fixture_plan(peaks)
    assert plan["selections"]["unit"]["module_peaks"] == peaks
    recut = sp.resolve_plan(plan, {"SHARD_COUNT": "1"})
    assert recut["selections"]["unit"]["shards"][0]["class"] == "heavy"
    plan["selections"]["unit"]["shards"][0]["peak_memory_mb"] = 1.0
    problems = sp.plan_problems(plan, sp.select_nodes(CLASS_MEMBERSHIP))
    assert any("records peaks" in p for p in problems)


def test_a_fixture_extended_plan_classes_docker_selections_docker_and_peaky_shards_heavy():
    nodes = {"e2e-ext": ["tests/e2e/test_x_docker.py::t"],
             "browser-ext": ["tests/e2e/test_browser_y.py::t"]}
    seconds = {"tests/e2e/test_x_docker.py": 10.0, "tests/e2e/test_browser_y.py": 10.0}
    plan = ep.build_plan(nodes, seconds, source="fixture", root=REPO)
    assert [s["class"] for s in plan["selections"]["e2e-ext"]["shards"]] == ["docker"]
    assert [s["class"] for s in plan["selections"]["browser-ext"]["shards"]] == ["light"]
    peaks = {"tests/e2e/test_browser_y.py": {"memory_mb": sp.LIGHT_BUDGET["memory_mb"] + 1}}
    heavy = ep.build_plan(nodes, seconds, source="fixture", root=REPO, module_peaks=peaks)
    assert [s["class"] for s in heavy["selections"]["browser-ext"]["shards"]] == ["heavy"]
    assert [s["class"] for s in heavy["selections"]["e2e-ext"]["shards"]] == ["docker"]


def test_a_recorded_peaks_file_is_validated_and_merged_over_the_plans_own(tmp_path):
    good = tmp_path / "peaks.json"
    good.write_text(json.dumps({"tests/unit/test_a.py": {"memory_mb": 5000}}))
    assert sp.read_peaks(good) == {"tests/unit/test_a.py": {"memory_mb": 5000.0}}
    for bad in ({"m": {"memory_mb": -1}}, {"m": {"gpus": 1}}, {"m": {}}, ["m"]):
        good.write_text(json.dumps(bad))
        with pytest.raises(sp.PlanError):
            sp.read_peaks(good)
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps({"selections": {"unit": {"module_peaks": {
        "tests/unit/test_a.py": {"cpus": 6.0}}}}}))
    good.write_text(json.dumps({"tests/unit/test_a.py": {"memory_mb": 5000}}))
    assert sp.recorded_peaks(plan_file, good) == {
        "tests/unit/test_a.py": {"cpus": 6.0, "memory_mb": 5000.0}}


def test_docs_ci_names_the_shard_classes_and_the_light_budget():
    text = (REPO / "docs" / "ci.md").read_text(encoding="utf-8")
    for name in ("light", "docker", "heavy", "mutation"):
        assert f"`{name}`" in text, name
    assert "light budget" in text
    assert "--peaks" in text


# --- a module above the target is packed by node (PRD C.2) -----------------------------------

BIG = "tests/component/fixture/test_big.py"
SMALL = "tests/component/fixture/test_small.py"


def synthetic(spec):
    """nodes_by_selection and durations of {module: [(test name, seconds)]} in `component`."""
    nodes = {"unit": ["tests/unit/test_u.py::t"], "component": [],
             "e2e-gate": ["tests/e2e/test_g.py::t"]}
    durations = {"tests/unit/test_u.py::t": 1.0, "tests/e2e/test_g.py::t": 1.0}
    for module, tests in spec.items():
        for name, seconds in tests:
            nodes["component"].append(f"{module}::{name}")
            durations[f"{module}::{name}"] = seconds
    return nodes, durations


def big_spec(extra=None):
    """A 600 s module of ten 60 s nodes beside a 100 s one of five 20 s nodes."""
    return {BIG: [(f"test_n{i}", 60.0) for i in range(10)],
            SMALL: [(f"test_s{i}", 20.0) for i in range(5)], **(extra or {})}


def recut_at_half(plan, modules):
    """`plan` cut again (`resolve_plan`) at half the recorded time of the largest of `modules` in its
    component selection, which makes that module one above the target: (module, target, plan)."""
    seconds = plan["selections"]["component"]["module_seconds"]
    module = max((m for m in modules if m in seconds), key=seconds.get)
    target = round(seconds[module] / 2, 1)
    return module, target, sp.resolve_plan(plan, {sp.TARGET_ENV: str(target)})


def split_nodes(plan, module=BIG, selection="component"):
    return [(shard["id"], n) for shard in plan["selections"][selection]["shards"]
            for n in shard.get("nodes", []) if sp.module_of(n) == module]


def test_an_oversized_module_is_split_by_node_and_every_node_is_placed_once(recorded):
    nodes = {n: [] for n in sp.SELECTIONS}
    nodes["component"] = sorted(recorded)
    plan = sp.build_plan(nodes, recorded, target=300, count=None)
    big = f"{PREFIX}test_big_scenarios.py"
    placed = split_nodes(plan, big)
    assert sorted(n for _, n in placed) == sorted(n for n in nodes["component"]
                                                  if sp.module_of(n) == big)
    assert len({n for _, n in placed}) == len(placed) == 2
    assert len({shard for shard, _ in placed}) == 2
    shards = plan["selections"]["component"]["shards"]
    assert all(big not in shard["modules"] for shard in shards)
    assert plan["selections"]["component"]["module_seconds"][big] == 500.0
    assert sp.plan_problems(plan, nodes) == []
    # a module within the target stays whole
    assert any(f"{PREFIX}test_slow_flow.py" in shard["modules"] for shard in shards)


def test_every_shard_of_a_plan_with_a_split_module_is_within_the_target():
    nodes, durations = synthetic(big_spec())
    plan = sp.build_plan(nodes, durations, target=240, count=None)
    shards = plan["selections"]["component"]["shards"]
    assert len(split_nodes(plan)) == 10 and len({s for s, _ in split_nodes(plan)}) >= 3
    assert all(shard["recorded_seconds"] <= 240 for shard in shards), shards
    assert sum(shard["recorded_seconds"] for shard in shards) == 700.0
    assert sp.plan_problems(plan, nodes) == []


def test_recutting_a_split_plan_is_stable():
    nodes, durations = synthetic(big_spec())
    plan = sp.build_plan(nodes, durations, target=240, count=None)
    assert sp.resolve_plan(plan, {"SHARD_TARGET_SECONDS": "240"}) == plan
    assert sp.resolve_plan(plan, {}) == plan
    finer = sp.resolve_plan(plan, {"SHARD_TARGET_SECONDS": "130"})
    assert finer["generated_with"]["target_seconds"] == 130.0
    assert all(s["recorded_seconds"] <= 130 for s in finer["selections"]["component"]["shards"])
    assert sp.plan_problems(finer, nodes) == []
    assert sp.resolve_plan(finer, {"SHARD_TARGET_SECONDS": "130.0"}) == finer
    back = sp.resolve_plan(finer, {"SHARD_TARGET_SECONDS": "240"})
    assert back["selections"] == plan["selections"]
    assert sp.build_plan(nodes, durations, target=240, count=None) == plan


def test_a_changed_node_set_in_a_split_module_is_detected():
    nodes, durations = synthetic(big_spec())
    plan = sp.build_plan(nodes, durations, target=240, count=None)
    added = f"{BIG}::test_new"
    grown = {**nodes, "component": [*nodes["component"], added]}
    assert sp.plan_problems(plan, grown) == [f"component: collected node {added} is in no shard"]
    gone = f"{BIG}::test_n3"
    shrunk = {**nodes, "component": [n for n in nodes["component"] if n != gone]}
    (problem,) = sp.plan_problems(plan, shrunk)
    assert problem.startswith(f"component: planned node {gone} (shard ")
    assert "regenerate the plan" in problem


def test_a_node_planned_twice_or_beside_its_whole_module_fails_the_guard():
    nodes, durations = synthetic(big_spec())
    plan = sp.build_plan(nodes, durations, target=240, count=None)
    shards = plan["selections"]["component"]["shards"]
    first = next(s for s in shards if "nodes" in s)
    other = next(s for s in shards if "nodes" in s and s is not first)
    twice = first["nodes"][0]
    other["nodes"] = sorted([*other["nodes"], twice])
    assert any(f"collected node {twice} is in 2 shards" in p for p in sp.plan_problems(plan, nodes))
    other["nodes"].remove(twice)
    other["modules"] = sorted([*other["modules"], BIG])
    problems = sp.plan_problems(plan, nodes)
    assert len(problems) >= 10 and all("is in 2 shards" in p or "above" in p for p in problems)


def test_a_single_node_above_the_target_fails_the_guard_naming_it(recorded):
    nodes = {n: [] for n in sp.SELECTIONS}
    nodes["component"] = sorted(recorded)
    plan = sp.build_plan(nodes, recorded, target=200, count=None)
    huge = f"{PREFIX}test_big_scenarios.py::test_a"
    assert sp.plan_problems(plan, nodes) == [
        f"component: node {huge} is recorded at 260.0 s, above the 200 s target, "
        "and a node cannot be split",
        f"component: node {huge[:-1]}b is recorded at 240.0 s, above the 200 s target, "
        "and a node cannot be split"]
    # an explicit count has no target to exceed
    counted = sp.build_plan(nodes, recorded, target=None, count=3)
    assert sp.plan_problems(counted, nodes) == []


def test_a_module_above_the_target_that_a_plan_holds_whole_fails_the_guard():
    nodes, durations = synthetic(big_spec())
    plan = sp.build_plan(nodes, durations, target=None, count=2)
    plan["generated_with"] = {**plan["generated_with"], "target_seconds": 240.0,
                              "count_override": None}
    problems = sp.plan_problems(plan, nodes)
    assert problems and all("above the 240 s target" in p and "cut by node" in p for p in problems)


def test_a_split_modules_parameterised_node_ids_reach_the_shard_spec_unchanged():
    ids = ["test_case[0-x/y]", "test_case[1-two words]", "test_case[2-a::b]", "test_case[3-'q']",
           "test_case[4-é]", "test_case[5-1]"]
    nodes, durations = synthetic({BIG: [(i, 100.0) for i in ids], SMALL: [("test_s", 5.0)]})
    plan = sp.build_plan(nodes, durations, target=250, count=None)
    seen: list[str] = []
    for shard in plan["selections"]["component"]["shards"]:
        lines = sp.shard_spec(plan, shard["id"])
        assert lines[:2] == ["marker=component", "docker=false"]
        seen += [line for line in lines[2:] if line.startswith(f"{BIG}::")]
        assert lines[2:] == [*shard["modules"], *shard.get("nodes", [])]
    assert sorted(seen) == sorted(f"{BIG}::{i}" for i in ids)


def test_an_explicit_count_cuts_whole_modules_exactly_as_before():
    nodes, durations = synthetic(big_spec())
    plan = sp.build_plan(nodes, durations, target=None, count=3)
    shards = plan["selections"]["component"]["shards"]
    assert all("nodes" not in shard for shard in shards)
    assert sorted(m for shard in shards for m in shard["modules"]) == [BIG, SMALL]
    seconds = plan["selections"]["component"]["module_seconds"]
    whole = sp.cut(seconds, target=None, count=3)
    assert [shard["modules"] for shard in shards] == [[m for m, _ in s] for s in whole]
    counted = sp.resolve_plan(sp.build_plan(nodes, durations, target=240, count=None),
                              {"SHARD_COUNT": "2"})
    assert all("nodes" not in shard for shard in counted["selections"]["component"]["shards"])
    assert sorted(m for shard in counted["selections"]["component"]["shards"]
                  for m in shard["modules"]) == [BIG, SMALL]


def test_the_extended_plan_keeps_a_module_above_its_target_whole():
    nodes = {"e2e-ext": ["tests/e2e/test_x_docker.py::t1", "tests/e2e/test_x_docker.py::t2"],
             "browser-ext": []}
    plan = ep.build_plan(nodes, {"tests/e2e/test_x_docker.py": 9000.0}, source="fixture", root=REPO)
    shards = plan["selections"]["e2e-ext"]["shards"]
    assert [s["modules"] for s in shards] == [["tests/e2e/test_x_docker.py"]]
    assert all("nodes" not in s for sel in plan["selections"].values() for s in sel["shards"])


def test_a_smaller_environment_target_splits_a_module_the_plan_held_whole():
    spec = {BIG: [(f"test_n{i}", 50.0) for i in range(4)], SMALL: [("test_s", 30.0)]}
    nodes, durations = synthetic(spec)
    plan = sp.build_plan(nodes, durations, target=240, count=None)
    assert split_nodes(plan) == []
    assert BIG in plan["selections"]["component"]["shards"][0]["modules"]
    recut = sp.resolve_plan(plan, {"SHARD_TARGET_SECONDS": "100"})
    assert recut["generated_with"]["target_seconds"] == 100.0
    assert len({s for s, _ in split_nodes(recut)}) == 2 and len(split_nodes(recut)) == 4
    assert all(s["recorded_seconds"] <= 100 for s in recut["selections"]["component"]["shards"])
    assert sp.plan_problems(recut, nodes) == []
    # the override is validated like the default
    for bad in ("0", "-5", "soon", "inf"):
        with pytest.raises(sp.PlanError):
            sp.resolve_plan(plan, {"SHARD_TARGET_SECONDS": bad})


def override_fixture(tmp_path, monkeypatch):
    """A plan at the default target over a 300 s module whose slowest node takes 70 s, written to
    disk, and the collection `--check` sees for it."""
    spec = {BIG: [("test_slow", 70.0), *[(f"test_n{i}", 23.0) for i in range(10)]],
            SMALL: [("test_s", 30.0)]}
    nodes, durations = synthetic(spec)
    plan = sp.build_plan(nodes, durations, target=240, count=None)
    path = tmp_path / "plan.json"
    path.write_text(sp.dump_plan(plan))
    membership = {n: [name.split("-")[0], *(["gate"] if name == "e2e-gate" else [])]
                  for name, ns in nodes.items() for n in ns}
    monkeypatch.setattr(sp, "collect_markers", lambda: membership)
    monkeypatch.delenv("SHARD_COUNT", raising=False)
    monkeypatch.delenv("SHARD_TARGET_SECONDS", raising=False)
    return plan, nodes, path


def test_an_environment_target_is_validated_like_the_default_by_emit_shard_and_check(
        tmp_path, monkeypatch, capsys):
    plan, nodes, path = override_fixture(tmp_path, monkeypatch)
    slow = f"{BIG}::test_slow"
    assert sp.resolved_problems(plan) == [] and sp.plan_problems(plan, nodes) == []
    # an override the plan's node seconds can meet: the recut is emitted and passes the guard
    monkeypatch.setenv("SHARD_TARGET_SECONDS", "100")
    assert sp.main(["--emit", "--out", str(path)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines and all(float(line.split("\t")[4]) <= 100 for line in lines)
    assert sp.main(["--check", "--out", str(path)]) == 0
    capsys.readouterr()
    # an override below the slowest node: refused by every surface, naming the node, as the
    # default target refuses a plan holding such a node
    monkeypatch.setenv("SHARD_TARGET_SECONDS", "50")
    want = (f"component: node {slow} is recorded at 70.0 s, above the 50 s target, "
            "and a node cannot be split")
    for argv in (["--emit"], ["--shard", "component-01"], ["--check"]):
        assert sp.main([*argv, "--out", str(path)]) == 1, argv
        captured = capsys.readouterr()
        assert want in captured.err.splitlines(), (argv, captured.err)
        assert captured.out == "", argv
    assert want in sp.resolved_problems(sp.resolve_plan(plan, {"SHARD_TARGET_SECONDS": "50"}))
    assert sp.plan_problems(plan, nodes) == []


def test_an_environment_target_the_plans_node_seconds_cannot_meet_names_the_whole_module(
        tmp_path, monkeypatch, capsys):
    """A module under the share of the target the plan keeps node seconds for stays whole in a
    recut, and a recut that leaves it above the new target is refused, not emitted."""
    spec = {BIG: [(f"test_n{i}", 10.0) for i in range(10)], SMALL: [("test_s", 5.0)]}
    nodes, durations = synthetic(spec)
    plan = sp.build_plan(nodes, durations, target=240, count=None)
    assert "node_seconds" not in plan["selections"]["component"]
    path = tmp_path / "plan.json"
    path.write_text(sp.dump_plan(plan))
    monkeypatch.delenv("SHARD_COUNT", raising=False)
    monkeypatch.setenv("SHARD_TARGET_SECONDS", "60")
    assert sp.main(["--emit", "--out", str(path)]) == 1
    err = capsys.readouterr().err
    assert "records 100.0 s, above the 60 s target" in err and BIG in err
    assert "--target-seconds 60" in err


def test_the_checked_in_plan_resolved_at_a_target_below_its_slowest_node_is_refused_naming_it(
        monkeypatch, capsys):
    plan = checked_in_plan()
    assert sp.resolved_problems(plan) == []
    seconds = plan["selections"]["component"]["node_seconds"]
    slowest = max(seconds, key=lambda n: (seconds[n], n))
    target = round(seconds[slowest] - 1.0, 1)
    monkeypatch.delenv("SHARD_COUNT", raising=False)
    monkeypatch.setenv("SHARD_TARGET_SECONDS", str(target))
    assert sp.main(["--emit"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert (f"component: node {slowest} is recorded at {seconds[slowest]:.1f} s, above the "
            f"{target:g} s target, and a node cannot be split") in captured.err.splitlines()


def test_a_resolved_plan_placing_a_node_twice_or_beside_its_whole_module_is_refused():
    nodes, durations = synthetic(big_spec())
    plan = sp.build_plan(nodes, durations, target=240, count=None)
    shards = plan["selections"]["component"]["shards"]
    first, other = [s for s in shards if s.get("nodes")][:2]
    twice = first["nodes"][0]
    other["nodes"] = [*other["nodes"], twice]
    assert f"component: {twice} is in 2 shards ({first['id']}, {other['id']})" in \
        sp.resolved_problems(plan)
    other["nodes"].remove(twice)
    other["modules"] = [*other["modules"], BIG]
    assert any(p.startswith(f"component: module {BIG} is in shard {other['id']} whole and in")
               for p in sp.resolved_problems(plan))


def test_a_module_the_plan_holds_without_node_seconds_stays_whole_and_the_guard_names_it():
    nodes, durations = synthetic(big_spec())
    old = sp.build_plan(nodes, durations, target=None, count=1)
    assert "node_seconds" in old["selections"]["component"]
    del old["selections"]["component"]["node_seconds"]
    recut = sp.resolve_plan(old, {"SHARD_TARGET_SECONDS": "240"})
    assert [s["modules"] for s in recut["selections"]["component"]["shards"]] == [[BIG], [SMALL]]
    assert any("cut by node" in p for p in sp.plan_problems(recut, nodes))


def test_resource_classes_are_kept_a_split_modules_nodes_share_shards_only_with_its_class():
    heavy_peak = {"memory_mb": sp.LIGHT_BUDGET["memory_mb"] + 1}
    other = "tests/component/fixture/test_other_heavy.py"
    spec = big_spec({other: [("test_h", 30.0)]})
    nodes, durations = synthetic(spec)
    peaks = {BIG: heavy_peak, other: heavy_peak}
    plan = sp.build_plan(nodes, durations, target=240, count=None, module_peaks=peaks)
    shards = plan["selections"]["component"]["shards"]
    assert all(shard["class"] == "heavy" for shard in shards if shard.get("nodes"))
    assert {s for s, _ in split_nodes(plan)} == {s["id"] for s in shards if s.get("nodes")}
    # the unsplit module keeps its own (light) class: no heavy shard of split nodes takes it in
    (home,) = [s for s in shards if SMALL in s["modules"]]
    assert home["class"] == "light" and not home.get("nodes") and home["modules"] == [SMALL]
    assert sp.plan_problems(plan, nodes) == []
    # a light module planted into a shard of the split module's nodes is a problem
    carrier = next(s for s in shards if s.get("nodes"))
    carrier["modules"] = sorted([*carrier["modules"], SMALL])
    home["modules"] = []
    assert any("mixes resource classes" in p for p in sp.plan_problems(plan, nodes))


def test_an_unsplit_module_has_the_class_the_checked_in_plan_gives_it():
    plan = checked_in_plan()
    for name, selection in plan["selections"].items():
        base = sp.SELECTIONS[name]["class"]
        for shard in selection["shards"]:
            for module in sp.shard_modules(shard):
                own = sp.class_of(base, sp.shard_peaks(selection["module_peaks"], [module]))
                assert shard["class"] == own, (shard["id"], module)


CLASSES_0_42 = REPO / "tests" / "data" / "shard-plan" / "classes-0.42.json"


def test_resource_classes_are_those_of_the_0_42_plan_for_whole_and_split_modules():
    """The class each module's shard had in ci/shard-plan.json at v0.42.0 (frozen in
    tests/data/shard-plan/classes-0.42.json): a module the plan still holds whole keeps it, and a
    split module's nodes land only in shards of that class."""
    before = json.loads(CLASSES_0_42.read_text(encoding="utf-8"))["selections"]
    plan = checked_in_plan()
    assert set(before) == set(plan["selections"])

    def checked(made):
        whole, split = 0, set()
        for name, selection in made["selections"].items():
            for shard in selection["shards"]:
                for module in shard["modules"]:
                    if module in before[name]:
                        assert shard["class"] == before[name][module], (name, shard["id"], module)
                        whole += 1
                for node in sp.shard_nodes(shard):
                    module = sp.module_of(node)
                    if module in before[name]:
                        assert shard["class"] == before[name][module], (name, shard["id"], node)
                        split.add(module)
        return whole, split

    whole_checked, _ = checked(plan)
    # the plan as it stands, and cut again so that a module the baseline knows is split by node
    big, _, recut = recut_at_half(plan, before["component"])
    _, split_checked = checked(recut)
    # the baseline covers the plan, not a corner of it: most modules, and a split module's nodes
    assert whole_checked >= 0.9 * sum(len(v) for v in before.values())
    assert big in split_checked


def test_the_checked_in_plan_splits_the_oversized_module_and_no_shard_is_above_the_target():
    assert sp.DEFAULT_TARGET_SECONDS == 240.0
    plan = checked_in_plan()
    assert plan["generated_with"]["target_seconds"] == 240.0
    for name, selection in plan["selections"].items():
        for shard in selection["shards"]:
            assert shard["recorded_seconds"] <= sp.DEFAULT_TARGET_SECONDS, (name, shard["id"])
        for module, seconds in selection["module_seconds"].items():
            if seconds > sp.DEFAULT_TARGET_SECONDS:
                assert any(module in {sp.module_of(n) for n in s.get("nodes", [])}
                           for s in selection["shards"]), module
    # The files that were far above the target (test_codex_runner.py among them) are cut into sibling
    # modules, so the oversized module is shown on the same plan cut again at half its largest one.
    big, target, recut = recut_at_half(plan, plan["selections"]["component"]["module_seconds"])
    component = recut["selections"]["component"]
    assert component["module_seconds"][big] > target
    homes = [s for s in component["shards"] if any(sp.module_of(n) == big
                                                   for n in s.get("nodes", []))]
    assert len(homes) >= 2
    assert all(big not in sp.shard_nodes(s) and big not in s["modules"]
               for s in component["shards"])
    assert all(s["recorded_seconds"] <= target for s in homes), homes
