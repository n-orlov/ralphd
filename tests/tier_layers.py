"""The layer scaffolding of the test suite: directory-derived layer markers, the
pre-move shim reference lists with their rename map, and the two guards' cores.

Stdlib only, so tests/conftest.py, the guard modules under
tests/component/docs/ and the planted trees those guards are proven against can
all import it. The behaviour is described in docs/testing.md ("The three
layers", "The shim", "The layout guard").

Three facts live here and nowhere else:

* the layer a module belongs to is a function of its path alone (`layer_of`);
* `smoke`/`fast` membership of a node that existed before the move is read from
  the checked-in reference lists (tests/data/layers/reference-<marker>.txt)
  through the rename map (tests/data/layers/rename-map.json), never recomputed
  from the module's path or source (`TierMembership`);
* the layout guard's own scan of the checkout (`list_test_modules`, generated and third-party
  trees excepted) defines the module set: a test module outside tests/unit/, tests/component/<area>/ and tests/e2e/ is a
  problem, with no exemption (`layout_problems`).
"""

from __future__ import annotations

import ast
import functools
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

LAYER_MARKERS = ("unit", "component", "e2e")
# The fixed set of component areas (PRD Decision 3). The table that maps a
# package path to an area is tests/data/layers/area-table.json.
AREAS = (
    "engine", "judges", "spend", "cli", "hub",
    "container", "distributed", "docs", "install",
)
REFERENCE_MARKERS = ("smoke", "fast", "docker", "browser")
DUMPED_MARKERS = REFERENCE_MARKERS + LAYER_MARKERS

DATA_DIR = Path("tests") / "data" / "layers"
RENAME_MAP_FILE = "rename-map.json"
# The pre-move nodes no `smoke`/`fast`/`docker`/`browser` list names (what the nightly lane alone ran at
# the launch sha), minus the nodes the move retired. They are references too: they keep their
# NON-membership in all four selections.
NIGHTLY_ONLY_FILE = "reference-nightly.txt"
AREA_TABLE_FILE = "area-table.json"

# A collect-only child never runs an assert, and pytest's assertion rewriting of every test module it
# imports is most of a cold collection's cost (no bytecode cache: a fresh lane checkout writes none,
# `PYTHONDONTWRITEBYTECODE=1` never does): about 34 s against 13 s for the 663 modules below e2e, and
# several times that on a loaded agent, which took a guard past the per-test bound. Markers, layers and
# membership do not depend on it.
COLLECT_PLAIN_ASSERT = ("--assert=plain",)

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent

# The bound of the whole-tree `--collect-only` child sessions this module runs (`collect_membership`,
# and `_collect_dump` behind the layout and ambient-marker guards). It bounds the child process only.
# The test that reaches one keeps the per-test bound it always had (pyproject's global 120 s at wait
# scale 1): a slower agent gets more time through `RALPHD_TEST_WAIT_SCALE`, which tests/conftest.py
# applies to every test's bound, never through a larger absolute bound stated on the module.
# tests/component/docs/test_tier_shim_guard.py fails a module below e2e that states one.
COLLECT_TIMEOUT_S = 600


# --- layers, from the directory alone -------------------------------------

def layer_of(rel_path: str) -> str | None:
    """The layer a rootdir-relative posix path (a module path or a node id)
    lives in, or None when it is outside the three layer directories."""
    parts = rel_path.split("::", 1)[0].split("/")
    if len(parts) < 3 or parts[0] != "tests":
        return None
    if parts[1] == "unit":
        return "unit"
    if parts[1] == "e2e":
        return "e2e"
    if parts[1] == "component" and len(parts) >= 4:
        return "component"
    return None


def area_of(rel_path: str) -> str | None:
    """The `<area>` of a tests/component/<area>/... path, else None."""
    parts = rel_path.split("::", 1)[0].split("/")
    if len(parts) >= 4 and parts[:2] == ["tests", "component"]:
        return parts[2]
    return None


def is_test_module(name: str) -> bool:
    """pytest's default `python_files`."""
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def _is_test_module_or_conftest(name: str) -> bool:
    return name == "conftest.py" or is_test_module(name)


# --- the rename map and the reference lists -------------------------------

def _data_dir(root: Path) -> Path:
    return Path(root) / DATA_DIR


