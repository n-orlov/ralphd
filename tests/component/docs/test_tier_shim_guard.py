"""The shim guard (PRD A.6, Decision 4): `-m smoke`, `-m fast`, `-m docker` and
`-m browser` select after the move the same node set they selected before it.

The reference is four checked-in node-id lists, generated before any module
moved (tests/data/layers/reference-<marker>.txt), and a fifth, the pre-move nodes
in none of the four (tests/data/layers/reference-nightly.txt, the nodes only the
nightly lane ran), which keep their non-membership in all four selections. A moved module's ids are
mapped through the checked-in rename map (tests/data/layers/rename-map.json),
keyed by node-id prefix, so a module split across layers maps too. The shim in
tests/conftest.py reads `smoke`/`fast` membership from the same lists and map.

The real guard collects this repository in a child session. The planted
mismatches below run the very same guard body (`assert_shim_holds`) over temp
trees, through pytester, and see it fail and name the node.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from tests import tier_layers
from tests.tier_layers import map_id, reference_ids


pytest_plugins = ["pytester"]

REPO = Path(__file__).resolve().parents[3]

# The size of each reference list at the launch sha. The lists are frozen: a
# changed length is an edited reference, never a legitimate update.
REFERENCE_SIZES = {"smoke": 7697, "fast": 9520, "docker": 45, "browser": 98}
# Their SHA-256, so an id swapped for another (same length) is caught too. The
# allowlist of the layout guard derives its launch membership from these lists.
REFERENCE_DIGESTS = {
    "smoke": "51bcdaa5b8e78c9b9d1077661937e1a6eaf59e0769b999f716caf20bdd307da4",
    "fast": "57eb52ddfabf58757b66361194828c77df65d34cc68c9bb4af58618cd8f602f2",
    "docker": "e66c72d78a30f415e51b6483cc81f3fd6d3762c6a6512308e5c9f414e052ab14",
    "browser": "436e9360d3f0dee9085c33061220be1f65971dfd0d7d278a8818f5aa779b3e43",
}
# The nightly-only list: the 31 launch nodes in none of the four lists, less the 4 dev-layout nodes
# the move retired (their checks are L2 install-variant nodes now).
NIGHTLY_ONLY_SIZE = 27
NIGHTLY_ONLY_DIGEST = "e75bddd8c340623a8e6d52e02bfc3692cc4517a88fb617a4331c044d23dfb64a"


# --- the real tree ---------------------------------------------------------

def test_the_shim_selects_the_reference_node_sets():
    tier_layers.assert_shim_holds(REPO)


def test_the_reference_lists_are_the_frozen_launch_lists():
    lists = reference_ids(REPO)
    assert {m: len(ids) for m, ids in lists.items()} == REFERENCE_SIZES
    data = REPO / tier_layers.DATA_DIR
    assert {
        m: hashlib.sha256((data / f"reference-{m}.txt").read_bytes()).hexdigest()
        for m in tier_layers.REFERENCE_MARKERS
    } == REFERENCE_DIGESTS
    for marker, ids in lists.items():
        assert ids == sorted(set(ids)), f"{marker}: sorted, no duplicates"
        assert all(i.startswith("tests/") and "::" in i for i in ids), marker
    assert set(lists["smoke"]) <= set(lists["fast"])
    assert not set(lists["docker"]) & set(lists["fast"])
    assert not set(lists["browser"]) & set(lists["fast"])
    assert not set(lists["browser"]) & set(lists["docker"])


def test_the_nightly_only_list_is_the_frozen_launch_list():
    ids = tier_layers.nightly_only_ids(REPO)
    assert len(ids) == NIGHTLY_ONLY_SIZE
    path = REPO / tier_layers.DATA_DIR / tier_layers.NIGHTLY_ONLY_FILE
    assert hashlib.sha256(path.read_bytes()).hexdigest() == NIGHTLY_ONLY_DIGEST
    assert ids == sorted(set(ids))
    assert all(i.startswith("tests/") and "::" in i for i in ids)
    listed = {i for marked in reference_ids(REPO).values() for i in marked}
    assert not set(ids) & listed


def test_the_nightly_only_nodes_stay_out_of_every_legacy_selection():
    """The dev-layout mechanics nodes were nightly-only before the move (the lane that ran them,
    not a marker, kept them out of `fast`), and three `nightly`-marked nodes of other modules
    were too. None of the 27 is in `smoke`, `fast`, `docker` or `browser` now, whatever its
    module is called and whatever its source carries."""
    rename_map = tier_layers.load_rename_map(REPO)
    observed = tier_layers.collect_membership(REPO)
    mapped = [map_id(i, rename_map) for i in tier_layers.nightly_only_ids(REPO)]
    mechanics = "tests/component/docs/test_host_like_dev_layout_mechanics.py::"
    assert sum(i.startswith(mechanics) for i in mapped) == 23
    for node in mapped:
        assert node in observed, node
        assert not set(observed[node]) & set(tier_layers.REFERENCE_MARKERS), (node, observed[node])
        assert "component" in observed[node], node


def test_the_rename_map_targets_the_layer_directories_only():
    rename_map = tier_layers.load_rename_map(REPO)
    for old, new in rename_map.items():
        probe = new + "x.py" if new.endswith("/") else new
        assert tier_layers.layer_of(probe) is not None, f"{old} -> {new}"


# --- the rename map, keyed by node-id prefix -------------------------------

RENAMES = {
    "tests/test_whole.py": "tests/component/engine/test_whole.py",
    "tests/test_split.py": "tests/component/hub/test_split.py",
    "tests/test_split.py::test_docker_half": "tests/e2e/test_split_docker.py::test_docker_half",
    "tests/test_split.py::TestKlass": "tests/component/hub/test_split_klass.py::TestKlass",
    "tests/flows/": "tests/e2e/flows/",
}


@pytest.mark.parametrize("old, new", [
    ("tests/test_whole.py::test_a", "tests/component/engine/test_whole.py::test_a"),
    ("tests/test_whole.py::test_a[p1-x::y]", "tests/component/engine/test_whole.py::test_a[p1-x::y]"),
    ("tests/test_whole.py::Cls::test_a", "tests/component/engine/test_whole.py::Cls::test_a"),
    ("tests/test_split.py::test_other", "tests/component/hub/test_split.py::test_other"),
    ("tests/test_split.py::test_docker_half", "tests/e2e/test_split_docker.py::test_docker_half"),
    ("tests/test_split.py::test_docker_half[a]", "tests/e2e/test_split_docker.py::test_docker_half[a]"),
    ("tests/test_split.py::TestKlass::test_m[1]", "tests/component/hub/test_split_klass.py::TestKlass::test_m[1]"),
    ("tests/flows/test_x.py::test_f", "tests/e2e/flows/test_x.py::test_f"),
    ("tests/test_untouched.py::test_a", "tests/test_untouched.py::test_a"),
    ("tests/test_whole.pyc::test_a", "tests/test_whole.pyc::test_a"),
])
def test_the_longest_prefix_in_the_rename_map_wins(old, new):
    assert map_id(old, RENAMES) == new


def test_an_empty_rename_map_is_the_identity():
    assert map_id("tests/test_a.py::test_x[1]", {}) == "tests/test_a.py::test_x[1]"


# --- planted mismatches, run through pytester ------------------------------

_INI = (
    "[pytest]\nmarkers =\n    unit: layer\n    component: layer\n    e2e: layer\n"
    "    smoke: tier\n    fast: tier\n    docker: tier\n    browser: tier\n"
    "    nightly: nightly lane\n")

_CONFTEST = (
    "import sys\n"
    f"sys.path.insert(0, {str(REPO)!r})\n"
    "from tests.conftest import pytest_collection_modifyitems  # noqa: F401\n")

_GUARD = (
    "import sys\n"
    "from pathlib import Path\n"
    f"sys.path.insert(0, {str(REPO)!r})\n"
    "from tests.tier_layers import assert_shim_holds\n\n"
    "def test_the_shim_guard():\n"
    "    assert_shim_holds(Path(__file__).parent)\n")

_PASS = "def test_node():\n    pass\n"


def _planted_tree(pytester, *, modules: dict[str, str], rename_map: dict[str, str],
                  reference: dict[str, list[str]]) -> None:
    pytester.makeini(_INI)
    pytester.makeconftest(_CONFTEST)
    pytester.makepyfile(test_guard=_GUARD)
    data = pytester.path / "tests" / "data" / "layers"
    data.mkdir(parents=True)
    (data / "rename-map.json").write_text(json.dumps(rename_map))
    for marker in tier_layers.REFERENCE_MARKERS:
        (data / f"reference-{marker}.txt").write_text(
            "".join(f"{i}\n" for i in reference.get(marker, [])))
    (data / tier_layers.NIGHTLY_ONLY_FILE).write_text(
        "".join(f"{i}\n" for i in reference.get("nightly", [])))
    for rel, source in modules.items():
        path = pytester.path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)


_MODULES = {
    "tests/test_a.py": "def test_one():\n    pass\n",
    "tests/component/engine/test_split.py": "def test_in_proc():\n    pass\n",
    "tests/e2e/test_split_proc.py": "def test_proc():\n    pass\n",
    "tests/test_d.py": "import pytest\n\n@pytest.mark.docker\ndef test_dk():\n    pass\n",
}
_RENAMES = {
    "tests/test_split.py": "tests/component/engine/test_split.py",
    "tests/test_split.py::test_proc": "tests/e2e/test_split_proc.py::test_proc",
}
_REFERENCE = {
    "smoke": ["tests/test_a.py::test_one", "tests/test_split.py::test_in_proc"],
    "fast": ["tests/test_a.py::test_one", "tests/test_split.py::test_in_proc",
             "tests/test_split.py::test_proc"],
    "docker": ["tests/test_d.py::test_dk"],
}


def _run_guard(pytester):
    return pytester.runpytest_inprocess("-p", "no:cacheprovider", "-p", "no:xdist", "-q", "test_guard.py")


def test_a_planted_tree_that_keeps_its_reference_passes_the_guard(pytester):
    """The control: a module split across layers, mapped by prefix, still passes."""
    _planted_tree(pytester, modules=_MODULES, rename_map=_RENAMES, reference=_REFERENCE)
    _run_guard(pytester).assert_outcomes(passed=1)


def test_a_reference_node_missing_from_the_collection_is_named(pytester):
    modules = {k: v for k, v in _MODULES.items() if k != "tests/test_a.py"}
    _planted_tree(pytester, modules=modules, rename_map=_RENAMES, reference=_REFERENCE)
    result = _run_guard(pytester)
    result.assert_outcomes(failed=1)
    text = result.stdout.str()
    assert "reference smoke node tests/test_a.py::test_one is not collected" in text
    assert "reference fast node tests/test_a.py::test_one is not collected" in text


def test_a_reference_node_through_a_wrong_rename_is_missing(pytester):
    renames = dict(_RENAMES, **{"tests/test_split.py::test_proc": "tests/e2e/test_nowhere.py::test_proc"})
    _planted_tree(pytester, modules=_MODULES, rename_map=renames, reference=_REFERENCE)
    result = _run_guard(pytester)
    result.assert_outcomes(failed=1)
    assert ("reference fast node tests/test_split.py::test_proc (now tests/e2e/test_nowhere.py::test_proc) "
            "is not collected") in result.stdout.str()


# A later collection hook that drops `smoke`/`fast` from one node: anything that
# runs after the shim and takes a reference node out of its set (a plugin, a
# conftest hook, a marker rewrite) looks like this to the guard. It is a plain
# hookimpl on a plugin object registered beside the imported shim, so it runs
# after the `tryfirst` shim and before the `trylast` dump the guard reads.
_STRIP_HOOK = (
    "class _Later:\n"
        "    def pytest_collection_modifyitems(self, items):\n"
    "        for item in items:\n"
    "            if item.nodeid == 'tests/test_a.py::test_one':\n"
    "                item.own_markers[:] = [m for m in item.own_markers if m.name not in ('smoke', 'fast')]\n\n"
    "def pytest_configure(config):\n"
    "    config.pluginmanager.register(_Later(), 'planted-later-hook')\n")


def test_a_node_reclassified_out_of_smoke_is_named(pytester):
    _planted_tree(pytester, modules=_MODULES, rename_map=_RENAMES, reference=_REFERENCE)
    (pytester.path / "conftest.py").write_text(_CONFTEST + "import pytest\n\n" + _STRIP_HOOK)
    result = _run_guard(pytester)
    result.assert_outcomes(failed=1)
    text = result.stdout.str()
    assert "reference smoke node tests/test_a.py::test_one is collected without the smoke marker" in text
    assert "reference fast node tests/test_a.py::test_one is collected without the fast marker" in text


def test_a_reference_node_that_gains_docker_is_named_and_keeps_its_tier(pytester):
    """The lists, not the source, give a reference node its tier: a `docker`
    marker added later leaves it in `smoke`/`fast`, and the guard names the
    marker as a reclassification into another set."""
    modules = dict(_MODULES, **{
        "tests/test_a.py": "import pytest\n\n@pytest.mark.docker\ndef test_one():\n    pass\n"})
    _planted_tree(pytester, modules=modules, rename_map=_RENAMES, reference=_REFERENCE)
    result = _run_guard(pytester)
    result.assert_outcomes(failed=1)
    text = result.stdout.str()
    assert "node tests/test_a.py::test_one carries docker but the reference does not put it there" in text
    assert "collected without the smoke marker" not in text
    assert "collected without the fast marker" not in text


def _selected(pytester, expr: str) -> set[str]:
    result = pytester.runpytest_inprocess(
        "-p", "no:cacheprovider", "-p", "no:xdist", "-q", "--collect-only", "-m", expr, "tests")
    return {ln for ln in result.stdout.lines if "::" in ln}


def test_a_reference_node_marked_nightly_keeps_its_smoke_and_fast_membership(pytester):
    """`nightly` takes a NEW node out of the tiers, never a reference node: the
    shim reads the lists before it looks at lane markers."""
    modules = dict(_MODULES, **{
        "tests/test_a.py": "import pytest\n\n@pytest.mark.nightly\ndef test_one():\n    pass\n",
        "tests/test_new.py": "import pytest\n\n@pytest.mark.nightly\ndef test_fresh():\n    pass\n",
    })
    _planted_tree(pytester, modules=modules, rename_map=_RENAMES, reference=_REFERENCE)
    assert "tests/test_a.py::test_one" in _selected(pytester, "smoke")
    assert "tests/test_a.py::test_one" in _selected(pytester, "fast")
    assert "tests/test_new.py::test_fresh" not in _selected(pytester, "fast")
    _run_guard(pytester).assert_outcomes(passed=1)


def test_a_docker_node_that_lost_its_marker_is_named(pytester):
    modules = dict(_MODULES, **{"tests/test_d.py": "def test_dk():\n    pass\n"})
    _planted_tree(pytester, modules=modules, rename_map=_RENAMES, reference=_REFERENCE)
    result = _run_guard(pytester)
    result.assert_outcomes(failed=1)
    text = result.stdout.str()
    assert "reference docker node tests/test_d.py::test_dk is collected without the docker marker" in text


def test_a_rename_target_outside_the_layers_is_named(pytester):
    renames = dict(_RENAMES, **{"tests/test_a.py": "tests/misc/test_a.py"})
    modules = dict(_MODULES)
    modules["tests/misc/test_a.py"] = modules.pop("tests/test_a.py")
    _planted_tree(pytester, modules=modules, rename_map=renames, reference=_REFERENCE)
    result = _run_guard(pytester)
    result.assert_outcomes(failed=1)
    assert "the target is outside the layer directories" in result.stdout.str()


def test_a_source_smoke_marker_does_not_move_a_fast_only_reference_node_into_smoke(pytester):
    """The lists, not the source, give a reference node its tier in both
    directions: a `smoke` marker set by a decorator, a module `pytestmark`, a
    class `pytestmark` or a parametrize `marks=` on a node the reference keeps
    out of `smoke` is dropped by the shim, so `-m smoke` still deselects it and
    the guard passes. A new node beside it keeps the module's own marker."""
    fast_only = {
        "tests/test_dec.py": "import pytest\n\n@pytest.mark.smoke\ndef test_dec():\n    pass\n",
        "tests/test_mod.py": ("import pytest\n\npytestmark = [pytest.mark.smoke, pytest.mark.fast]\n\n"
                              "def test_mod():\n    pass\n\n"
                              "def test_mod_new():\n    pass\n"),
        "tests/test_cls.py": ("import pytest\n\nclass TestK:\n    pytestmark = pytest.mark.smoke\n\n"
                              "    def test_cls(self):\n        pass\n"),
        "tests/test_par.py": ("import pytest\n\n"
                              "@pytest.mark.parametrize('x', [pytest.param(1, marks=pytest.mark.smoke)])\n"
                              "def test_par(x):\n    pass\n"),
    }
    reference = {k: list(v) for k, v in _REFERENCE.items()}
    reference["fast"] += ["tests/test_dec.py::test_dec", "tests/test_mod.py::test_mod",
                          "tests/test_cls.py::TestK::test_cls", "tests/test_par.py::test_par[1]"]
    _planted_tree(pytester, modules=dict(_MODULES, **fast_only), rename_map=_RENAMES, reference=reference)
    smoke = _selected(pytester, "smoke")
    for node in ("tests/test_dec.py::test_dec", "tests/test_mod.py::test_mod",
                 "tests/test_cls.py::TestK::test_cls", "tests/test_par.py::test_par[1]"):
        assert node not in smoke
        assert node in _selected(pytester, "fast")
    assert "tests/test_mod.py::test_mod_new" in smoke
    assert "tests/test_a.py::test_one" in smoke
    _run_guard(pytester).assert_outcomes(passed=1)


