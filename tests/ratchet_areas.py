"""The area guards of the ratchet data files (PRD E.1 and E.2), stdlib only.

* `tests/data/ratchets/covers-baseline.txt`: every line carries `# area: <area>`, naming one
  of the nine areas of `tests/data/layers/area-table.json` (the area whose source the clause
  describes). A line tagged with a *drained* area fails: that area's clauses all have an owning
  test by the time the area is drained, so none may stay in the baseline.
* `tests/data/ratchets/{fake-clock,nested-pytest,stub-env}-allowlist.txt`: an entry whose module
  sits under `tests/component/<area>/` of a drained area fails unless the line carries
  `# needs: engine-clock` (the entry can only be drained with an engine-side clock, T2b).
* `tests/data/ratchets/drained-areas.txt` is the drained set: one T2a area per line.

`python -m tests.ratchet_areas [--root DIR]` prints one `file:line: problem` per violation and
exits 1 when there is one. The behaviour is described in docs/testing.md ("Area guards").
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from tests import tier_layers

DATA_DIR = Path("tests") / "data" / "ratchets"
DRAINED_FILE = "drained-areas.txt"
COVERS_FILE = "covers-baseline.txt"
ALLOWLIST_FILES = ("fake-clock-allowlist.txt", "nested-pytest-allowlist.txt", "stub-env-allowlist.txt")
# The areas a wave may drain: every area with test machinery of its own to consolidate
# (engine and cli stay with T2b).
DRAINABLE = ("docs", "judges", "spend", "hub", "install", "container", "distributed")
ENGINE_CLOCK_TAG = "needs: engine-clock"

_AREA_TAG = re.compile(r"#\s*area:\s*(\S+)\s*$")
_NEEDS_TAG = re.compile(r"#\s*needs:\s*engine-clock\s*$")


@dataclass(frozen=True)
class Line:
    file: str
    number: int
    text: str

    @property
    def key(self) -> str:
        return tier_layers.entry_key(self.text)


def data_lines(root: Path, name: str) -> list[Line]:
    """The entry lines of a ratchet data file, with their 1-based line numbers."""
    path = Path(root) / DATA_DIR / name
    if not path.is_file():
        return []
    rel = (DATA_DIR / name).as_posix()
    return [Line(rel, n, text.rstrip()) for n, text in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
            if tier_layers.entry_key(text)]


def area_tag(text: str) -> str | None:
    """The area a data line's trailing `# area: <area>` tag names, or None without one."""
    match = _AREA_TAG.search(text)
    return None if match is None else match.group(1)


def drained_areas(root: Path) -> list[str]:
    return [line.key for line in data_lines(root, DRAINED_FILE)]


def drained_problems(root: Path) -> list[str]:
    """A drained-set line that names no area that a wave may drain."""
    return [f"{line.file}:{line.number}: {line.key!r} is not a drainable area ({', '.join(DRAINABLE)})"
            for line in data_lines(root, DRAINED_FILE) if line.key not in DRAINABLE]


def covers_area_problems(root: Path, drained: set[str] | None = None) -> list[str]:
    drained = set(drained_areas(root) if drained is None else drained)
    problems = []
    for line in data_lines(root, COVERS_FILE):
        area = area_tag(line.text)
        if area is None:
            problems.append(f"{line.file}:{line.number}: {line.key} has no '# area: <area>' tag")
        elif area not in tier_layers.AREAS:
            problems.append(
                f"{line.file}:{line.number}: {line.key} is tagged with {area!r}, "
                f"which is none of the areas {', '.join(tier_layers.AREAS)}")
        elif area in drained:
            problems.append(
                f"{line.file}:{line.number}: {line.key} is tagged '# area: {area}', a drained "
                "area: give the clause an owning test and remove the entry")
    return problems


def allowlist_area_problems(root: Path, drained: set[str] | None = None) -> list[str]:
    drained = set(drained_areas(root) if drained is None else drained)
    problems = []
    for name in ALLOWLIST_FILES:
        for line in data_lines(root, name):
            area = tier_layers.area_of(line.key)
            if area in drained and not _NEEDS_TAG.search(line.text):
                problems.append(
                    f"{line.file}:{line.number}: {line.key} sits in the drained area {area} and is not "
                    f"tagged '# {ENGINE_CLOCK_TAG}': drain the module or tag the entry")
    return problems


def area_problems(root: Path, drained: set[str] | None = None) -> list[str]:
    return (drained_problems(root) + covers_area_problems(root, drained)
            + allowlist_area_problems(root, drained))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tests.ratchet_areas", description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=str(tier_layers.REPO_ROOT))
    args = parser.parse_args(argv)
    problems = area_problems(Path(args.root))
    for problem in problems:
        print(problem)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
