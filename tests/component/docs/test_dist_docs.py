"""A.4: docs/distributed.md names every member of the code's six registries.

The registries are module-level constants of any module under ``ralphd.dist``, found by name:

* ``FRAME_TYPES``, ``ADMIN_VERBS``, ``REFUSAL_REASONS``, ``HOLD_CAUSES``, ``STOP_CAUSES`` and
  ``CATALOGUE_TABLES``,

each a collection of strings (or a mapping whose keys are the strings). A module may define several
of them; the members of every module's constant are unioned. A module that cannot be imported because
an optional dependency is missing is skipped. A member counts as named when the page holds it in
backticks. Later tasks add the registries; this check needs no change when they do.
"""

from __future__ import annotations

import importlib
import pkgutil
import re
import types
from pathlib import Path

import pytest

import ralphd.dist

REPO = Path(__file__).resolve().parents[3]
DOC = REPO / "docs" / "distributed.md"

REGISTRIES = (
    "FRAME_TYPES",
    "ADMIN_VERBS",
    "REFUSAL_REASONS",
    "HOLD_CAUSES",
    "STOP_CAUSES",
    "CATALOGUE_TABLES",
)

REQUIRED_HEADINGS = (
    "Frames and versioning",
    "The admin interface",
    "The catalogue schema and migrations",
    "The protocol P",
    "The refusal and hold matrix (D.3)",
    "Known limits (F.3)",
)


def _dist_modules() -> list[types.ModuleType]:
    modules = [ralphd.dist]
    for info in pkgutil.walk_packages(ralphd.dist.__path__, prefix="ralphd.dist."):
        try:
            modules.append(importlib.import_module(info.name))
        except ModuleNotFoundError as exc:
            # only an optional third-party dependency may be absent, never a ralphd module
            if exc.name is None or exc.name.startswith("ralphd"):
                raise
    return modules


def registry_members(modules: list[types.ModuleType]) -> dict[str, set[str]]:
    """The members of each of the six registries, unioned over ``modules``."""
    found: dict[str, set[str]] = {name: set() for name in REGISTRIES}
    for module in modules:
        for name in REGISTRIES:
            value = getattr(module, name, None)
            if value is None:
                continue
            members = set(value)
            bad = sorted(m for m in members if not isinstance(m, str) or not m)
            assert not bad, f"{module.__name__}.{name} holds non-string or empty members {bad!r}"
            found[name] |= members
    return found


def missing_from(doc_text: str, members: dict[str, set[str]]) -> dict[str, list[str]]:
    """Members of each registry the page does not hold in backticks."""
    named = set(re.findall(r"`([^`\n]+)`", doc_text))
    return {
        name: sorted(m for m in found if m not in named)
        for name, found in members.items()
        if any(m not in named for m in found)
    }


def _registry_module(name: str, **registries: tuple[str, ...]) -> types.ModuleType:
    module = types.ModuleType(name)
    for key, value in registries.items():
        setattr(module, key, value)
    return module


def test_the_doc_exists_with_its_headings():
    text = DOC.read_text(encoding="utf-8")
    headings = {line.lstrip("#").strip() for line in text.splitlines() if line.startswith("## ")}
    assert set(REQUIRED_HEADINGS) <= headings, sorted(set(REQUIRED_HEADINGS) - headings)


def test_the_doc_names_every_registry_member_the_tree_defines():
    members = registry_members(_dist_modules())
    assert set(members) == set(REGISTRIES)
    assert missing_from(DOC.read_text(encoding="utf-8"), members) == {}


@pytest.mark.parametrize("registry", REGISTRIES)
def test_a_planted_member_of_each_registry_is_reported_missing(registry):
    planted = f"planted_{registry.lower()}_member"
    module = _registry_module("planted", **{registry: ("hello", planted)})
    members = registry_members([module])
    assert members[registry] == {"hello", planted}
    doc = DOC.read_text(encoding="utf-8")
    assert missing_from(doc, members)[registry] == sorted({"hello", planted} - set(re.findall(r"`([^`\n]+)`", doc)))
    assert planted in missing_from(doc, members)[registry]
    # naming it in backticks satisfies the check; a bare word does not
    assert missing_from(doc + f"\n`hello` `{planted}`\n", members) == {}
    assert planted in missing_from(doc + f"\n{planted}\n", members)[registry]


def test_registries_are_unioned_across_modules_and_mappings_count_by_key():
    a = _registry_module("a", HOLD_CAUSES=("one",))
    b = types.ModuleType("b")
    b.HOLD_CAUSES = {"two": "text"}  # type: ignore[attr-defined]
    assert registry_members([a, b])["HOLD_CAUSES"] == {"one", "two"}


def test_a_registry_with_a_non_string_member_is_refused():
    module = _registry_module("bad", STOP_CAUSES=("ok", 3))  # type: ignore[arg-type]
    with pytest.raises(AssertionError, match="non-string"):
        registry_members([module])