def read_lines(path: Path) -> list[str]:
    if not path.is_file():
        return []
    return [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def load_rename_map(root: Path) -> dict[str, str]:
    """old node-id prefix -> new node-id prefix. A key is a module path, a
    `module::name` (a test or class split off its module), or a directory
    ending in `/`. The longest matching key wins."""
    path = _data_dir(root) / RENAME_MAP_FILE
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _candidates(node_id: str) -> Iterable[str]:
    """Every prefix of a node id a rename-map key may name, longest first."""
    yield node_id
    base = node_id.split("[", 1)[0]
    segments = base.split("::")
    for end in range(len(segments), 0, -1):
        cand = "::".join(segments[:end])
        if cand != node_id:
            yield cand
    directories = segments[0].split("/")[:-1]
    for end in range(len(directories), 0, -1):
        yield "/".join(directories[:end]) + "/"


def map_id(old_id: str, rename_map: Mapping[str, str]) -> str:
    """The post-move node id (or module path) of a pre-move one."""
    if not rename_map:
        return old_id
    for cand in _candidates(old_id):
        new = rename_map.get(cand)
        if new is not None:
            return new + old_id[len(cand):]
    return old_id


def split_images(module: str, rename_map: Mapping[str, str]) -> set[str]:
    """The modules the rename map carries single nodes of `module` to (a `module::name` key):
    the halves a module was split into, apart from the one `map_id(module)` names."""
    prefix = module + "::"
    return {new.split("::", 1)[0] for key, new in rename_map.items() if key.startswith(prefix)}


@dataclass(frozen=True)
class TierMembership:
    """The reference lists, already mapped to the post-move node ids."""

    by_marker: Mapping[str, frozenset[str]]
    universe: frozenset[str]
    nightly_only: frozenset[str] = frozenset()

    def knows(self, node_id: str) -> bool:
        return node_id in self.universe

    def has(self, marker: str, node_id: str) -> bool:
        return node_id in self.by_marker.get(marker, frozenset())


def reference_ids(root: Path) -> dict[str, list[str]]:
    """marker -> the pre-move node ids, as checked in."""
    return {m: read_lines(_data_dir(root) / f"reference-{m}.txt") for m in REFERENCE_MARKERS}


def nightly_only_ids(root: Path) -> list[str]:
    """The pre-move node ids that sat in none of the four reference lists, as checked in."""
    return read_lines(_data_dir(root) / NIGHTLY_ONLY_FILE)


@functools.cache
def tier_membership(root: str) -> TierMembership:
    """Membership for the tree at `root`; empty when it carries no reference
    lists (a planted tree that does not exercise the shim)."""
    rename_map = load_rename_map(Path(root))
    by_marker = {
        marker: frozenset(map_id(i, rename_map) for i in ids)
        for marker, ids in reference_ids(Path(root)).items()
    }
    nightly_only = frozenset(map_id(i, rename_map) for i in nightly_only_ids(Path(root)))
    universe = (frozenset().union(*by_marker.values()) if by_marker else frozenset()) | nightly_only
    return TierMembership(by_marker, universe, nightly_only)


# --- the shim guard --------------------------------------------------------

def shim_problems(root: Path, observed: Mapping[str, Iterable[str]]) -> list[str]:
    """Every way the collection at `root` departs from the reference lists.

    `observed` maps each collected node id to the marker names it carries. A
    reference node must be collected with its marker (missing, or reclassified
    out), a node the reference places in one set must not carry another set's
    marker (reclassified in), and the rename map must be well formed. Nodes the
    reference has never heard of are new, and are free. A node of the nightly-only list (a
    pre-move node in none of the four lists) must be collected and must carry none of the four
    markers: gaining one is a reclassification into a set it was never in.
    """
    root = Path(root)
    problems: list[str] = []
    rename_map = load_rename_map(root)
    references = reference_ids(root)
    membership = tier_membership(str(root))
    seen = {i: set(m) for i, m in observed.items()}

    for key, target in sorted(rename_map.items()):
        if not key.startswith("tests/") or not target.startswith("tests/"):
            problems.append(f"rename-map entry {key!r} -> {target!r}: both sides are tests/ paths")
        elif key.endswith("/") != target.endswith("/"):
            problems.append(f"rename-map entry {key!r} -> {target!r}: a directory maps to a directory")
        elif layer_of(target + "x.py" if target.endswith("/") else target) is None:
            problems.append(
                f"rename-map entry {key!r} -> {target!r}: the target is outside the layer directories")

    for marker, old_ids in references.items():
        new_ids = [map_id(i, rename_map) for i in old_ids]
        if len(set(new_ids)) != len(new_ids):
            problems.append(f"reference {marker}: two old ids map to one new id")
        for old, new in zip(old_ids, new_ids, strict=True):
            where = old if old == new else f"{old} (now {new})"
            if new not in seen:
                problems.append(f"reference {marker} node {where} is not collected")
            elif marker not in seen[new]:
                problems.append(
                    f"reference {marker} node {where} is collected without the {marker} marker "
                    "(reclassified out of its set)")

    nightly_only = nightly_only_ids(root)
    new_nightly = [map_id(i, rename_map) for i in nightly_only]
    if len(set(new_nightly)) != len(new_nightly):
        problems.append("reference nightly: two old ids map to one new id")
    listed = {i for ids in references.values() for i in ids}
    for old, new in zip(nightly_only, new_nightly, strict=True):
        where = old if old == new else f"{old} (now {new})"
        if old in listed:
            problems.append(f"reference nightly node {old} is also in a smoke/fast/docker/browser list")
        if new not in seen:
            problems.append(f"reference nightly node {where} is not collected")

    for node_id, markers in sorted(seen.items()):
        if not membership.knows(node_id):
            continue
        if node_id in membership.nightly_only:
            for marker in REFERENCE_MARKERS:
                if marker in markers:
                    problems.append(
                        f"node {node_id} carries {marker} but the reference puts it in none of the "
                        "smoke, fast, docker and browser sets (reclassified into a legacy selection)")
            continue
        for marker in REFERENCE_MARKERS:
            if marker in markers and not membership.has(marker, node_id):
                problems.append(
                    f"node {node_id} carries {marker} but the reference does not put it there "
                    "(reclassified into another set)")
    return problems


def collect_membership(root: Path) -> dict[str, list[str]]:
    """node id -> its tier and layer markers, from a real `--collect-only`
    child session in `root` (one session; the plugin is tests/tier_dump.py)."""
    return dict(_collect_membership(str(root)))


@functools.cache
def _collect_membership(root: str) -> tuple[tuple[str, tuple[str, ...]], ...]:
    fd, dump_name = tempfile.mkstemp(prefix="tier-dump-", suffix=".json")
    os.close(fd)
    out = Path(dump_name)
    env = {k: v for k, v in os.environ.items() if k != "RALPHD_NOTIFIER_URL"}
    env["RALPHD_TIER_DUMP"] = str(out)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(TESTS_DIR)] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "--collect-only", "-p", "tier_dump",
             "-p", "no:cacheprovider", "-p", "no:randomly", *COLLECT_PLAIN_ASSERT],
            cwd=root, capture_output=True, text=True, env=env, timeout=COLLECT_TIMEOUT_S)
        if proc.returncode not in (0, 5) or not out.stat().st_size:
            raise AssertionError(
                f"collect-only in {root} failed ({proc.returncode}):\n"
                f"{proc.stdout[-3000:]}\n{proc.stderr[-2000:]}")
        data = json.loads(out.read_text(encoding="utf-8"))
    finally:
        out.unlink(missing_ok=True)
    return tuple((i, tuple(m)) for i, m in data.items())


