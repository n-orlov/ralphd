"""The layout guard (PRD A.1): every test module of the checkout lives under exactly one of
tests/unit/, tests/component/<area>/ or tests/e2e/, and a layer marker never
contradicts its directory.

The guard's own scan of the whole checkout (generated and third-party trees excepted) defines the module set and nothing is exempt: there is no
flat-module allowlist and no tests/flows/ directory any more. The guard is proven on
planted trees (a stray module, an unknown area, a contradicting marker) and the layers'
directory-derived markers are proven through a child pytest that reuses the REAL
collection hook from tests/conftest.py.
"""

from __future__ import annotations

import os
import subprocess
import tomllib
from pathlib import Path

import pytest

from tests import event_wait, retired_tier_cases, tier_layers
from tests.tier_layers import AREAS, LAYER_MARKERS, layout_problems

pytest_plugins = ["pytester"]

REPO = Path(__file__).resolve().parents[3]



def _plant(root: Path, files: dict[str, str]) -> Path:
    for rel, source in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    return root


def _git(root: Path, *args: str) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t",
                    "-c", "commit.gpgsign=false", *args],
                   check=True, capture_output=True, env=env, timeout=60)


def _commit(root: Path, files: dict[str, str]) -> Path:
    """Plant `files` in a git repository at `root` and commit them (tracked)."""
    if not (root / ".git").exists():
        root.mkdir(parents=True, exist_ok=True)
        _git(root, "init", "-q")
    _plant(root, files)
    _git(root, "add", "-f", "--", *files)
    _git(root, "commit", "-q", "--no-verify", "-m", "plant")
    return root


VENV_CFG = "home = /usr/bin\ninclude-system-site-packages = false\nversion = 3.12.3\n"


# --- the real tree ---------------------------------------------------------
# The scan of the checkout runs in fixed parts, one item each: a file belongs to a part by its path
# alone (`tier_layers.layout_part`) and every rule, the retired tiers included, is put to it there.
# The whole scan in one item took 119 s of its 120 s bound on a loaded agent.

REAL_TREE_PARTS = tuple((index, 8) for index in range(8))


@pytest.mark.parametrize("part", REAL_TREE_PARTS,
                         ids=[f"part{index}of{count}" for index, count in REAL_TREE_PARTS])
def test_the_repository_tree_obeys_the_layout_rule(part):
    assert layout_problems(REPO, part) == []


def _parts_the_items_run() -> tuple:
    """The parts as the item above is parametrized with them, not as a name says they are."""
    [mark] = [m for m in test_the_repository_tree_obeys_the_layout_rule.pytestmark
              if m.name == "parametrize"]
    return tuple(mark.args[1])


def _assert_the_parts_are_the_whole_scan(root: Path, parts) -> None:
    """Under each rule, every file of the whole scan is in exactly one of `parts`. Both sides read
    one git listing of the tree: a running lane writes and removes untracked, unignored coverage
    data files at the root of the checkout, so two listings of it need not agree."""
    listing = tier_layers._git_listing(Path(root))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(tier_layers, "_git_listing", lambda _root: listing)
        whole = tier_layers.layout_scan(root)
        pieces = [tier_layers.layout_scan(root, part) for part in parts]
    for rule, files in whole.items():
        assert files, f"the {rule} rule scans nothing"
        assert sorted(rel for piece in pieces for rel in piece[rule]) == sorted(files), rule


def test_the_parts_the_items_run_are_the_whole_scan_of_the_repository():
    _assert_the_parts_are_the_whole_scan(REPO, _parts_the_items_run())


def test_no_flat_module_is_exempt_and_the_flows_directory_is_gone():
    assert not (REPO / "tests" / "flows").exists()
    assert not (REPO / tier_layers.DATA_DIR / "flat-modules-allowlist.txt").exists()
    assert not hasattr(tier_layers, "flat_allowlist")
    assert [m for m in tier_layers.list_test_modules(REPO) if tier_layers.layer_of(m) is None] == []


def test_the_layer_directories_exist():
    for rel in ("tests/unit", "tests/e2e", *(f"tests/component/{a}" for a in AREAS)):
        assert (REPO / rel).is_dir(), f"{rel}/ is missing"
    assert len(AREAS) == 9
    assert sorted(AREAS) == sorted(
        ["engine", "judges", "spend", "cli", "hub", "container", "distributed", "docs", "install"])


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
    """The planted stray modules sit flat and under a tests/flows/ directory: the guard's
    scan finds both and no allowlist exempts either."""
    _plant(tmp_path, {
        "tests/test_stray.py": "def test_x(): pass\n",
        "tests/flows/test_stray_flow.py": "def test_y(): pass\n",
        "tests/component/engine/test_fine.py": "def test_z(): pass\n",
        "tests/unit/test_fine.py": "def test_z(): pass\n",
        "tests/e2e/test_fine.py": "def test_z(): pass\n",
    })
    problems = layout_problems(tmp_path)
    assert [p.split(":")[0] for p in problems] == [
        "tests/flows/test_stray_flow.py", "tests/test_stray.py"]
    assert all("outside tests/unit/, tests/component/<area>/ and tests/e2e/" in p for p in problems)


@pytest.mark.parametrize("rel", [
    "src/ralphd/test_planted.py",            # the finding's own case: inside the package
    "scripts/test_planted.py",
    "tools/sub/dir/planted_test.py",         # the other pytest filename pattern, nested
    "docs/examples/test_planted.py",
    "ci/test_planted.py",
    "test_at_the_root.py",
    "tests_package_pin_dir/test_planted.py",  # a first-party dir whose name merely starts like tests
    # first-party packages that merely share a name with a generated tree (the finding's case
    # first): only a virtualenv, another checkout or a root-level output is skipped
    "src/ralphd/engine/env/test_verifier_environment_defaults.py",
    "src/ralphd/build/test_planted.py",
    "src/ralphd/dist/test_planted.py",
    "tools/venv/test_planted.py",
    "scripts/artifacts/test_planted.py",
    "src/ralphd/.hidden/test_planted.py",
    ".github/scripts/test_planted.py",
])
def test_a_test_module_anywhere_outside_tests_is_named_with_its_path(tmp_path, rel):
    _plant(tmp_path, {rel: "def test_x(): pass\n", "tests/unit/test_fine.py": "def test_z(): pass\n"})
    problems = layout_problems(tmp_path)
    assert [p.split(":")[0] for p in problems] == [rel]
    assert "outside tests/unit/, tests/component/<area>/ and tests/e2e/" in problems[0]


