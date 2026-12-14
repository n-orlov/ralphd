"""The collection-timeout guard: no test module below e2e states a `pytest.mark.timeout` above
pyproject's global bound.

A module that reaches one of tier_layers's whole-tree `--collect-only` sessions keeps the
per-test bound every test has; a slow agent gets its extra time from `RALPHD_TEST_WAIT_SCALE`,
never from an absolute mark. The planted modules below run the very same check over source
text and see it fail and name the session the module reaches.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests import tier_layers

REPO = Path(__file__).resolve().parents[3]


# --- no module below e2e states a bigger absolute timeout than the global one ------------------
# A test's pytest-timeout bound is pyproject's `timeout` (120 s), and at wait scale 1 it stays that:
# a node that is slow on a contended agent (a whole-tree `--collect-only` session through
# `_collect_dump` behind the layout and ambient-marker
# guards, or a scan of large fixtures) gets its extra time from `RALPHD_TEST_WAIT_SCALE`, which
# tests/conftest.py multiplies into every test's bound, never from an absolute `pytest.mark.timeout`
# above the global one. Such a mark widens the deadline of the default agent. The entry points of
# the collection sessions are read from tier_layers itself: every function that runs a
# `--collect-only` subprocess, and every function that calls one of those, so the problem line
# names the session a module reaches. This source check sees literal `pytest.mark.timeout(...)`
# spellings only. The authoritative check is tests/conftest.py's setup report hook, which reads the
# bound pytest-timeout resolved for each item (an alias, a computed attribute, `pytest.param(marks=)`).
# tests/component/docs/test_scaled_timeouts.py plants those spellings.


def collection_entry_points(source: str) -> set[str]:
    """The functions of a module (its source) that run a `--collect-only` subprocess, directly or
    through another function of the same module."""
    import ast
    tree = ast.parse(source)
    funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}

    def calls(fn):
        return {c.func.id for c in ast.walk(fn)
                if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}

    reaching = {name for name, fn in funcs.items()
                if any(isinstance(c, ast.Constant) and c.value == "--collect-only" for c in ast.walk(fn))
                and "subprocess" in ast.unparse(fn)}
    grown = True
    while grown:
        more = {name for name, fn in funcs.items() if name not in reaching and calls(fn) & reaching}
        reaching |= more
        grown = bool(more)
    return reaching


_COLLECTION_ENTRY_POINTS = frozenset(
    collection_entry_points((REPO / "tests" / "tier_layers.py").read_text(encoding="utf-8")))


def _timeout_of(node) -> float | None:
    """The seconds a `pytest.mark.timeout(...)` call states, `inf` when its first argument is not a
    plain number (a name, an attribute, a call: the guard cannot prove it is within the global
    bound), None when `node` is no such call."""
    import ast
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "timeout"
            and ast.unparse(node.func.value) in ("pytest.mark", "mark")):
        return None
    arg = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == "timeout"), None)
    if isinstance(arg, ast.Constant) and isinstance(arg.value, (int, float)) and not isinstance(arg.value, bool):
        return float(arg.value)
    return float("inf")


def collection_timeout_problems(sources, bound: float, entry_points=_COLLECTION_ENTRY_POINTS) -> list[str]:
    """One line per test module (path -> source) that states a `pytest.mark.timeout` above `bound`
    seconds, as a module `pytestmark`, a class or function decorator, or a `.add_marker` argument."""
    import ast
    problems = []
    for rel, text in sorted(sources.items()):
        tree = ast.parse(text)
        stated = [s for s in (_timeout_of(n) for n in ast.walk(tree)) if s is not None]
        if not stated or max(stated) <= bound:
            continue
        reached = sorted({name for n in ast.walk(tree)
                          for name in (getattr(n, "attr", None), getattr(n, "id", None),
                                       n.name if isinstance(n, ast.alias) else None)
                          if name in entry_points})
        shown = "an unprovable" if max(stated) == float("inf") else f"a {max(stated):g} s"
        problems.append(f"{rel}: states {shown} timeout above the global {bound:g} s"
                        + (f" (reaches {', '.join(reached)})" if reached else ""))
    return problems


def _global_timeout() -> float:
    import tomllib
    return float(tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
                 ["tool"]["pytest"]["ini_options"]["timeout"])


def _below_e2e_sources() -> dict[str, str]:
    return {rel: (REPO / rel).read_text(encoding="utf-8")
            for rel in tier_layers.list_test_modules(REPO) if not rel.startswith("tests/e2e/")}


def test_no_module_below_e2e_widens_the_global_timeout():
    sources = _below_e2e_sources()
    assert {"_collect_dump", "collected_layer_contradictions", "ambient_marker_problems"} <= _COLLECTION_ENTRY_POINTS, sorted(_COLLECTION_ENTRY_POINTS)
    reaching = [rel for rel in sources
                if any(name in sources[rel] for name in _COLLECTION_ENTRY_POINTS)]
    assert len(reaching) >= 3, reaching
    assert collection_timeout_problems(sources, _global_timeout()) == []


_REACHING = ("from tests import tier_layers\n\n{mark}\n"
             "def test_x():\n    assert tier_layers.collected_layer_contradictions('.')\n")


@pytest.mark.parametrize("name,mark,flagged", [
    ("no-timeout", "", False),
    ("global-sized-timeout", "pytestmark = pytest.mark.timeout(120)", False),
    ("other-marks-only", "pytestmark = [pytest.mark.slow]", False),
    ("per-test-bound", "", True),
    ("literal-bound", "pytestmark = pytest.mark.timeout(660)", True),
    ("the-constant", "pytestmark = pytest.mark.timeout(tier_layers.COLLECT_TIMEOUT_S)", True),
    ("in-a-list", "pytestmark = [pytest.mark.slow, pytest.mark.timeout(900)]", True),
    ("keyword-form", "pytestmark = pytest.mark.timeout(timeout=360)", True),
    ("added-at-collection", "def pytest_collection_modifyitems(items):\n"
                            "    items[0].add_marker(pytest.mark.timeout(360))", True),
    ("lower-bound", "pytestmark = pytest.mark.timeout(30)", False),
])
def test_the_collection_timeout_guard_judges_a_module(name, mark, flagged):
    source = "import pytest\n" + _REACHING.format(mark=mark)
    if name == "per-test-bound":
        source = source.replace("def test_x", "@pytest.mark.timeout(360)\ndef test_x")
    problems = collection_timeout_problems({"tests/component/docs/test_m.py": source}, 120)
    assert bool(problems) is flagged, (name, problems)


def test_a_module_without_any_timeout_mark_is_never_flagged():
    assert collection_timeout_problems({"tests/unit/test_m.py": "def test_x():\n    pass\n"}, 120) == []


def test_the_entry_points_follow_a_wrapper_of_a_collect_only_subprocess():
    source = (
        "import subprocess\n"
        "def _run(root):\n    return subprocess.run(['pytest', '--collect-only', root])\n"
        "def guard(root):\n    return _run(root)\n"
        "def outer(root):\n    return guard(root)\n"
        "def unrelated(root):\n    return subprocess.run(['git', 'status'])\n")
    assert collection_entry_points(source) == {"_run", "guard", "outer"}


def test_a_module_reaching_the_ambient_marker_guard_is_named_when_it_widens_the_bound():
    source = ("import pytest\nfrom tests import tier_layers\n\npytestmark = pytest.mark.timeout(660)\n\n"
              "def test_x():\n    assert tier_layers.ambient_marker_problems('.') == []\n")
    problems = collection_timeout_problems({"tests/component/docs/test_m.py": source}, 120)
    assert problems and "ambient_marker_problems" in problems[0], problems
