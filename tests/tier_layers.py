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
* the flat modules that have not moved yet are exempt from the layout guard only
  through tests/data/layers/flat-modules-allowlist.txt, which may only shrink:
  it names launch-sha modules the rename map has not moved, and nothing else
  (`launch_flat_modules`).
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
ALLOWLIST_FILE = "flat-modules-allowlist.txt"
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


@dataclass(frozen=True)
class TierMembership:
    """The reference lists, already mapped to the post-move node ids."""

    by_marker: Mapping[str, frozenset[str]]
    universe: frozenset[str]

    def knows(self, node_id: str) -> bool:
        return node_id in self.universe

    def has(self, marker: str, node_id: str) -> bool:
        return node_id in self.by_marker.get(marker, frozenset())


def reference_ids(root: Path) -> dict[str, list[str]]:
    """marker -> the pre-move node ids, as checked in."""
    return {m: read_lines(_data_dir(root) / f"reference-{m}.txt") for m in REFERENCE_MARKERS}


@functools.cache
def tier_membership(root: str) -> TierMembership:
    """Membership for the tree at `root`; empty when it carries no reference
    lists (a planted tree that does not exercise the shim)."""
    rename_map = load_rename_map(Path(root))
    by_marker = {
        marker: frozenset(map_id(i, rename_map) for i in ids)
        for marker, ids in reference_ids(Path(root)).items()
    }
    universe = frozenset().union(*by_marker.values()) if by_marker else frozenset()
    return TierMembership(by_marker, universe)


# --- the shim guard --------------------------------------------------------

def shim_problems(root: Path, observed: Mapping[str, Iterable[str]]) -> list[str]:
    """Every way the collection at `root` departs from the reference lists.

    `observed` maps each collected node id to the marker names it carries. A
    reference node must be collected with its marker (missing, or reclassified
    out), a node the reference places in one set must not carry another set's
    marker (reclassified in), and the rename map must be well formed. Nodes the
    reference has never heard of are new, and are free.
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

    for node_id, markers in sorted(seen.items()):
        if not membership.knows(node_id):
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

def list_test_modules(root: Path) -> list[str]:
    """Every pytest test module under <root>/tests, as sorted posix paths."""
    base = Path(root) / "tests"
    found = []
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if not d.startswith(".") and d != "__pycache__"]
        for name in filenames:
            if is_test_module(name):
                found.append(Path(dirpath, name).relative_to(root).as_posix())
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


def flat_allowlist(root: Path) -> list[str]:
    return read_lines(_data_dir(root) / ALLOWLIST_FILE)


# The one flat test module of the launch sha that no reference list names: its
# only node runs in the nightly lane alone (tests/conftest.py `_NIGHTLY_MODULES`),
# so `-m smoke/fast/docker/browser` never selected it. Frozen with the lists.
LAUNCH_MODULES_OUTSIDE_THE_LISTS = ("tests/test_host_like_dev_layout_script.py",)


def launch_flat_modules(root: Path) -> frozenset[str]:
    """The test modules that existed before any module moved: every module path
    the frozen reference lists of `root` name, plus
    `LAUNCH_MODULES_OUTSIDE_THE_LISTS`. The flat-modules allowlist may name
    these and nothing else, which is what makes it shrink-only by membership
    and not merely by length: a module added after the launch can never be
    listed, and one swapped in for a moved module is refused the same way."""
    named = {i.split("::", 1)[0] for ids in reference_ids(Path(root)).values() for i in ids}
    return frozenset(named | set(LAUNCH_MODULES_OUTSIDE_THE_LISTS))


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


def layout_problems(root: Path, allowlist: Iterable[str] | None = None) -> list[str]:
    """Every way the tree at `root` breaks the layout rule: a test module
    outside tests/unit/, tests/component/<area>/ and tests/e2e/ that the
    allowlist does not exempt, a component module outside the nine areas, a
    layer marker that contradicts the directory, and an allowlist entry that is
    not a flat module any more, was not a test module at the launch sha, or
    names a module the rename map has moved (the list only shrinks)."""
    root = Path(root)
    allowed = set(flat_allowlist(root) if allowlist is None else allowlist)
    launch = launch_flat_modules(root)
    rename_map = load_rename_map(root)
    modules = list_test_modules(root)
    problems: list[str] = []
    flat = set()
    for module in modules:
        layer = layer_of(module)
        if layer is None:
            flat.add(module)
            if module not in allowed:
                problems.append(
                    f"{module}: a test module outside tests/unit/, tests/component/<area>/ and tests/e2e/")
        elif layer == "component" and area_of(module) not in AREAS:
            problems.append(
                f"{module}: tests/component/ holds only the areas {', '.join(AREAS)}, not {area_of(module)!r}")
    for entry in sorted(allowed - flat):
        problems.append(
            f"{entry}: in the flat-modules allowlist but not a flat test module any more "
            "(remove the entry: the list only shrinks)")
    for entry in sorted(allowed):
        if entry not in launch:
            problems.append(
                f"{entry}: in the flat-modules allowlist but not a test module of the launch sha "
                "(the list only shrinks: a new module goes into a layer directory)")
        elif map_id(entry, rename_map) != entry:
            problems.append(
                f"{entry}: in the flat-modules allowlist but the rename map moved it to "
                f"{map_id(entry, rename_map)} (remove the entry: the list only shrinks)")
    for path in sorted(Path(root, "tests").rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        layer = layer_of(rel)
        if layer is None or "/." in rel or "__pycache__" in rel:
            continue
        for used in sorted(_layer_marker_uses(path.read_text(encoding="utf-8", errors="replace")) - {layer}):
            problems.append(f"{rel}: applies the {used} marker but lives under the {layer} layer")
    return problems
