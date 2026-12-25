"""The guard-decision seam (PRD section P, task: one switch and one hit record per bracketed id).

A sample decision site shows the seam's contract: the decision changes only when its own id is
disabled, hits are recorded per id, a disabling lasts one test, and the source tree is read to show
nothing but tests and the test-support package can disable a guard.
"""

from __future__ import annotations

import ast
import re
import unicodedata
from collections.abc import Iterator
from pathlib import Path

import pytest

from ralphd.dist.protocol import seam

SRC = Path(__file__).resolve().parents[2] / "src" / "ralphd"
SEAM_MODULE = "ralphd.dist.protocol.seam"
SEAM_FILE = SRC / "dist" / "protocol" / "seam.py"
# Production code may ask the seam a question; everything else on it is for tests and distfake.
PRODUCTION_API = frozenset({"enabled"})


def admit(run: str, held: frozenset[str], stopped: bool) -> str:
    """A sample decision site with two independently switchable decisions."""
    if seam.enabled("stop_admission") and stopped:
        return "refused: stopped"
    if seam.enabled("hold_admission") and run in held:
        return "refused: held"
    return "admitted"


@pytest.fixture(autouse=True)
def _seam_is_clean_around_each_test() -> Iterator[None]:
    assert seam.disabled_ids() == frozenset(), "a previous test leaked a disabled guard"
    seam.reset_hits()
    yield
    leaked = seam.disabled_ids()
    seam.reset_hits()
    assert leaked == frozenset(), f"this test left {sorted(leaked)} disabled"


# ---- the decision changes only with its own id ------------------------------------------------


def test_every_id_is_enabled_by_default() -> None:
    assert seam.enabled("hold_admission") is True
    assert seam.enabled("anything_else_9") is True
    assert seam.disabled_ids() == frozenset()


def test_a_decision_changes_only_when_its_own_id_is_disabled() -> None:
    held = frozenset({"run-1"})
    assert admit("run-1", held, stopped=False) == "refused: held"
    assert admit("run-2", held, stopped=True) == "refused: stopped"
    with seam.disabled("hold_admission"):
        assert admit("run-1", held, stopped=False) == "admitted"  # its own id: the decision changed
        assert admit("run-2", held, stopped=True) == "refused: stopped"  # another id: unchanged
    with seam.disabled("stop_admission"):
        assert admit("run-2", held, stopped=True) == "admitted"
        assert admit("run-1", held, stopped=False) == "refused: held"
    assert admit("run-1", held, stopped=False) == "refused: held"
    assert admit("run-2", held, stopped=True) == "refused: stopped"


def test_disabling_two_ids_switches_exactly_those_two() -> None:
    held = frozenset({"run-1"})
    with seam.disabled("hold_admission", "stop_admission"):
        assert seam.disabled_ids() == {"hold_admission", "stop_admission"}
        assert admit("run-1", held, stopped=True) == "admitted"
        assert seam.enabled("some_third_id") is True


def test_a_malformed_id_is_refused_rather_than_silently_matching_nothing() -> None:
    for bad in ("", "Hold", "hold-admission", "1hold", " hold", "hold\n"):
        with pytest.raises(ValueError):
            seam.enabled(bad)
        with pytest.raises(ValueError), seam.disabled(bad):
            pass
    assert seam.hits() == {}


# ---- hits are recorded per id -----------------------------------------------------------------


def test_hits_are_recorded_per_id_whether_or_not_the_id_is_disabled() -> None:
    held = frozenset({"run-1"})
    assert seam.hits() == {}
    admit("run-1", held, stopped=False)  # reaches both: stop (not stopped), then hold (refuses)
    admit("run-2", held, stopped=True)  # stops at the first
    assert seam.hits() == {"stop_admission": 2, "hold_admission": 1}
    assert seam.bypassed() == {}
    with seam.disabled("hold_admission"):
        admit("run-1", held, stopped=False)
    assert seam.hits() == {"stop_admission": 3, "hold_admission": 2}
    assert seam.bypassed() == {"hold_admission": 1}


def test_a_site_never_reached_has_no_hit() -> None:
    with seam.disabled("hold_admission"):
        admit("run-2", frozenset(), stopped=True)  # refused by the stop before the hold is asked
    assert "hold_admission" not in seam.hits()
    assert seam.bypassed() == {}


