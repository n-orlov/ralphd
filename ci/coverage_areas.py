#!/usr/bin/env python3
"""Per-area line and branch coverage (docs/ci.md "Coverage by area"): the gate's combined coverage
data file, split over the source areas of tests/data/layers/area-table.json.

    ci/coverage_areas.py --data coverage/.coverage --rcfile ci/coveragerc --out coverage/areas.json

Every measured source file belongs to the area of the longest table key that is the path itself or a
directory prefix of it (`tier_layers.area_for_path`). For each area the output carries the number of
files, the statements and the branches the measurement counts, how many of each ran, and the two
percentages, in one decimal:

    {"areas": {"judges": {"files": 2, "lines": {"covered": 8, "total": 10, "percent": 80.0},
                          "branches": {"covered": 3, "total": 4, "percent": 75.0}}, ...}}

An area whose files have no branches (or no statements) is fully covered for that kind: 100.0. A file
no area claims is listed under "unmapped". Run from the checkout whose sources the data file names
(its file names are relative to each shard's checkout, ci/coveragerc), or pass --root.

The module needs the `coverage` package, which the controller's step installs from the wheelhouse
(ci/jenkins-coverage.sh); everything else is the standard library.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from tests import tier_layers  # noqa: E402


def percent(covered: int, total: int) -> float:
    """`covered` of `total` as a percentage rounded to one decimal. Nothing to cover (an area whose
    files have no branch) is fully covered: 100.0, so every area with source has a number."""
    if total <= 0:
        return 100.0
    return round(100.0 * covered / total, 1)


def aggregate(files: Mapping[str, Mapping], table: Mapping[str, str]) -> dict:
    """The per-area summary of `coverage json`'s `files` mapping (path -> {"summary": ...})."""
    tally: dict[str, dict[str, int]] = {}
    unmapped: list[str] = []
    for path in sorted(files):
        area = tier_layers.area_for_path(path.replace(os.sep, "/"), table)
        if area is None:
            unmapped.append(path)
            continue
        summary = files[path]["summary"]
        row = tally.setdefault(area, dict.fromkeys(
            ("files", "lines_covered", "lines_total", "branches_covered", "branches_total"), 0))
        row["files"] += 1
        row["lines_covered"] += summary["covered_lines"]
        row["lines_total"] += summary["num_statements"]
        row["branches_covered"] += summary.get("covered_branches", 0)
        row["branches_total"] += summary.get("num_branches", 0)
    areas = {}
    for area in sorted(tally):
        row = tally[area]
        areas[area] = {
            "files": row["files"],
            "lines": {"covered": row["lines_covered"], "total": row["lines_total"],
                      "percent": percent(row["lines_covered"], row["lines_total"])},
            "branches": {"covered": row["branches_covered"], "total": row["branches_total"],
                         "percent": percent(row["branches_covered"], row["branches_total"])},
        }
    return {"areas": areas, "unmapped": unmapped}


def measure(data_file: Path, rcfile: Path, root: Path, table: Mapping[str, str]) -> dict:
    """Read `data_file` with `rcfile`'s settings, from `root`, and summarise it per area."""
    import coverage

    data_file = Path(data_file).resolve()
    rcfile = Path(rcfile).resolve()
    here = Path.cwd()
    os.chdir(root)
    try:
        cov = coverage.Coverage(data_file=str(data_file), config_file=str(rcfile))
        cov.load()
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp) / "coverage.json"
            cov.json_report(outfile=str(raw))
            files = json.loads(raw.read_text(encoding="utf-8"))["files"]
    finally:
        os.chdir(here)
    return aggregate(files, table)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--data", required=True, type=Path, help="the combined coverage data file")
    ap.add_argument("--rcfile", default=REPO_ROOT / "ci" / "coveragerc", type=Path)
    ap.add_argument("--root", default=Path.cwd(), type=Path, help="the checkout the data file names")
    ap.add_argument("--table", type=Path, help="the area table (default: the root's)")
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args(argv)
    root = args.root.resolve()
    out = args.out.resolve()
    table = (json.loads(args.table.read_text(encoding="utf-8")) if args.table
             else tier_layers.load_area_table(root))
    result = measure(args.data, args.rcfile, root, table)
    out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    for area, row in result["areas"].items():
        print(f"coverage: {area}: lines {row['lines']['percent']}% branches {row['branches']['percent']}%")
    return 0


if __name__ == "__main__":
    sys.exit(main())