def assert_shim_holds(root: Path) -> None:
    """The shim guard's whole body: collect `root`, compare to its lists."""
    observed = collect_membership(root)
    problems = shim_problems(root, observed)
    assert not problems, (
        f"{len(problems)} departures from the pre-move reference lists:\n"
        + "\n".join(problems[:40]))


# --- the layout guard ------------------------------------------------------

# Generated and third-party trees are told apart from first-party files by what they ARE, never
# by a name or a marker file a first-party tree could also carry.
#
# In a git checkout, git is the authority on what is first-party (`_git_listing`):
# * a TRACKED file is first-party by the repository's own declaration, so a tracked test module
#   is scanned wherever it sits, with no exemption at all: a tracked `conda-meta/` or
#   `pyvenv.cfg` fixture beside it, or a tracked path under `build/` or `node_modules/`, never
#   hides it;
# * a file git IGNORES is generated (the `.gitignore` names the virtualenvs, outputs and caches);
# * an untracked file git does not ignore would be committed by `git add -A`, so it is scanned
#   unless it sits in a generated tree by identity (`is_generated_dir` below), where a
#   directory git tracks any file under is never an environment, whatever marker files it
#   holds: a real environment is never committed. Another checkout (a nested repository or a submodule) is never descended into.
#
# Outside git (an exported tree), the same identity rules apply to every directory, and an
# environment is recognised by what its tool always writes: a `pyvenv.cfg` carrying a `home`
# key, a `conda-meta/history` file. The identity rules are:
# * at any depth, a tree a tool owns by construction: a virtualenv or conda env whatever its
#   name, another checkout (a nested directory holding `.git`, such as a git worktree or a lane
#   clone), and the names a tool reserves for its own output (`TOOL_OWNED_DIRS`, `*.egg-info`,
#   `*.dist-info`);
# * at the checkout root only, the generated outputs and tool state this repository writes
#   there (`ROOT_GENERATED_DIRS`, the `.gitignore` anchors them to the root too).
TOOL_OWNED_DIRS = frozenset({
    ".git", "__pycache__", "node_modules", "site-packages", "dist-packages",
})
TOOL_OWNED_DIR_SUFFIXES = (".egg-info", ".dist-info")
ROOT_GENERATED_DIRS = frozenset({
    "build", "dist", "artifacts", "coverage", "htmlcov", "allure-report", "allure-history",
    "ci-summary", "junit", "previous",
    ".venv", ".lanes", ".tox", ".nox", ".pytest_cache", ".ruff_cache", ".mypy_cache",
    ".hypothesis", ".cache", ".local", ".playwright", ".playwright-cli", ".wheelhouse-stash",
    ".idea", ".vscode", ".claude",
})
ROOT_GENERATED_DIR_PREFIXES = ("allure-results", ".docker-e2e-")


def _is_virtualenv(path: Path) -> bool:
    cfg = path / "pyvenv.cfg"
    if not cfg.is_file():
        return False
    try:
        lines = cfg.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False
    return any(line.partition("=")[0].strip().lower() == "home" for line in lines if "=" in line)


def _is_conda_env(path: Path) -> bool:
    return (path / "conda-meta" / "history").is_file()


def is_generated_dir(path: Path, *, at_root: bool, root: Path | None = None,
                     tracked_dirs: frozenset[str] = frozenset()) -> bool:
    """Whether the directory `path` holds generated or third-party files, never first-party
    tests. `at_root` says it sits directly in the checkout `root`. A directory listed in
    `tracked_dirs` (repo-relative posix directories git tracks a file under) is first-party: a
    marker file inside it is a fixture and never makes it an environment."""
    name = path.name
    if name in TOOL_OWNED_DIRS or name.endswith(TOOL_OWNED_DIR_SUFFIXES):
        return True
    if at_root and (name in ROOT_GENERATED_DIRS or name.startswith(ROOT_GENERATED_DIR_PREFIXES)):
        return True
    if (path / ".git").exists():
        return True
    if tracked_dirs and root is not None and path.relative_to(root).as_posix() in tracked_dirs:
        return False
    return _is_virtualenv(path) or _is_conda_env(path)