# A later collection hook that adds `smoke` to a fast-only reference node: the
# shim cannot see what runs after it, so the guard names the node instead.
_ADD_HOOK = (
    "class _Later:\n"
        "    def pytest_collection_modifyitems(self, items):\n"
    "        for item in items:\n"
    "            if item.nodeid == 'tests/e2e/test_split_proc.py::test_proc':\n"
    "                item.add_marker(pytest.mark.smoke)\n\n"
    "def pytest_configure(config):\n"
    "    config.pluginmanager.register(_Later(), 'planted-later-hook')\n")


def test_a_node_reclassified_into_smoke_after_the_shim_is_named(pytester):
    _planted_tree(pytester, modules=_MODULES, rename_map=_RENAMES, reference=_REFERENCE)
    (pytester.path / "conftest.py").write_text(_CONFTEST + "import pytest\n\n" + _ADD_HOOK)
    result = _run_guard(pytester)
    result.assert_outcomes(failed=1)
    assert "carries smoke but the reference does not put it there" in result.stdout.str()


# --- the nightly-only reference: pre-move nodes in none of the four lists ---

# `tests/test_old_nightly.py` was nightly-only before the move (a lane ran it, no marker said so)
# and now sits below e2e with no marker at all, the way the dev-layout mechanics module does.
_NIGHTLY_MODULES_PLANTED = dict(_MODULES, **{
    "tests/component/engine/test_old_nightly.py": "def test_one():\n    pass\n\ndef test_two():\n    pass\n",
})
_NIGHTLY_RENAMES = dict(_RENAMES, **{
    "tests/test_old_nightly.py": "tests/component/engine/test_old_nightly.py"})