@pytest.mark.parametrize("rel", [
    ".venv/lib/python3.12/site-packages/pkg/test_vendor.py",
    "node_modules/pkg/test_vendor.py",
    "src/web/node_modules/pkg/test_vendor.py",
    "vendor/lib/python3.12/site-packages/pkg/test_vendor.py",
    "build/lib/ralphd/test_built.py",
    "dist/pkg/test_built.py",
    "ralphd.egg-info/test_meta.py",
    "artifacts/run/test_output.py",
    ".lanes/shard-1/test_checkout.py",
    "allure-results-fast/test_report.py",
    "src/ralphd/__pycache__/test_cached.py",
    ".git/hooks/test_hook.py",
])
def test_generated_and_third_party_trees_are_not_scanned(tmp_path, rel):
    _plant(tmp_path, {rel: "def test_x(): pass\n", "tests/unit/test_fine.py": "def test_z(): pass\n"})
    assert layout_problems(tmp_path) == []
    assert tier_layers.list_test_modules(tmp_path) == ["tests/unit/test_fine.py"]


@pytest.mark.parametrize("marker_file, rel", [
    # a virtualenv is known by its pyvenv.cfg, whatever its name or depth
    ("env/pyvenv.cfg", "env/lib/python3.12/site-packages/pkg/test_vendor.py"),
    ("venv/pyvenv.cfg", "venv/lib/pkg/test_vendor.py"),
    ("tools/py312/pyvenv.cfg", "tools/py312/lib/pkg/test_vendor.py"),
    # a conda env by its conda-meta/
    ("src/condaenv/conda-meta/history", "src/condaenv/lib/pkg/test_vendor.py"),
    # another checkout (a git worktree's .git file, a lane clone's .git directory)
    ("wt/feature/.git", "wt/feature/tests/test_stray.py"),
    ("scratch/clone/.git/HEAD", "scratch/clone/test_other_repo.py"),
])
def test_a_virtualenv_or_another_checkout_is_skipped_by_identity_not_name(tmp_path, marker_file, rel):
    content = VENV_CFG if marker_file.endswith("pyvenv.cfg") else ""
    _plant(tmp_path, {marker_file: content, rel: "def test_x(): pass\n",
                      "tests/unit/test_fine.py": "def test_z(): pass\n"})
    assert layout_problems(tmp_path) == []
    assert tier_layers.list_test_modules(tmp_path) == ["tests/unit/test_fine.py"]


@pytest.mark.parametrize("venv_dir, rel", [
    ("src/ralphd/engine/env", "src/ralphd/engine/env/test_x.py"),
    ("tools/venv", "tools/venv/lib/test_x.py"),
    ("scripts/build", "scripts/build/test_x.py"),
])
def test_the_same_directory_is_skipped_only_once_it_is_a_virtualenv(tmp_path, venv_dir, rel):
    """The name alone never exempts a directory: the same tree is named until a pyvenv.cfg
    makes it a virtualenv."""
    _plant(tmp_path, {rel: "def test_x(): pass\n", "tests/unit/test_fine.py": "def test_z(): pass\n"})
    assert [p.split(":")[0] for p in layout_problems(tmp_path)] == [rel]
    _plant(tmp_path, {venv_dir + "/pyvenv.cfg": "home = /usr/bin\n"})
    assert layout_problems(tmp_path) == []


# --- git is the authority on what is first-party ---------------------------

@pytest.mark.parametrize("fixture, content", [
    # the finding's own case: a tracked conda-meta fixture beside a tracked test module
    ("tools/environment-audit/conda-meta/example-export.json", "{}\n"),
    # the same rule, with fixtures the finding did not list
    ("tools/environment-audit/conda-meta/history", "==> 2024-01-01 <==\n"),
    ("tools/environment-audit/pyvenv.cfg", VENV_CFG),
    ("tools/conda-meta/history", "==> 2024-01-01 <==\n"),  # the fixture makes an ANCESTOR look like an env
])
def test_a_tracked_environment_fixture_never_exempts_a_tracked_test_module(tmp_path, fixture, content):
    rel = "tools/environment-audit/test_export.py"
    _commit(tmp_path, {rel: "def test_normalizes_exported_packages(): pass\n",
                       "tests/unit/test_fine.py": "def test_z(): pass\n"})
    assert [p.split(":")[0] for p in layout_problems(tmp_path)] == [rel]
    _commit(tmp_path, {fixture: content})
    problems = layout_problems(tmp_path)
    assert [p.split(":")[0] for p in problems] == [rel]
    assert "outside tests/unit/, tests/component/<area>/ and tests/e2e/" in problems[0]


@pytest.mark.parametrize("rel", [
    "build/lib/test_committed.py",          # a root output name, but committed
    "src/web/node_modules/pkg/test_committed.py",
    "pkg.egg-info/test_committed.py",
    "tools/env/lib/python3.12/site-packages/pkg/test_committed.py",
])
def test_a_tracked_test_module_is_scanned_whatever_tree_it_sits_in(tmp_path, rel):
    _commit(tmp_path, {rel: "def test_x(): pass\n", "tests/unit/test_fine.py": "def test_z(): pass\n"})
    assert [p.split(":")[0] for p in layout_problems(tmp_path)] == [rel]


def test_an_untracked_module_beside_a_tracked_environment_fixture_is_named(tmp_path):
    """A directory git tracks any file under is first-party: its marker files are fixtures,
    so an untracked (not yet committed) planted module there is still named."""
    _commit(tmp_path, {"tools/audit/conda-meta/history": "x\n", "tools/audit/pyvenv.cfg": VENV_CFG,
                       "tests/unit/test_fine.py": "def test_z(): pass\n"})
    _plant(tmp_path, {"tools/audit/test_planted.py": "def test_x(): pass\n",
                      "tools/audit/lib/test_deeper.py": "def test_x(): pass\n"})
    assert [p.split(":")[0] for p in layout_problems(tmp_path)] == [
        "tools/audit/lib/test_deeper.py", "tools/audit/test_planted.py"]