def _git_listing(root: Path) -> tuple[frozenset[str], frozenset[str]] | None:
    """(tracked, untracked-and-not-ignored) repo-relative files when `root` is the top of a git
    work tree, else None. Inherited GIT_* variables (a hook's GIT_DIR or GIT_INDEX_FILE) are
    dropped, so the listing is always of `root`'s own repository."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}

    def git(*args: str) -> str | None:
        try:
            proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                                  text=True, env=env, timeout=120)
        except (OSError, subprocess.SubprocessError):
            return None
        return proc.stdout if proc.returncode == 0 else None

    top = git("rev-parse", "--show-toplevel")
    if top is None or Path(top.strip()).resolve() != root.resolve():
        return None
    tracked = git("ls-files", "-z", "--cached")
    others = git("ls-files", "-z", "--others", "--exclude-standard")
    if tracked is None or others is None:
        return None
    split = lambda out: frozenset(p for p in out.split("\0") if p and not p.endswith("/"))  # noqa: E731
    return split(tracked), split(others)


def _tracked_dirs(tracked: Iterable[str]) -> frozenset[str]:
    dirs = set()
    for rel in tracked:
        parts = rel.split("/")[:-1]
        dirs.update("/".join(parts[:i]) for i in range(1, len(parts) + 1))
    return frozenset(dirs)


def _in_generated_tree(rel: str, root: Path, tracked_dirs: frozenset[str]) -> bool:
    parts = rel.split("/")[:-1]
    here = root
    for depth, part in enumerate(parts):
        here = here / part
        if is_generated_dir(here, at_root=depth == 0, root=root, tracked_dirs=tracked_dirs):
            return True
    return False


def list_test_modules(root: Path, *, conftest: bool = False) -> list[str]:
    """Every pytest test module anywhere in the checkout at <root> (generated and third-party
    trees excepted, see the rules above `TOOL_OWNED_DIRS`), as sorted posix paths, with every
    conftest.py too when `conftest` is set."""
    root = Path(root)
    wanted = _is_test_module_or_conftest if conftest else is_test_module
    listing = _git_listing(root)
    if listing is not None:
        tracked, untracked = listing
        found = {rel for rel in tracked
                 if wanted(rel.rsplit("/", 1)[-1]) and (root / rel).is_file()}
        tracked_dirs = _tracked_dirs(tracked)
        found |= {rel for rel in untracked
                  if wanted(rel.rsplit("/", 1)[-1]) and (root / rel).is_file()
                  and not _in_generated_tree(rel, root, tracked_dirs)}
        return sorted(found)
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        at_root = here == root
        dirnames[:] = [d for d in dirnames if not is_generated_dir(here / d, at_root=at_root)]
        for name in filenames:
            if wanted(name):
                found.append((here / name).relative_to(root).as_posix())
    return sorted(found)


def load_area_table(root: Path) -> dict[str, str]:
    """src path prefix -> component area (tests/data/layers/area-table.json)."""
    return json.loads((_data_dir(root) / AREA_TABLE_FILE).read_text(encoding="utf-8"))


def area_for_path(rel_path: str, table: Mapping[str, str]) -> str | None:
    """The area a repo-relative source path belongs to: the longest table key
    that is the path itself or a directory prefix (a key ending in `/`)."""
    best = None
    for key in table:
        if rel_path == key or (key.endswith("/") and rel_path.startswith(key)):
            if best is None or len(key) > len(best):
                best = key
    return table[best] if best is not None else None


def _layer_marker_uses(source: str, markers: Iterable[str] = LAYER_MARKERS) -> dict[str, int]:
    """Layer marker name -> the first line that applies it, for each of `markers` a source
    file applies anywhere (a decorator, a `pytestmark`, a parametrize `marks=`, a call,
    `add_marker`). The question is the ambient guard's (`_AmbientFlow`), asked of each layer
    marker: it follows values, not spellings, so `pytest.mark.e2e`, `from pytest import mark`
    then `mark.e2e`, `MARK_GEN.e2e`, `getattr(pytest.mark, "e2e")`, `Mark("e2e", (), {})` and
    a name bound to any of them all reach the same answer. The lint lane runs this with the
    standard library only (ci/check_layout.py)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}
    found = _AmbientFlow(tree, targets=tuple(markers)).marker_lines()
    return {marker: lines[0] for marker, lines in found.items()}


def layout_problems(root: Path) -> list[str]:
    """Every way the tree at `root` breaks the layout rule: a test module found by the scan
    of the checkout outside tests/unit/, tests/component/<area>/ and tests/e2e/, a component
    module outside the nine areas, and a layer marker that contradicts the directory.

    The layer-marker question has two layers, like the ambient guard's, and the second is the
    authority. This one, the source analysis (`_layer_marker_uses`), names the line in a test
    module or a conftest.py, standard library only. Then a real `--collect-only` child session
    of the layer directories (`ci/check_layout.py --collect`, run by the lint lane too) asks
    pytest itself which collected items carry a layer marker other than
    their directory's (`collected_layer_contradictions`): it does not read spellings at all, so
    a marker applied at collection through an alias, a bound method, a computed name or another
    module is named even when the source analysis saw nothing. A collection that fails is a
    problem too, since its items cannot be judged (the guard fails closed)."""
    root = Path(root)
    problems: list[str] = []
    for module in list_test_modules(root):
        layer = layer_of(module)
        if layer is None:
            problems.append(
                f"{module}: a test module outside tests/unit/, tests/component/<area>/ and tests/e2e/")
        elif layer == "component" and area_of(module) not in AREAS:
            problems.append(
                f"{module}: tests/component/ holds only the areas {', '.join(AREAS)}, not {area_of(module)!r}")
    for path in sorted(Path(root, "tests").rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        layer = layer_of(rel)
        if layer is None or "/." in rel or "__pycache__" in rel:
            continue
        others = [m for m in LAYER_MARKERS if m != layer]
        uses = _layer_marker_uses(path.read_text(encoding="utf-8", errors="replace"), others)
        for used, lineno in sorted(uses.items()):
            problems.append(f"{rel}:{lineno}: applies the {used} marker but lives under the {layer} layer")
    return problems


def collected_layer_contradictions(root: Path) -> list[str]:
    """One line per collected item, in a real `--collect-only` child session of the layer
    directories under `root`, that carries a layer marker other than its directory's by the
    end of collection -- read from pytest's own `iter_markers()` (tests/tier_dump.py), the same
    markers `-m` selects on. A collection that exits with errors is one problem naming them."""
    root = Path(root)
    modules = [rel for rel in list_test_modules(root) if layer_of(rel) is not None]
    if not modules:
        return []
    returncode, dump, output = _collect_dump(root, modules, "RALPHD_LAYER_DUMP")
    problems = []
    if returncode not in (0, 5) or dump is None:
        problems.append(
            f"tests/: the layout guard's collect-only session failed ({returncode}), so the "
            f"markers of its items cannot be judged:\n{output}")
    for nodeid, layers in sorted((dump or {}).items()):
        layer = layer_of(nodeid)
        for used in layers:
            if layer is not None and used != layer:
                problems.append(f"{nodeid}: carries the {used} marker at collection but lives "
                                f"under the {layer} layer")
    return problems


def _collect_dump(root: Path, modules: Iterable[str], variable: str) -> tuple[int, object, str]:
    """Run a `--collect-only` child session in `root` over `modules` with the tests/tier_dump.py
    plugin writing the dump `variable` names; its exit status, the parsed dump (None when it
    wrote none) and the tail of its output."""
    fd, dump_name = tempfile.mkstemp(prefix="marker-dump-", suffix=".json")
    os.close(fd)
    out = Path(dump_name)
    out.unlink()
    env = {k: v for k, v in os.environ.items()
           if k not in ("RALPHD_NOTIFIER_URL", "RALPHD_TIER_DUMP", "RALPHD_AMBIENT_DUMP",
                        "RALPHD_LAYER_DUMP")}
    env[variable] = str(out)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(TESTS_DIR)] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "--collect-only", "-p", "tier_dump",
             "-p", "no:cacheprovider", "-p", "no:randomly", "-p", "no:xdist", *COLLECT_PLAIN_ASSERT,
             f"--rootdir={root}", *sorted(modules)],
            cwd=str(root), capture_output=True, text=True, env=env, timeout=COLLECT_TIMEOUT_S)
        dump = json.loads(out.read_text(encoding="utf-8")) if out.exists() else None
        return proc.returncode, dump, f"{proc.stdout[-3000:]}\n{proc.stderr[-2000:]}"
    finally:
        out.unlink(missing_ok=True)


