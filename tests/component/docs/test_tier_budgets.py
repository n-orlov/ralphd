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
* **Sweep timing targets (stated, not recorded).** Measuring a lane's wall clock means *running* it,
  which no per-task check can afford, so no document carries a measurement and nothing here reads
  one. What `docs/testing.md`'s "Budgets" section states, and what is checked here, is the policy:
  the plain Jenkins gate's and `ci/verify-task`'s targets, where the timings are recorded (the run's
  artifacts, never a commit) and the launch-SHA comparison for a miss. The section carries no
  wall-clock table, and the retired dev-layout rows are gone.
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
    "unit": {"tests": 3257, "modules": 107},
    "component": {"tests": 30855, "modules": 1015},
    "e2e": {"tests": 522, "modules": 130},
    "engine": {"tests": 5676, "modules": 288},
    "judges": {"tests": 1913, "modules": 92},
    "spend": {"tests": 839, "modules": 38},
    "cli": {"tests": 3877, "modules": 124},
    "hub": {"tests": 1124, "modules": 56},
    "container": {"tests": 75, "modules": 6},
    "distributed": {"tests": 14064, "modules": 327},
    "docs": {"tests": 2961, "modules": 68},
    "install": {"tests": 326, "modules": 16},
}

# What the "Budgets" section of docs/testing.md must state about the sweep timing targets. Each clause
# is a name and the phrase (whitespace-normalised, case-insensitive) that carries it.
BUDGETS_HEADING = "## Budgets"
SWEEP_CLAUSES: dict[str, str] = {
    "gate-target": r"plain Jenkins gate .{0,40}finishes within 30 minutes",
    "gate-without-mutation": r"no `ralphd/mutation` build running at the same time",
    "verify-task-target": r"`ci/verify-task` finishes within 2 minutes for a diff that touches one area",
    "verify-task-where": r"measured on the job container",
    "recorded-outside-the-repo": r"recorded in the run's artifacts .{0,40}never in a commit",
    "launch-sha-comparison": r"same measurement is taken at the launch SHA",
    "only-slower-is-a-finding": r"only a head that is slower than the launch SHA is a finding",
}
# A table whose header names a wall-clock column is a recorded measurement, which this doc no longer
# carries; `wall clock` in prose is fine.
_RECORDED_COLUMN_RE = re.compile(
    r"^\s*\|(?:[^|\n]*\|)*?\s*(?:budget )?(?:wall clock|PRD target|target met\?)\s*\|[^\n]*$",
    re.IGNORECASE | re.MULTILINE)


def budgets_section(text: str) -> str:
    """The text of the "## Budgets" section, up to the next level-two heading."""
    start = text.index(BUDGETS_HEADING + "\n")
    end = re.search(r"^## ", text[start + len(BUDGETS_HEADING):], re.MULTILINE)
    return text[start:start + len(BUDGETS_HEADING) + end.start()] if end else text[start:]


def budget_doc_problems(text: str) -> list[str]:
    """Every way the doc fails to state the sweep targets, or still records a wall-clock table.

    The whole discriminator of this module's doc half, kept as a plain function over the doc's text
    so a mutated doc can be checked without touching the file."""
    problems: list[str] = []
    section = " ".join(budgets_section(text).split())
    for name, pattern in SWEEP_CLAUSES.items():
        if not re.search(pattern, section, re.IGNORECASE):
            problems.append(f"the Budgets section does not state `{name}` (/{pattern}/)")
    for match in _RECORDED_COLUMN_RE.finditer(text):
        problems.append(f"a table header records wall clock again: {match.group(0).strip()[:80]!r}")
    for retired in ("dev-layout, `PYTHONUSERBASE`", "retired unfiltered measurement"):
        if retired in text:
            problems.append(f"the retired dev-layout measurement is back: {retired!r}")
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
# the sweep timing targets, stated in the doc
# --------------------------------------------------------------------------

def test_the_budgets_section_states_the_sweep_timing_targets() -> None:
    problems = budget_doc_problems(TESTING_DOC.read_text())
    assert not problems, "docs/testing.md:\n" + "\n".join(problems)


def test_the_sweep_target_guard_discriminates() -> None:
    """Each clause is load-bearing: dropping or changing the phrase that carries it is reported by
    name, on a copy of the real doc. A retired dev-layout row or a recorded wall-clock table put back
    is reported too."""
    text = TESTING_DOC.read_text()
    assert not budget_doc_problems(text)
    section = budgets_section(text)
    for name, pattern in SWEEP_CLAUSES.items():
        flat = " ".join(section.split())
        phrase = re.search(pattern, flat, re.IGNORECASE).group(0)
        # the section is hard-wrapped, so mutate its whitespace-normalised copy
        body = flat[len(BUDGETS_HEADING):].replace(phrase, "X")
        mutated = text.replace(section, BUDGETS_HEADING + "\n" + body + "\n\n", 1)
        assert mutated != text, name
        assert any(f"`{name}`" in p for p in budget_doc_problems(mutated)), name
    recorded = text + "\n| lane | wall clock | budget wall clock |\n|---|---|---|\n| gate | 1 s | 9 s |\n"
    assert any("records wall clock again" in p for p in budget_doc_problems(recorded))
    retired = text + "\n| dev-layout, `PYTHONUSERBASE` unset | 2047.32 s |\n"
    assert any("retired dev-layout" in p for p in budget_doc_problems(retired))


def test_spec_14_4_points_at_the_budgets_section_not_a_wall_clock_table() -> None:
    """SPEC §14.4 describes what the linked section holds: the sweep targets and the ceilings, with
    the measured wall clocks in the run's artifacts."""
    spec = " ".join((REPO_ROOT / "SPEC.md").read_text().split())
    start = spec.index("### 14.4 Running the suite")
    section = spec[start:spec.index("## 15. Deferred", start)]
    assert re.search(r'the "Budgets" section of `docs/testing\.md` states the sweep timing targets', section)
    assert "records each lane's wall clock" not in section
    assert "budget table" not in section
    assert "never in a document" in section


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
