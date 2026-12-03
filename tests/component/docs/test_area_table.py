"""The area table (PRD Decision 3): tests/data/layers/area-table.json maps a
src/ralphd path prefix to one of the nine component areas, and every source file
of the package resolves through it. docs/testing.md ("The area table") describes it.
"""

from __future__ import annotations

from pathlib import Path

from tests import tier_layers
from tests.tier_layers import AREAS, area_for_path, load_area_table

REPO = Path(__file__).resolve().parents[3]
SRC = REPO / "src" / "ralphd"
SOURCE_SUFFIXES = {".py", ".md", ".js", ".html", ".css", ".json", ".yaml", ".sh"}


def _source_files() -> list[str]:
    return sorted(
        p.relative_to(REPO).as_posix()
        for p in SRC.rglob("*")
        if p.is_file() and p.suffix in SOURCE_SUFFIXES and "__pycache__" not in p.parts
    )


def test_every_table_value_is_one_of_the_nine_areas_and_every_area_is_used():
    table = load_area_table(REPO)
    assert set(table.values()) <= set(AREAS), sorted(set(table.values()) - set(AREAS))
    assert set(table.values()) == set(AREAS), sorted(set(AREAS) - set(table.values()))


def test_every_key_is_a_package_path_and_a_directory_key_ends_in_a_slash():
    table = load_area_table(REPO)
    for key in table:
        assert key.startswith("src/ralphd/"), key
        target = REPO / key
        # `testing/l2/` is the distributed area's harness package; a key may name a
        # package that does not exist yet only for that area.
        if table[key] == "distributed":
            continue
        assert target.exists(), f"{key} names no path"
        assert target.is_dir() == key.endswith("/"), f"{key}: a directory key ends in a slash"


def test_every_source_file_of_the_package_resolves_to_an_area():
    table = load_area_table(REPO)
    files = _source_files()
    assert files, "no source files found"
    unmapped = [f for f in files if area_for_path(f, table) is None]
    assert not unmapped, f"no area for {unmapped[:5]}"


def test_the_longest_matching_key_wins():
    table = {"src/ralphd/": "engine", "src/ralphd/cli/": "cli", "src/ralphd/cli/web/": "hub",
             "src/ralphd/cli/image.py": "install"}
    assert area_for_path("src/ralphd/cli/main.py", table) == "cli"
    assert area_for_path("src/ralphd/cli/web/app.js", table) == "hub"
    assert area_for_path("src/ralphd/cli/image.py", table) == "install"
    assert area_for_path("src/ralphd/engine/loop.py", table) == "engine"
    assert area_for_path("elsewhere/x.py", table) is None


def test_the_table_is_read_from_the_data_directory():
    assert (REPO / tier_layers.DATA_DIR / tier_layers.AREA_TABLE_FILE).is_file()


# --- every package path is named on purpose (ci/verify-task reaches areas through this table) ---

DEFAULT_KEY = "src/ralphd/"


def unnamed_package_paths(src_root: Path, table: dict[str, str]) -> list[str]:
    """The top-level paths of the package (a module or a subpackage) that no explicit key names.
    The default key `src/ralphd/` only makes a new path resolve to `engine`, so it does not count:
    a path placed by default is a path nobody placed."""
    explicit = {k: v for k, v in table.items() if k != DEFAULT_KEY}
    rel_root = Path("src") / "ralphd"
    missing = []
    for child in sorted(src_root.iterdir()):
        if child.name == "__pycache__" or (child.is_file() and child.suffix not in SOURCE_SUFFIXES):
            continue
        probe = (rel_root / child.name).as_posix() + ("/x" if child.is_dir() else "")
        if area_for_path(probe, explicit) is None:
            missing.append((rel_root / child.name).as_posix() + ("/" if child.is_dir() else ""))
    return missing


def test_every_top_level_package_path_is_named_by_an_explicit_key():
    assert unnamed_package_paths(SRC, load_area_table(REPO)) == []


def test_a_planted_package_path_missing_from_the_table_fails(tmp_path):
    src = tmp_path / "src" / "ralphd"
    (src / "engine").mkdir(parents=True)
    (src / "engine" / "loop.py").write_text("")
    (src / "__init__.py").write_text("")
    table = {DEFAULT_KEY: "engine", "src/ralphd/engine/": "engine",
             "src/ralphd/__init__.py": "install"}
    assert unnamed_package_paths(src, table) == []
    (src / "newpkg").mkdir()
    (src / "newpkg" / "__init__.py").write_text("")
    assert unnamed_package_paths(src, table) == ["src/ralphd/newpkg/"]
    (src / "newmod.py").write_text("")
    assert unnamed_package_paths(src, table) == ["src/ralphd/newmod.py", "src/ralphd/newpkg/"]
    table["src/ralphd/newpkg/"] = "engine"
    table["src/ralphd/newmod.py"] = "engine"
    assert unnamed_package_paths(src, table) == []
