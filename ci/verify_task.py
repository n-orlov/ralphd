#!/usr/bin/env python3
"""The task-verify recipe (docs/testing.md "Verifying a task"): run `unit` plus the component
shards of the areas a diff touches, instead of a whole tier.

    ci/verify-task                       # this branch against main (committed, staged, untracked)
    ci/verify-task --base <ref>          # against another base
    ci/verify-task --paths-file <f>      # changed paths from a file, one per line ("-" is stdin)
    ci/verify-task --list                # print the selection and stop

A changed path reaches an area through the area table (tests/data/layers/area-table.json) for a
`src/ralphd/` path, through its directory for a `tests/component/<area>/` path, and through
OTHER_PATHS for the files outside the package (docs, CI, the container, packaging). A change to the
test support outside tests/unit, tests/component/<area>/ and tests/e2e/ touches every area. The
component shards are the ones of ci/shard-plan.json: the selection holds the touched areas' modules,
grouped by the plan shard each sits in, so a red `component-07` here is the CI stage of that name.
The modules run are the ones on disk in the checkout, never the plan's list: a module on disk that
the plan does not hold yet (new or moved work) is added under `unplanned`, and a plan module no
longer on disk (moved or removed) is dropped. The unit modules are every test module under
tests/unit/ on disk. The e2e layer is the gate's, never this recipe's. Stdlib only.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import risky_paths  # noqa: E402
import shard_plan  # noqa: E402
from tests import tier_layers  # noqa: E402

PLAN_FILE = REPO_ROOT / "ci" / "shard-plan.json"
MAX_WORKERS = 8

# Files outside src/ralphd/ and tests/, in prefix order: (prefix or exact path, area).
OTHER_PATHS: tuple[tuple[str, str], ...] = (
    ("docs/", "docs"), ("SPEC.md", "docs"), ("README.md", "docs"), ("REMIX.md", "docs"),
    ("examples/", "docs"), ("ci/", "docs"), ("Jenkinsfile", "docs"), ("scripts/", "docs"),
    ("container/", "container"),
    ("pyproject.toml", "install"), ("tests_package_pin.py", "install"), ("skills/", "install"),
)


def area_of_changed_path(path: str, table: Mapping[str, str]) -> str | None:
    """The area a changed path belongs to, `*` for every area, None for a path no area owns
    (the unit layer and the e2e layer, or a file no test area reads)."""
    path = path.strip().removeprefix("./")
    if path.startswith("src/ralphd/"):
        return tier_layers.area_for_path(path, table)
    if path.startswith("tests/"):
        area = tier_layers.area_of(path)
        if area in tier_layers.AREAS:
            return area
        if path.startswith(("tests/unit/", "tests/e2e/")):
            return None
        return "*"
    for prefix, area in OTHER_PATHS:
        if path == prefix or (prefix.endswith("/") and path.startswith(prefix)):
            return area
    return None


def areas_touched(paths: Iterable[str], table: Mapping[str, str]) -> list[str]:
    """The touched areas, in the area order of tier_layers.AREAS."""
    hit: set[str] = set()
    for path in paths:
        area = area_of_changed_path(path, table)
        if area == "*":
            return list(tier_layers.AREAS)
        if area:
            hit.add(area)
    return [a for a in tier_layers.AREAS if a in hit]


def _modules_under(root: Path, *parts: str) -> list[str]:
    base = root.joinpath("tests", *parts)
    if not base.is_dir():
        return []
    return sorted(p.relative_to(root).as_posix() for p in base.rglob("*.py")
                  if tier_layers.is_test_module(p.name) and "__pycache__" not in p.parts)


def disk_modules(root: Path, area: str) -> list[str]:
    """The test modules of tests/component/<area>/ on disk."""
    return _modules_under(root, "component", area)


def unit_modules(root: Path) -> list[str]:
    """The test modules of tests/unit/ on disk."""
    return _modules_under(root, "unit")


def select(plan: Mapping, paths: Iterable[str], table: Mapping[str, str],
           root: Path = REPO_ROOT) -> dict:
    """What the recipe runs for a diff: the touched areas, the unit modules on disk, and the
    component modules on disk of those areas, grouped by plan shard id (`unplanned` for a module
    the plan lacks). A plan module that is not on disk is never selected."""
    areas = areas_touched(paths, table)
    on_disk = {m for area in areas for m in disk_modules(root, area)}
    component: dict[str, list[str]] = {}
    planned: set[str] = set()
    for shard in plan["selections"]["component"]["shards"]:
        # A module split across shards (a shard's `nodes`) is run whole, once, by the first shard
        # that holds any of it: the recipe runs modules on disk, so a node is never listed twice.
        for module in shard_plan.shard_modules(shard):
            if module in planned:
                continue
            planned.add(module)
            if module in on_disk:
                component.setdefault(shard["id"], []).append(module)
    unplanned = sorted(on_disk - planned)
    if unplanned:
        component["unplanned"] = unplanned
    return {"areas": areas, "unit": unit_modules(root), "component": component}


def selection_lines(chosen: Mapping) -> list[str]:
    lines = ["areas touched: " + (", ".join(chosen["areas"]) or "none"),
             f"unit: {len(chosen['unit'])} modules"]
    for shard_id, modules in chosen["component"].items():
        by_area = sorted({tier_layers.area_of(m) or "?" for m in modules})
        lines.append(f"{shard_id} ({', '.join(by_area)}): {len(modules)} modules")
    return lines


def pytest_args(chosen: Mapping, workers: int) -> list[str]:
    modules = list(chosen["unit"])
    for group in chosen["component"].values():
        modules.extend(group)
    modules = list(dict.fromkeys(modules))
    return ["-q", "-n", str(workers), "--dist", "loadfile", "--max-worker-restart=2",
            "--timeout=120", *modules]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--base", help="the ref to compare against (default origin/main, else main)")
    ap.add_argument("--paths-file", help="changed paths from this file instead of git")
    ap.add_argument("--list", action="store_true", help="print the selection and stop")
    ap.add_argument("--workers", type=int, default=MAX_WORKERS,
                    help=f"pytest-xdist workers, at most {MAX_WORKERS}")
    ap.add_argument("--plan", default=str(PLAN_FILE), help="the shard plan")
    ap.add_argument("--root", default=str(REPO_ROOT), help="the repository to diff")
    args, extra = ap.parse_known_args(argv)
    if not 1 <= args.workers <= MAX_WORKERS:
        print(f"verify-task: --workers is 1..{MAX_WORKERS}", file=sys.stderr)
        return 2
    try:
        plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
        table = tier_layers.load_area_table(REPO_ROOT)
        if args.paths_file:
            text = sys.stdin.read() if args.paths_file == "-" else Path(args.paths_file).read_text()
            paths = text.splitlines()
        else:
            root = Path(args.root)
            paths = risky_paths.changed_paths(root, risky_paths.base_ref(root, args.base))
    except (risky_paths.RiskyError, OSError, ValueError) as err:
        print(f"verify-task: {err}", file=sys.stderr)
        return 2
    chosen = select(plan, paths, table, Path(args.root))
    print("\n".join(selection_lines(chosen)))
    if args.list:
        return 0
    cmd = [sys.executable, "-m", "pytest", *pytest_args(chosen, args.workers), *extra]
    os.chdir(args.root)
    os.execv(cmd[0], cmd)


if __name__ == "__main__":
    sys.exit(main())
