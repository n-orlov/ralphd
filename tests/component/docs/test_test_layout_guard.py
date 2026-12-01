"""The layout guard (PRD A.1): every test module lives under exactly one of
tests/unit/, tests/component/<area>/ or tests/e2e/, and a layer marker never
contradicts its directory.

The flat modules that have not moved yet are exempt only through the checked-in,
shrink-only tests/data/layers/flat-modules-allowlist.txt: it may name a module of
the launch sha that the rename map has not moved, and nothing else. The guard is proven on
planted trees (a stray module, an unknown area, a contradicting marker, a stale
allowlist entry) and the layers' directory-derived markers are proven through a
child pytest that reuses the REAL collection hook from tests/conftest.py.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest

from tests import tier_layers
from tests.tier_layers import AREAS, LAYER_MARKERS, layout_problems

pytest_plugins = ["pytester"]

REPO = Path(__file__).resolve().parents[3]



def _plant(root: Path, files: dict[str, str]) -> Path:
    for rel, source in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    return root


def _plant_launch(root: Path, modules: list[str], rename_map: dict[str, str] | None = None) -> None:
    """Give a planted tree its own frozen launch: a fast reference list naming
    one node of each of `modules`, and a rename map."""
    data = root / tier_layers.DATA_DIR
    data.mkdir(parents=True, exist_ok=True)
    (data / "reference-fast.txt").write_text("".join(f"{m}::test_x\n" for m in modules))
    (data / tier_layers.RENAME_MAP_FILE).write_text(json.dumps(rename_map or {}))


# --- the real tree ---------------------------------------------------------

def test_the_repository_tree_obeys_the_layout_rule():
    assert layout_problems(REPO) == []


def test_the_layer_directories_exist():
    for rel in ("tests/unit", "tests/e2e", *(f"tests/component/{a}" for a in AREAS)):
        assert (REPO / rel).is_dir(), f"{rel}/ is missing"
    assert len(AREAS) == 9
    assert sorted(AREAS) == sorted(
        ["engine", "judges", "spend", "cli", "hub", "container", "distributed", "docs", "install"])


def test_the_flat_allowlist_is_sorted_unique_and_names_launch_modules_only():
    entries = tier_layers.flat_allowlist(REPO)
    assert entries == sorted(set(entries)), "the allowlist is sorted and has no duplicates"
    launch = tier_layers.launch_flat_modules(REPO)
    rename_map = tier_layers.load_rename_map(REPO)
    for entry in entries:
        assert entry in launch, f"{entry} was not a test module at the launch sha: the list only shrinks"
        assert tier_layers.map_id(entry, rename_map) == entry, f"{entry} has moved: remove the entry"
        assert tier_layers.layer_of(entry) is None, f"{entry} is in a layer directory already"
        assert (REPO / entry).is_file(), f"{entry} is gone: remove the entry"


def test_the_launch_modules_outside_the_reference_lists_are_frozen():
    # The one launch module no reference list names (its node runs in the
    # nightly lane only). Frozen like the lists: adding a path here would let a
    # new flat module into the allowlist.
    assert tier_layers.LAUNCH_MODULES_OUTSIDE_THE_LISTS == ("tests/test_host_like_dev_layout_script.py",)
    named = {i.split("::", 1)[0] for ids in tier_layers.reference_ids(REPO).values() for i in ids}
    assert not set(tier_layers.LAUNCH_MODULES_OUTSIDE_THE_LISTS) & named


def test_the_three_layer_markers_are_registered():
    cfg = tomllib.loads((REPO / "pyproject.toml").read_text())
    registered = {m.split(":", 1)[0].strip() for m in cfg["tool"]["pytest"]["ini_options"]["markers"]}
    assert set(LAYER_MARKERS) <= registered


def test_this_module_is_a_component_test_by_directory_alone(request):
    assert request.node.get_closest_marker("component") is not None
    assert request.node.get_closest_marker("unit") is None
    assert request.node.get_closest_marker("e2e") is None


# --- planted trees ---------------------------------------------------------

def test_a_stray_module_in_a_temp_tree_is_named_by_the_guard(tmp_path):
    _plant(tmp_path, {
        "tests/test_stray.py": "def test_x(): pass\n",
        "tests/flows/test_stray_flow.py": "def test_y(): pass\n",
        "tests/component/engine/test_fine.py": "def test_z(): pass\n",
        "tests/unit/test_fine.py": "def test_z(): pass\n",
        "tests/e2e/test_fine.py": "def test_z(): pass\n",
    })
    problems = layout_problems(tmp_path, allowlist=[])
    assert [p.split(":")[0] for p in problems] == [
        "tests/flows/test_stray_flow.py", "tests/test_stray.py"]
    assert all("outside tests/unit/, tests/component/<area>/ and tests/e2e/" in p for p in problems)


def test_a_flat_module_is_exempt_only_through_the_allowlist(tmp_path):
    _plant(tmp_path, {"tests/test_old.py": "def test_x(): pass\n"})
    _plant_launch(tmp_path, ["tests/test_old.py"])
    assert layout_problems(tmp_path, allowlist=["tests/test_old.py"]) == []
    assert layout_problems(tmp_path, allowlist=[]) != []


def test_an_allowlist_entry_for_a_module_that_moved_is_stale(tmp_path):
    _plant(tmp_path, {"tests/component/hub/test_moved.py": "def test_x(): pass\n"})
    _plant_launch(tmp_path, ["tests/test_moved.py"],
                  {"tests/test_moved.py": "tests/component/hub/test_moved.py"})
    problems = layout_problems(tmp_path, allowlist=["tests/test_moved.py"])
    assert [p.split(":")[0] for p in problems] == ["tests/test_moved.py", "tests/test_moved.py"]
    assert "not a flat test module any more" in problems[0] and "only shrinks" in problems[0]
    assert "the rename map moved it to tests/component/hub/test_moved.py" in problems[1]


def test_a_new_flat_module_swapped_into_the_allowlist_for_a_moved_one_is_named(tmp_path):
    """The allowlist shrinks by membership, not by length: moving one launch
    module out and listing a new flat module in its place keeps the length and
    still fails, naming the new module."""
    launch = ["tests/flows/test_old_flow.py", "tests/test_kept.py"]
    _plant_launch(tmp_path, launch)
    _plant(tmp_path, {
        "tests/unit/test_old_flow.py": "def test_x(): pass\n",
        "tests/test_kept.py": "def test_x(): pass\n",
        "tests/test_new_flat_module.py": "def test_x(): pass\n",
    })
    swapped = ["tests/test_kept.py", "tests/test_new_flat_module.py"]
    assert len(swapped) == len(launch)
    problems = layout_problems(tmp_path, allowlist=swapped)
    assert len(problems) == 1, problems
    assert problems[0].startswith("tests/test_new_flat_module.py:")
    assert "not a test module of the launch sha" in problems[0]


def test_a_new_flat_module_recreated_at_a_moved_path_stays_refused(tmp_path):
    """A launch path the rename map has moved cannot be re-listed, even when a
    new flat file is put back at that path."""
    _plant_launch(tmp_path, ["tests/flows/test_old_flow.py"], {"tests/flows/": "tests/e2e/flows/"})
    _plant(tmp_path, {
        "tests/e2e/flows/test_old_flow.py": "def test_x(): pass\n",
        "tests/flows/test_old_flow.py": "def test_x(): pass\n",
    })
    problems = layout_problems(tmp_path, allowlist=["tests/flows/test_old_flow.py"])
    assert len(problems) == 1, problems
    assert "the rename map moved it to tests/e2e/flows/test_old_flow.py" in problems[0]


def test_a_component_module_outside_the_nine_areas_is_named(tmp_path):
    _plant(tmp_path, {
        "tests/component/bogus/test_a.py": "def test_x(): pass\n",
        "tests/component/test_b.py": "def test_x(): pass\n",
    })
    problems = layout_problems(tmp_path, allowlist=[])
    names = sorted(p.split(":")[0] for p in problems)
    assert names == ["tests/component/bogus/test_a.py", "tests/component/test_b.py"]


@pytest.mark.parametrize("directory, wrong", [
    ("tests/unit", "e2e"), ("tests/unit", "component"),
    ("tests/component/spend", "unit"), ("tests/e2e", "component"),
])
def test_a_layer_marker_that_contradicts_its_directory_is_named(tmp_path, directory, wrong):
    sources = {
        "decorator": f"import pytest\n\n@pytest.mark.{wrong}\ndef test_x(): pass\n",
        "pytestmark": f"import pytest\n\npytestmark = pytest.mark.{wrong}\n\ndef test_x(): pass\n",
        "parametrize": (
            "import pytest\n\n@pytest.mark.parametrize('v', "
            f"[pytest.param(1, marks=pytest.mark.{wrong})])\ndef test_x(v): pass\n"),
    }
    for style, source in sources.items():
        root = tmp_path / style
        _plant(root, {f"{directory}/test_marked.py": source})
        problems = layout_problems(root, allowlist=[])
        assert len(problems) == 1, (style, problems)
        assert problems[0].startswith(f"{directory}/test_marked.py:")
        assert f"applies the {wrong} marker" in problems[0]


def test_a_layer_marker_that_agrees_with_its_directory_passes(tmp_path):
    _plant(tmp_path, {"tests/e2e/test_ok.py": "import pytest\n\n@pytest.mark.e2e\ndef test_x(): pass\n"})
    assert layout_problems(tmp_path, allowlist=[]) == []


# --- markers from the directory alone -------------------------------------

def test_collection_applies_the_layer_marker_from_the_directory_alone(pytester):
    pytester.makeini(
        "[pytest]\nmarkers =\n    unit: layer\n    component: layer\n    e2e: layer\n"
        "    smoke: tier\n    fast: tier\n    docker: tier\n    browser: tier\n"
        "    flaky_infra: host-only flake\n")
    pytester.makeconftest(
        "import sys\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        "from tests.conftest import pytest_collection_modifyitems  # noqa: F401\n")
    body = "def test_node():\n    assert True\n"
    for rel in ("tests/unit/test_u.py", "tests/component/engine/test_c.py",
                "tests/component/hub/test_h.py", "tests/e2e/test_e.py", "tests/test_flat.py"):
        _plant(pytester.path, {rel: body})
    base = ["-p", "no:cacheprovider", "-p", "no:xdist"]

    def run(expr: str) -> int:
        result = pytester.runpytest_inprocess(*base, "-m", expr, "tests")
        outcomes = result.parseoutcomes()
        return outcomes.get("passed", 0)

    assert run("unit") == 1
    assert run("component") == 2
    assert run("e2e") == 1
    assert run("not unit and not component and not e2e") == 1
    assert run("unit or component or e2e") == 4
