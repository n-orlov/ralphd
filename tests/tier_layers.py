"""The layer scaffolding of the test suite: directory-derived layer markers, the area
table and the layout guard's core.

Stdlib only, so tests/conftest.py, the guard modules under tests/component/docs/ and the
planted trees those guards are proven against can all import it. The behaviour is described
in docs/testing.md ("The three layers", "The layout guard").

Two facts live here and nowhere else:

* the layer a module belongs to is a function of its path alone (`layer_of`);
* the layout guard's own scan of the checkout (`list_test_modules`, generated and third-party
  trees excepted) defines the module set: a test module outside tests/unit/, tests/component/<area>/ and tests/e2e/ is a
  problem, with no exemption (`layout_problems`).
"""

from __future__ import annotations

import ast
import configparser
import functools
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import zlib
from collections.abc import Iterable, Mapping
from pathlib import Path

LAYER_MARKERS = ("unit", "component", "e2e")
# The fixed set of component areas (PRD Decision 3). The table that maps a
# package path to an area is tests/data/layers/area-table.json.
AREAS = (
    "engine", "judges", "spend", "cli", "hub",
    "container", "distributed", "docs", "install",
)
# The lane markers are applied by hand to the nodes that need them; the layers are derived.
LANE_MARKERS = ("docker", "browser", "nightly")

DATA_DIR = Path("tests") / "data" / "layers"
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
# tests/component/docs/test_collection_timeout_guard.py fails a module below e2e that states one.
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


# --- data files -------------------------------------------------------------

def _data_dir(root: Path) -> Path:
    return Path(root) / DATA_DIR


