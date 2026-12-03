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

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent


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
             "-p", "no:cacheprovider", "-p", "no:randomly"],
            cwd=root, capture_output=True, text=True, env=env, timeout=600)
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


def list_test_modules(root: Path) -> list[str]:
    """Every pytest test module anywhere in the checkout at <root> (generated and third-party
    trees excepted, see the rules above `TOOL_OWNED_DIRS`), as sorted posix paths."""
    root = Path(root)
    listing = _git_listing(root)
    if listing is not None:
        tracked, untracked = listing
        found = {rel for rel in tracked
                 if is_test_module(rel.rsplit("/", 1)[-1]) and (root / rel).is_file()}
        tracked_dirs = _tracked_dirs(tracked)
        found |= {rel for rel in untracked
                  if is_test_module(rel.rsplit("/", 1)[-1]) and (root / rel).is_file()
                  and not _in_generated_tree(rel, root, tracked_dirs)}
        return sorted(found)
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        at_root = here == root
        dirnames[:] = [d for d in dirnames if not is_generated_dir(here / d, at_root=at_root)]
        for name in filenames:
            if is_test_module(name):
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


def _layer_marker_uses(source: str) -> set[str]:
    """Layer marker names applied anywhere in a source file as `<x>.mark.<layer>`
    (a decorator, a `pytestmark`, a parametrize `marks=`, a call)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    return {
        node.attr for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and node.attr in LAYER_MARKERS
        and isinstance(node.value, ast.Attribute) and node.value.attr == "mark"
    }


def layout_problems(root: Path) -> list[str]:
    """Every way the tree at `root` breaks the layout rule: a test module found by the scan
    of the checkout outside tests/unit/, tests/component/<area>/ and tests/e2e/, a component
    module outside the nine areas, and a layer marker that contradicts the directory."""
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
        for used in sorted(_layer_marker_uses(path.read_text(encoding="utf-8", errors="replace")) - {layer}):
            problems.append(f"{rel}: applies the {used} marker but lives under the {layer} layer")
    return problems


# --- the ambient marker's guard --------------------------------------------

AMBIENT_MARKER = "ambient"


def _mark_generators(tree: ast.AST) -> tuple[set[str], set[str]]:
    """The names a module binds to pytest itself and to pytest's marker generator
    (`import pytest as pt`, `from pytest import mark as m`, `m = pt.mark`, and the
    internal `MARK_GEN`), found by looping the bindings until no new name appears."""
    modules: set[str] = set()
    marks: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update((a.asname or a.name) for a in node.names if a.name == "pytest")
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for a in node.names:
                if node.module == "pytest" and a.name == "mark":
                    marks.add(a.asname or a.name)
                elif node.module.startswith("_pytest.mark") and a.name == "MARK_GEN":
                    marks.add(a.asname or a.name)
                elif node.module == "_pytest" and a.name == "mark":
                    modules.add(a.asname or a.name)

    def is_mark(expr: ast.AST) -> bool:
        if isinstance(expr, ast.Name):
            return expr.id in marks
        if isinstance(expr, ast.Attribute):
            return expr.attr in ("mark", "MARK_GEN")
        return False

    grew = True
    while grew:
        grew = False
        for node in ast.walk(tree):
            targets: list[ast.expr] = []
            value = None
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
                targets, value = [node.target], node.value
            if value is None:
                continue
            for target in targets:
                if not isinstance(target, ast.Name):
                    continue
                if isinstance(value, ast.Name) and value.id in modules and target.id not in modules:
                    modules.add(target.id)
                    grew = True
                if is_mark(value) and target.id not in marks:
                    marks.add(target.id)
                    grew = True
    return modules, marks


def _ambient_uses(tree: ast.AST) -> list[int]:
    """Line numbers where a module applies the `ambient` marker by any spelling the
    fixture's `get_closest_marker("ambient")` would see: `<mark>.ambient` where `<mark>`
    is pytest's marker generator under any alias, `getattr(<mark>, "ambient")`, and the
    dynamic `add_marker` / `applymarker` given the name, or a marker object built by hand."""
    _modules, marks = _mark_generators(tree)

    def is_mark(expr: ast.AST) -> bool:
        if isinstance(expr, ast.Name):
            return expr.id in marks
        return isinstance(expr, ast.Attribute) and expr.attr in ("mark", "MARK_GEN")

    def names_ambient(expr: ast.AST) -> bool:
        return isinstance(expr, ast.Constant) and expr.value == AMBIENT_MARKER

    lines = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == AMBIENT_MARKER and is_mark(node.value):
            lines.append(node.lineno)
        elif isinstance(node, ast.Call):
            func = node.func
            callee = func.id if isinstance(func, ast.Name) else (
                func.attr if isinstance(func, ast.Attribute) else "")
            first = node.args[0] if node.args else None
            if (callee == "getattr" and len(node.args) >= 2
                    and is_mark(node.args[0]) and names_ambient(node.args[1])):
                lines.append(node.lineno)
            elif callee in ("add_marker", "applymarker", "Mark", "MarkDecorator") and first is not None \
                    and names_ambient(first):
                lines.append(node.lineno)
    return sorted(set(lines))


def ambient_marker_problems(root: Path) -> list[str]:
    """One line per use of the `ambient` marker, however pytest's marker generator is
    imported or aliased, in a test module outside tests/e2e/. The marker opts a test out of
    the hermetic environment fixture and only an e2e test may do that."""
    problems = []
    for rel in list_test_modules(root):
        if layer_of(rel) == "e2e":
            continue
        try:
            tree = ast.parse((Path(root) / rel).read_text(encoding="utf-8"), filename=rel)
        except SyntaxError:
            continue
        for lineno in _ambient_uses(tree):
            problems.append(
                f"{rel}:{lineno}: the `{AMBIENT_MARKER}` marker is for tests under "
                f"tests/e2e/ only (below it the hermetic fixture ignores it): remove it")
    return problems