def test_in_git_ignored_and_untracked_generated_trees_are_skipped(tmp_path):
    _commit(tmp_path, {".gitignore": "/scratch/\n", "tests/unit/test_fine.py": "def test_z(): pass\n"})
    _plant(tmp_path, {
        "scratch/test_ignored.py": "def test_x(): pass\n",                 # ignored by .gitignore
        "envs/py312/pyvenv.cfg": VENV_CFG,                                 # an untracked virtualenv
        "envs/py312/lib/pkg/test_vendor.py": "def test_x(): pass\n",
        "envs/conda/conda-meta/history": "x\n",                            # an untracked conda env
        "envs/conda/lib/pkg/test_vendor.py": "def test_x(): pass\n",
        "src/web/node_modules/pkg/test_vendor.py": "def test_x(): pass\n",
        "src/ralphd/test_untracked_stray.py": "def test_x(): pass\n",      # first-party, uncommitted
    })
    _commit(tmp_path / "wt", {"test_other_repo.py": "def test_x(): pass\n"})  # a nested checkout
    assert [p.split(":")[0] for p in layout_problems(tmp_path)] == ["src/ralphd/test_untracked_stray.py"]


def test_an_inherited_git_dir_does_not_redirect_the_scan(tmp_path, monkeypatch):
    """Inside a git hook GIT_DIR/GIT_INDEX_FILE point at the outer repository: the scan of a
    planted checkout still lists that checkout's own files."""
    _commit(tmp_path, {"tools/test_stray.py": "def test_x(): pass\n"})
    monkeypatch.setenv("GIT_DIR", str(REPO / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(REPO / ".git" / "index"))
    assert [p.split(":")[0] for p in layout_problems(tmp_path)] == ["tools/test_stray.py"]


@pytest.mark.parametrize("fixture, content", [
    ("tools/audit/conda-meta/example-export.json", "{}\n"),   # conda-meta/ without a history
    ("tools/audit/pyvenv.cfg", "version = 3.12\n"),          # a pyvenv.cfg without a home key
])
def test_outside_git_an_environment_needs_what_its_tool_always_writes(tmp_path, fixture, content):
    _plant(tmp_path, {fixture: content, "tools/audit/test_export.py": "def test_x(): pass\n"})
    assert [p.split(":")[0] for p in layout_problems(tmp_path)] == ["tools/audit/test_export.py"]


def test_the_checked_in_packaging_ignores_apply_only_at_the_checkout_root(tmp_path):
    """The repository's own `.gitignore` anchors dist/ and build/, so git itself hides the root
    packaging outputs and never a first-party directory of the same name nested below."""
    real = (Path(__file__).resolve().parents[3] / ".gitignore").read_text(encoding="utf-8")
    _commit(tmp_path, {".gitignore": real, "tests/unit/test_fine.py": "def test_z(): pass\n"})
    _plant(tmp_path, {
        "dist/test_built.py": "def test_x(): pass\n",                        # root control: generated
        "build/lib/ralphd/test_built.py": "def test_x(): pass\n",             # root control: generated
        "src/ralphd/dist/test_first_party.py": "def test_x(): pass\n",        # nested: first-party
        "src/ralphd/build/test_first_party.py": "def test_x(): pass\n",       # nested: first-party
        "tools/release/build/lib/test_deeper.py": "def test_x(): pass\n",     # nested, deeper
        "packages/web/dist/test_other.py": "def test_x(): pass\n",            # nested, another tree
    })
    assert [p.split(":")[0] for p in layout_problems(tmp_path)] == [
        "packages/web/dist/test_other.py",
        "src/ralphd/build/test_first_party.py",
        "src/ralphd/dist/test_first_party.py",
        "tools/release/build/lib/test_deeper.py",
    ]


def test_a_root_level_output_name_is_skipped_only_at_the_root(tmp_path):
    _plant(tmp_path, {
        "build/lib/test_built.py": "def test_x(): pass\n",
        "artifacts/test_out.py": "def test_x(): pass\n",
        "src/ralphd/build/test_first_party.py": "def test_x(): pass\n",
        "src/ralphd/artifacts/test_first_party.py": "def test_x(): pass\n",
        "tests/unit/build/test_fine.py": "def test_z(): pass\n",
    })
    assert [p.split(":")[0] for p in layout_problems(tmp_path)] == [
        "src/ralphd/artifacts/test_first_party.py", "src/ralphd/build/test_first_party.py"]


def test_the_real_checkout_scan_covers_first_party_directories_but_not_the_virtualenv():
    modules = tier_layers.list_test_modules(REPO)
    assert modules and all(m.startswith("tests/") for m in modules)
    assert not [m for m in modules if ".venv" in m or "site-packages" in m]


def test_a_component_module_outside_the_nine_areas_is_named(tmp_path):
    _plant(tmp_path, {
        "tests/component/bogus/test_a.py": "def test_x(): pass\n",
        "tests/component/test_b.py": "def test_x(): pass\n",
    })
    problems = layout_problems(tmp_path)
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
        # The marker is judged by value, not spelling: each of these reaches the same marker.
        "imported-mark": f"from pytest import mark\n\n@mark.{wrong}\ndef test_x(): pass\n",
        "aliased-module": f"import pytest as pt\n\nLAYER = pt.mark.{wrong}\n\n@LAYER\ndef test_x(): pass\n",
        "mark-gen": f"from _pytest.mark import MARK_GEN\n\npytestmark = [MARK_GEN.{wrong}]\n",
        "getattr": f"import pytest\n\n@getattr(pytest.mark, {wrong!r})\ndef test_x(): pass\n",
        "mark-class": ("from _pytest.mark.structures import Mark, MarkDecorator\n\n"
                       f"pytestmark = MarkDecorator(Mark({wrong!r}, (), {{}}))\n"),
        "add-marker": f"def test_x(request):\n    request.node.add_marker({wrong!r})\n",
    }
    for style, source in sources.items():
        root = tmp_path / style
        _plant(root, {f"{directory}/test_marked.py": source})
        problems = layout_problems(root)
        assert len(problems) == 1, (style, problems)
        assert problems[0].startswith(f"{directory}/test_marked.py:")
        assert f"applies the {wrong} marker" in problems[0]