_NIGHTLY_REFERENCE = dict(_REFERENCE, nightly=[
    "tests/test_old_nightly.py::test_one", "tests/test_old_nightly.py::test_two"])
_OLD = "tests/component/engine/test_old_nightly.py::"


def _nightly_tree(pytester, **overrides) -> None:
    _planted_tree(pytester, modules=overrides.get("modules", _NIGHTLY_MODULES_PLANTED),
                  rename_map=_NIGHTLY_RENAMES, reference=overrides.get("reference", _NIGHTLY_REFERENCE))


def test_a_nightly_only_reference_node_without_a_marker_stays_out_of_fast_and_smoke(pytester):
    """The control, and the cure: a module that moved without any marker would derive `fast`,
    and the list keeps its two nodes out of both tiers while a new node beside it is `fast`."""
    modules = dict(_NIGHTLY_MODULES_PLANTED, **{
        "tests/component/engine/test_brand_new.py": "def test_fresh():\n    pass\n"})
    _nightly_tree(pytester, modules=modules)
    fast = _selected(pytester, "fast")
    assert _OLD + "test_one" not in fast and _OLD + "test_two" not in fast
    assert not {n for n in _selected(pytester, "smoke") if n.startswith(_OLD)}
    assert "tests/component/engine/test_brand_new.py::test_fresh" in fast
    assert not {n for n in _selected(pytester, "docker or browser") if n.startswith(_OLD)}
    _run_guard(pytester).assert_outcomes(passed=1)


