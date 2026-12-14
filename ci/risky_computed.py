#!/usr/bin/env python3
"""The computed risky-path category (docs/ci.md "The risky-path rule"): a source file whose lines
only the extended build's tests mostly cover is risky even when nobody wrote it into `ci/risky-paths`.

    ci/risky_computed.py --gate <gate data> --extended <extended data> [--risky ci/risky-paths]

`--gate` is the combined coverage data file of the gate's shards, `--extended` the combined data
file of the extended build's shards (ci/jenkins-coverage.sh writes both). For each file either one
measured, the union of the lines the two ran is compared with the lines the gate ran: a file is
*extended-mainly* when more than half of its union-covered lines were run by the extended data
and not by the gate (the gate vouches for less than half of what any test touched). Each such
file must match a glob of the risky table, or the check fails: it prints one
`risky-computed: <path>: <n> of <m> union-covered lines only in the extended tests, not in ci/risky-paths`
line per file and exits 1. A clean pass prints how many files it checked and exits 0. Exit 2 is a
usage or data problem (a missing or unreadable file), never a verdict.

The module needs the `coverage` package, which the controller's step installs from the wheelhouse
(ci/jenkins-coverage.sh); the glob matching is ci/risky_paths.py's, stdlib only.
"""
from __future__ import annotations

import argparse
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

import risky_paths


def extended_mainly(gate: Iterable[int], extended: Iterable[int]) -> tuple[int, int]:
    """(lines only the extended data ran, lines either ran) for one file."""
    gate = set(gate)
    union = gate | set(extended)
    return len(union - gate), len(union)


def is_extended_mainly(only_extended: int, union: int) -> bool:
    """More than half of the union-covered lines ran in the extended data alone."""
    return union > 0 and 2 * only_extended > union


def uncovered_risky(lines: Mapping[str, tuple[set[int], set[int]]], globs: Iterable[str]) -> list[tuple[str, int, int]]:
    """(path, only-extended lines, union lines) for each extended-mainly file no glob matches,
    in path order. `lines` maps a path to its (gate lines, extended lines)."""
    globs = list(globs)
    found = []
    for path in sorted(lines):
        gate, extended = lines[path]
        only_extended, union = extended_mainly(gate, extended)
        if is_extended_mainly(only_extended, union) and not risky_paths.risky_matches([path], globs):
            found.append((path, only_extended, union))
    return found


def read_lines(data_file: Path) -> dict[str, set[int]]:
    """Each measured file of a coverage data file and the lines it ran (arcs count as their lines)."""
    import coverage

    data = coverage.CoverageData(basename=str(data_file))
    data.read()
    return {path: set(data.lines(path) or ()) for path in data.measured_files()}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--gate", required=True, type=Path, help="the gate shards' combined data file")
    ap.add_argument("--extended", required=True, type=Path, help="the extended shards' combined data file")
    ap.add_argument("--risky", default=risky_paths.TABLE_FILE, type=Path, help="the glob table")
    args = ap.parse_args(argv)
    try:
        globs = risky_paths.read_table(args.risky.read_text(encoding="utf-8"))
        for path in (args.gate, args.extended):
            if not path.is_file():
                raise OSError(f"{path}: no such coverage data file")
        gate = read_lines(args.gate)
        extended = read_lines(args.extended)
    except Exception as err:  # coverage raises its own errors for a file that is not data
        print(f"risky_computed: {err}", file=sys.stderr)
        return 2
    lines = {path: (gate.get(path, set()), extended.get(path, set())) for path in sorted(set(gate) | set(extended))}
    missing = uncovered_risky(lines, globs)
    for path, only_extended, union in missing:
        print(f"risky-computed: {path}: {only_extended} of {union} union-covered lines only in the "
              "extended tests, not in ci/risky-paths")
    if missing:
        print(f"risky-computed: {len(missing)} extended-mainly file(s) missing from the risky table; "
              "add each to ci/risky-paths")
        return 1
    print(f"risky-computed: {len(lines)} measured files checked, none extended-mainly outside ci/risky-paths")
    return 0


if __name__ == "__main__":
    sys.exit(main())
