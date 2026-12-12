"""Task 004 (requirement G.8): the suite has declared budgets, and a layer or area that outgrows its
budget fails here.

Two halves, because the two facts have very different costs to check:

* **Counts (live).** A layer (`unit`, `component`, `e2e`) and each component area (the directory
  under tests/component/) holds the tests collected there. This module asks pytest itself, in a
  `--collect-only` child, how many tests and how many modules each holds and compares that against
  the ratcheting ceiling `TIER_CEILINGS` declares, in this module, as a code constant (v0.21 task
  062, requirement N.4: "the ratcheting ceilings ... are code, they cannot go stale silently").
  Add enough tests to push a layer or an area past its ceiling and this goes red; a planted module
  proves it does.
* **Wall clock (recorded).** Measuring a lane's wall clock means *running* it, which no per-task
  records test can afford. So the wall clock is a recorded measurement in `docs/testing.md`'s
  budget table, and what is checked here is that every recorded number sits inside the budget
  declared beside it, and that a number which misses the PRD's target is disclosed as missed *with*
  that measured number rather than quietly rounded into compliance.

The wall-clock half still reads the doc, since that half checks a *recorded*
measurement against a *recorded* budget -- both numbers already live nowhere
else. The live count/module ratchet no longer does: its ceiling is a code
constant below, not a doc cell, so it cannot drift when `docs/testing.md`'s
count rows are edited or deleted (v0.21 task 063).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests import tier_layers


REPO_ROOT = Path(__file__).resolve().parents[3]
TESTING_DOC = REPO_ROOT / "docs" / "testing.md"
VERIFY_PROMPT = REPO_ROOT / "src" / "ralphd" / "prompts" / "task-verify.md"

# The PRD's own G.8 targets (docs/prds/v0.19-a-note-is-not-a-rejection.md,
# requirement G.8): the contract this suite is measured against. Wall-clock
# targets are per lane and live in the table's own "PRD target" column; the
# tier-wide test/module counts used to be checked here too, by
# `test_the_tier_wide_count_targets_are_met_or_disclosed`, which v0.21 task
# 043 retired -- see that retirement's note below.

# The new layers (PRD A.7): marker applied from the directory at collection.
LAYER_MARKERS = ("unit", "component", "e2e")

# The ratcheting ceilings for the live collected-count check below: a code constant, so it cannot go
# stale silently. One entry per layer (`unit`, `component`, `e2e`) and per component area (the
# directory under tests/component/); each value sits on the count `--collect-only` measured when it
# last moved (a test count and a module count, the modules being the files that hold them). A value
# may be lowered to the measured count freely; raising one needs the tests that earned the room named
# in the commit message that moves it.
TIER_CEILINGS: dict[str, dict[str, int]] = {
    "unit": {"tests": 1700, "modules": 84},
    "component": {"tests": 11380, "modules": 583},
    "e2e": {"tests": 183, "modules": 46},
    "engine": {"tests": 4004, "modules": 250},
    "judges": {"tests": 1420, "modules": 91},
    "spend": {"tests": 904, "modules": 38},
    "cli": {"tests": 963, "modules": 65},
    "hub": {"tests": 827, "modules": 47},
    "container": {"tests": 70, "modules": 5},
    "distributed": {"tests": 107, "modules": 4},
    "docs": {"tests": 2786, "modules": 67},
    "install": {"tests": 299, "modules": 16},
}

# The budget table: one row per *lane* (a tier plus the recipe that runs it).
# No `tests`/`modules`/`budget tests`/`budget modules` columns -- those moved
# out of this doc entirely (v0.21 task 062/063, requirement N.4); this table
# now carries only the wall-clock half, which is a recorded measurement
# against a recorded budget, not a live collected count.
BUDGET_COLUMNS = ("lane", "marker", "recipe", "wall clock",
                  "budget wall clock", "PRD target", "target met?")

_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
# A cell that deliberately states "no target of this kind for this lane".
_NO_TARGET = {"-", "--", "\u2014", "n/a", "none"}


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _is_separator(cells: list[str]) -> bool:
    return all(set(c) <= set("-: ") and c for c in cells)


def parse_budget_table(text: str) -> list[dict[str, str]]:
    """Every row of the budget table, as `column name -> raw cell text`.

    The table is found by its header, not by position, so prose may move
    around it freely.
    """
    rows: list[dict[str, str]] = []
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if not line.lstrip().startswith("|"):
            continue
        header = _cells(line)
        if [c.lower() for c in header] != [c.lower() for c in BUDGET_COLUMNS]:
            continue
        for following in lines[index + 1:]:
            if not following.lstrip().startswith("|"):
                break
            cells = _cells(following)
            if _is_separator(cells):
                continue
            if len(cells) != len(BUDGET_COLUMNS):
                pytest.fail(f"budget table row has {len(cells)} cells, "
                            f"expected {len(BUDGET_COLUMNS)}: {following!r}")
            rows.append(dict(zip(BUDGET_COLUMNS, cells)))
        break
    return rows


def _number(cell: str) -> float | None:
    match = _NUMBER_RE.search(cell.replace(",", ""))
    return float(match.group(0)) if match else None


def budget_violations(text: str) -> list[str]:
    """Every lane whose recorded measurement exceeds its declared budget.

    The whole discriminator of this module, kept as a plain function over the
    doc's text so a mutated table can be checked without touching the file.
    """
    problems: list[str] = []
    for row in parse_budget_table(text):
        lane = row["lane"]
        for measured_col, budget_col in (("wall clock", "budget wall clock"),):
            measured, budget = _number(row[measured_col]), _number(row[budget_col])
            if measured is None or budget is None:
                problems.append(f"{lane}: {measured_col}/{budget_col} carries no "
                                f"number ({row[measured_col]!r} / {row[budget_col]!r})")
                continue
            if measured > budget:
                problems.append(
                    f"{lane}: measured {measured_col} {row[measured_col]!r} exceeds "
                    f"the declared budget {row[budget_col]!r}")
    return problems


def _modules(node_ids: list[str]) -> set[str]:
    return {node.split("::", 1)[0] for node in node_ids}


# --------------------------------------------------------------------------
# the tiers exist and are wired where the requirement says
# --------------------------------------------------------------------------

def test_the_verify_prompt_selects_the_projects_per_task_tier() -> None:
    # The verify prompt is generic across projects, so it names no marker of
    # this repository's own: it selects the project's per-task tier from the
    # measured test commands the Standing rules block records.
    verify = " ".join(VERIFY_PROMPT.read_text().split())
    assert re.search(r"cheapest per-task tier -- the measured test commands "
                     r"the notes' `## Standing rules` block records", verify), (
        "the verify prompt does not select the project's per-task tier for "
        "its per-task run")


# --------------------------------------------------------------------------
# the budget guard
# --------------------------------------------------------------------------

def test_the_budget_table_exists() -> None:
    rows = parse_budget_table(TESTING_DOC.read_text())
    assert rows, ("docs/testing.md has no budget table with the columns "
                  f"{BUDGET_COLUMNS}")


def test_no_lane_exceeds_its_declared_budget() -> None:
    problems = budget_violations(TESTING_DOC.read_text())
    assert not problems, (
        "docs/testing.md records a tier over its own declared budget:\n"
        + "\n".join(problems))


def test_the_budget_guard_discriminates() -> None:
    """The mutation this guard exists to catch: a measurement pushed past the
    budget beside it. Applied to a copy of the real table, so the check is
    proven on the real column layout rather than on a hand-built fixture."""
    text = TESTING_DOC.read_text()
    assert not budget_violations(text)
    rows = parse_budget_table(text)
    row = rows[0]
    blown = text.replace(
        f"| {row['recipe']} | {row['wall clock']} |",
        f"| {row['recipe']} | 99999 s |", 1)
    assert blown != text, "could not mutate the first budget row"
    problems = budget_violations(blown)
    assert any("wall clock" in p for p in problems), (
        f"a 99999 s wall clock inside a smaller budget went unreported: {problems}")


def test_a_missed_prd_target_is_disclosed_with_its_measured_number() -> None:
    """A target the suite does not meet is stated as missed, with the number.

    The PRD's rule for requirement G: "a missed target is disclosed with its
    number, not hidden".
    """
    text = TESTING_DOC.read_text()
    for row in parse_budget_table(text):
        target = _number(row["PRD target"])
        if target is None:
            assert row["PRD target"].lower() in _NO_TARGET, (
                f"{row['lane']}: PRD target cell {row['PRD target']!r} carries "
                "neither a number nor an explicit 'no target' marker")
            continue
        measured = _number(row["wall clock"])
        verdict = row["target met?"]
        if measured is not None and measured > target:
            assert "MISSED" in verdict.upper(), (
                f"{row['lane']}: measured {row['wall clock']} against a "
                f"{row['PRD target']} target, but the verdict cell says "
                f"{verdict!r}")
            assert _NUMBER_RE.search(verdict), (
                f"{row['lane']}: the miss is declared without its measured "
                f"number: {verdict!r}")
        else:
            assert "MISSED" not in verdict.upper(), (
                f"{row['lane']}: measured {row['wall clock']} is inside its "
                f"{row['PRD target']} target, but the verdict says {verdict!r}")


# --------------------------------------------------------------------------
# the live half: what the tiers actually collect
# --------------------------------------------------------------------------

def ceiling_problems(node_ids: list[str], ceilings: dict[str, dict[str, int]]) -> list[str]:
    """Every layer or area whose collected tests or modules exceed its ceiling.

    A node belongs to its layer (`tier_layers.layer_of`) and, below e2e, to the component area of its
    directory (`tier_layers.area_of`); the `component` layer holds every area."""
    held: dict[str, list[str]] = {name: [] for name in ceilings}
    for node in node_ids:
        for name in (tier_layers.layer_of(node), tier_layers.area_of(node)):
            if name in held:
                held[name].append(node)
    problems = []
    for name, ceiling in ceilings.items():
        nodes = held[name]
        if len(nodes) > ceiling["tests"]:
            problems.append(f"{name} collects {len(nodes)} tests, over the {ceiling['tests']} "
                            "ceiling in TIER_CEILINGS")
        modules = _modules(nodes)
        if len(modules) > ceiling["modules"]:
            problems.append(f"{name} collects {len(modules)} modules, over the {ceiling['modules']} "
                            "ceiling in TIER_CEILINGS")
    return problems


def test_every_layer_and_area_is_inside_its_declared_ceiling() -> None:
    assert set(TIER_CEILINGS) == set(LAYER_MARKERS) | set(tier_layers.AREAS)
    node_ids = sorted(tier_layers.collect_membership(REPO_ROOT))
    assert node_ids, "the collection holds no test at all"
    problems = ceiling_problems(node_ids, TIER_CEILINGS)
    assert not problems, "\n".join(problems)


def test_a_planted_module_pushes_its_layer_or_area_past_the_ceiling() -> None:
    """The ratchet fires: one more module with one more test in a layer or area is over the ceiling
    that sits on its measured count, and only the entries that hold the plant go over. The plant is
    added to the real collection, so the ceilings checked are the real ones. A ceiling above its
    count would absorb the plant and fail here: each is the measured count, not a round number above."""
    node_ids = sorted(tier_layers.collect_membership(REPO_ROOT))
    plants = {"unit": "tests/unit", "e2e": "tests/e2e",
              **{area: f"tests/component/{area}" for area in tier_layers.AREAS}}
    for name, directory in plants.items():
        planted = node_ids + [f"{directory}/test_planted_over_the_ceiling.py::test_one"]
        problems = ceiling_problems(planted, TIER_CEILINGS)
        held_by = {name} | ({"component"} if name in tier_layers.AREAS else set())
        for held in held_by:
            mine = [p for p in problems if p.startswith(f"{held} collects")]
            assert any("tests, over" in p for p in mine) and any("modules, over" in p for p in mine), (
                name, held, problems)
        assert {p.split(" collects ")[0] for p in problems} == held_by, (name, problems)
