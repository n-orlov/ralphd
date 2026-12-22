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


# F.3: every known limit, by the words its one sentence must hold. The first seven are F.3's own; the
# rest are P.15's list: the unsupported conditions, the assumptions and the limits of the model's evidence.
KNOWN_LIMITS: dict[str, tuple[str, ...]] = {
    "catalogue loss": ("loss, emptying, restore or rollback", "refused or stops", "for good"),
    "retiring the installation": (
        "offline procedure", "retires the whole old installation", "never clears a stop or a hold",
        "keep the stop's evidence", "no engine, pending record or launcher state", "survives",
        "state directory, run root and marker", "`--init` at a fresh path", "resubmit",
    ),
    "rollback detection": ("Rollback detection covers only evidence a worker still holds",),
    "abort": ("abort needs a connected worker with an accepted assignment",),
    "node loss": ("no node loss",),
    "trusted workers": ("Workers are trusted",),
    "local lock": ("lock is proven on local filesystems only",),
    "authority not recalled": ("authority once delivered is never recalled",),
    "no recovery": ("Nothing recovers from a hold or the stop",),
    "crash-only holds": (
        "launcher writing ahead", "between `starting` and the spawn", "before its identity matched",
        "`launch_ambiguous`", "`execution_mismatch`",
    ),
    "beyond the refusals": ("loss, corruption or rollback beyond",),
    "torn commit": ("torn catalogue commit",),
    "reordering": ("reordered within one websocket",),
    "second intruder": ("second intruding holder",),
    "pid reuse": ("reused pid beyond", "pidfd check"),
    "vanished holder": ("foreign lock holder", "gone before its observation is logged"),
    "power loss": ("Power loss",),
    "clock faults": ("Clock faults",),
    "full disk": ("full disk",),
    "cloned identities": ("Cloned installation identities",),
    "unstable scan": ("scan that never stabilises",),
    "atomic replacement": ("replaced atomically", "order it was synced"),
    "lock release": ("releases the lock of a holder that dies",),
    "waitpid and pidfd": ("`waitpid` and pidfds",),
    "detached engine": ("detached engine", "unidentified holder"),
    "frame order": ("keeps frame order", "half-close", "late `hello`"),
    "lost queue": ("lost its request queue",),
    "serializer": ("serializer",),
    "engine refusals": ("engine itself refuses a command bound to another epoch",),
    "drain bound": ("drain bound holds against real timing",),
    "model bounds": (
        "exhaustively per family at small bounds", "one controller, two installations, two runs",
        "two epochs, two events, three links", "two worker and one launcher crash",
        "never as one combined search",
    ),
    "completed families": (
        "completed families", "one owner per run", "resume only after `failed`", "command and retry",
        "mixed-evidence", "fault ceilings", "random walks only",
    ),
    "not modelled": (
        "not real registration", "more installations", "launcher isolation", "refused offline binds nothing",
        "codec", "rules this package adds", "drain bound against real timing",
    ),
    "tests not exhaustive": ("tests go further than the model", "not exhaustive"),
}


def known_limit_entries(doc_text: str) -> list[str]:
    """The list entries of the known-limits section, each on one line."""
    section = doc_text.split("\n## Known limits (F.3)\n", 1)[1].split("\n## ", 1)[0]
    entries = re.findall(r"^- (.*(?:\n  .*)*)", section, flags=re.MULTILINE)
    return [" ".join(entry.split()) for entry in entries]


def missing_limits(doc_text: str) -> list[str]:
    """The limits that no single one-sentence entry of the section states."""

    def one_sentence(entry: str) -> bool:
        return entry.endswith(".") and not re.search(r"[.!?] ", entry)

    entries = [entry for entry in known_limit_entries(doc_text) if one_sentence(entry)]
    return [
        name for name, phrases in KNOWN_LIMITS.items()
        if not any(all(phrase in entry for phrase in phrases) for entry in entries)
    ]


def test_the_doc_states_every_known_limit_in_one_sentence():
    assert missing_limits(DOC.read_text(encoding="utf-8")) == []


def test_a_removed_or_two_sentence_known_limit_is_reported_missing():
    entries = known_limit_entries(DOC.read_text(encoding="utf-8"))

    def page(chosen: list[str]) -> str:
        return "\n## Known limits (F.3)\n\n" + "".join(f"- {entry}\n" for entry in chosen)

    for name, phrases in KNOWN_LIMITS.items():
        kept = [entry for entry in entries if not all(phrase in entry for phrase in phrases)]
        assert name in missing_limits(page(kept))
        split = [f"{entry} And more." for entry in entries if entry not in kept]
        assert name in missing_limits(page(kept + split))
