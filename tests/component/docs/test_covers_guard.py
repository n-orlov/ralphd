"""`covers` and its guard (PRD A.4): `@covers("SPEC §x.y")` names the test that owns a SPEC
clause, at the unit, component and e2e layers alike. The guard lists the SPEC clauses no test
owns, compares the list to the checked-in, shrink-only baseline
(tests/data/ratchets/covers-baseline.txt), and fails when one clause has owners at two layers
(a reference from a higher layer is not an owner).

The real tree is held to it, the baseline is held to its frozen launch seed, and the guard is
proven on planted trees: a new unowned clause, a clause owned at two layers, a higher-layer
reference that is not an owner, a typo'd clause and a stale baseline entry.
"""

from __future__ import annotations

import hashlib
import json
import tomllib
from pathlib import Path

import pytest

from tests import covers_ratchet as guard
from tests import tier_layers

pytest_plugins = ["pytester"]

REPO = Path(__file__).resolve().parents[3]

# The frozen seed: the SPEC clauses no test owned at the launch tree.
LAUNCH_SIZE = 86
LAUNCH_DIGEST = "976775562c999be3e53c888eada761bb3b82cd0a6f55cd0570b5502e8d257a8e"

SPEC = (
    "# product spec\n\n## 1. Why\n\ntext\n\n## 4. The loop\n\n### 4.1 Phases\n\n"
    "```\n# 9.9 a comment inside a fence is no clause\n```\n\n### 4.2 Iterations\n\n"
    "#### 4.2.1 Deep\n\n### Unnumbered heading\n")
CLAUSES = ["SPEC §1", "SPEC §4", "SPEC §4.1", "SPEC §4.2", "SPEC §4.2.1"]


def _tree(root: Path, modules: dict[str, str], baseline: list[str], *, launch: list[str] | None = None,
          rename_map: dict[str, str] | None = None, spec: str = SPEC) -> Path:
    files = dict(modules)
    files[guard.SPEC_FILE] = spec
    files[f"{tier_layers.DATA_DIR}/{tier_layers.RENAME_MAP_FILE}"] = json.dumps(rename_map or {})
    files[f"{guard.DATA_DIR}/{guard.BASELINE_FILE}"] = "".join(f"{c}\n" for c in baseline)
    files[f"{guard.DATA_DIR}/{guard.LAUNCH_FILE}"] = "".join(f"{c}\n" for c in (baseline if launch is None else launch))
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def _owner(*clauses: str, reference: bool = False) -> str:
    args = ", ".join(repr(c) for c in clauses) + (", reference=True" if reference else "")
    return f"from tests.covers import covers\n\n\n@covers({args})\ndef test_x():\n    assert True\n"


def _all_but(*owned: str) -> list[str]:
    return [c for c in CLAUSES if c not in owned]


# --- the real tree ---------------------------------------------------------

def test_the_repository_obeys_the_covers_guard():
    assert guard.covers_problems(REPO) == []


def test_the_launch_seed_is_frozen():
    seed = REPO / guard.DATA_DIR / guard.LAUNCH_FILE
    assert len(guard.launch_clauses(REPO)) == LAUNCH_SIZE
    assert hashlib.sha256(seed.read_bytes()).hexdigest() == LAUNCH_DIGEST


def test_the_baseline_is_a_subset_of_the_seed_and_of_spec():
    baseline = guard.baseline(REPO)
    assert set(baseline) <= set(guard.launch_clauses(REPO))
    assert set(baseline) <= set(guard.spec_clauses(REPO))
    assert len(baseline) <= LAUNCH_SIZE


def test_spec_clauses_are_the_numbered_headings_outside_a_fence(tmp_path):
    _tree(tmp_path, {}, [])
    assert list(guard.spec_clauses(tmp_path)) == CLAUSES
    assert guard.spec_clauses(tmp_path)["SPEC §4.1"] == "Phases"