def test_a_source_fast_marker_does_not_pull_a_nightly_only_node_into_the_tiers(pytester):
    """Decorator, module `pytestmark` and parametrize `marks=` are dropped for a nightly-only node."""
    modules = dict(_NIGHTLY_MODULES_PLANTED, **{
        "tests/component/engine/test_old_nightly.py": (
            "import pytest\n\npytestmark = pytest.mark.fast\n\n"
            "@pytest.mark.smoke\ndef test_one():\n    pass\n\n"
            "def test_two():\n    pass\n")})
    _nightly_tree(pytester, modules=modules)
    assert not {n for n in _selected(pytester, "fast or smoke") if n.startswith(_OLD)}
    _run_guard(pytester).assert_outcomes(passed=1)


@pytest.mark.parametrize("marker", ["docker", "browser"])
def test_a_nightly_only_node_that_gains_a_lane_marker_is_named(pytester, marker):
    modules = dict(_NIGHTLY_MODULES_PLANTED, **{
        "tests/component/engine/test_old_nightly.py": (
            f"import pytest\n\n@pytest.mark.{marker}\ndef test_one():\n    pass\n\n"
            "def test_two():\n    pass\n")})
    _nightly_tree(pytester, modules=modules)
    result = _run_guard(pytester)
    result.assert_outcomes(failed=1)
    text = result.stdout.str()
    assert f"node {_OLD}test_one carries {marker} but the reference puts it in none of the" in text
    assert "test_two carries" not in text


