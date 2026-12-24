"""The task-verify recipe (PRD E.7, docs/testing.md "Verifying a task"): ci/verify-task runs `unit`
plus the component shards of the areas a diff touches, through the area table. Proven over planted
diffs (path lists and a planted git history) against the real shard plan, and against a small
planted plan and planted checkouts for the grouping, the `unplanned` rule and the on-disk rule (a new
unit module runs, a moved plan module is dropped). Nothing here starts a pytest."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest

from tests import tier_layers

REPO = Path(__file__).resolve().parents[3]


def _load():
    spec = importlib.util.spec_from_file_location("verify_task", REPO / "ci" / "verify_task.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


vt = _load()
TABLE = tier_layers.load_area_table(REPO)
PLAN = json.loads((REPO / "ci" / "shard-plan.json").read_text())


def _component_modules(area: str) -> set[str]:
    # A module the plan splits by node sits in a shard's `nodes`, not its `modules`.
    return {m for shard in PLAN["selections"]["component"]["shards"]
            for m in vt.shard_plan.shard_modules(shard) if tier_layers.area_of(m) == area}


def _chosen_component(chosen) -> set[str]:
    return {m for group in chosen["component"].values() for m in group}


# --- paths to areas, through the area table --------------------------------------------------------

@pytest.mark.parametrize("path,area", [
    ("src/ralphd/engine/loop.py", "engine"),
    ("src/ralphd/engine/pricing.py", "spend"),
    ("src/ralphd/engine/petitions.py", "judges"),
    ("src/ralphd/engine/privsep.py", "container"),
    ("src/ralphd/cli/main.py", "cli"),
    ("src/ralphd/cli/web/app.js", "hub"),
    ("src/ralphd/cli/image.py", "install"),
    ("src/ralphd/testing/l2/docker.py", "distributed"),
    ("tests/component/hub/test_x.py", "hub"),
    ("docs/ci.md", "docs"),
    ("Jenkinsfile", "docs"),
    ("ci/shard_plan.py", "docs"),
    ("container/Dockerfile", "container"),
    ("pyproject.toml", "install"),
])
def test_a_changed_path_reaches_its_area(path, area):
    assert vt.area_of_changed_path(path, TABLE) == area


@pytest.mark.parametrize("path", ["tests/unit/test_x.py", "tests/e2e/test_y.py", "LICENSE",
                                  ".gitignore"])
def test_a_path_no_component_area_owns_touches_no_area(path):
    assert vt.area_of_changed_path(path, TABLE) is None


@pytest.mark.parametrize("path", ["tests/conftest.py", "tests/tier_layers.py",
                                  "tests/data/layers/area-table.json"])
def test_test_support_outside_the_layer_directories_touches_every_area(path):
    assert vt.areas_touched([path], TABLE) == list(tier_layers.AREAS)


# --- the selection over planted diffs ----------------------------------------------------------------

def test_a_diff_in_one_area_runs_unit_and_that_areas_component_modules_only():
    chosen = vt.select(PLAN, ["src/ralphd/engine/pricing.py"], TABLE)
    assert chosen["areas"] == ["spend"]
    unit = {m for m in tier_layers.list_test_modules(REPO) if tier_layers.layer_of(m) == "unit"}
    assert set(chosen["unit"]) == unit and unit
    modules = _chosen_component(chosen)
    assert modules == _component_modules("spend") and modules
    assert all(tier_layers.area_of(m) == "spend" for m in modules)


def test_a_diff_over_two_areas_runs_both_and_names_the_plan_shards_they_sit_in():
    chosen = vt.select(PLAN, ["src/ralphd/engine/privsep.py", "src/ralphd/cli/web/app.js"], TABLE)
    assert chosen["areas"] == ["hub", "container"]
    assert _chosen_component(chosen) == _component_modules("hub") | _component_modules("container")
    shard_ids = {s["id"] for s in PLAN["selections"]["component"]["shards"]}
    assert set(chosen["component"]) <= shard_ids
    for shard_id, modules in chosen["component"].items():
        planned = next(s for s in PLAN["selections"]["component"]["shards"] if s["id"] == shard_id)
        assert set(modules) <= set(vt.shard_plan.shard_modules(planned))


def test_a_diff_that_touches_no_area_runs_unit_alone():
    chosen = vt.select(PLAN, ["tests/unit/test_x.py", "LICENSE"], TABLE)
    assert chosen["areas"] == [] and chosen["component"] == {}
    assert chosen["unit"]


def test_a_diff_of_test_support_runs_every_area():
    chosen = vt.select(PLAN, ["tests/conftest.py"], TABLE)
    all_planned = {m for s in PLAN["selections"]["component"]["shards"]
                   for m in vt.shard_plan.shard_modules(s)}
    assert _chosen_component(chosen) >= all_planned


def test_a_component_module_changed_in_place_runs_its_own_area():
    chosen = vt.select(PLAN, ["tests/component/judges/test_whatever.py"], TABLE)
    assert chosen["areas"] == ["judges"]
    assert _chosen_component(chosen) >= _component_modules("judges")


def test_no_e2e_module_is_ever_selected():
    chosen = vt.select(PLAN, [f for f in ("src/ralphd/engine/loop.py", "tests/conftest.py")], TABLE)
    modules = chosen["unit"] + [m for g in chosen["component"].values() for m in g]
    assert not any(m.startswith("tests/e2e/") for m in modules)


def _plant(root: Path, *modules: str) -> None:
    for module in modules:
        path = root / module
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")


PLANTED_PLAN = {"selections": {
    "unit": {"shards": [{"id": "unit-01", "modules": ["tests/unit/test_a.py"]}]},
    "component": {"shards": [
        {"id": "component-01", "modules": ["tests/component/cli/test_a.py",
                                           "tests/component/hub/test_b.py"]},
        {"id": "component-02", "modules": ["tests/component/cli/test_c.py",
                                           "tests/component/spend/test_old.py"]}]}}}


def test_a_module_on_disk_the_plan_lacks_runs_as_unplanned(tmp_path):
    _plant(tmp_path, "tests/unit/test_a.py", "tests/component/cli/test_a.py",
           "tests/component/cli/test_c.py", "tests/component/cli/test_new.py",
           "tests/component/cli/helper.py")
    chosen = vt.select(PLANTED_PLAN, ["src/ralphd/cli/main.py"], TABLE, tmp_path)
    assert chosen["unit"] == ["tests/unit/test_a.py"]
    assert chosen["component"] == {"component-01": ["tests/component/cli/test_a.py"],
                                   "component-02": ["tests/component/cli/test_c.py"],
                                   "unplanned": ["tests/component/cli/test_new.py"]}


def test_a_new_unit_module_the_plan_lacks_runs_beside_a_new_component_module(tmp_path):
    _plant(tmp_path, "tests/unit/test_a.py", "tests/unit/test_new_leaf.py",
           "tests/unit/sub/test_nested_leaf.py", "tests/unit/conftest.py",
           "tests/component/spend/test_old.py", "tests/component/spend/test_new_leaf.py")
    chosen = vt.select(PLANTED_PLAN, ["tests/unit/test_new_leaf.py",
                                      "tests/component/spend/test_new_leaf.py"], TABLE, tmp_path)
    assert chosen["unit"] == ["tests/unit/sub/test_nested_leaf.py", "tests/unit/test_a.py",
                              "tests/unit/test_new_leaf.py"]
    assert chosen["component"] == {"component-02": ["tests/component/spend/test_old.py"],
                                   "unplanned": ["tests/component/spend/test_new_leaf.py"]}
    args = vt.pytest_args(chosen, 8)
    assert "tests/unit/test_new_leaf.py" in args and "tests/component/spend/test_new_leaf.py" in args


def test_a_plan_module_moved_or_removed_on_disk_is_never_handed_to_pytest(tmp_path):
    _plant(tmp_path, "tests/component/spend/sub/test_old.py", "tests/component/cli/test_a.py")
    paths = ["tests/component/spend/test_old.py", "tests/component/spend/sub/test_old.py",
             "src/ralphd/cli/main.py", "tests/unit/test_a.py"]
    chosen = vt.select(PLANTED_PLAN, paths, TABLE, tmp_path)
    assert chosen["unit"] == []
    assert chosen["component"] == {"component-01": ["tests/component/cli/test_a.py"],
                                   "unplanned": ["tests/component/spend/sub/test_old.py"]}
    modules = [a for a in vt.pytest_args(chosen, 8) if a.startswith("tests/")]
    assert modules and all((tmp_path / m).is_file() for m in modules)


def test_the_real_selection_names_only_modules_on_disk_and_every_unit_module():
    chosen = vt.select(PLAN, ["tests/conftest.py"], TABLE)
    modules = [a for a in vt.pytest_args(chosen, 8) if a.startswith("tests/")]
    assert modules and all((REPO / m).is_file() for m in modules)
    assert set(chosen["unit"]) == {
        m for m in tier_layers.list_test_modules(REPO) if tier_layers.layer_of(m) == "unit"}


def test_the_pytest_command_is_the_gates_parallel_recipe_within_the_worker_cap():
    chosen = {"unit": ["tests/unit/test_a.py"],
              "component": {"component-01": ["tests/component/cli/test_a.py"]}}
    args = vt.pytest_args(chosen, 8)
    assert args[:6] == ["-q", "-n", "8", "--dist", "loadfile", "--max-worker-restart=2"]
    assert "--timeout=120" in args
    assert args[-2:] == ["tests/unit/test_a.py", "tests/component/cli/test_a.py"]
    assert vt.MAX_WORKERS == 8


# --- the command line over a planted history ------------------------------------------------------------

def _git(cwd: Path, *args: str) -> None:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=env,
                   check=True)


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([os.sys.executable, str(REPO / "ci" / "verify_task.py"), *args],
                          capture_output=True, text=True)


def test_list_prints_the_selection_for_a_planted_branch_diff(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("x\n")
    _plant(repo, "tests/unit/test_a.py", "tests/component/hub/test_b.py",
           "tests/component/cli/test_a.py")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "switch", "-q", "-c", "work")
    (repo / "src" / "ralphd" / "cli" / "web").mkdir(parents=True)
    (repo / "src" / "ralphd" / "cli" / "web" / "app.js").write_text("x\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "work")
    done = _run("--root", str(repo), "--base", "main", "--list")
    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    assert lines[0] == "areas touched: hub"
    assert lines[1] == "unit: 1 modules"
    assert all("(hub)" in line for line in lines[2:]) and len(lines) > 2
    assert lines[2:] == ["unplanned (hub): 1 modules"]


def test_list_over_a_paths_file_runs_nothing_and_a_bad_worker_count_is_refused(tmp_path):
    listing = tmp_path / "paths.txt"
    listing.write_text("src/ralphd/engine/pricing.py\n")
    done = _run("--paths-file", str(listing), "--list")
    assert done.returncode == 0 and done.stdout.splitlines()[0] == "areas touched: spend"
    assert _run("--paths-file", str(listing), "--workers", "9", "--list").returncode == 2
    assert _run("--root", str(tmp_path), "--base", "nope", "--list").returncode == 2


def test_the_wrapper_script_hands_its_arguments_to_the_recipe(tmp_path):
    listing = tmp_path / "paths.txt"
    listing.write_text("src/ralphd/cli/main.py\n")
    done = subprocess.run([str(REPO / "ci" / "verify-task"), "--paths-file", str(listing), "--list"],
                          capture_output=True, text=True,
                          env={**os.environ, "PYTHON": os.sys.executable})
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines()[0] == "areas touched: cli"


# --- a module split across shards (C.2 rollout, stage 1) -------------------------------------------

SPLIT_MODULE = "tests/component/cli/test_big.py"
SPLIT_PLAN = {"selections": {
    "unit": {"shards": [{"id": "unit-01", "modules": ["tests/unit/test_a.py"]}]},
    "component": {
        "module_seconds": {SPLIT_MODULE: 300.0, "tests/component/cli/test_a.py": 10.0},
        "node_seconds": {f"{SPLIT_MODULE}::test_one": 150.0, f"{SPLIT_MODULE}::test_two[x-1]": 150.0},
        "shards": [
            {"id": "component-01", "modules": [], "nodes": [f"{SPLIT_MODULE}::test_one"]},
            {"id": "component-02", "modules": ["tests/component/cli/test_a.py"],
             "nodes": [f"{SPLIT_MODULE}::test_two[x-1]"]}]}}}


def test_a_module_split_across_two_shards_is_selected_once_and_is_not_unplanned(tmp_path):
    _plant(tmp_path, "tests/unit/test_a.py", SPLIT_MODULE, "tests/component/cli/test_a.py")
    chosen = vt.select(SPLIT_PLAN, ["src/ralphd/cli/main.py"], TABLE, tmp_path)
    assert "unplanned" not in chosen["component"]
    assert chosen["component"] == {"component-01": [SPLIT_MODULE],
                                   "component-02": ["tests/component/cli/test_a.py"]}
    listed = [m for group in chosen["component"].values() for m in group]
    assert len(listed) == len(set(listed))
    assert [a for a in vt.pytest_args(chosen, 8) if a == SPLIT_MODULE] == [SPLIT_MODULE]


def test_a_module_listed_in_two_shards_reaches_pytest_once(tmp_path):
    chosen = {"areas": ["cli"], "unit": [], "component": {"component-01": [SPLIT_MODULE],
                                                          "component-02": [SPLIT_MODULE]}}
    assert vt.pytest_args(chosen, 8).count(SPLIT_MODULE) == 1


def test_an_old_whole_module_plan_selects_as_before(tmp_path):
    _plant(tmp_path, "tests/unit/test_a.py", "tests/component/cli/test_a.py",
           "tests/component/cli/test_c.py")
    chosen = vt.select(PLANTED_PLAN, ["src/ralphd/cli/main.py"], TABLE, tmp_path)
    assert chosen["component"] == {"component-01": ["tests/component/cli/test_a.py"],
                                   "component-02": ["tests/component/cli/test_c.py"]}