# --- the marker, at every layer ---------------------------------------------

def test_the_marker_is_registered():
    markers = tomllib.loads((REPO / "pyproject.toml").read_text())["tool"]["pytest"]["ini_options"]["markers"]
    assert any(m.startswith("covers:") for m in markers)


def test_covers_is_usable_at_the_unit_component_and_e2e_layers(pytester):
    markers = tomllib.loads((REPO / "pyproject.toml").read_text())["tool"]["pytest"]["ini_options"]["markers"]
    pytester.makeini("[pytest]\nmarkers =\n" + "".join(f"    {m.splitlines()[0]}\n" for m in markers if m.startswith("covers:")))
    pytester.makeconftest(f"import sys\nsys.path.insert(0, {str(REPO)!r})\n")
    layers = {
        "tests/unit/test_u.py": ("SPEC §1", False),
        "tests/component/engine/test_c.py": ("SPEC §4.1", False),
        "tests/e2e/test_e.py": ("SPEC §4.2", True),
    }
    for rel, (clause, ref) in layers.items():
        path = pytester.path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_owner(clause, reference=ref))
    result = pytester.runpytest_inprocess("-p", "no:cacheprovider", "-p", "no:xdist", "--strict-markers", "tests")
    result.assert_outcomes(passed=3)
    marked = pytester.runpytest_inprocess(
        "-p", "no:cacheprovider", "-p", "no:xdist", "--strict-markers", "-m", "covers", "--collect-only", "-q", "tests")
    assert marked.stdout.str().count("::test_x") == 3


def test_the_decorator_rejects_an_empty_clause():
    from tests.covers import covers

    with pytest.raises(TypeError):
        covers()
    with pytest.raises(TypeError):
        covers("  ")


@pytest.mark.parametrize("source", [
    "from tests.covers import covers\n\n@covers('SPEC §4.1')\ndef test_x(): pass\n",
    "import pytest\n\n@pytest.mark.covers('SPEC §4.1')\ndef test_x(): pass\n",
    "from tests.covers import covers\n\npytestmark = covers('SPEC §4.1')\n",
    "import pytest\nfrom tests.covers import covers\n\n@pytest.mark.parametrize('a', [pytest.param(1, marks=covers('SPEC §4.1'))])\ndef test_x(a): pass\n",
    "from tests import covers as c\n\n@c.covers('SPEC §4.1')\ndef test_x(): pass\n",
])
def test_every_application_form_is_read_from_the_syntax_tree(source):
    uses = guard.covers_uses(source, "tests/unit/test_x.py")
    assert [(u.clause, u.reference) for u in uses] == [("SPEC §4.1", False)]


# --- planted trees -----------------------------------------------------------

def test_a_tree_with_every_clause_owned_or_baselined_passes(tmp_path):
    _tree(tmp_path, {"tests/unit/test_a.py": _owner("SPEC §1", "SPEC §4")}, _all_but("SPEC §1", "SPEC §4"),
          launch=CLAUSES)
    assert guard.covers_problems(tmp_path) == []


def test_a_new_unowned_clause_beyond_the_baseline_fails_and_names_the_clause(tmp_path):
    _tree(tmp_path, {}, CLAUSES, launch=CLAUSES)
    (tmp_path / guard.SPEC_FILE).write_text(SPEC + "\n## 5. Data model\n")
    problems = guard.covers_problems(tmp_path)
    assert len(problems) == 1, problems
    assert problems[0].startswith("SPEC §5 (Data model): no test owns it and it is not in the baseline")


def test_a_clause_owned_at_two_layers_fails_naming_both_owners(tmp_path):
    _tree(tmp_path, {
        "tests/unit/test_a.py": _owner("SPEC §4.1"),
        "tests/component/engine/test_b.py": _owner("SPEC §4.1"),
    }, _all_but("SPEC §4.1"), launch=CLAUSES)
    problems = guard.covers_problems(tmp_path)
    assert len(problems) == 1, problems
    assert problems[0].startswith("SPEC §4.1: owned at 2 layers")
    assert "tests/unit/test_a.py" in problems[0] and "tests/component/engine/test_b.py" in problems[0]