@pytest.mark.parametrize("marker", ["fast", "smoke"])
def test_a_nightly_only_node_that_gains_a_tier_marker_after_the_shim_is_named(pytester, marker):
    """A later hook (a plugin, a conftest) stamps the tier on a nightly-only node: the guard names it."""
    hook = _ADD_HOOK.replace("tests/e2e/test_split_proc.py::test_proc", _OLD + "test_two") \
                    .replace("pytest.mark.smoke", f"pytest.mark.{marker}")
    _nightly_tree(pytester)
    (pytester.path / "conftest.py").write_text(_CONFTEST + "import pytest\n\n" + hook)
    result = _run_guard(pytester)
    result.assert_outcomes(failed=1)
    text = result.stdout.str()
    assert f"node {_OLD}test_two carries {marker} but the reference puts it in none of the" in text
    assert "test_one carries" not in text


def test_a_nightly_only_reference_node_missing_from_the_collection_is_named(pytester):
    modules = {k: v for k, v in _NIGHTLY_MODULES_PLANTED.items()
               if k != "tests/component/engine/test_old_nightly.py"}
    _nightly_tree(pytester, modules=modules)
    result = _run_guard(pytester)
    result.assert_outcomes(failed=1)
    text = result.stdout.str()
    assert (f"reference nightly node tests/test_old_nightly.py::test_one (now {_OLD}test_one) "
            "is not collected") in text