# --- the ambient marker's guard --------------------------------------------

AMBIENT_MARKER = "ambient"

# What an expression may evaluate to, as far as the guard cares (`_AmbientFlow`).
_PYTEST = "pytest"            # the pytest module
_PRIVATE = "_pytest.mark"     # `_pytest.mark` or `_pytest.mark.structures`
_PRIVATE_PKG = "_pytest"      # the `_pytest` package itself
_GEN = "generator"            # pytest's marker generator (`pytest.mark`, `MARK_GEN`)
_GEN_CLASS = "MarkGenerator"
_MARK_CLASS = "Mark"          # `Mark` or `MarkDecorator`
_MARK_OF = "mark:"            # `mark:<name>`: a marker (or a decorator holding one) named <name>
_NAMESPACE = "namespace"      # `vars(pytest)` / `pytest.__dict__` and the like
_SYS = "sys"
_SYS_MODULES = "sys.modules"
_ATTRGETTER = "attrgetter"
_IMPORTER = "importer"        # `__import__`, `importlib.import_module`
_GETATTR = "getattr"

_MODULE_KINDS = {"pytest": _PYTEST, "_pytest.mark": _PRIVATE,
                 "_pytest.mark.structures": _PRIVATE, "_pytest": _PRIVATE_PKG}
# Attribute name -> kind, per kind of owner.
_MEMBERS = {
    _PYTEST: {"mark": _GEN, "Mark": _MARK_CLASS, "MarkDecorator": _MARK_CLASS,
              "MarkGenerator": _GEN_CLASS},
    _PRIVATE: {"MARK_GEN": _GEN, "Mark": _MARK_CLASS, "MarkDecorator": _MARK_CLASS,
               "MarkGenerator": _GEN_CLASS, "structures": _PRIVATE},
    _PRIVATE_PKG: {"mark": _PRIVATE},
    _SYS: {"modules": _SYS_MODULES},
    "importlib": {"import_module": _IMPORTER},
    "operator": {"attrgetter": _ATTRGETTER},
}
_PLAIN_MODULES = {"pytest": _PYTEST, "sys": _SYS, "importlib": "importlib", "operator": "operator"}
_STRING_METHODS = {"lower": str.lower, "upper": str.upper, "strip": str.strip,
                   "casefold": str.casefold, "lstrip": str.lstrip, "rstrip": str.rstrip}
_STRING_LIMIT = 64