def test_reset_forgets_hits_but_not_the_disabled_set() -> None:
    with seam.disabled("hold_admission"):
        seam.enabled("hold_admission")
        seam.reset_hits()
        assert seam.hits() == {} and seam.bypassed() == {}
        assert seam.enabled("hold_admission") is False


def test_the_hit_record_is_a_copy() -> None:
    seam.enabled("hold_admission")
    seam.hits()["hold_admission"] = 99
    assert seam.hits() == {"hold_admission": 1}


# ---- a disabling is scoped to its block and so to one test ------------------------------------


def test_disabling_is_restored_when_the_block_leaves_by_an_exception() -> None:
    with pytest.raises(RuntimeError), seam.disabled("hold_admission"):
        assert seam.enabled("hold_admission") is False
        raise RuntimeError("the test body failed")
    assert seam.disabled_ids() == frozenset()
    assert seam.enabled("hold_admission") is True


def test_nested_disablings_restore_what_the_outer_block_found() -> None:
    with seam.disabled("hold_admission"):
        with seam.disabled("hold_admission", "stop_admission"):
            assert seam.disabled_ids() == {"hold_admission", "stop_admission"}
        assert seam.disabled_ids() == {"hold_admission"}
        assert seam.enabled("hold_admission") is False
    assert seam.disabled_ids() == frozenset()


@pytest.fixture
def hold_guard_off() -> Iterator[None]:
    with seam.disabled("hold_admission"):
        yield


def test_a_fixture_scoped_disabling_applies_inside_the_test(hold_guard_off: None) -> None:
    assert seam.enabled("hold_admission") is False
    # The module's autouse fixture asserts nothing is left disabled once this test is torn down.


def test_the_test_after_a_fixture_scoped_disabling_sees_the_guard_enabled() -> None:
    assert seam.enabled("hold_admission") is True


# ---- nothing outside tests and the test-support package can disable a guard -------------------


def _seam_uses(tree: ast.AST, module: str, path: Path) -> list[str]:
    """Every way `tree` touches the seam beyond the production API, as readable problems."""
    problems: list[str] = []
    parent: dict[ast.AST, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parent[child] = node
    pkg = module if path.name == "__init__.py" else module.rpartition(".")[0]
    mod_aliases: set[str] = set()
    seam_parent, _, seam_leaf = SEAM_MODULE.rpartition(".")

    def absolute(node: ast.ImportFrom) -> str:
        if not node.level:
            return node.module or ""
        base = pkg.split(".")
        base = base[: len(base) - (node.level - 1)]
        return ".".join([*base, *([node.module] if node.module else [])])

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == SEAM_MODULE:
                    mod_aliases.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom):
            target = absolute(node)
            for alias in node.names:
                if target == SEAM_MODULE:
                    if alias.name == "*" or alias.name not in PRODUCTION_API:
                        problems.append(f"line {node.lineno}: imports {alias.name!r} from the seam")
                elif target == seam_parent and alias.name == seam_leaf:
                    mod_aliases.add(alias.asname or alias.name)
        elif isinstance(node, ast.Call) and node.args:
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            arg = node.args[0]
            if (
                name in ("import_module", "__import__")
                and isinstance(arg, ast.Constant)
                and arg.value == SEAM_MODULE
            ):
                problems.append(f"line {node.lineno}: imports the seam dynamically")
    for node in ast.walk(tree):
        name = None
        if isinstance(node, ast.Name):
            name = node.id
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Attribute | ast.Name):
            # dotted use of the full module path: ralphd.dist.protocol.seam.<x>
            dotted = ast.unparse(node.value)
            if dotted == SEAM_MODULE:
                if node.attr not in PRODUCTION_API:
                    problems.append(f"line {node.lineno}: uses seam.{node.attr}")
                continue
        if name in mod_aliases:
            up = parent.get(node)
            if not (
                isinstance(up, ast.Attribute) and up.value is node and up.attr in PRODUCTION_API
            ):
                attr = (
                    up.attr
                    if isinstance(up, ast.Attribute) and up.value is node
                    else "(the module object)"
                )
                problems.append(f"line {node.lineno}: uses seam.{attr}")
    return problems