def read_lines(path: Path) -> list[str]:
    if not path.is_file():
        return []
    return [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def entry_key(line: str) -> str:
    """The entry a ratchet-data line names: the text before a trailing `# tag` comment."""
    return line.split("#", 1)[0].strip()


def read_entries(path: Path) -> list[str]:
    """The entries of a ratchet data file, one per line, each without its `# tag` comment
    (`# area: <area>`, `# needs: engine-clock`); a blank or comment-only line holds none."""
    return [key for key in (entry_key(ln) for ln in read_lines(path)) if key]


# --- the collected markers --------------------------------------------------

def collect_membership(root: Path) -> dict[str, list[str]]:
    """node id -> its lane and layer markers, from a real `--collect-only`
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


def _all_nodes(tree: ast.AST) -> list[ast.AST]:
    """`list(ast.walk(tree))`, the same nodes in the same order, without its generators: the walks
    over every module are a large part of the guard's time."""
    nodes = [tree]
    for node in nodes:  # the list grows while it is read: breadth first, as `ast.walk` goes
        for name in node._fields:
            value = getattr(node, name, None)
            if value.__class__ is list:
                for item in value:
                    if isinstance(item, ast.AST):
                        nodes.append(item)
            elif isinstance(value, ast.AST):
                nodes.append(value)
    return nodes


def _layer_marker_uses(source: str, markers: Iterable[str] = LAYER_MARKERS,
                       findings: dict | None = None) -> dict[str, int]:
    """Layer marker name -> the first line that applies it, for each of `markers` a source
    file applies anywhere (a decorator, a `pytestmark`, a parametrize `marks=`, a call,
    `add_marker`). The question is the ambient guard's (`_AmbientFlow`), asked of each layer
    marker: it follows values, not spellings, so `pytest.mark.e2e`, `from pytest import mark`
    then `mark.e2e`, `MARK_GEN.e2e`, `getattr(pytest.mark, "e2e")`, `Mark("e2e", (), {})` and
    a name bound to any of them all reach the same answer. The lint lane runs this with the
    standard library only (ci/check_layout.py).

    `findings`, when given, takes this module's `_python_findings` under its source text, read
    from the same parse and the same walk, for `retired_tier_problems` not to repeat them."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}
    flow = _AmbientFlow(tree, targets=tuple(markers))
    if findings is not None:
        findings[source] = _node_findings(flow._nodes)
    found = flow.marker_lines()
    return {marker: lines[0] for marker, lines in found.items()}


def layout_part(rel_path: str, count: int) -> int:
    """Which of `count` parts of the layout scan holds a file: a function of its path alone, the
    same in every process, so a file added later falls into one part without being listed."""
    return zlib.crc32(rel_path.encode("utf-8", "surrogateescape")) % count


def _files_of_part(files: list[str], part: tuple[int, int] | None) -> list[str]:
    if part is None:
        return files
    index, count = part
    return [rel for rel in files if layout_part(rel, count) == index]


def _marker_rule_files(root: Path) -> list[str]:
    """The files the layer-marker rule reads: every Python file of a layer under tests/."""
    rels = (path.relative_to(root).as_posix() for path in sorted(Path(root, "tests").rglob("*.py")))
    return [rel for rel in rels
            if layer_of(rel) is not None and "/." not in rel and "__pycache__" not in rel]


def layout_scan(root: Path, part: tuple[int, int] | None = None) -> dict[str, list[str]]:
    """The files `layout_problems(root, part)` puts each rule to: the test modules whose place is
    judged (`modules`), the files read for layer markers (`markers`) and the files read for a
    retired tier (`retired_tiers`). `part` is (index, count), see `layout_problems`."""
    root = Path(root)
    return {"modules": _files_of_part(list_test_modules(root), part),
            "markers": _files_of_part(_marker_rule_files(root), part),
            "retired_tiers": _files_of_part(_retired_tier_files(root), part)}


def layout_problems(root: Path, part: tuple[int, int] | None = None) -> list[str]:
    """Every way the tree at `root` breaks the layout rule: a test module found by the scan
    of the checkout outside tests/unit/, tests/component/<area>/ and tests/e2e/, a component
    module outside the nine areas, a layer marker that contradicts the directory, and a selection or
    a declaration of a retired tier (`retired_tier_problems`).

    The layer-marker question has two layers, like the ambient guard's, and the second is the
    authority. This one, the source analysis (`_layer_marker_uses`), names the line in a test
    module or a conftest.py, standard library only. Then a real `--collect-only` child session
    of the layer directories (`ci/check_layout.py --collect`, run by the lint lane too) asks
    pytest itself which collected items carry a layer marker other than
    their directory's (`collected_layer_contradictions`): it does not read spellings at all, so
    a marker applied at collection through an alias, a bound method, a computed name or another
    module is named even when the source analysis saw nothing. A collection that fails is a
    problem too, since its items cannot be judged (the guard fails closed).

    Without `part` this is the whole scan (ci/check_layout.py). `part`, as (index, count), puts
    every rule above to the files of that one part alone (`layout_part`): every rule judges one
    file at a time, so the `count` parts together give the lines of the whole scan."""
    root = Path(root)
    problems: list[str] = []
    findings: dict = {}  # source text -> its `_python_findings`, parsed and walked once
    for module in _files_of_part(list_test_modules(root), part):
        layer = layer_of(module)
        if layer is None:
            problems.append(
                f"{module}: a test module outside tests/unit/, tests/component/<area>/ and tests/e2e/")
        elif layer == "component" and area_of(module) not in AREAS:
            problems.append(
                f"{module}: tests/component/ holds only the areas {', '.join(AREAS)}, not {area_of(module)!r}")
    for rel in _files_of_part(_marker_rule_files(root), part):
        layer = layer_of(rel)
        others = [m for m in LAYER_MARKERS if m != layer]
        source = (root / rel).read_text(encoding="utf-8", errors="replace")
        uses = _layer_marker_uses(source, others, findings)
        for used, lineno in sorted(uses.items()):
            problems.append(f"{rel}:{lineno}: applies the {used} marker but lives under the {layer} layer")
    problems.extend(retired_tier_problems(root, findings, part))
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


# A module named on pytest's command line has its directory listed again for every such module:
# pytest does not deduplicate a directory's collection when the next path part is a file given
# directly, so N modules of one directory build N x N file nodes (about 90,000 for the 667 modules
# below e2e, most of the child's cost). `_collect_dump` names the modules' common directory instead
# and hands the tests/tier_dump.py plugin the module list (RALPHD_COLLECT_MODULES): its
# `pytest_ignore_collect` collects exactly those modules and the directories that lead to them, the
# way naming them would (an ignore rule never drops one) and nothing else (a sibling module is
# never imported). A path that is not an existing test module is still named directly.
COLLECT_MODULES_VARIABLE = "RALPHD_COLLECT_MODULES"


def _collect_args(root: Path, modules: list[str]) -> tuple[list[str], list[str]]:
    """The command-line paths of a collect-only child over `modules` (relative to `root`), and the
    modules the plugin restricts the collection of those paths to (empty: no restriction)."""
    listed = [m for m in modules if is_test_module(Path(m).name) and (Path(root) / m).is_file()]
    named = [m for m in modules if m not in set(listed)]
    if not listed:
        return named, []
    common = os.path.commonpath([os.path.dirname(os.path.normpath(m)) or "." for m in listed])
    return [common or ".", *named], listed


def _collect_dump(root: Path, modules: Iterable[str], variable: str) -> tuple[int, object, str]:
    """Run a `--collect-only` child session in `root` over `modules` with the tests/tier_dump.py
    plugin writing the dump `variable` names; its exit status, the parsed dump (None when it
    wrote none) and the tail of its output. The child collects exactly `modules`, from their
    common directory (`_collect_args`)."""
    fd, dump_name = tempfile.mkstemp(prefix="marker-dump-", suffix=".json")
    os.close(fd)
    out = Path(dump_name)
    out.unlink()
    fd, list_name = tempfile.mkstemp(prefix="collect-modules-", suffix=".txt")
    os.close(fd)
    listing = Path(list_name)
    args, listed = _collect_args(root, sorted(modules))
    listing.write_text("".join(f"{m}\n" for m in listed), encoding="utf-8")
    env = {k: v for k, v in os.environ.items()
           if k not in ("RALPHD_NOTIFIER_URL", "RALPHD_TIER_DUMP", "RALPHD_AMBIENT_DUMP",
                        "RALPHD_LAYER_DUMP", COLLECT_MODULES_VARIABLE)}
    env[variable] = str(out)
    if listed:
        env[COLLECT_MODULES_VARIABLE] = str(listing)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(TESTS_DIR)] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "--collect-only", "-p", "tier_dump",
             "-p", "no:cacheprovider", "-p", "no:randomly", "-p", "no:xdist", *COLLECT_PLAIN_ASSERT,
             f"--rootdir={root}", *args],
            cwd=str(root), capture_output=True, text=True, env=env, timeout=COLLECT_TIMEOUT_S)
        dump = json.loads(out.read_text(encoding="utf-8")) if out.exists() else None
        return proc.returncode, dump, f"{proc.stdout[-3000:]}\n{proc.stderr[-2000:]}"
    finally:
        out.unlink(missing_ok=True)
        listing.unlink(missing_ok=True)


# --- the retired tiers' guard -----------------------------------------------
# `smoke` and `fast` were derived tiers; they are gone, and a selection names a layer, an area
# or a lane (`docker`, `browser`, `nightly`). The guard reads every first-party text file of the
# checkout (the layout guard's own file listing) outside docs/prds/, where earlier versions'
# requirement documents keep their history, and names a line that selects by either name through
# the `-m` flag, or declares either as a marker (an ini or pyproject entry, an
# `addinivalue_line`, a `pytest.mark.<name>` use). It also holds their replacement to its word: a
# `-m` selection annotated "outside the lanes" (on its own line or the line above) excludes every
# lane marker, so a recipe that calls `not docker and not browser` everything outside the lanes,
# while it still collects the `nightly` nodes, is named.
#
# A selection is found by decoding first and matching second: a shell script is read whole into the
# commands bash makes of it (a quote spans lines, touching quoted fragments are one word), any other
# file's logical lines are split into the words bash makes of each (continuations joined, quotes and
# `$'...'` resolved) and into its comma-separated argv lists of literals, the `-m` option and
# its value are looked for among those decoded words only, and the value is read as the pytest mark
# expression it is, so a retired name counts only where it names a marker (`docker(mode='fast')`
# names `docker`; `mode` and `'fast'` are a keyword and its value). No pattern is matched against
# the raw text of a line to decide that it holds an option.

RETIRED_TIERS = ("smoke", "fast")
_TIER_NAMES = "|".join(RETIRED_TIERS)
_TIER_DECLARATIONS = (
    re.compile(rf"\bmark\.({_TIER_NAMES})\b"),
    re.compile(rf"(?m)^[ \t]*[\"']?({_TIER_NAMES})[\"']?[ \t]*:[ \t]"),
    re.compile(rf"(?:\\n|\n)[ \t]*({_TIER_NAMES}):[ \t]"),
    re.compile(rf"[\"']markers[\"']\s*,\s*[\"']({_TIER_NAMES})\b"),
    re.compile(rf"markers\s*=\s*\[?\s*[\"']({_TIER_NAMES})\b"),
)
# A marker entry as pytest reads it: `<name>` or `<name>: <description>`, in any position of the
# `markers` list (an array of strings, or an ini value with one entry per indented line).
_TIER_ENTRY = re.compile(rf"^\s*({_TIER_NAMES})\s*(?::|$)")
# The `markers` key, bare or quoted (a TOML key may be `"markers"` or `'markers'`, alone or as the
# last part of a dotted key), before an array value or an ini / TOML string value.
_MARKERS_ARRAY = re.compile(r"""\bmarkers["']?\s*[=:]\s*\[""")
_MARKERS_INI = re.compile(
    r"""(?m)^[ \t]*(?:(?:[\w-]+|"[^"\n]*"|'[^'\n]*')[ \t]*\.[ \t]*)*["']?markers["']?[ \t]*[=:][ \t]*""")
_OUTSIDE_THE_LANES = re.compile(r"\boutside\s+the\s+lanes\b", re.IGNORECASE)
_TIER_SCAN_LIMIT = 2_000_000
RETIRED_TIER_EXEMPT_PREFIXES = ("docs/prds/",)


# Three facts about the readings below let most of a checkout skip the decoding, with the same
# findings. No reading makes a character it was not given except from a backslash escape, so a word
# starting with `-` (every option) needs a `-` or a backslash in what is decoded. Without a
# backslash, decoding only drops quotes and `$`, so a word naming a retired tier needs the name in
# the text with those dropped. The declaration patterns spell the name out as it stands. These
# only say what a text cannot hold; whether it holds it is read from the decoded words.
_QUOTING = str.maketrans("", "", "'\"$")


def _may_hold_an_option(text: str) -> bool:
    return "-" in text or "\\" in text


def _spells_a_retired_name(text: str) -> bool:
    return any(map(text.__contains__, RETIRED_TIERS))


def _may_name_a_retired_tier(text: str) -> bool:
    """Whether some word decoded from `text` may name a retired tier."""
    return "\\" in text or _spells_a_retired_name(text.translate(_QUOTING))


def _retired_tier_files(root: Path) -> list[str]:
    """Every first-party file of the checkout at <root>, the retired-tier rule's candidates."""
    root = Path(root)
    listing = _git_listing(root)
    if listing is not None:
        tracked, untracked = listing
        tracked_dirs = _tracked_dirs(tracked)
        files = sorted(tracked | {rel for rel in untracked
                                   if not _in_generated_tree(rel, root, tracked_dirs)})
    else:
        files = []
        for dirpath, dirnames, filenames in os.walk(root):
            here = Path(dirpath)
            dirnames[:] = [d for d in dirnames
                           if not is_generated_dir(here / d, at_root=here == root)]
            files.extend((here / name).relative_to(root).as_posix() for name in filenames)
        files.sort()
    return files


def retired_tier_problems(root: Path, findings: Mapping | None = None,
                          part: tuple[int, int] | None = None) -> list[str]:
    """One line per place in a first-party text file outside docs/prds/ that selects by a retired
    tier name through `-m` (alone or inside an expression), declares either as a marker, or
    annotates a `-m` selection as "outside the lanes" while it keeps a lane (`LANE_MARKERS`).
    `findings` holds the `_python_findings` already read, by source text. `part` restricts the
    files read to one part of the layout scan (`layout_problems`)."""
    root = Path(root)
    problems: list[str] = []
    for rel in _files_of_part(_retired_tier_files(root), part):
        if rel.startswith(RETIRED_TIER_EXEMPT_PREFIXES):
            continue
        path = root / rel
        try:
            if not path.is_file() or path.stat().st_size > _TIER_SCAN_LIMIT:
                continue
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        annotated = bool(_OUTSIDE_THE_LANES.search(text))
        shell = is_shell_script(rel, text)
        commands = _script_problems(rel, text, annotated) if shell else {}
        carried = False  # an annotation on a line of its own covers the next logical line's selection
        reported: set[int] = set()
        for number, readings in _logical_lines(text):
            line = readings[0]
            outside = annotated and (carried or bool(_OUTSIDE_THE_LANES.search(line)))
            lane_selection = False
            named: list[str] = commands.pop(number, [])  # once each, whatever reading found them
            for reading in readings:
                # a script's selections are its commands', read whole above
                # (a lane selection matters only to an annotation, whatever names it holds)
                if not shell and _may_hold_an_option(reading) and (annotated or _may_name_a_retired_tier(reading)):
                    words = _shell_words(reading)
                    for expr in _line_expressions(reading, words):
                        extra, lane = _expression_problems(rel, number, expr, outside)
                        named += extra
                        lane_selection = lane_selection or lane
                    for names in _override_declarations(words):
                        named.append(f"{rel}:{number}: declares the retired {names} marker")
                for declaration in _TIER_DECLARATIONS if _spells_a_retired_name(reading) else ():
                    found = declaration.search(reading)
                    if found:
                        named.append(f"{rel}:{number}: declares the retired {found.group(1)} marker")
                        break
            carried = annotated and bool(_OUTSIDE_THE_LANES.search(line)) and not lane_selection
            unique = list(dict.fromkeys(named))
            if any("the retired" in problem for problem in unique):
                reported.add(number)
            problems.extend(unique)
        for number, named in sorted(commands.items()):
            reported.add(number)
            problems.extend(dict.fromkeys(named))
        for match in () if shell else _WRAPPED_ARGV.finditer(text):
            names = _retired_names(_ansi_c(match.group("expr")))
            number = text.count("\n", 0, match.start()) + 1
            if names and number not in reported:
                problems.append(f"{rel}:{number}: selects by the retired {'/'.join(names)} tier "
                                "(-m): select by layer, area or lane marker")
        for number, name in _declared_marker_entries(text):
            if number not in reported:
                problems.append(f"{rel}:{number}: declares the retired {name} marker")
                reported.add(number)
        problems.extend(_parsed_problems(rel, text, [p for p in problems if p.startswith(f"{rel}:")],
                                         findings))
    return problems


def _expression_problems(rel: str, number: int, expr: str, outside: bool) -> tuple[list[str], bool]:
    """The problems of one `-m` expression at line `number`, and whether it selects by a lane: a
    retired name it references as a marker, and, `outside` the lanes, a lane it keeps."""
    named: list[str] = []
    names = _retired_names(expr)
    if names:
        named.append(f"{rel}:{number}: selects by the retired {'/'.join(names)} tier "
                     "(-m): select by layer, area or lane marker")
    references = _marker_references(expr)
    if not any(name in LANE_MARKERS for name, _ in references):
        return named, False  # `python -m pytest`, a layer or an area: not a lane selection
    excluded = {name for name, negated in references if negated}
    kept = [lane for lane in LANE_MARKERS if lane not in excluded]
    if outside and kept:
        named.append(f"{rel}:{number}: an 'outside the lanes' selection (-m) keeps the "
                     f"{'/'.join(kept)} lane: exclude {' and '.join(LANE_MARKERS)}")
    return named, True


def _script_problems(rel: str, text: str, annotated: bool) -> dict[int, list[str]]:
    """The problems of a shell script's commands, read whole as bash reads the script, by the line
    each command starts on: its `-m` selections and its `-o markers=...` registrations. An
    'outside the lanes' annotation covers a command on its lines, or the next command when the
    annotation's line holds no lane selection."""
    rows = text.split("\n")

    def annotation(number: int) -> bool:
        return annotated and 0 < number <= len(rows) and bool(_OUTSIDE_THE_LANES.search(rows[number - 1]))

    found: dict[int, list[str]] = {}
    lane_lines: set[int] = set()
    for first, last, words in _shell_commands(text):
        outside = any(annotation(number) for number in range(first, last + 1)) \
            or (annotation(first - 1) and first - 1 not in lane_lines)
        for expr in _argv_expressions(words):
            named, lane = _expression_problems(rel, first, expr, outside)
            found.setdefault(first, []).extend(named)
            if lane:
                lane_lines.update(range(first, last + 1))
        for names in _override_declarations(words):
            found.setdefault(first, []).append(f"{rel}:{first}: declares the retired {names} marker")
    return {number: named for number, named in found.items() if named}


# --- reading a file as the tool that runs it does -------------------------------
# The line readings above find a retired name as text. A tool reads more than text: bash removes
# quotes and joins the pieces of a word (`'fa'"st"` is one word, `fast`), pytest's short options
# combine (`-qm <expr>`), TOML and ini files have string syntaxes of their own (`"""..."""`,
# `'''...'''`, `\uXXXX` escapes, inline tables) and Python joins adjacent string literals. So each
# logical line is also split into shell words, and a TOML, ini/cfg or Python file is also parsed
# by the same parser its tool uses, and the guard asks what pytest would receive: the `-m`
# argument, and the name pytest registers for each `markers` entry
# (`entry.split(":")[0].split("(")[0].strip()`, after pytest splits a string value into lines).

_OPERATOR_CHARS = frozenset(";&|<>()")
# pytest's short options that take no value, so `-q`, `-v`, ... may stand before `m` in one word
_FLAG_LETTERS = "qvxslhV"
_SHORT_M = re.compile(rf"^-[{_FLAG_LETTERS}]*m(?P<attached>.*)$", re.DOTALL)
_ANSI_C = {"a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n", "r": "\r",
           "t": "\t", "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?"}


def _ansi_c(body: str) -> str:
    """The value of a bash `$'...'` string body."""
    out: list[str] = []
    i = 0
    while i < len(body):
        char = body[i]
        if char != "\\" or i + 1 >= len(body):
            out.append(char)
            i += 1
            continue
        nxt = body[i + 1]
        if nxt in _ANSI_C:
            out.append(_ANSI_C[nxt])
            i += 2
            continue
        width = {"x": 2, "u": 4, "U": 8}.get(nxt)
        if width:
            digits = re.match(rf"[0-9a-fA-F]{{1,{width}}}", body[i + 2:])
            if digits:
                out.append(chr(int(digits.group(0), 16)))
                i += 2 + len(digits.group(0))
                continue
        octal = re.match(r"[0-7]{1,3}", body[i + 1:])
        if octal:
            out.append(chr(int(octal.group(0), 8) & 0xFF))
            i += 1 + len(octal.group(0))
            continue
        out.append(char + nxt)
        i += 2
    return "".join(out)


# One token of a shell line: the whitespace and control operators that end a word, or a piece that
# joins the word it touches (a backslash escape, a single-quoted, `$'...'`-quoted or double-quoted
# string, or a run of plain characters). An unterminated quote runs to the end of the line.
_SHELL_TOKEN = re.compile(
    r"""(?P<sep>[ \t\n;&|<>()]+)"""
    r"""|\\(?P<esc>.?)"""
    r"""|'(?P<sq>[^']*)'?"""
    r"""|\$'(?P<ansi>(?:[^'\\]|\\.)*)(?P<ansi_tail>\\?)'?"""
    r"""|\$?"(?P<dq>(?:[^"\\]|\\.)*)(?P<dq_tail>\\?)"?"""
    r"""|(?P<plain>[^ \t\n;&|<>()\\'"$]+)"""
    r"""|(?P<dollar>\$)""", re.DOTALL)
_DOUBLE_QUOTE_ESCAPE = re.compile(r"\\(.)", re.DOTALL)


def _double_quoted(body: str) -> str:
    """The value of a bash double-quoted string body: a backslash before `$`, a backtick, `"` or a
    backslash is dropped, a backslash-newline vanishes, any other backslash stays."""
    def unescape(match: re.Match[str]) -> str:
        char = match.group(1)
        if char in '$`"\\':
            return char
        return "" if char == "\n" else match.group(0)
    return _DOUBLE_QUOTE_ESCAPE.sub(unescape, body)


def _shell_words(line: str) -> list[str]:
    """The words bash makes of `line` after quote removal: whitespace and the control operators
    end a word, a quoted or escaped piece joins the word it touches, `$'...'` is decoded, and an
    unterminated quote runs to the end of the line."""
    words: list[str] = []
    word: list[str] = []
    started = False
    for match in _SHELL_TOKEN.finditer(line):
        kind = match.lastgroup
        if kind == "sep":
            if started:
                words.append("".join(word))
            word, started = [], False
            continue
        started = True
        if kind == "plain":
            word.append(match.group("plain"))
        elif kind == "esc":
            if match.group("esc") not in ("", "\n"):
                word.append(match.group("esc"))
        elif kind == "sq":
            word.append(match.group("sq"))
        elif kind in ("ansi", "ansi_tail"):
            word.append(_ansi_c(match.group("ansi") + match.group("ansi_tail")))
        elif kind in ("dq", "dq_tail"):
            word.append(_double_quoted(match.group("dq")) + match.group("dq_tail"))
        else:
            word.append("$")
    if started:
        words.append("".join(word))
    return words


# A shell script is read whole, as bash reads it, not line by line: a quoted string runs over as
# many lines as it spans, quoted fragments that touch are one word, an unquoted newline, `;`, `&`,
# `|`, `(` or `)` ends a command, and a backslash-newline outside single quotes vanishes. A
# comment, a here-document's body, a `$(...)` or backtick substitution (also inside double quotes)
# and the script of `<shell> -c` or `eval` are read as scripts of their own.
_SHELLS = frozenset({"sh", "bash", "dash", "zsh", "ksh"})
_SHEBANG = re.compile(r"^#![ \t]*\S*?(?:/env[ \t]+(?:-\S+[ \t]+)*)?(?:\S*/)?(?:ba|da|z|k)?sh(?=\s|$)")
_SHELL_SUFFIXES = (".sh", ".bash")
_HEREDOC = re.compile(r"""<<(?P<strip>-?)[ \t]*(?:'(?P<sq>[^'\n]*)'|"(?P<dq>[^"\n]*)"|\\?(?P<bare>[^\s;&|<>()'"]+))""")
_SHELL_OPTION_C = re.compile(r"^-[a-zA-Z]*c[a-zA-Z]*$")
_SHELL_DEPTH = 4


def is_shell_script(rel: str, text: str) -> bool:
    """A file bash (or another POSIX shell) runs: a `.sh`/`.bash` name, or a shell `#!` line."""
    return rel.endswith(_SHELL_SUFFIXES) or bool(_SHEBANG.match(text))


def _quoted_end(text: str, at: int, quote: str, escapes: bool = True) -> int:
    """The offset of the `quote` that closes the string whose body starts at `at` (with `escapes`,
    a backslash escapes the next character, as in a double-quoted, `$'...'` or backtick body); the
    end of the text when the string is not closed."""
    i = at
    while i < len(text):
        char = text[i]
        if char == "\\" and escapes:
            i += 2
            continue
        if char == quote:
            return i
        i += 1
    return len(text)


def _word_start(text: str, at: int, origin: int) -> bool:
    """Whether the character at `at` begins a word, so a `#` there starts a comment."""
    return at == origin or text[at - 1] in " \t\n;&|()"


def _paren_end(text: str, at: int) -> int:
    """The offset of the `)` that closes the `$(` whose script starts at `at`, read as bash reads
    a script: a quoted string, an escaped character, a comment and a nested substitution cannot
    close it. The end of the text when nothing closes it."""
    depth, i, n = 1, at, len(text)
    while i < n:
        char = text[i]
        if char == "\\":
            i += 2
        elif char == "'":
            i = _quoted_end(text, i + 1, "'", escapes=False) + 1
        elif char == "$" and text.startswith("'", i + 1):
            i = _quoted_end(text, i + 2, "'") + 1
        elif char == '"':
            i = _double_quoted_end(text, i + 1)[0] + 1
        elif char == "`":
            i = _quoted_end(text, i + 1, "`") + 1
        elif char == "#" and _word_start(text, i, at):
            close = text.find("\n", i)
            i = n if close < 0 else close
        elif char == "(":
            depth += 1
            i += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return i
            i += 1
        else:
            i += 1
    return n


def _double_quoted_end(text: str, at: int) -> tuple[int, list[tuple[str, int, int]]]:
    """The offset of the `"` that closes the double-quoted string whose body starts at `at`, and
    the command substitutions bash runs inside it, as (opener, script start, script end): a
    `$(...)` or a backtick piece. An escaped dollar sign or backtick opens nothing, a `$((...))` is
    arithmetic, and a quote inside a substitution belongs to the substitution's script."""
    found: list[tuple[str, int, int]] = []
    i, n = at, len(text)
    while i < n:
        char = text[i]
        if char == "\\":
            i += 2
        elif char == '"':
            return i, found
        elif char == "`":
            close = _quoted_end(text, i + 1, "`")
            found.append(("`", i + 1, close))
            i = close + 1
        elif char == "$" and text.startswith("((", i + 1):
            i = _paren_end(text, i + 2) + 1
        elif char == "$" and text.startswith("(", i + 1):
            close = _paren_end(text, i + 2)
            found.append(("$(", i + 2, close))
            i = close + 1
        elif char == "$" and text.startswith("{", i + 1):
            close = text.find("}", i + 2)
            i = n if close < 0 else close + 1
        else:
            i += 1
    return n, found


_BACKTICK_ESCAPE = re.compile(r"\\([$`\\])")


def _backtick_script(body: str) -> str:
    """The script a backtick substitution runs: a backslash before `$`, a backtick or a backslash
    is dropped first."""
    return _BACKTICK_ESCAPE.sub(r"\1", body)


_ECHO_OPTIONS = re.compile(r"^-[neE]+$")
_PRINTF_CONVERSION = re.compile(r"(%.?)", re.DOTALL)


def _printf_output(args: list[str]) -> str | None:
    """What bash's `printf` prints for `args` when its format holds only `%s`, `%d`/`%i` of whole
    numbers, `%%`, plain text and backslash escapes: the format is reused until the arguments are
    used up. None for anything else."""
    if args[:1] == ["--"]:
        args = args[1:]
    if not args or (args[0].startswith("-") and args[0] != "-") or re.search(r"\\c|\\$", args[0]):
        return None
    pieces, rest = _PRINTF_CONVERSION.split(args[0]), args[1:]
    out: list[str] = []
    while True:
        used = 0
        for k, piece in enumerate(pieces):
            if k % 2 == 0:
                out.append(_ansi_c(piece))
            elif piece == "%%":
                out.append("%")
            else:
                value = rest[used] if used < len(rest) else ""
                used += 1
                if piece in ("%d", "%i"):
                    if not re.fullmatch(r"[+-]?\d*", value):
                        return None
                    value = str(int(value or "0"))
                elif piece != "%s":
                    return None
                out.append(value)
        rest = rest[used:]
        if not used or not rest:
            return "".join(out)


def _substitution_output(script: str) -> str | None:
    """The text a command substitution yields, trailing newlines removed, when its script is one
    `printf` or `echo` command of literal words (no expansion bash would make at run time); None
    when only running the script would tell."""
    if "`" in script or re.search(r"\$(?!')", script):
        return None
    commands = _shell_commands(script, depth=_SHELL_DEPTH)
    if len(commands) != 1 or not commands[0][2]:
        return None
    head, *args = commands[0][2]
    if head == "printf":
        out = _printf_output(args)
    elif head == "echo":
        flags = 0
        while flags < len(args) and _ECHO_OPTIONS.match(args[flags]):
            flags += 1
        out = None if any("e" in flag for flag in args[:flags]) and any("\\" in a for a in args[flags:]) \
            else " ".join(args[flags:])
    else:
        return None
    return None if out is None else out.rstrip("\n")


def _shell_commands(text: str, first_line: int = 1, depth: int = 0) -> list[tuple[int, int, list[str]]]:
    """(first line, last line, words) of every simple command bash reads from the script `text`,
    the words after quote removal, in the order the commands start."""
    commands: list[tuple[int, int, list[str]]] = []
    nested: list[tuple[int, int, list[str]]] = []

    def nest(script: str, line: int) -> None:
        if depth < _SHELL_DEPTH and script.strip():
            nested.extend(_shell_commands(script, line, depth + 1))

    words: list[str] = []
    word: list[str] = []
    started = False
    start = end = line = first_line
    heredocs: list[tuple[str, bool]] = []
    i, n = 0, len(text)

    def end_word() -> None:
        nonlocal word, started, end
        if started:
            words.append("".join(word))
            end = line
        word, started = [], False

    def end_command() -> None:
        nonlocal words
        end_word()
        if words:
            commands.append((start, end, words))
            for k, head in enumerate(words):
                if head.rsplit("/", 1)[-1] == "eval":
                    nest(" ".join(words[k + 1:]), start)
                    break
                if head.rsplit("/", 1)[-1] in _SHELLS:
                    for j in range(k + 1, len(words) - 1):
                        if _SHELL_OPTION_C.match(words[j]):
                            nest(words[j + 1], start)
                            break
                    break
        words = []

    def begin() -> None:
        nonlocal started, start
        if not started:
            started = True
            if not words:
                start = line

    def substitute(opener: str, script_at: int, script_end: int, at_line: int) -> str | None:
        """The text a command substitution puts in its word: the output of a script whose output
        is known without running it, else None (the script is read as commands of its own)."""
        script = text[script_at:script_end]
        if opener == "`":
            script = _backtick_script(script)
        output = _substitution_output(script) if depth < _SHELL_DEPTH else None
        if output is None:
            nest(script, at_line)
        return output

    while i < n:
        char = text[i]
        if char == "\\":
            if text.startswith("\n", i + 1):
                line += 1
                i += 2
                continue
            begin()
            word.append(text[i + 1] if i + 1 < n else "\\")
            i += 2
        elif char == "'" or (char == "$" and text.startswith("'", i + 1)):
            begin()
            body_at = i + (1 if char == "'" else 2)
            close = _quoted_end(text, body_at, "'", escapes=char != "'")
            body = text[body_at:close]
            word.append(body if char == "'" else _ansi_c(body))
            line += body.count("\n")
            i = close + 1
        elif char == '"' or (char == "$" and text.startswith('"', i + 1)):
            begin()
            body_at = i + (1 if char == '"' else 2)
            close, found = _double_quoted_end(text, body_at)
            piece = body_at
            for opener, script_at, script_end in found:
                word.append(_double_quoted(text[piece:script_at - len(opener)]))
                output = substitute(opener, script_at, script_end,
                                    line + text.count("\n", body_at, script_at))
                word.append(text[script_at - len(opener):script_end + 1] if output is None else output)
                piece = min(script_end + 1, close)
            word.append(_double_quoted(text[piece:close]))
            line += text.count("\n", body_at, close)
            i = close + 1
        elif char == "`" or (char == "$" and text.startswith("(", i + 1)
                             and not text.startswith("((", i + 1)):
            opener = "`" if char == "`" else "$("
            script_at = i + len(opener)
            close = _quoted_end(text, script_at, "`") if char == "`" else _paren_end(text, script_at)
            output = substitute(opener, script_at, close, line)
            line += text.count("\n", i, close)
            i = close + 1
            if output is None:
                begin()
                word.append(text[script_at - len(opener):close + 1])
            for piece in [] if output is None else re.split(r"([ \t\n]+)", output):
                if piece and piece[0] in " \t\n":
                    end_word()  # an unquoted substitution's output is split into words
                elif piece:
                    begin()
                    word.append(piece)
        elif char == "#" and not started:
            close = text.find("\n", i)
            close = n if close < 0 else close
            nest(text[i + 1:close], line)
            i = close
        elif char in " \t":
            end_word()
            i += 1
        elif char == "\n":
            end_command()
            line += 1
            i += 1
            for delimiter, strip in heredocs:
                body: list[str] = []
                body_line = line
                while i < n:
                    close = text.find("\n", i)
                    close = n if close < 0 else close
                    row = text[i:close]
                    i = min(close + 1, n)
                    line += 1
                    if (row.lstrip("\t") if strip else row) == delimiter:
                        break
                    body.append(row)
                nest("\n".join(body), body_line)  # a script bash runs (`bash <<EOF`) ...
                for offset, row in enumerate(body):  # ... or text, whose quotes end with its lines
                    nest(row, body_line + offset)
            heredocs = []
        elif char in ";&|()":
            end_command()
            i += 1
        elif char == "<" and text.startswith("<<", i) and not text.startswith("<<<", i):
            end_word()
            found = _HEREDOC.match(text, i)
            if found:
                heredocs.append((found.group("sq") if found.group("sq") is not None
                                 else found.group("dq") if found.group("dq") is not None
                                 else found.group("bare"), bool(found.group("strip"))))
                i = found.end()
            else:
                i += 2
        elif char in "<>":
            end_word()
            i += 1
        else:
            begin()
            word.append(char)
            i += 1
    end_command()
    return sorted(commands + nested, key=lambda command: command[0])

# A pytest mark expression (`-m`): `and`, `or`, `not`, parentheses, marker names and the matcher
# form `name(kwarg=value, ...)`. A name is `(:?\w|:|\+|-|\.|\[|\]|\\|/)+` as pytest's own lexer reads
# it; a quoted string is a keyword's value. Any other character ends nothing and names nothing.
_MARK_TOKEN = re.compile(
    r"""\s*(?:(?P<open>\()|(?P<close>\))|(?P<string>"(?:\\.|[^"\\])*"?|'(?:\\.|[^'\\])*'?)"""
    r"""|(?P<name>(?:\w|:|\+|-|\.|\[|\]|\\|/)+)|(?P<other>.))""", re.DOTALL)
_MARK_KEYWORDS = frozenset({"and", "or", "not"})


def _marker_references(expr: str) -> list[tuple[str, bool]]:
    """(name, negated) of each marker a mark expression names, in order: a name outside a matcher's
    parentheses that is not `and`/`or`/`not`; negated when `not` stands right before it. What stands
    inside `name(...)` is that matcher's keyword arguments, so the keywords and their values are not
    marker references. An expression that does not parse is read as far as it goes: pytest refuses
    it, but a retired name written in it is still a reference."""
    tokens = [(m.lastgroup, m.group(m.lastgroup)) for m in _MARK_TOKEN.finditer(expr)
              if m.lastgroup is not None and m.group(m.lastgroup).strip()]
    found: list[tuple[str, bool]] = []
    stack: list[str] = []  # "group" for a bare parenthesis, "call" for a matcher's arguments
    previous = ""
    for index, (kind, text) in enumerate(tokens):
        if stack and stack[-1] == "call":
            if kind == "open":
                stack.append("call")
            elif kind == "close":
                stack.pop()
        elif kind == "open":
            stack.append("group")
        elif kind == "close":
            if stack:
                stack.pop()
        elif kind == "name" and text not in _MARK_KEYWORDS:
            found.append((text, previous == "not"))
            if index + 1 < len(tokens) and tokens[index + 1][0] == "open":
                stack.append("call")
                tokens[index + 1] = ("consumed", "(")
        previous = text if kind == "name" else ""
    return found


def _retired_names(expr: str) -> list[str]:
    """The retired tier names a mark expression names as markers, sorted and once each."""
    return sorted({name for name, _ in _marker_references(expr) if name in RETIRED_TIERS})


_MARKERS_OPTION = re.compile(r"^--markers(?:=(?P<value>.*))?$", re.DOTALL)


def _argv_expressions(argv: list[str | None]) -> list[str]:
    """The mark expression of each `-m` of an argv: `-m <expr>`, `-m<expr>`, `-m=<expr>`, the option
    combined after pytest's value-less short flags (`-qm <expr>`, `-qm<expr>`), and `--markers`
    (`--markers <expr>`, `--markers=<expr>`) read the same way. An element that is not a known
    string (None) selects nothing."""
    found: list[str] = []
    for i, word in enumerate(argv):
        if not word:
            continue
        word = word.lstrip("`")
        if not word.startswith("-"):
            continue  # an option word starts with a dash
        long = _MARKERS_OPTION.match(word)
        option = None if long else _SHORT_M.match(word)
        if not (long or option):
            continue
        if long:
            expr = long.group("value")
        else:
            expr = option.group("attached")
            if expr.startswith("="):
                expr = expr[1:]
        if not expr:
            expr = argv[i + 1] if i + 1 < len(argv) else None
        if expr:
            found.append(expr)
    return found


def _argv_selections(argv: list[str | None]) -> list[list[str]]:
    """The retired names each `-m` of an argv selects (a mark expression read as pytest reads it)."""
    return [names for names in (_retired_names(expr) for expr in _argv_expressions(argv)) if names]


_LITERAL = re.compile(r"""(?:"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*')""")


def _literal_lists(line: str) -> list[list[str]]:
    """The argv lists of a line in a list syntax (`["pytest", "-m", "<expr>"]`): runs of string
    literals that commas separate, each literal with its escapes decoded. Words in such a list are
    not bash words, so this is the decoding of that other syntax; literals that touch without a
    comma (bash's quoted fragments of one word) are no list."""
    lists: list[list[str]] = []
    last = -1
    for match in _LITERAL.finditer(line):
        value = _ansi_c(match.group(0)[1:-1])
        if lists and last >= 0 and _LIST_COMMA.fullmatch(line, last, match.start()):
            lists[-1].append(value)
        else:
            lists.append([value])
        last = match.end()
    return lists


_LIST_COMMA = re.compile(r"\s*,\s*")


def _line_expressions(line: str, words: list[str] | None = None) -> list[str]:
    """The mark expressions of `line`'s `-m` options, read from the words bash makes of the line
    (`words`, when the caller has them) and from its argv lists of another syntax."""
    if words is None:
        words = _shell_words(line)
    both = _argv_expressions(words)
    for argv in _literal_lists(line):
        both += _argv_expressions(argv)
    return list(dict.fromkeys(both))


_OVERRIDE_INI = re.compile(r"^(?:-o|--override-ini)(?P<value>.*)$", re.DOTALL)


def _override_declarations(argv: list[str]) -> list[str]:
    """The retired names an argv's `-o markers=...` / `--override-ini markers=...` registers."""
    found: list[str] = []
    for i, word in enumerate(argv):
        word = word.lstrip("`")
        option = _OVERRIDE_INI.match(word) if word.startswith("-") else None
        if not option:
            continue
        value = option.group("value").lstrip("=")
        if not value:
            value = argv[i + 1] if i + 1 < len(argv) else ""
        key, _, entries = value.partition("=")
        if key.strip() == "markers":
            found.extend(name for name in _registered_names(entries) if name in RETIRED_TIERS)
    return list(dict.fromkeys(found))


# `"-m",` then, on a later line, the expression of an argv list that wraps between them. Neither
# literal is on the line the other is, so the line readings cannot pair them.
_WRAPPED_ARGV = re.compile(
    r"""["']-m["']\s*,[^\S\n]*(?:\#[^\n]*)?\n\s*(?P<quote>["'])(?P<expr>(?:\\.|(?!(?P=quote))[^\n])*)(?P=quote)""")


def _shell_selections(line: str) -> list[list[str]]:
    """The retired names `line`'s `-m` options select, read as bash reads the line. A line is left
    undecoded only when no reading of it could name one (`_may_hold_an_option`,
    `_may_name_a_retired_tier`)."""
    # a word of one character is no option
    if len(line) < 2 or not _may_hold_an_option(line) or not _may_name_a_retired_tier(line):
        return []
    return _argv_selections(_shell_words(line))


def _registered_names(value: object) -> list[str]:
    """The marker names pytest registers from a `markers` value: a list holds one entry per item,
    a string one per non-blank line; each entry's name is what stands before `:` and `(`."""
    if isinstance(value, str):
        entries = [line.strip() for line in value.split("\n") if line.strip()]
    elif isinstance(value, list):
        entries = [item for item in value if isinstance(item, str)]
    else:
        return []
    return [entry.split(":", 1)[0].split("(")[0].strip() for entry in entries]


def _line_of(text: str, name: str, after: int) -> int:
    """The line of the first whole-word `name` at or after offset `after` (else of `after`)."""
    found = re.compile(rf"(?<![\w-]){name}(?![\w-])").search(text, after)
    return text.count("\n", 0, found.start() if found else after) + 1


def _toml_findings(text: str) -> tuple[list[tuple[int, int, list[str]]], list[tuple[int, str]]]:
    """(selections, declarations) of a TOML file as tomllib reads it: every `markers` key, at any
    depth (a table, a dotted key, an inline table), and every string or string array that passes
    `-m` to pytest (`addopts`, which pytest shlex-splits when it is a string)."""
    try:
        document = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, ValueError):
        return [], []
    keys = [m.start() for m in re.finditer(r"markers", text)]
    after_key = keys[0] if keys else 0
    first_m = text.find("-m")
    selections: list[tuple[int, int, list[str]]] = []
    declarations: list[tuple[int, str]] = []

    def walk(value: object, key: str | None) -> None:
        if isinstance(value, dict):
            for sub_key, sub in value.items():
                walk(sub, sub_key)
            return
        if key == "markers":
            for name in _registered_names(value):
                if name in RETIRED_TIERS:
                    declarations.append((_line_of(text, name, after_key), name))
        if isinstance(value, list):
            if all(isinstance(item, str) for item in value):
                for names in _argv_selections(list(value)):
                    line = _line_of(text, names[0], max(first_m, 0))
                    selections.append((line, line, names))
            for item in value:
                if isinstance(item, (dict, list, str)):
                    walk(item, None)
        elif isinstance(value, str):
            for names in _shell_selections(value):
                line = _line_of(text, names[0], max(first_m, 0))
                selections.append((line, line, names))

    walk(document, None)
    return selections, declarations