class _AmbientFlow:
    """A flow-insensitive value analysis of one module: for each name, the set of things it
    may hold (pytest, its marker generator, the `Mark` classes, an `ambient` marker, ...) and
    the strings it may hold. The guard then asks, for each expression, whether it may evaluate
    to a marker named `ambient` -- or named `target`, which the layout guard sets to each layer
    marker in turn (`_layer_marker_uses`). It does not match spellings: `pytest.mark.ambient`,
    `getattr(getattr(pytest, "mark"), NAME)`, `vars(pytest)["mark"].ambient` and
    `Mark(name="ambient", ...)` all reach the same kind through the same rules."""

    def __init__(self, tree: ast.AST, targets: tuple[str, ...] = (AMBIENT_MARKER,)):
        self.tree = tree
        self.targets = targets  # the marker names asked about (`ambient`, or layer markers)
        self.kinds: dict[str, set[str]] = {}
        self.strings: dict[str, set[str]] = {}
        self._bind_imports()
        grew = True
        while grew:
            grew = False
            for target, value in self._bindings():
                grew |= self._bind(target, value)

    # -- bindings ----------------------------------------------------------
    def _add(self, name: str, kinds: set[str], strings: set[str] | None) -> bool:
        grew = False
        if kinds - self.kinds.get(name, set()):
            self.kinds.setdefault(name, set()).update(kinds)
            grew = True
        if strings and (strings - self.strings.get(name, set())) \
                and len(self.strings.get(name, set())) < _STRING_LIMIT:
            self.strings.setdefault(name, set()).update(strings)
            grew = True
        return grew

    def _bind_imports(self) -> None:
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    if a.asname:
                        kind = _MODULE_KINDS.get(a.name) or _PLAIN_MODULES.get(a.name)
                        if kind:
                            self._add(a.asname, {kind}, None)
                    else:
                        head = a.name.split(".")[0]
                        kind = _PLAIN_MODULES.get(head) or (
                            _PRIVATE_PKG if head == "_pytest" else None)
                        if kind:
                            self._add(head, {kind}, None)
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                owner = _MODULE_KINDS.get(node.module)
                for a in node.names:
                    local = a.asname or a.name
                    if owner and a.name in _MEMBERS.get(owner, {}):
                        self._add(local, {_MEMBERS[owner][a.name]}, None)
                    elif node.module == "importlib" and a.name == "import_module":
                        self._add(local, {_IMPORTER}, None)
                    elif node.module == "operator" and a.name == "attrgetter":
                        self._add(local, {_ATTRGETTER}, None)
                    elif node.module == "sys" and a.name == "modules":
                        self._add(local, {_SYS_MODULES}, None)

    def _bindings(self) -> Iterable[tuple[ast.expr, ast.expr]]:
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    yield from self._pairs(target, node.value)
            elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
                yield node.target, node.value
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                args = node.args
                positional = args.posonlyargs + args.args
                for arg, default in zip(positional[len(positional) - len(args.defaults):],
                                        args.defaults):
                    yield ast.Name(id=arg.arg, ctx=ast.Store()), default
                for arg, default in zip(args.kwonlyargs, args.kw_defaults):
                    if default is not None:
                        yield ast.Name(id=arg.arg, ctx=ast.Store()), default
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if item.optional_vars is not None:
                        yield item.optional_vars, item.context_expr
            elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
                if isinstance(node.iter, (ast.List, ast.Tuple, ast.Set)):
                    for elt in node.iter.elts:
                        yield node.target, elt

    def _pairs(self, target: ast.expr, value: ast.expr) -> Iterable[tuple[ast.expr, ast.expr]]:
        if isinstance(target, (ast.Tuple, ast.List)) and isinstance(value, (ast.Tuple, ast.List)) \
                and len(target.elts) == len(value.elts):
            for t, v in zip(target.elts, value.elts):
                yield from self._pairs(t, v)
        else:
            yield target, value

    def _bind(self, target: ast.expr, value: ast.expr) -> bool:
        if not isinstance(target, ast.Name):
            return False
        kinds = self.kinds_of(value)
        strings = self.strings_of(value)
        return self._add(target.id, kinds, strings)

    # -- evaluation --------------------------------------------------------
    def strings_of(self, expr: ast.AST) -> set[str]:
        """The strings `expr` may evaluate to (empty when none is known)."""
        if isinstance(expr, ast.Constant):
            return {expr.value} if isinstance(expr.value, str) else set()
        if isinstance(expr, ast.Name):
            return set(self.strings.get(expr.id, ()))
        if isinstance(expr, ast.IfExp):
            return self.strings_of(expr.body) | self.strings_of(expr.orelse)
        if isinstance(expr, ast.BoolOp):
            return set().union(*(self.strings_of(v) for v in expr.values))
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
            return self._product([self.strings_of(expr.left), self.strings_of(expr.right)])
        if isinstance(expr, ast.JoinedStr):
            parts = []
            for v in expr.values:
                if isinstance(v, ast.FormattedValue):
                    if v.format_spec is not None or v.conversion not in (-1, 115):
                        return set()
                    parts.append(self.strings_of(v.value))
                else:
                    parts.append(self.strings_of(v))
            return self._product(parts)
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute):
            receiver = self.strings_of(expr.func.value)
            method = expr.func.attr
            if method in _STRING_METHODS and not expr.args:
                return {_STRING_METHODS[method](s) for s in receiver}
            if method == "join" and len(expr.args) == 1 \
                    and isinstance(expr.args[0], (ast.List, ast.Tuple)):
                parts = []
                for i, elt in enumerate(expr.args[0].elts):
                    if i:
                        parts.append(receiver)
                    parts.append(self.strings_of(elt))
                return self._product(parts)
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) \
                and expr.func.id == "str" and len(expr.args) == 1:
            return self.strings_of(expr.args[0])
        return set()

    @staticmethod
    def _product(parts: list[set[str]]) -> set[str]:
        out = {""}
        for part in parts:
            if not part:
                return set()
            out = {a + b for a in out for b in part}
            if len(out) > _STRING_LIMIT:
                return set()
        return out

    def _member(self, owner: set[str], name: str) -> set[str]:
        """What `<owner>.<name>` may be."""
        out: set[str] = set()
        for kind in owner:
            out.update(k for n, k in _MEMBERS.get(kind, {}).items() if n == name)
            if kind == _GEN and name in self.targets:
                out.add(_MARK_OF + name)
            if kind.startswith(_MARK_OF) and name in ("with_args", "mark", "combined_with"):
                out.add(kind)
            if kind == _NAMESPACE:
                out.update(self._member({_PYTEST, _PRIVATE}, name))
            if kind in (_PYTEST, _PRIVATE, _GEN) and name in ("__getattr__", "__getattribute__"):
                out.add(f"{_GETATTR}:{kind}")
            if kind in (_PYTEST, _PRIVATE) and name == "__dict__":
                out.add(_NAMESPACE)
        # Any `<x>.mark` / `<x>.MARK_GEN` is read as pytest's marker generator: an unknown
        # owner is far more often pytest under a spelling the analysis does not model.
        if name in ("mark", "MARK_GEN"):
            out.add(_GEN)
        return out

    def _attr_path(self, owner: set[str], dotted: str) -> set[str]:
        for name in dotted.split("."):
            owner = self._member(owner, name)
        return owner

    def kinds_of(self, expr: ast.AST) -> set[str]:
        if isinstance(expr, ast.Name):
            kinds = set(self.kinds.get(expr.id, ()))
            if expr.id == "__import__":
                kinds.add(_IMPORTER)
            elif expr.id == "getattr":
                kinds.add(_GETATTR)
            elif expr.id == "vars":
                kinds.add("vars")
            return kinds
        if isinstance(expr, ast.Attribute):
            return self._member(self.kinds_of(expr.value), expr.attr)
        if isinstance(expr, ast.Subscript):
            owner = self.kinds_of(expr.value)
            keys = self.strings_of(expr.slice)
            out: set[str] = set()
            for key in keys:
                if _SYS_MODULES in owner and key in _MODULE_KINDS:
                    out.add(_MODULE_KINDS[key])
                if _NAMESPACE in owner:
                    out.update(self._member({_NAMESPACE}, key))
            return out
        if isinstance(expr, (ast.IfExp,)):
            return self.kinds_of(expr.body) | self.kinds_of(expr.orelse)
        if isinstance(expr, ast.BoolOp):
            return set().union(*(self.kinds_of(v) for v in expr.values))
        if isinstance(expr, ast.NamedExpr):
            return self.kinds_of(expr.value)
        if isinstance(expr, ast.Call):
            return self._call(expr)
        return set()

    def _arg(self, call: ast.Call, index: int, keyword: str | None) -> ast.expr | None:
        if len(call.args) > index and not isinstance(call.args[index], ast.Starred):
            return call.args[index]
        for kw in call.keywords:
            if keyword is not None and kw.arg == keyword:
                return kw.value
        return None

    def _call(self, call: ast.Call) -> set[str]:
        func = self.kinds_of(call.func)
        out: set[str] = set()
        first = self._arg(call, 0, None)
        if _GETATTR in func and len(call.args) >= 2:
            owner = self.kinds_of(call.args[0])
            for name in self.strings_of(call.args[1]):
                out |= self._member(owner, name)
        for kind in func:
            if kind.startswith(_GETATTR + ":") and first is not None:
                for name in self.strings_of(first):
                    out |= self._member({kind.split(":", 1)[1]}, name)
        if _IMPORTER in func and first is not None:
            out.update(_MODULE_KINDS[s] for s in self.strings_of(first) if s in _MODULE_KINDS)
        if "vars" in func and first is not None and self.kinds_of(first) & {_PYTEST, _PRIVATE}:
            out.add(_NAMESPACE)
        if _GEN_CLASS in func:
            out.add(_GEN)
        if _MARK_CLASS in func:
            name = self._arg(call, 0, "name")
            if name is not None:
                out.update(_MARK_OF + t for t in self.targets if t in self.strings_of(name))
            held = self._arg(call, 0, "mark")
            if held is not None:
                out.update(k for k in self.kinds_of(held) if k.startswith(_MARK_OF))
        # `@pytest.mark.ambient(...)`, `.with_args(...)`
        out.update(k for k in func if k.startswith(_MARK_OF))
        if _ATTRGETTER in func:
            out.add(_ATTRGETTER + ":" + "|".join(sorted(self.strings_of(first)))
                    if first is not None else _ATTRGETTER)
        for kind in func:
            if kind.startswith(_ATTRGETTER + ":") and first is not None:
                owner = self.kinds_of(first)
                for dotted in filter(None, kind.split(":", 1)[1].split("|")):
                    out |= self._attr_path(owner, dotted)
        return out

    # -- the question --------------------------------------------------------
    def marker_lines(self) -> dict[str, list[int]]:
        """Target marker name -> the lines holding an expression that may evaluate to a marker
        of that name, or a call to `add_marker` / `applymarker` handed that name (positionally
        or as `marker=`). Only targets with at least one line appear."""
        lines: dict[str, set[int]] = {}
        for node in ast.walk(self.tree):
            if not isinstance(node, (ast.Attribute, ast.Call, ast.Subscript)):
                continue
            for kind in self.kinds_of(node):
                if kind.startswith(_MARK_OF):
                    lines.setdefault(kind[len(_MARK_OF):], set()).add(node.lineno)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                    and node.func.attr in ("add_marker", "applymarker"):
                marker = self._arg(node, 0, "marker")
                if marker is not None:
                    for name in self.strings_of(marker) & set(self.targets):
                        lines.setdefault(name, set()).add(node.lineno)
        return {name: sorted(found) for name, found in lines.items()}

    def ambient_lines(self) -> list[int]:
        """The lines that apply the `ambient` marker (see `marker_lines`)."""
        return self.marker_lines().get(AMBIENT_MARKER, [])