def test_a_node_in_the_nightly_list_and_a_tier_list_is_named(pytester):
    reference = dict(_NIGHTLY_REFERENCE, nightly=_NIGHTLY_REFERENCE["nightly"] + ["tests/test_a.py::test_one"])
    _nightly_tree(pytester, reference=reference)
    result = _run_guard(pytester)
    result.assert_outcomes(failed=1)
    assert "reference nightly node tests/test_a.py::test_one is also in a smoke/fast/docker/browser list" \
        in result.stdout.str()


def test_a_pre_move_node_in_no_list_that_was_never_collected_again_stays_free(pytester):
    """A node the move retired is in no list at all, so a new node under the same id is free:
    only the nodes the nightly list names keep their non-membership."""
    _nightly_tree(pytester, modules=dict(_NIGHTLY_MODULES_PLANTED, **{
        "tests/component/engine/test_old_nightly.py": (
            "def test_one():\n    pass\n\ndef test_two():\n    pass\n\ndef test_three():\n    pass\n")}))
    assert _OLD + "test_three" in _selected(pytester, "fast")
    _run_guard(pytester).assert_outcomes(passed=1)


# --- no module below e2e states a bigger absolute timeout than the global one ------------------
# A test's pytest-timeout bound is pyproject's `timeout` (120 s), and at wait scale 1 it stays that:
# a node that is slow on a contended agent (a whole-tree `--collect-only` session through
# `collect_membership`, cached per process, or `_collect_dump` behind the layout and ambient-marker
# guards, or a scan of large fixtures) gets its extra time from `RALPHD_TEST_WAIT_SCALE`, which
# tests/conftest.py multiplies into every test's bound, never from an absolute `pytest.mark.timeout`
# above the global one. Such a mark widens the deadline of the default agent. The entry points of
# the collection sessions are read from tier_layers itself: every function that runs a
# `--collect-only` subprocess, and every function that calls one of those, so the problem line
# names the session a module reaches. This source check sees literal `pytest.mark.timeout(...)`
# spellings only. The authoritative check is tests/conftest.py's setup report hook, which reads the
# bound pytest-timeout resolved for each item (an alias, a computed attribute, `pytest.param(marks=)`).
# tests/component/docs/test_scaled_timeouts.py plants those spellings.