def _ini_findings(text: str) -> tuple[list[tuple[int, int, list[str]]], list[tuple[int, str]]]:
    """(selections, declarations) of an ini/cfg file as an ini parser reads it: every section's
    `markers` value, split into lines as pytest does, and its `addopts`, shlex-split."""
    parser = configparser.RawConfigParser(strict=False, interpolation=None)
    try:
        parser.read_string(text)
    except configparser.Error:
        return [], []
    keys = [m.start() for m in re.finditer(r"markers", text)]
    after_key = keys[0] if keys else 0
    first_m = max(text.find("-m"), 0)
    selections: list[tuple[int, int, list[str]]] = []
    declarations: list[tuple[int, str]] = []
    for section in parser.sections():
        for key, value in parser.items(section):
            if key == "markers":
                for name in _registered_names(value):
                    if name in RETIRED_TIERS:
                        declarations.append((_line_of(text, name, after_key), name))
            for names in _shell_selections(value or ""):
                line = _line_of(text, names[0], first_m)
                selections.append((line, line, names))
    return selections, declarations


def _python_findings(text: str) -> tuple[list[tuple[int, int, list[str]]], list[tuple[int, str]]]:
    """(selections, declarations) of a Python module as its parser reads it: a string literal
    (adjacent literals joined, escapes and backslash-newlines applied) that passes `-m`, an argv
    list or tuple of literals whose `-m` selects a retired name, and an `addinivalue_line("markers",
    ...)` entry. A `pytest.mark.<name>` use is the line readings' (`_TIER_DECLARATIONS`)."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return [], []
    return _node_findings(_all_nodes(tree))


def _node_findings(nodes: list[ast.AST]) -> tuple[list[tuple[int, int, list[str]]], list[tuple[int, str]]]:
    """`_python_findings` of a module already parsed and walked."""
    selections: list[tuple[int, int, list[str]]] = []
    declarations: list[tuple[int, str]] = []
    for node in nodes:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            for names in _shell_selections(node.value):
                selections.append((node.lineno, node.end_lineno or node.lineno, names))
        elif isinstance(node, (ast.List, ast.Tuple)):
            argv = [elt.value if isinstance(elt, ast.Constant) and isinstance(elt.value, str) else None
                    for elt in node.elts]
            for i, word in enumerate(argv):
                if not (word and _SHORT_M.match(word)):
                    continue
                names_list = _argv_selections(argv[i:i + 2] if _SHORT_M.match(word).group("attached") == ""
                                              else [word])
                for names in names_list:
                    last = node.elts[min(i + 1, len(node.elts) - 1)]
                    selections.append((node.elts[i].lineno, last.end_lineno or last.lineno, names))
        elif isinstance(node, ast.Call) and isinstance(node.func, (ast.Attribute, ast.Name)) \
                and getattr(node.func, "attr", getattr(node.func, "id", None)) == "addinivalue_line" \
                and len(node.args) >= 2 and isinstance(node.args[0], ast.Constant) \
                and node.args[0].value == "markers" and isinstance(node.args[1], ast.Constant):
            for name in _registered_names([node.args[1].value]):
                if name in RETIRED_TIERS:
                    declarations.append((node.lineno, name))
    return selections, declarations


def _parsed_problems(rel: str, text: str, already: list[str],
                     findings: Mapping | None = None) -> list[str]:
    """The problems the parsed readings of `rel` find that the line readings did not: a selection
    is new unless a selection problem already names a line it spans, a declaration unless one
    already names the same marker."""
    name = rel.rsplit("/", 1)[-1]
    if name.endswith(".toml"):
        selections, declarations = _toml_findings(text)
    elif name.endswith((".ini", ".cfg")):
        selections, declarations = _ini_findings(text)
    elif name.endswith(".py"):
        read = findings.get(text) if findings else None
        selections, declarations = read if read is not None else _python_findings(text)
    else:
        return []
    selected = {int(p.split(":")[1]) for p in already if "selects by the retired" in p}
    declared = {p.rsplit(" declares the retired ", 1)[1].split(" ")[0]
                for p in already if " declares the retired " in p}
    out: list[str] = []
    for start, end, names in sorted(selections):
        if selected & set(range(start, end + 1)):
            continue
        selected.add(start)
        out.append(f"{rel}:{start}: selects by the retired {'/'.join(names)} tier "
                   "(-m): select by layer, area or lane marker")
    for line, marker in sorted(declarations):
        if marker in declared:
            continue
        declared.add(marker)
        out.append(f"{rel}:{line}: declares the retired {marker} marker")
    return out


def _logical_lines(text: str) -> list[tuple[int, tuple[str, ...]]]:
    """The text's logical lines, numbered by their first physical line: a line ending in a
    backslash continues on the next one, so a command wrapped over several physical lines is one
    entry. Each entry carries every reading a tool gives the join, because they differ: the shell
    (and a Python string literal) deletes the backslash-newline outright, so `fa\\` + `st` is one
    word; a make recipe also drops the continuation line's leading tab; make variables, tox and
    other ini readers put one space there. The first reading is the spaced one; a single physical
    line has that reading alone."""
    out: list[tuple[int, tuple[str, ...]]] = []
    pending: list[str] = []
    start = 0

    def flush() -> None:
        spaced = " ".join(part.strip() if i else part for i, part in enumerate(pending))
        if len(pending) == 1:
            out.append((start, (spaced,)))
            return
        shell = "".join(pending)
        recipe = pending[0] + "".join(part.lstrip() for part in pending[1:])
        out.append((start, tuple(dict.fromkeys((spaced, shell, recipe)))))

    for number, line in enumerate(text.splitlines(), 1):
        if not pending:
            start = number
        stripped = line.rstrip()
        trailing = len(stripped) - len(stripped.rstrip("\\"))
        if trailing % 2 == 1:
            pending.append(stripped[:-1])
            continue
        pending.append(line)
        flush()
        pending = []
    if pending:
        flush()
    return out


def _array_strings(text: str, at: int) -> list[tuple[int, str]]:
    """The string literals (with the offset each starts at) of the array whose `[` is at `at`:
    brackets inside a string do not count, and a `#` comment runs to the end of its line."""
    found: list[tuple[int, str]] = []
    depth = 0
    i = at
    while i < len(text):
        char = text[i]
        if char in "\"'":
            j = i + 1
            while j < len(text) and text[j] != char and text[j] != "\n":
                j += 2 if text[j] == "\\" else 1
            found.append((i, text[i + 1:j]))
            i = j
        elif char == "#":
            i = text.find("\n", i)
            if i < 0:
                break
        elif char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                break
        i += 1
    return found


def _declared_marker_entries(text: str) -> list[tuple[int, str]]:
    """(line, name) of every retired marker declared as an entry of a `markers` list, whatever its
    position in the list and however its key is spelled (bare, quoted or dotted): a bare `<name>`
    or a `<name>: <description>` string of an array, an indented line of an ini value, or a line
    of a TOML string value (a `\\n` escape or a multi-line string's own line breaks)."""
    if not _spells_a_retired_name(text):  # an entry is a piece of the text, its name unchanged
        return []
    found: list[tuple[int, str]] = []
    for match in _MARKERS_ARRAY.finditer(text):
        for offset, entry in _array_strings(text, match.end() - 1):
            entered = _TIER_ENTRY.match(entry)
            if entered:
                found.append((text.count("\n", 0, offset) + 1, entered.group(1)))
    lines = text.splitlines()
    for match in _MARKERS_INI.finditer(text):
        number = text.count("\n", 0, match.start()) + 1
        rest = text[match.end():].split("\n", 1)[0]
        if rest.lstrip().startswith("["):
            continue  # an array: read above, entry by entry
        following = [(number, rest)]
        quote = rest.lstrip()[:3]
        if quote in ('"""', "'''"):
            # a TOML multi-line string: pytest splits its value into lines, indented or not
            following = [(number, rest.lstrip()[3:])]
            if quote not in following[0][1]:
                for extra in range(number, len(lines)):
                    following.append((extra + 1, lines[extra]))
                    if quote in lines[extra]:
                        break
            following = [(at, entry.split(quote, 1)[0]) for at, entry in following]
        else:
            for extra in range(number, len(lines)):
                if lines[extra][:1] not in (" ", "\t"):
                    break
                following.append((extra + 1, lines[extra]))
        for at, value in following:
            # a TOML basic string spells its line breaks `\n`; pytest splits the value on them
            for entry in value.split("\\n"):
                entered = _TIER_ENTRY.match(entry.strip().strip(",").strip("\"'"))
                if entered:
                    found.append((at, entered.group(1)))
    return sorted(set(found))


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
        # the module's nodes and its bindings, walked once: every round of the fixpoint below,
        # the imports and the marker lines read the same lists
        self._nodes = _all_nodes(tree)
        self._bind_imports()
        bindings = list(self._bindings())
        grew = True
        while grew:
            grew = False
            for target, value in bindings:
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
        for node in self._nodes:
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
        for node in self._nodes:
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
        for node in self._nodes:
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