def _ambient_uses(tree: ast.AST) -> list[int]:
    """Line numbers where a module applies the `ambient` marker (see `_AmbientFlow`)."""
    return _AmbientFlow(tree).ambient_lines()


def ambient_marker_problems(root: Path) -> list[str]:
    """One line per module outside tests/e2e/ that applies the `ambient` marker. The marker opts a
    test out of the hermetic environment fixture and only an e2e test may do that.

    Two layers, and the second is the authority. The source analysis (`_AmbientFlow`) names the
    line, in a test module or a conftest.py, however pytest's marker generator is reached. Then a
    real `--collect-only` child session of the same modules asks pytest itself which collected
    items carry the marker (`collected_ambient_carriers`): whatever spelling applied it at
    collection -- a name built from a dict, a call, another module -- a module whose items carry it
    is named even when the source analysis saw nothing there. A marker applied only at run time
    (from a fixture or the body) is caught by `ambient_marker_runtime_problem`, from the
    teardown report hook in tests/conftest.py."""
    problems = []
    flagged: set[str] = set()
    below = [rel for rel in list_test_modules(root, conftest=True) if layer_of(rel) != "e2e"]
    for rel in below:
        try:
            tree = ast.parse((Path(root) / rel).read_text(encoding="utf-8"), filename=rel)
        except SyntaxError:
            continue
        for lineno in _ambient_uses(tree):
            flagged.add(rel)
            problems.append(
                f"{rel}:{lineno}: the `{AMBIENT_MARKER}` marker is for tests under "
                f"tests/e2e/ only (below it the hermetic fixture ignores it): remove it")
    modules = [rel for rel in below if is_test_module(Path(rel).name)]
    seen: set[str] = set()
    for nodeid in collected_ambient_carriers(root, modules):
        module = nodeid.split("::", 1)[0]
        if layer_of(nodeid) == "e2e" or module in flagged or module in seen:
            continue
        seen.add(module)
        problems.append(
            f"{module}: {nodeid} carries the `{AMBIENT_MARKER}` marker at collection, which is "
            f"for tests under tests/e2e/ only (below it the hermetic fixture ignores it): remove it")
    return problems