def test_two_owners_in_one_layer_are_fine(tmp_path):
    _tree(tmp_path, {
        "tests/component/engine/test_a.py": _owner("SPEC §4.1"),
        "tests/component/hub/test_b.py": _owner("SPEC §4.1"),
    }, _all_but("SPEC §4.1"), launch=CLAUSES)
    assert guard.covers_problems(tmp_path) == []


def test_a_reference_from_a_higher_layer_is_not_an_owner(tmp_path):
    _tree(tmp_path, {
        "tests/unit/test_a.py": _owner("SPEC §4.1"),
        "tests/e2e/test_b.py": _owner("SPEC §4.1", reference=True),
    }, _all_but("SPEC §4.1"), launch=CLAUSES)
    assert guard.covers_problems(tmp_path) == []


def test_a_reference_alone_leaves_the_clause_unowned(tmp_path):
    _tree(tmp_path, {"tests/e2e/test_b.py": _owner("SPEC §4.1", reference=True)}, _all_but("SPEC §4.1"),
          launch=CLAUSES)
    problems = guard.covers_problems(tmp_path)
    assert len(problems) == 1 and problems[0].startswith("SPEC §4.1 (Phases): no test owns it")


def test_a_flat_module_and_the_layer_it_moves_to_are_one_owner_through_the_rename_map(tmp_path):
    _tree(tmp_path, {
        "tests/component/engine/test_a.py": _owner("SPEC §4.1"),
        "tests/test_b.py": _owner("SPEC §4.1"),
    }, _all_but("SPEC §4.1"), launch=CLAUSES, rename_map={"tests/test_b.py": "tests/component/hub/test_b.py"})
    assert guard.covers_problems(tmp_path) == []


def test_a_flat_owner_and_a_component_owner_are_two_layers(tmp_path):
    _tree(tmp_path, {
        "tests/component/engine/test_a.py": _owner("SPEC §4.1"),
        "tests/test_b.py": _owner("SPEC §4.1"),
    }, _all_but("SPEC §4.1"), launch=CLAUSES)
    assert len(guard.covers_problems(tmp_path)) == 1


def test_a_clause_spec_does_not_have_fails_and_a_prd_id_is_not_checked(tmp_path):
    _tree(tmp_path, {
        "tests/unit/test_a.py": _owner("SPEC §7.7"),
        "tests/unit/test_b.py": _owner("A.4"),
    }, CLAUSES, launch=CLAUSES)
    problems = guard.covers_problems(tmp_path)
    assert len(problems) == 1 and "names no numbered heading of SPEC.md" in problems[0]


def test_a_baseline_entry_that_is_owned_now_must_be_removed(tmp_path):
    _tree(tmp_path, {"tests/unit/test_a.py": _owner("SPEC §4.1")}, CLAUSES, launch=CLAUSES)
    problems = guard.covers_problems(tmp_path)
    assert len(problems) == 1 and problems[0].startswith("SPEC §4.1: in the covers baseline but a test owns it")


def test_a_baseline_entry_spec_lost_must_be_removed(tmp_path):
    _tree(tmp_path, {}, [*CLAUSES, "SPEC §9"], launch=[*CLAUSES, "SPEC §9"])
    problems = guard.covers_problems(tmp_path)
    assert len(problems) == 1 and "SPEC has no such clause" in problems[0]


def test_a_baseline_entry_that_was_never_unowned_at_launch_fails(tmp_path):
    _tree(tmp_path, {}, CLAUSES, launch=_all_but("SPEC §4.2.1"))
    problems = guard.covers_problems(tmp_path)
    assert len(problems) == 1 and problems[0].startswith("SPEC §4.2.1: in the covers baseline but not unowned")