def test_a_layer_marker_that_agrees_with_its_directory_passes(tmp_path):
    _plant(tmp_path, {"tests/e2e/test_ok.py": "import pytest\n\n@pytest.mark.e2e\ndef test_x(): pass\n"})
    assert layout_problems(tmp_path) == []
    # Only applying a marker is a contradiction: asking for one, or a parameter that happens
    # to share its name, is not.
    _plant(tmp_path, {"tests/unit/test_ok.py": (
        "import pytest\n\n@pytest.mark.parametrize('e2e', [1])\n"
        "def test_x(e2e, request):\n"
        "    assert request.node.get_closest_marker('e2e') is None\n"
        "    assert 'component' not in [m.name for m in request.node.iter_markers()]\n")})
    assert layout_problems(tmp_path) == []


# --- markers from the directory alone -------------------------------------

def test_collection_applies_the_layer_marker_from_the_directory_alone(pytester):
    pytester.makeini(
        "[pytest]\nmarkers =\n    unit: layer\n    component: layer\n    e2e: layer\n"
        "    docker: lane\n    browser: lane\n    nightly: lane\n")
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


def test_the_lane_markers_select_the_hand_marked_nodes_and_give_them_the_lane_bound(pytester):
    """`docker`, `browser` and `nightly` are applied by hand and still select what they mark; the
    layer markers come from the directory, and a node of a lane carries the lane's own bound."""
    pytester.makeini(
        "[pytest]\nmarkers =\n    unit: layer\n    component: layer\n    e2e: layer\n"
        "    docker: lane\n    browser: lane\n    nightly: lane\n")
    pytester.makeconftest(
        "import sys\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        "from tests.conftest import pytest_collection_modifyitems  # noqa: F401\n")
    # the lane's 1200 s, at the wait scale this session runs under (1 on a fast agent)
    bound = 1200 * event_wait.wait_scale()
    for lane in ("docker", "browser", "nightly"):
        _plant(pytester.path, {f"tests/e2e/test_{lane}.py": (
            f"import pytest\n\n@pytest.mark.{lane}\ndef test_node(request):\n"
            f"    assert request.node.get_closest_marker('timeout').args == ({bound!r},)\n")})
    _plant(pytester.path, {"tests/component/engine/test_plain.py": "def test_node():\n    pass\n"})
    base = ["-p", "no:cacheprovider", "-p", "no:xdist"]

    def run(expr: str) -> int:
        return pytester.runpytest_inprocess(*base, "-m", expr, "tests").parseoutcomes().get("passed", 0)

    assert run("docker") == 1
    assert run("browser") == 1
    assert run("nightly") == 1
    assert run("not docker and not browser and not nightly") == 1
    assert run("docker or browser or nightly") == 3


# --- the retired tiers ---------------------------------------------------------
# No tracked file outside docs/prds/ selects by the `smoke` or `fast` tier through `-m`, or declares
# either as a marker; `tier_layers.retired_tier_problems` reads every first-party text file and
# `layout_problems` (run by the lint lane too) includes it. Planted files in a temp git repository
# show it name each shape; the real tree is held to it by the parts above, and the lane markers stay
# applicable. The retired names are assembled from halves, so this module neither selects by them nor
# declares them.

SMOKE = "smo" + "ke"
FAST = "fa" + "st"
OUTSIDE = "outside the " + "lanes"


def _git_repo(root: Path, files: dict[str, str], *, track: bool = True) -> Path:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q"], cwd=root, check=True)
    if track:
        subprocess.run([*git, "add", "-A"], cwd=root, check=True)
    return root


def test_the_retired_names_are_not_registered_and_the_lane_markers_still_are():
    cfg = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    registered = {m.split(":", 1)[0].strip() for m in cfg["tool"]["pytest"]["ini_options"]["markers"]}
    assert set(tier_layers.RETIRED_TIERS) == {SMOKE, FAST}
    assert not registered & {SMOKE, FAST}
    assert {"docker", "browser", "nightly"} <= registered


_SELECTIONS = [
    ("scripts/run.sh", f"python -m pytest -q -m {SMOKE} -n 8\n"),
    ("scripts/run.sh", f"python -m pytest -q -m '{FAST}'\n"),
    ("ci/recipe.md", f'pytest -m "not docker and {FAST}"\n'),
    ("ci/run.py", f'subprocess.run(["pytest", "-m", "{SMOKE}"])\n'),
    ("ci/run.py", f"args = ['pytest', '-m={FAST}']\n"),
    ("docs/recipe.md", f"    .venv/bin/python -m pytest -q -m {FAST} -n 8 --dist loadfile\n"),
    # `--markers` takes the expression after it, as `-m` does; an argv list of another language
    ("scripts/run.sh", f"pytest --markers {FAST}\n"),
    ("scripts/run.sh", f"pytest --markers=\"not {SMOKE}\"\n"),
    ("ci/Jenkinsfile", f"def args = ['pytest', '-m', '{SMOKE}']\n"),
    ("ci/Jenkinsfile", f"def args = ['pytest', '-m', \"docker(mode='x') or {FAST}\"]\n"),
]


def test_a_tracked_file_selecting_a_retired_tier_is_named(tmp_path):
    for number, (rel, text) in enumerate(_SELECTIONS):
        root = _git_repo(tmp_path / str(number), {rel: text, "README.md": "nothing to see\n"})
        problems = tier_layers.retired_tier_problems(root)
        assert len(problems) == 1, (rel, text, problems)
        assert problems[0].startswith(f"{rel}:1:") and "selects by the retired" in problems[0], (rel, problems)


_DECLARATIONS = [
    ("tests/unit/test_x.py", f"import pytest\n\npytestmark = pytest.mark.{SMOKE}\n"),
    ("tests/unit/test_x.py", f"import pytest\n\n@pytest.mark.{FAST}\ndef test_x():\n    pass\n"),
    ("tests/unit/test_x.py", f"from pytest import mark\n\npytestmark = [mark.{FAST}]\n"),
    ("pyproject.toml", f'markers = [\n    "{SMOKE}: the per-task tier",\n]\n'),
    ("pytest.ini", f"[pytest]\nmarkers =\n    {FAST}: the final-sha tier\n"),
    ("tests/conftest.py", f'config.addinivalue_line("markers", "{SMOKE}: a tier")\n'),
    ("tests/unit/test_x.py", f'ini = "[pytest]\\nmarkers =\\n    {FAST}: tier\\n"\n'),
]


def test_a_tracked_file_declaring_a_retired_marker_is_named(tmp_path):
    for number, (rel, text) in enumerate(_DECLARATIONS):
        root = _git_repo(tmp_path / str(number), {rel: text})
        problems = tier_layers.retired_tier_problems(root)
        assert len(problems) == 1, (rel, text, problems)
        assert problems[0].startswith(f"{rel}:") and "declares the retired" in problems[0], (rel, problems)


_WRAPPED_SELECTIONS = [
    # a logical command wrapped by shell continuation lines is read whole, and named at its first line
    ("scripts/run.sh", f"python -m pytest -q \\\n    -m {SMOKE} \\\n    -n 8\n", 1),
    ("scripts/run.sh", f"echo start\npytest -q -m \\\n  '{FAST}'\n", 2),
    ("scripts/run.sh", f'pytest -m "not docker and \\\n    {FAST}"\n', 1),
    ("docs/recipe.md", f"    .venv/bin/python -m pytest -q \\\n        -m {SMOKE} -n 8\n", 1),
    # the attached short option, and an argv list that wraps between the flag and its expression
    ("scripts/run.sh", f"pytest -m{SMOKE}\n", 1),
    ("ci/run.py", f'subprocess.run(["pytest", "-m",\n    "{FAST}"])\n', 1),
    ("ci/run.py", f'args = [\n    "pytest", "-m",  # the tier\n    "{SMOKE}",\n]\n', 2),
    ("ci/Jenkinsfile", f"def args = ['pytest', '-m',\n    \"docker(mode='x') or {FAST}\"]\n", 1),
    # bash deletes a backslash-newline outright, so a word split over it is one word: the name, the
    # flag itself, a make recipe line (make drops the continuation's leading tab first), and a
    # Python string literal all select the retired tier
    ("scripts/run.sh", f"pytest -m {FAST[:2]}\\\n{FAST[2:]}\n", 1),
    ("scripts/run.sh", f"echo start\npytest -q -\\\nm {SMOKE}\n", 2),
    ("Makefile", f"check:\n\tpytest -q -m {FAST[:2]}\\\n\t{FAST[2:]}\n", 2),
    ("ci/run.py", f'subprocess.run(["pytest", "-m", "{SMOKE[:3]}\\\n{SMOKE[3:]}"])\n', 1),
    # bash removes quotes and joins the pieces of a word, so quoted halves on either side of a
    # continuation, or touching on one line, are one word; `$'...'` is decoded; pytest's value-less
    # short flags combine with `-m` in one word; Python joins adjacent literals; TOML decodes escapes
    ("scripts/run.sh", f"pytest -m '{FAST[:2]}'\\\n\"{FAST[2:]}\" tests\n", 1),
    ("scripts/run.sh", f"pytest -q -m '{FAST[:2]}'\"{FAST[2:]}\"\n", 1),
    ("scripts/run.sh", f"pytest -qm {FAST}\n", 1),
    ("scripts/run.sh", f"pytest -m $'{FAST[:2]}\\x73t'\n", 1),
    ("ci/run.py", f'import subprocess\nsubprocess.run(["pytest", "-m", "{FAST[:2]}" "{FAST[2:]}"])\n', 2),
    ("pyproject.toml", f'[tool.pytest.ini_options]\naddopts = ["-q", "-m", "{FAST[:2]}\\u0073t"]\n', 2),
    # a script is read whole: a quote spans lines, and a `<shell> -c` script, a `$(...)` inside
    # double quotes and a here-document line are commands too; a file is a script by its `#!` line
    ("ci/check", f"#!/bin/sh\necho start\npytest -m 'not docker\nor {FAST}'\n", 3),
    ("scripts/run.sh", f"bash -ec 'pytest -m {SMOKE}'\n", 1),
    ("ci/check", f"#!/usr/bin/env bash\necho \"$(pytest -m {FAST})\"\n", 2),
    ("scripts/run.sh", f"cat <<'EOF'\ndon't\nEOF\nbash <<EOF\npytest -m {SMOKE}\nEOF\n", 5),
    # the guard leaves a line undecoded only when it cannot select: outside a script, an escape may
    # spell the flag's dash or a letter of the name, and quotes may split the name
    ("Makefile", f"check:\n\tpytest $'\\x2dm' {FAST}\n", 2),
    ("Makefile", f"check:\n\tpytest -m $'\\x66{FAST[1:]}'\n", 2),
    ("Makefile", f"check:\n\tpytest -m {FAST[:2]}'{FAST[2:]}'\n", 2),
]


def test_a_wrapped_selection_of_a_retired_tier_is_named_at_its_first_line(tmp_path):
    for number, (rel, text, line) in enumerate(_WRAPPED_SELECTIONS):
        root = _git_repo(tmp_path / str(number), {rel: text})
        problems = tier_layers.retired_tier_problems(root)
        assert len(problems) == 1, (rel, text, problems)
        assert problems[0].startswith(f"{rel}:{line}:") and "selects by the retired" in problems[0], (rel, problems)


def test_the_recorded_cases_are_decoded_as_bash_does_and_named_as_pytest_reads_them(tmp_path):
    """`tests/retired_tier_cases.py` records, per tracked file, the words real bash makes of its
    line and the retired names real pytest's selection or registration depends on (the e2e node
    `test_the_retired_tier_cases_match_real_bash_and_real_pytest` derives both again from the real
    tools). The guard must decode every script into the recorded words, and name exactly the cases
    that carry a name: a name used as a keyword argument or its value is not one."""
    expand = retired_tier_cases.expand
    for number, case in enumerate(retired_tier_cases.SHELL_CASES):
        text = expand(case.text)
        commands = [words for _first, _last, words in tier_layers._shell_commands(text)]
        assert commands == [[expand(word) for word in case.argv]], (case.name, commands)
        root = _git_repo(tmp_path / f"shell{number}", {"scripts/run.sh": text})
        problems = tier_layers.retired_tier_problems(root)
        names = [expand(name) for name in case.names]
        kind = "selects by the retired" if case.option == "-m" else "declares the retired"
        if names:
            assert len(problems) == 1 and problems[0].startswith("scripts/run.sh:1:") \
                and kind in problems[0] and all(name in problems[0] for name in names), (case.name, problems)
        else:
            assert problems == [], (case.name, problems)
    for number, case in enumerate(retired_tier_cases.CONFIG_CASES):
        root = _git_repo(tmp_path / f"config{number}", {case.rel: expand(case.text)})
        problems = tier_layers.retired_tier_problems(root)
        names = [expand(name) for name in case.names]
        if names:
            assert len(problems) == 1 and problems[0].startswith(f"{case.rel}:") \
                and "declares the retired" in problems[0] and all(name in problems[0] for name in names), \
                (case.name, problems)
        else:
            assert problems == [], (case.name, problems)


_MARKER_LISTS = [
    # a bare name, in any position of the markers list: first, middle, last, on one line or wrapped
    ("pyproject.toml", f'markers = [\n    "docker: needs docker",\n    "{FAST}",\n]\n', 3),
    ("pyproject.toml", f'markers = [\n    "docker: needs docker",\n    "{FAST}",\n    "browser: ui",\n]\n', 3),
    ("pyproject.toml", f'markers = [\n    "{SMOKE}",\n    "docker: needs docker",\n]\n', 2),
    ("pyproject.toml", f'markers = ["docker", "{FAST}"]\n', 1),
    ("pyproject.toml", f'markers = ["docker: a [b] marker", "browser", "{SMOKE}: the tier"]\n', 1),
    ("pyproject.toml", f'[tool.pytest.ini_options]\nmarkers = [\n    # tiers\n    "docker",  # lane\n    "{FAST}"\n]\n', 5),
    ("pytest.ini", f"[pytest]\nmarkers =\n    docker: needs docker\n    {FAST}\n", 4),
    ("tox.ini", f"[pytest]\nmarkers = {SMOKE}\n    docker\n", 2),
    ("tests/conftest.py", f'config.addinivalue_line("markers", "{FAST}")\n', 1),
    # the key quoted, or as the last part of a dotted key, and a TOML string value that pytest
    # splits into lines (a `\n` escape, or a multi-line string whose lines are not indented)
    ("pyproject.toml", f'[tool.pytest.ini_options]\n"markers" = ["docker", "{SMOKE}", "nightly"]\n', 2),
    ("pyproject.toml", f"[tool.pytest.ini_options]\n'markers' = ['docker', '{FAST}']\n", 2),
    ("pyproject.toml", f'[tool.pytest]\nini_options."markers" = ["{SMOKE}: tier"]\n', 2),
    ("pyproject.toml", f'[tool.pytest.ini_options]\n"markers" = "docker\\n{SMOKE}"\n', 2),
    ("pyproject.toml", f'[tool.pytest.ini_options]\nmarkers = """\ndocker: x\n{FAST}\n"""\n', 4),
    # a triple-quoted entry in the middle of the array, a literal-string entry, the signature form
    # pytest strips at `(`, an inline table with an escaped name, a setup.cfg entry, and a conftest
    # `addinivalue_line` of joined literals: each registers the retired marker with pytest
    ("pyproject.toml", f'[tool.pytest.ini_options]\nmarkers = [\n    "docker",\n    """\n{SMOKE}:quick\n""",\n    "nightly",\n]\n', 5),
    ("pyproject.toml", f"[tool.pytest.ini_options]\nmarkers = ['docker', '''{FAST}''', 'nightly']\n", 2),
    ("pyproject.toml", f'[tool.pytest.ini_options]\nmarkers = ["docker", "{SMOKE}(level): parametrised", "nightly"]\n', 2),
    ("pyproject.toml", f'[tool.pytest]\nini_options = {{ markers = ["docker", "{FAST[:2]}\\u0073t"] }}\n', 2),
    ("setup.cfg", f"[tool:pytest]\nmarkers =\n    docker\n    {FAST}(x): y\n    nightly\n", 4),
    ("tests/conftest.py", f'def pytest_configure(config):\n    config.addinivalue_line("markers", "{SMOKE[:3]}" "{SMOKE[3:]}: tier")\n', 2),
]


def test_a_retired_marker_in_any_position_of_a_markers_list_is_named(tmp_path):
    for number, (rel, text, line) in enumerate(_MARKER_LISTS):
        root = _git_repo(tmp_path / str(number), {rel: text})
        problems = tier_layers.retired_tier_problems(root)
        assert len(problems) == 1, (rel, text, problems)
        assert problems[0].startswith(f"{rel}:{line}:") and "declares the retired" in problems[0], (rel, problems)


_ACCEPTED = [
    ("scripts/run.sh", "python -m pytest -q \\\n    -m docker \\\n    -n 8\n"),
    ("scripts/run.sh", "pytest -m 'not docker and \\\n    not browser'\n"),
    ("scripts/run.sh", f"echo {SMOKE} \\\n  && pytest -n 8\n"),
    ("ci/run.py", 'subprocess.run(["pytest", "-m",\n    "nightly"])\n'),
    ("pyproject.toml", 'markers = [\n    "docker: needs docker",\n    "browser",\n    "nightly",\n]\n'),
    ("pyproject.toml", f'markers = ["docker"]\nkeywords = ["{FAST}"]\n'),
    ("pytest.ini", f"[pytest]\nmarkers =\n    docker\n    browser: ui\naddopts = --{FAST}\n"),
    ("scripts/run.sh", "pytest -m dock\\\ner\n"),
    ("scripts/run.sh", f"echo {FAST[:2]}\\\n{FAST[2:]} && pytest -m nightly\n"),
    ("pyproject.toml", '[tool.pytest.ini_options]\n"markers" = ["docker", "browser", "nightly"]\n'),
    ("pyproject.toml", f'markers = """\ndocker\nnightly\n"""\nkeywords = "{FAST}"\n'),
    ("scripts/run.sh", "pytest -qm 'not docker and not browser and not nightly'\n"),
    ("scripts/run.sh", "pytest -m 'dock'\"er\" tests\n"),
    ("scripts/run.sh", f"echo '{FAST[:2]}'\"{FAST[2:]}\" && pytest -m nightly\n"),
    ("pyproject.toml", f"[tool.pytest.ini_options]\nmarkers = ['docker', '''browser: ui''', \"{SMOKE}_test: x\"]\n"),
    ("ci/run.py", f'import subprocess\nsubprocess.run(["pytest", "-m", "docker", "tests/{FAST}_check.py"])\n'),
    ("setup.cfg", "[tool:pytest]\nmarkers =\n    docker\n    browser(x): ui\naddopts = -q -m 'not nightly'\n"),
    # a retired name used only as a keyword argument's name or value is no marker reference
    ("scripts/run.sh", f"pytest -m \"docker(mode='{FAST}')\"\n"),
    ("scripts/run.sh", f"pytest -m \\\n  \"docker({FAST}=1) and not browser({SMOKE}='{FAST}')\"\n"),
    ("ci/run.py", f'subprocess.run(["pytest", "-m", "docker(mode=\'{FAST}\')"])\n'),
    ("ci/run.py", f'subprocess.run(["pytest", "-m",\n    "browser({SMOKE}=1)"])\n'),
    ("ci/Jenkinsfile", f"def args = ['pytest', '-m', \"docker(mode='{FAST}')\"]\n"),
    ("pyproject.toml", f'[tool.pytest.ini_options]\naddopts = ["-m", "docker(mode=\'{FAST}\')"]\n'),
    ("setup.cfg", f"[tool:pytest]\naddopts = -m \"docker(mode='{FAST}')\"\n"),
    ("scripts/run.sh", f"pytest -o markers=docker -m 'not browser'\necho markers={FAST}\n"),
    # bash's quoted fragments of one word are no argv list, in a script or in a make recipe
    ("Makefile", f"check:\n\tpytest -m \"docker(mode='\"'-m'\\ '{FAST}'\"')\"\n"),
    ("scripts/run.sh", f"cat <<EOF\ndon't\nEOF\npytest -m 'docker(mode=\"-m {SMOKE}\")'\n"),
]


def test_wrapped_active_lane_selections_and_other_lists_naming_the_words_pass(tmp_path):
    for number, (rel, text) in enumerate(_ACCEPTED):
        root = _git_repo(tmp_path / str(number), {rel: text})
        assert tier_layers.retired_tier_problems(root) == [], (rel, text)


def test_a_wrapped_outside_the_lanes_selection_that_keeps_a_lane_is_named(tmp_path):
    root = _git_repo(tmp_path, {
        "SPEC.md": (f"# everything {OUTSIDE}\n"
                    "pytest -q \\\n  -m 'not docker and not browser' \\\n  -n 8\n")})
    problems = tier_layers.retired_tier_problems(root)
    assert len(problems) == 1 and problems[0].startswith("SPEC.md:2:") and "keeps the nightly lane" in problems[0]


def test_a_file_under_docs_prds_keeps_its_history(tmp_path):
    root = _git_repo(tmp_path, {
        "docs/prds/v0.1-old.md": (f"run `-m {SMOKE}` and `-m {FAST}`\n"
                                  f"pytest -q \\\n  -m {SMOKE}\n"
                                  f'markers = ["docker", "{FAST}"]\n')})
    assert tier_layers.retired_tier_problems(root) == []


def test_an_untracked_file_is_scanned_too(tmp_path):
    root = _git_repo(tmp_path, {"run.sh": f"pytest -m {SMOKE}\n"}, track=False)
    assert len(tier_layers.retired_tier_problems(root)) == 1


@pytest.mark.parametrize("text", [
    f'pytest -m "not docker and not browser and not nightly"    # everything {OUTSIDE}\n',
    "pytest -m docker\npytest -m browser\npytest -m nightly\n",
    "pytest -m 'e2e and gate'\n",
    "pytest -m unit -n 8 --dist loadfile\n",
    f"pip install {FAST}api\n",
    "git commit -m 'msg'\n",
    f"the {FAST} lane and a {SMOKE} check are prose\n",
    "python -m pip install -e .\n",
    f"def test_{SMOKE}_check():\n    pass\n",
])
def test_docker_browser_nightly_and_layer_selections_and_plain_prose_pass(tmp_path, text):
    root = _git_repo(tmp_path, {"scripts/run.sh": text})
    assert tier_layers.retired_tier_problems(root) == []


def test_the_lane_and_layer_selections_are_not_flagged_by_the_layout_guard(tmp_path):
    root = _git_repo(tmp_path, {
        "tests/e2e/test_x.py": "import pytest\n\n@pytest.mark.docker\ndef test_x():\n    pass\n",
        "scripts/run.sh": "pytest -m 'docker or browser or nightly'\n"})
    assert tier_layers.layout_problems(root) == []


def test_the_layout_guard_names_a_retired_tier_selection_and_a_lane_kept_outside_the_lanes(tmp_path):
    root = _git_repo(tmp_path / "tier", {"scripts/run.sh": f"pytest -q -m {SMOKE}\n"})
    problems = layout_problems(root)
    assert len(problems) == 1 and problems[0].startswith("scripts/run.sh:1:") and SMOKE in problems[0]
    # The replacement recipe excludes every lane: a selection annotated as everything outside the
    # lanes, on its own line or in a comment the line above, that still collects nightly is named.
    root = _git_repo(tmp_path / "lanes", {
        "SPEC.md": f"pytest -m 'not docker and not browser'    # everything {OUTSIDE}\n",
        "docs/testing.md": (f"    # everything {OUTSIDE}, in parallel\n"
                            "    pytest -q -m \"not docker and not nightly\" -n 8\n")})
    problems = layout_problems(root)
    assert sorted(p.split(" ", 1)[0] for p in problems) == ["SPEC.md:1:", "docs/testing.md:2:"], problems
    assert "keeps the nightly lane" in problems[0] and "keeps the browser lane" in problems[1]
    # A module of a layer is parsed once for its markers and its selections: a selection only the
    # parser reads is still named.
    root = _git_repo(tmp_path / "parsed", {
        "tests/unit/test_x.py": f'ARGS = ("pytest -m "\n        "{SMOKE}")\n'})
    problems = layout_problems(root)
    assert len(problems) == 1 and problems[0].startswith("tests/unit/test_x.py:1:"), problems
    assert f"selects by the retired {SMOKE}" in problems[0]


# --- the parts of the real tree's scan ---------------------------------------

def _a_file_in_every_part(count: int) -> dict[str, str]:
    """Clean test modules, which all three rules read, until each of `count` parts holds one."""
    files: dict[str, str] = {}
    held: set[int] = set()
    number = 0
    while len(held) < count:
        rel = f"tests/unit/test_clean_{number}.py"
        files[rel] = "def test_x(): pass\n"
        held.add(tier_layers.layout_part(rel, count))
        number += 1
    return files


def test_a_violation_of_each_rule_is_found_by_the_item_whose_part_holds_the_file(tmp_path, monkeypatch):
    violations = {
        "tools/test_stray.py": ("def test_x(): pass\n", "a test module outside"),
        "tests/component/bogus/test_area.py": ("def test_x(): pass\n", "holds only the areas"),
        "tests/unit/test_marked.py": (
            "import pytest\n\n@pytest.mark.e2e\ndef test_x(): pass\n", "applies the e2e marker"),
        "tests/component/engine/conftest.py": (
            "import pytest\n\npytestmark = pytest.mark.unit\n", "applies the unit marker"),
        "scripts/run.sh": (f"pytest -q -m {SMOKE}\n", "selects by the retired"),
        "ci/run.py": (f'ARGS = ("pytest -m "\n        "{FAST}")\n', "selects by the retired"),
        "ci/Jenkinsfile": (f"def args = ['pytest', '-m',\n    '{FAST}']\n", "selects by the retired"),
        "pyproject.toml": (f'markers = [\n    "{FAST}",\n]\n', "declares the retired"),
        "SPEC.md": (f"pytest -m 'not docker and not browser'    # everything {OUTSIDE}\n",
                    "keeps the nightly lane"),
    }
    parts = _parts_the_items_run()
    root = _git_repo(tmp_path, {**_a_file_in_every_part(len(parts)),
                                **{rel: source for rel, (source, _) in violations.items()}})
    whole = layout_problems(root)
    assert sorted(line.split(":")[0] for line in whole) == sorted(violations), whole
    for rel, (_, text) in violations.items():
        assert [text in line for line in whole if line.startswith(f"{rel}:")] == [True], (rel, whole)

    monkeypatch.setitem(globals(), "REPO", root)  # the items now scan the planted tree
    holding = set()
    for index, count in parts:
        expected = [line for line in whole
                    if tier_layers.layout_part(line.split(":")[0], count) == index]
        assert layout_problems(root, (index, count)) == expected
        if expected:
            holding.add(index)
            with pytest.raises(AssertionError):
                test_the_repository_tree_obeys_the_layout_rule((index, count))
        else:
            test_the_repository_tree_obeys_the_layout_rule((index, count))
    assert len(holding) > 1  # the violations are spread over several items


def test_the_parts_read_the_files_of_the_whole_scan_and_each_retired_tier_file_once(tmp_path, monkeypatch):
    """What the scan opens, not what `layout_scan` lists: a layer's Python file once for its
    markers and once for its retired tiers, any other file once."""
    parts = _parts_the_items_run()
    root = _git_repo(tmp_path, {**_a_file_in_every_part(len(parts)), "tests/helper.py": "X = 1\n",
                                "tests/unit/helper.py": "X = 1\n", "docs/notes.md": "text\n"})
    reads: list[str] = []
    real = Path.read_text

    def recording(path, *args, **kwargs):
        if path.is_relative_to(root):
            reads.append(path.relative_to(root).as_posix())
        return real(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", recording)
    assert layout_problems(root) == []
    whole, reads[:] = sorted(reads), []
    for part in parts:
        assert layout_problems(root, part) == []
    assert sorted(reads) == whole
    scan = tier_layers.layout_scan(root)
    assert whole == sorted(scan["markers"] + scan["retired_tiers"])
    assert len(set(scan["retired_tiers"])) == len(scan["retired_tiers"])


def test_the_proof_of_the_parts_holds_while_files_appear_in_the_checkout(tmp_path, monkeypatch):
    """A new untracked file before every listing of the tree, as a lane's coverage writer makes."""
    parts = _parts_the_items_run()
    root = _git_repo(tmp_path, _a_file_in_every_part(len(parts)))
    real = tier_layers._git_listing
    written: list[Path] = []

    def listing_after_a_write(at):
        written.append(at / f".coverage.lane.{len(written)}")
        written[-1].write_bytes(b"\0")
        return real(at)

    monkeypatch.setattr(tier_layers, "_git_listing", listing_after_a_write)
    _assert_the_parts_are_the_whole_scan(root, parts)
    assert written


@pytest.mark.parametrize("victim", [
    "tests/unit/test_clean_0.py",    # every rule reads it
    "tests/unit/helper.py",          # the marker and retired-tier rules
    "docs/notes.md",                 # the retired-tier rule alone
])
def test_the_proof_of_the_parts_fails_when_one_part_is_dropped_or_one_file_taken_out(
        tmp_path, monkeypatch, victim):
    parts = _parts_the_items_run()
    root = _git_repo(tmp_path, {**_a_file_in_every_part(len(parts)),
                                "tests/unit/helper.py": "X = 1\n", "docs/notes.md": "text\n"})
    _assert_the_parts_are_the_whole_scan(root, parts)
    for dropped in parts:
        with pytest.raises(AssertionError):
            _assert_the_parts_are_the_whole_scan(root, [part for part in parts if part != dropped])
    real = tier_layers._files_of_part
    monkeypatch.setattr(tier_layers, "_files_of_part", lambda files, part: [
        rel for rel in real(files, part) if part is None or rel != victim])
    with pytest.raises(AssertionError):
        _assert_the_parts_are_the_whole_scan(root, parts)