def collection_entry_points(source: str) -> set[str]:
    """The functions of a module (its source) that run a `--collect-only` subprocess, directly or
    through another function of the same module."""
    import ast
    tree = ast.parse(source)
    funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}

    def calls(fn):
        return {c.func.id for c in ast.walk(fn)
                if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}

    reaching = {name for name, fn in funcs.items()
                if any(isinstance(c, ast.Constant) and c.value == "--collect-only" for c in ast.walk(fn))
                and "subprocess" in ast.unparse(fn)}
    grown = True
    while grown:
        more = {name for name, fn in funcs.items() if name not in reaching and calls(fn) & reaching}
        reaching |= more
        grown = bool(more)
    return reaching


_COLLECTION_ENTRY_POINTS = frozenset(
    collection_entry_points((REPO / "tests" / "tier_layers.py").read_text(encoding="utf-8")))


def _timeout_of(node) -> float | None:
    """The seconds a `pytest.mark.timeout(...)` call states, `inf` when its first argument is not a
    plain number (a name, an attribute, a call: the guard cannot prove it is within the global
    bound), None when `node` is no such call."""
    import ast
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "timeout"
            and ast.unparse(node.func.value) in ("pytest.mark", "mark")):
        return None
    arg = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == "timeout"), None)
    if isinstance(arg, ast.Constant) and isinstance(arg.value, (int, float)) and not isinstance(arg.value, bool):
        return float(arg.value)
    return float("inf")


def collection_timeout_problems(sources, bound: float, entry_points=_COLLECTION_ENTRY_POINTS) -> list[str]:
    """One line per test module (path -> source) that states a `pytest.mark.timeout` above `bound`
    seconds, as a module `pytestmark`, a class or function decorator, or a `.add_marker` argument."""
    import ast
    problems = []
    for rel, text in sorted(sources.items()):
        tree = ast.parse(text)
        stated = [s for s in (_timeout_of(n) for n in ast.walk(tree)) if s is not None]
        if not stated or max(stated) <= bound:
            continue
        reached = sorted({name for n in ast.walk(tree)
                          for name in (getattr(n, "attr", None), getattr(n, "id", None),
                                       n.name if isinstance(n, ast.alias) else None)
                          if name in entry_points})
        shown = "an unprovable" if max(stated) == float("inf") else f"a {max(stated):g} s"
        problems.append(f"{rel}: states {shown} timeout above the global {bound:g} s"
                        + (f" (reaches {', '.join(reached)})" if reached else ""))
    return problems