def collected_ambient_carriers(root: Path, modules: Iterable[str]) -> list[str]:
    """The node ids, among the items a real `--collect-only` child session in `root` collects
    from `modules`, that carry the `ambient` marker by the end of collection -- read from pytest's
    own `iter_markers()` (the plugin is tests/tier_dump.py), so no spelling is involved."""
    modules = sorted(modules)
    if not modules:
        return []
    returncode, dump, output = _collect_dump(root, modules, "RALPHD_AMBIENT_DUMP")
    if dump is None:
        raise AssertionError(f"collect-only in {root} wrote no ambient dump ({returncode}):\n{output}")
    return list(dump)


def ambient_marker_runtime_problem(nodeid: str, has_marker: bool) -> str | None:
    """The teardown report hook's check (tests/conftest.py): a test outside tests/e2e/ that
    carries the `ambient` marker by the end of its run -- applied however it was spelt, since
    pytest itself reports it, and whether the test passed, failed or was skipped -- fails,
    naming its module."""
    if not has_marker or layer_of(nodeid) == "e2e":
        return None
    module = nodeid.split("::", 1)[0]
    return (f"{module}: carries the `{AMBIENT_MARKER}` marker, which is for tests under "
            f"tests/e2e/ only (below it the hermetic fixture ignores it): remove it")


def timeout_widening_runtime_problem(nodeid: str, timeout: float | None, func_only: bool | None,
                                     allowed: float) -> str | None:
    """The runtime check of tests/conftest.py's report hooks (F.3): a test outside tests/e2e/ whose
    enforced deadline in a phase -- the shortest of the timers pytest-timeout armed for it that still
    run, read from the timers themselves, so neither the spelling that applied the marker nor a later
    change to it plays a part -- is longer than `allowed` (its lane's bound, pyproject's global
    `timeout` or the nightly lane's, times the agent class's wait scale) fails, naming its module.
    No running timer (None) and `func_only=True` (fixture time outside the bound) are both longer
    deadlines."""
    if layer_of(nodeid) == "e2e":
        return None
    module = nodeid.split("::", 1)[0]
    if not timeout:
        stated = "no pytest-timeout bound"
    elif float(timeout) > allowed + 1e-6:
        stated = f"a {float(timeout):g} s pytest-timeout bound"
    elif func_only:
        stated = "a pytest-timeout bound with func_only=True (fixture time outside it)"
    else:
        return None
    return (f"{module}: {nodeid.split('::', 1)[-1]} runs with {stated}, above the {allowed:g} s "
            f"its lane allows (pyproject `timeout`, or the nightly lane's bound, times "
            f"RALPHD_TEST_WAIT_SCALE) below tests/e2e/: remove the mark, a slower agent gets its "
            f"time from the scale")


def timeout_interference_runtime_problem(nodeid: str, when: str, events: list, allowed: float,
                                         slack: float = 0.0) -> str | None:
    """The second half of the runtime check (F.3): `events` are the calls a test or fixture made, inside
    one phase (`when`: setup, call or teardown), that change the process interval timer or its SIGALRM
    handler -- pytest-timeout's own arming and cancelling are not among them. Each is `(kind, deadline)`:
    `cancelled` (the interval timer was stopped), `displaced` (another handler took the SIGALRM slot),
    `masked` (the main thread blocked SIGALRM, so the timer's expiry is held back) or `arm` (re-armed,
    `deadline` seconds counted from when the bound running at the phase's start was armed). A timer that
    was interrupted inside the phase did not bound all of it, however it was put back before the phase
    ended, and a re-arm beyond `allowed` widened it for as long as it stood. A node in tests/e2e/ is not
    judged."""
    if layer_of(nodeid) == "e2e":
        return None
    stated = None
    for kind, deadline in events:
        if kind == "cancelled":
            stated = "cancelled the pytest-timeout interval timer"
        elif kind == "displaced":
            stated = "replaced the SIGALRM handler pytest-timeout installed"
        elif kind == "masked":
            stated = "blocked SIGALRM, the signal pytest-timeout's interval timer delivers,"
        elif kind == "arm" and deadline is not None and deadline > allowed + slack + 1e-6:
            stated = f"re-armed the interval timer to a {deadline:g} s deadline"
        if stated:
            break
    if stated is None:
        return None
    module = nodeid.split("::", 1)[0]
    return (f"{module}: {nodeid.split('::', 1)[-1]} {stated} during {when}, beyond the {allowed:g} s its lane "
            f"allows or interrupting it (restoring it before the phase ended does not undo that): below "
            f"tests/e2e/ the pytest-timeout bound must stay armed and within the limit through each phase")