def _module_of(root: Path, path: Path) -> str:
    parts = list(path.relative_to(root.parent).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _letter(c: str) -> str:
    """`c` as it is or as any escape that a string literal may hold in its place."""
    n = ord(c)
    escapes = (rf"x(?i:{n:02x})", rf"{n:03o}", rf"u(?i:{n:04x})", rf"U(?i:{n:08x})")
    return rf"(?:{c}|\\(?:{'|'.join(escapes)}|N\{{(?i:latin small letter {c})\}}))"


# The seam's name with any letter escaped or the string literal continued on the next line.
RESPELLED = re.compile(r"(?:\\\n)*".join(_letter(c) for c in "seam"))


def _names_the_seam(module: str, text: str) -> bool:
    """Whether `text` holds the word `seam` as Python reads it, so that the rules may find a use."""
    return (
        "seam" in text
        # An identifier may use other forms of its letters, which Python folds with NFKC.
        or RESPELLED.search(unicodedata.normalize("NFKC", text)) is not None
        # A package in the seam's place names it by its path: `from . import disabled`.
        or f"{module}.".startswith(f"{SEAM_MODULE}.")
    )


def restricted_uses(root: Path) -> list[str]:
    """Seam uses beyond `enabled` anywhere under `root` (the `ralphd` dir) but the seam and distfake."""
    found: list[str] = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root)
        if rel == SEAM_FILE.relative_to(SRC) or rel.parts[:2] == ("testing", "distfake"):
            continue
        text = path.read_text(encoding="utf-8")
        module = _module_of(root, path)
        # A file without the word is not parsed.  The only thing lost is a module name put together
        # from adjacent string literals: accepted.
        if not _names_the_seam(module, text):
            continue
        tree = ast.parse(text, filename=str(path))
        found += [f"{rel.as_posix()}: {p}" for p in _seam_uses(tree, module, path)]
    return found


def test_no_source_file_but_the_test_support_package_can_disable_a_guard() -> None:
    assert restricted_uses(SRC) == []


def test_the_seam_lives_in_one_module_under_dist() -> None:
    assert SEAM_FILE.is_file()
    assert _module_of(SRC, SEAM_FILE) == SEAM_MODULE
    assert set(PRODUCTION_API) <= set(dir(seam))


@pytest.mark.parametrize(
    "source",
    [
        "from ralphd.dist.protocol.seam import disabled\n",
        "from ralphd.dist.protocol.seam import enabled, reset_hits\n",
        "from ralphd.dist.protocol.seam import *\n",
        "from ralphd.dist.protocol import seam\nseam.disabled('x')\n",
        "from ralphd.dist.protocol import seam as s\nwith s.disabled('x'):\n    pass\n",
        "from . import seam\nseam.disabled('x')\n",
        "from .seam import disabled\n",
        "from ..protocol import seam\nseam.hits()\n",
        "import ralphd.dist.protocol.seam as s\ns.disabled('x')\n",
        "import ralphd.dist.protocol.seam\nralphd.dist.protocol.seam.disabled('x')\n",
        "from ralphd.dist.protocol import seam\ngetattr(seam, 'disabled')\n",
        "from ralphd.dist.protocol import seam\nf = seam\n",
        "import importlib\nimportlib.import_module('ralphd.dist.protocol.seam')\n",
    ],
)
def test_the_scanner_reports_every_way_to_reach_past_the_production_api(
    tmp_path: Path, source: str
) -> None:
    tree = ast.parse(source)
    module = "ralphd.dist.protocol.other"
    found = _seam_uses(tree, module, tmp_path / "other.py")
    assert found, source
    # The same source in a planted tree: the text filter of `restricted_uses` does not drop it.
    planted = tmp_path / "ralphd" / "dist" / "protocol" / "other.py"
    planted.parent.mkdir(parents=True)
    planted.write_text(source, encoding="utf-8")
    assert restricted_uses(tmp_path / "ralphd"), source


@pytest.mark.parametrize(
    "source",
    [
        "from ralphd.dist.protocol.seam import enabled\nenabled('x')\n",
        "from ralphd.dist.protocol import seam\nif seam.enabled('x'):\n    pass\n",
        "from . import seam\nseam.enabled('x')\n",
        "import ralphd.dist.protocol.seam as s\ns.enabled('x')\n",
        "import ralphd.dist.protocol.seam\nralphd.dist.protocol.seam.enabled('x')\n",
        "import os\n",
    ],
)
def test_the_scanner_accepts_the_production_form(tmp_path: Path, source: str) -> None:
    assert _seam_uses(ast.parse(source), "ralphd.dist.protocol.other", tmp_path / "other.py") == []