def _global_timeout() -> float:
    import tomllib
    return float(tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
                 ["tool"]["pytest"]["ini_options"]["timeout"])


def _below_e2e_sources() -> dict[str, str]:
    return {rel: (REPO / rel).read_text(encoding="utf-8")
            for rel in tier_layers.list_test_modules(REPO) if not rel.startswith("tests/e2e/")}


def test_no_module_below_e2e_widens_the_global_timeout():
    sources = _below_e2e_sources()
    assert {"collect_membership", "_collect_dump", "collected_layer_contradictions",
            "ambient_marker_problems"} <= _COLLECTION_ENTRY_POINTS, sorted(_COLLECTION_ENTRY_POINTS)
    reaching = [rel for rel in sources
                if any(name in sources[rel] for name in _COLLECTION_ENTRY_POINTS)]
    assert len(reaching) >= 7, reaching
    assert collection_timeout_problems(sources, _global_timeout()) == []


_REACHING = ("from tests import tier_layers\n\n{mark}\n"
             "def test_x():\n    assert tier_layers.collect_membership('.')\n")


@pytest.mark.parametrize("name,mark,flagged", [
    ("no-timeout", "", False),
    ("global-sized-timeout", "pytestmark = pytest.mark.timeout(120)", False),
    ("other-marks-only", "pytestmark = [pytest.mark.slow]", False),
    ("per-test-bound", "", True),
    ("literal-bound", "pytestmark = pytest.mark.timeout(660)", True),
    ("the-constant", "pytestmark = pytest.mark.timeout(tier_layers.COLLECT_TIMEOUT_S)", True),
    ("in-a-list", "pytestmark = [pytest.mark.slow, pytest.mark.timeout(900)]", True),
    ("keyword-form", "pytestmark = pytest.mark.timeout(timeout=360)", True),
    ("added-at-collection", "def pytest_collection_modifyitems(items):\n"
                            "    items[0].add_marker(pytest.mark.timeout(360))", True),
    ("lower-bound", "pytestmark = pytest.mark.timeout(30)", False),
])
def test_the_collection_timeout_guard_judges_a_module(name, mark, flagged):
    source = "import pytest\n" + _REACHING.format(mark=mark)
    if name == "per-test-bound":
        source = source.replace("def test_x", "@pytest.mark.timeout(360)\ndef test_x")
    problems = collection_timeout_problems({"tests/component/docs/test_m.py": source}, 120)
    assert bool(problems) is flagged, (name, problems)


def test_a_module_without_any_timeout_mark_is_never_flagged():
    assert collection_timeout_problems({"tests/unit/test_m.py": "def test_x():\n    pass\n"}, 120) == []


def test_the_entry_points_follow_a_wrapper_of_a_collect_only_subprocess():
    source = (
        "import subprocess\n"
        "def _run(root):\n    return subprocess.run(['pytest', '--collect-only', root])\n"
        "def guard(root):\n    return _run(root)\n"
        "def outer(root):\n    return guard(root)\n"
        "def unrelated(root):\n    return subprocess.run(['git', 'status'])\n")
    assert collection_entry_points(source) == {"_run", "guard", "outer"}


def test_a_module_reaching_the_ambient_marker_guard_is_named_when_it_widens_the_bound():
    source = ("import pytest\nfrom tests import tier_layers\n\npytestmark = pytest.mark.timeout(660)\n\n"
              "def test_x():\n    assert tier_layers.ambient_marker_problems('.') == []\n")
    problems = collection_timeout_problems({"tests/component/docs/test_m.py": source}, 120)
    assert problems and "ambient_marker_problems" in problems[0], problems