def test_a_planted_tree_reports_a_production_file_that_disables_and_spares_distfake(
    tmp_path: Path,
) -> None:
    root = tmp_path / "ralphd"
    files = {
        "__init__.py": "",
        "dist/__init__.py": "",
        "dist/protocol/__init__.py": "",
        "dist/protocol/seam.py": "def disabled(): ...\n",
        "dist/controller/__init__.py": "",
        "dist/controller/ledger.py": "from ralphd.dist.protocol import seam\nseam.enabled('x')\n",
        "dist/controller/bad.py": "from ralphd.dist.protocol import seam\nseam.disabled('x')\n",
        "testing/__init__.py": "",
        "testing/distfake/__init__.py": "from ralphd.dist.protocol import seam\nseam.disabled('x')\n",
    }
    for rel, text in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    problems = restricted_uses(root)
    assert len(problems) == 1 and "dist/controller/bad.py" in problems[0], problems


def test_a_file_without_the_word_is_not_parsed_and_a_finding_is_still_reported(
    tmp_path: Path,
) -> None:
    planted = tmp_path / "ralphd" / "dist" / "controller"
    planted.mkdir(parents=True)
    (planted / "bad.py").write_text(
        "from ralphd.dist.protocol import seam\nseam.disabled('x')\n", encoding="utf-8"
    )
    (planted / "broken.py").write_text("def (:\n", encoding="utf-8")  # parsing it would raise
    assert restricted_uses(tmp_path / "ralphd") == [
        "dist/controller/bad.py: line 2: uses seam.disabled"
    ]


@pytest.mark.parametrize(
    ("rel", "source"),
    [
        ("dist/other.py", "__import__('ralphd.dist.protocol.\\x73eam')\n"),
        ("dist/other.py", "__import__('ralphd.dist.protocol.s\\145am')\n"),
        ("dist/other.py", "__import__('ralphd.dist.protocol.se\\u0061m')\n"),
        ("dist/other.py", "__import__('ralphd.dist.protocol.sea\\x6D')\n"),
        ("dist/other.py", "__import__('ralphd.dist.protocol.sea\\U0000006d')\n"),
        ("dist/other.py", "__import__('ralphd.dist.protocol.\\N{Latin Small Letter S}eam')\n"),
        ("dist/other.py", "__import__('ralphd.dist.protocol.se\\\nam')\n"),
        ("dist/other.py", "from ralphd.dist.protocol import \u017feam as s\ns.disabled('x')\n"),
        ("dist/other.py", "from ralphd.dist.protocol.\uff53eam import disabled\n"),
        ("dist/protocol/seam/__init__.py", "from . import disabled\n"),
        ("dist/protocol/seam/other.py", "from . import disabled\n"),
    ],
    ids=[
        "hex",
        "octal",
        "u4",
        "hex_upper",
        "u8",
        "named",
        "continued_line",
        "long_s",
        "wide_letter",
        "package_init",
        "package_member",
    ],
)
def test_a_use_that_avoids_the_plain_word_is_still_reported(
    tmp_path: Path, rel: str, source: str
) -> None:
    root = tmp_path / "ralphd"
    path = root / rel
    path.parent.mkdir(parents=True)
    path.write_text(source, encoding="utf-8")
    assert "seam" not in source
    by_the_rules = _seam_uses(ast.parse(source), _module_of(root, path), path)
    assert by_the_rules, source
    assert restricted_uses(root) == [f"{rel}: {p}" for p in by_the_rules]


@pytest.mark.parametrize(
    ("rel", "source"),
    [
        ("dist/other.py", "from ralphd.dist.protocol.\uff53eam import enabled\nenabled('x')\n"),
        ("dist/other.py", "from ralphd.dist.protocol import \u017feam as s\ns.enabled('x')\n"),
        ("dist/other.py", "NAME = 'ralphd.dist.protocol.\\x73eam'\n"),
        ("dist/protocol/seam/other.py", "from . import enabled\nenabled('x')\n"),
    ],
    ids=["wide_letter", "long_s", "hex", "package_member"],
)
def test_an_allowed_use_that_avoids_the_plain_word_is_not_reported(
    tmp_path: Path, rel: str, source: str
) -> None:
    path = tmp_path / "ralphd" / rel
    path.parent.mkdir(parents=True)
    path.write_text(source, encoding="utf-8")
    assert "seam" not in source
    assert restricted_uses(tmp_path / "ralphd") == []
