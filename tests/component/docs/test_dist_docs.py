"""A.4, G.3: the pages of ``ralphd.dist`` name every member of the code's registries.

Six registries are module-level constants of any module under ``ralphd.dist``, found by name:

* ``FRAME_TYPES``, ``ADMIN_VERBS``, ``REFUSAL_REASONS``, ``HOLD_CAUSES``, ``STOP_CAUSES`` and
  ``CATALOGUE_TABLES``,

each a collection of strings (or a mapping whose keys are the strings). A module may define several
of them; the members of every module's constant are unioned. A module that cannot be imported because
an optional dependency is missing is skipped. The others are read from the live tables themselves
(:data:`LIVE`): the API's routes, the actions of the policy, the configuration keys of the three
processes and the client's verbs.

A member counts as named when its page holds it in backticks, and it has to be named where the page owns
it (:data:`OWNERS`), so that removing it from its table is found although prose elsewhere still mentions
it.

The limits of the evidence (the model's and the tests') stand in their own subsection of the known
limits, apart from the limits of the package, and docs/testing.md names the e2e dist modules.
"""

from __future__ import annotations

import argparse
import fnmatch
import importlib
import inspect
import pkgutil
import re
import types
from pathlib import Path

import pytest

import ralphd.dist
from ralphd.dist.controller import facts
from ralphd.testing.distfake import needs

REPO = Path(__file__).resolve().parents[3]
DOC = REPO / "docs" / "distributed.md"
API_DOC = REPO / "docs" / "controller-api.md"
TESTING_DOC = REPO / "docs" / "testing.md"

NAMED = (
    "FRAME_TYPES",
    "ADMIN_VERBS",
    "REFUSAL_REASONS",
    "HOLD_CAUSES",
    "STOP_CAUSES",
    "CATALOGUE_TABLES",
)


def client_verbs(parser: argparse.ArgumentParser, verb: str = "") -> set[str]:
    """Each verb the client's parser takes, a group's verbs as the two words that ask one."""
    found: set[str] = set()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, inner in action.choices.items():
                found |= client_verbs(inner, f"{verb} {name}".strip())
    return found or {verb}


# each live table that is a registry: the module that holds it, and its members
LIVE = {
    "API_ROUTES": (
        "ralphd.dist.controller.api",
        lambda api: {f"{route.method} {route.path.replace(':any', '')}" for route in api.ROUTES},
    ),
    "ACTIONS": ("ralphd.dist.controller.policy", lambda policy: set(policy.ACTIONS)),
    "CONTROLLER_KEYS": (
        "ralphd.dist.controller.config", lambda config: {*config.CONFIG_FIELDS, *config.OPTIONAL},
    ),
    "WORKER_KEYS": ("ralphd.dist.worker.start", lambda start: set(start.CONFIG_FIELDS)),
    "LAUNCHER_KEYS": ("ralphd.dist.launcher.server", lambda server: set(server.CONFIG_FIELDS)),
    "CLIENT_VERBS": ("ralphd.dist.client.cli", lambda cli: client_verbs(cli.parser())),
}
REGISTRIES = (*NAMED, *LIVE)
# the live tables whose module imports `websockets`
NEED_WEBSOCKETS = ("API_ROUTES", "WORKER_KEYS")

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
    """The members of each registry, unioned over ``modules``; a live table is read from its module."""
    found: dict[str, set[str]] = {name: set() for name in REGISTRIES}
    for module in modules:
        for name, (holder, members_of) in LIVE.items():
            if module.__name__ == holder:
                found[name] |= members_of(module)
        for name in NAMED:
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


# where its page owns each registry: the headings whose sections count, and what in them does ("first":
# a table row's first cell; "rows": any cell of a table row; "text": the whole section)
_MATRIX = "The refusal and hold matrix (D.3)"
_ADMIN = "The admin interface"
OWNERS: dict[str, tuple[tuple[str, ...], str]] = {
    "FRAME_TYPES": (("Frame types",), "first"),
    "ADMIN_VERBS": ((_ADMIN,), "first"),
    "REFUSAL_REASONS": ((_ADMIN, _MATRIX), "rows"),
    "HOLD_CAUSES": ((_MATRIX,), "rows"),
    "STOP_CAUSES": ((_MATRIX,), "rows"),
    "CATALOGUE_TABLES": (("Tables",), "text"),
    "API_ROUTES": (("Routes",), "first"),
    "ACTIONS": (("Roles",), "rows"),
    "CONTROLLER_KEYS": (("The controller's configuration",), "first"),
    "WORKER_KEYS": (("Installations and provisioning",), "text"),
    "LAUNCHER_KEYS": (("The launcher",), "text"),
    "CLIENT_VERBS": (("The client",), "first"),
}
# the registries that docs/controller-api.md owns; docs/distributed.md owns the others
OF_THE_API_PAGE = ("API_ROUTES", "ACTIONS", "CLIENT_VERBS")
# owned by the section's own lines alone: its subsections have tables and prose that name members too
WITHOUT_SUBSECTIONS = tuple(LIVE)


def page_of(registry: str) -> Path:
    return API_DOC if registry in OF_THE_API_PAGE else DOC


def owned_lines(doc_text: str, registry: str) -> list[int]:
    """The indexes of the lines that may name a member of ``registry``."""
    headings, part = OWNERS[registry]
    found, level = [], 0
    for index, line in enumerate(doc_text.split("\n")):
        heading = re.match(r"(#+) (.*)", line)
        if heading:
            depth = len(heading[1])
            if heading[2] in headings:
                level = depth
            elif depth <= level or registry in WITHOUT_SUBSECTIONS:
                level = 0
        elif level and (part == "text" or line.startswith("|")):
            found.append(index)
    return found


def _member(registry: str, span: str) -> str:
    """The member a backticked span names: a client verb's is the words before what the verb takes."""
    if registry == "CLIENT_VERBS":
        words = re.match(r"[a-z]+(?: [a-z]+)*(?= |$)", span)
        return words[0] if words else span
    return span


def _names(doc_text: str, registry: str, line: str) -> set[str]:
    if OWNERS[registry][1] == "first":
        line = re.split(r"(?<!\\)\|", line)[1]
    return {_member(registry, span) for span in re.findall(r"`([^`]+)`", line)}


def unowned(doc_text: str, members: dict[str, set[str]]) -> dict[str, list[str]]:
    """Members of each registry that no line of the place owning it holds in backticks."""
    lines = doc_text.split("\n")
    missing = {}
    for registry, found in members.items():
        named: set[str] = set()
        for index in owned_lines(doc_text, registry):
            named |= _names(doc_text, registry, lines[index])
        if found - named:
            missing[registry] = sorted(found - named)
    return missing


def without(doc_text: str, registry: str, member: str) -> str:
    """The page with ``member`` removed from the place owning ``registry``, and nowhere else."""
    lines = doc_text.split("\n")
    for index in owned_lines(doc_text, registry):
        if member in _names(doc_text, registry, lines[index]):
            lines[index] = re.sub(
                r"`([^`]+)`",
                lambda span: span[1] if _member(registry, span[1]) == member else span[0],
                lines[index],
            )
    return "\n".join(lines)


def _needs(registry: str) -> None:
    if registry in NEED_WEBSOCKETS:
        needs.require_websockets()


def test_the_doc_names_every_member_where_it_owns_it():
    missing = {}
    for registry, found in registry_members(_dist_modules()).items():
        missing |= unowned(page_of(registry).read_text(encoding="utf-8"), {registry: found})
    assert missing == {}


@pytest.mark.parametrize("registry", REGISTRIES)
def test_a_planted_removal_of_each_member_is_reported_missing(registry):
    _needs(registry)
    doc = page_of(registry).read_text(encoding="utf-8")
    members = registry_members(_dist_modules())
    assert members[registry]
    for member in sorted(members[registry]):
        planted = without(doc, registry, member)
        assert unowned(planted, {registry: members[registry]}) == {registry: [member]}, member


def _plant(monkeypatch: pytest.MonkeyPatch, registry: str) -> str:
    """Add one member to the live table of ``registry``, as the code would; its name."""
    module = importlib.import_module(LIVE[registry][0])
    name = "planted_member"
    if registry == "API_ROUTES":
        route = module.Route("GET", "/api/v1/planted", "catalogue", module._catalogue)
        monkeypatch.setattr(module, "ROUTES", (*module.ROUTES, route))
        return "GET /api/v1/planted"
    if registry == "ACTIONS":
        monkeypatch.setattr(module, "ACTIONS", {**module.ACTIONS, name: "viewer"})
    elif registry == "CONTROLLER_KEYS":
        monkeypatch.setattr(module, "OPTIONAL", {**module.OPTIONAL, name: module.OPTIONAL["auth"]})
    elif registry in ("WORKER_KEYS", "LAUNCHER_KEYS"):
        fields = module.CONFIG_FIELDS
        monkeypatch.setattr(module, "CONFIG_FIELDS", {**fields, name: fields["run_root"]})
    else:
        made = module.parser

        def parser() -> argparse.ArgumentParser:
            top = made()
            verbs = next(one for one in top._actions if isinstance(one, argparse._SubParsersAction))
            verbs.add_parser("planted")
            return top

        monkeypatch.setattr(module, "parser", parser)
        return "planted"
    return name


@pytest.mark.parametrize("registry", tuple(LIVE))
def test_a_member_planted_in_a_live_table_is_reported_missing(registry, monkeypatch):
    _needs(registry)
    planted = _plant(monkeypatch, registry)
    members = registry_members(_dist_modules())
    doc = page_of(registry).read_text(encoding="utf-8")
    assert unowned(doc, {registry: members[registry]}) == {registry: [planted]}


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
    named = {registry: members[registry] for registry in NAMED}
    assert missing_from(DOC.read_text(encoding="utf-8"), named) == {}


@pytest.mark.parametrize("registry", NAMED)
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
# rest are P.15's list: the unsupported conditions, the assumptions and the limits of the model's evidence,
# and last those of the authenticated controller.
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
    "audit log": ("audit log only grows",),
    "restored backup": ("brings back a revoked token or key", "a journal and a mark put back together"),
    "auth none": ("`auth` `none`", "is `local`, with the role admin", "loopback"),
    "node_auth none": ("`node_auth` `none`", "believes the node name and installation identity", "loopback"),
    "tls proxy": ("TLS proxy", "clear", "asserts no identity", "forwarder that nobody declared"),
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


EVIDENCE_HEADING = "\n### Limits of the evidence\n"
EVIDENCE_ONLY = "limits of the evidence for the protocol only"
# the drain sets are a limit of the tests, stated beside the model's limits and not as one of F.3's
EVIDENCE_LIMITS: dict[str, tuple[str, ...]] = {
    **{name: KNOWN_LIMITS[name] for name in (
        "model bounds", "completed families", "not modelled", "tests not exhaustive")},
    "drain sets": (
        "gate drains each of its 300 schedules from three states only",
        "its last one and two drawn earlier ones",
        "full matrix drains just 20 fixed schedules from every state each visits",
    ),
}


def misplaced_evidence_limits(doc_text: str) -> list[str]:
    """The evidence limits not stated as such: absent from their subsection, or stated outside it too."""
    before, found, rest = doc_text.partition(EVIDENCE_HEADING)
    section = re.split(r"\n##+ ", rest, maxsplit=1)[0]
    if not found or EVIDENCE_ONLY not in " ".join(section.split("\n- ", 1)[0].split()):
        return sorted(EVIDENCE_LIMITS)
    inside = known_limit_entries("\n## Known limits (F.3)\n" + section)
    outside = known_limit_entries(before + rest[len(section):])

    def stated(entries: list[str], phrases: tuple[str, ...]) -> bool:
        return any(all(phrase in entry for phrase in phrases) for entry in entries)

    return sorted(
        name for name, phrases in EVIDENCE_LIMITS.items()
        if not stated(inside, phrases) or stated(outside, phrases)
    )


def test_the_doc_states_the_evidence_limits_as_limits_of_the_evidence_only():
    text = DOC.read_text(encoding="utf-8")
    assert misplaced_evidence_limits(text) == []
    # unsaid, the whole subsection is refused; an entry moved among the package's limits is named
    assert misplaced_evidence_limits(text.replace("protocol only", "protocol")) == sorted(EVIDENCE_LIMITS)
    head, section = text.split(EVIDENCE_HEADING)
    entry = re.search(r"^- The gate drains .*(?:\n  .*)*\n", section, flags=re.MULTILINE)[0]
    moved = head + entry + EVIDENCE_HEADING + section.replace(entry, "")
    assert misplaced_evidence_limits(moved) == ["drain sets"]
    copied = head + entry + EVIDENCE_HEADING + section
    assert misplaced_evidence_limits(copied) == ["drain sets"]


E2E_DIST = "tests/e2e/test_dist_"
# the two drain sets as docs/testing.md words them, and where the exhaustive one is excepted
DRAIN_SETS = (
    "drains each of them from its last state and two drawn earlier ones",
    "drains 20 fixed schedules from every state each visits",
    "exception is the exhaustive drain set",
)


def e2e_dist_mismatch(text: str, modules: list[str]) -> list[str]:
    """Modules the page does not name, and names of the page that no module answers to."""
    named = {token for token in re.findall(r"`([^`\n]+)`", text) if token.startswith(E2E_DIST)}
    unnamed = [m for m in modules if not any(fnmatch.fnmatch(m, token) for token in named)]
    stale = [token for token in named if not fnmatch.filter(modules, token)]
    return sorted(unnamed + stale)


def test_the_testing_doc_names_both_drain_sets_and_the_e2e_dist_modules():
    text = TESTING_DOC.read_text(encoding="utf-8")
    modules = [path.relative_to(REPO).as_posix() for path in (REPO / "tests" / "e2e").glob("test_dist_*.py")]
    assert e2e_dist_mismatch(text, modules) == []
    assert [words for words in DRAIN_SETS if words not in " ".join(text.split())] == []
    planted = [*modules, E2E_DIST + "unnamed.py"]
    assert e2e_dist_mismatch(text, planted) == [E2E_DIST + "unnamed.py"]
    gone = E2E_DIST + "l2_docker.py"
    assert e2e_dist_mismatch(text, [m for m in modules if m != gone]) == [gone]


def fact_members() -> dict[str, set[str]]:
    """Each fact that ``controller/facts.py`` builds, with its members beside its name."""
    given = {"payload": b"{}", "record": "{}"}
    built = [
        build(**{name: given.get(name) for name in inspect.signature(build).parameters})
        for _, build in inspect.getmembers(facts, inspect.isfunction)
        if build.__module__ == facts.__name__
    ]
    return {fact["fact"]: set(fact) - {"fact"} for fact in built}


def documented_facts(doc_text: str) -> dict[str, set[str]]:
    """Each fact of the page's table of facts, with the members its row names."""
    section = re.split(r"\n##+ ", doc_text.split("\n### The facts\n")[1], maxsplit=1)[0]
    rows = re.findall(r"^\|([^|]*`[^|]*)\|[^|]*\|([^|]*)\|$", section, flags=re.MULTILINE)
    return {
        fact: set(re.findall(r"`([^`]+)`", members)) - {"fact", "null", "submit", "resume"}
        for facts_named, members in rows
        for fact in re.findall(r"`([^`]+)`", facts_named)
    }


def test_the_doc_names_exactly_the_members_of_each_fact_the_controller_says():
    text = DOC.read_text(encoding="utf-8")
    members = fact_members()
    assert set(members) >= {"node", "reserve", "accept", "verdict", "command", "command_answer", "hold", "hold_end"}
    assert documented_facts(text) == members
    # a row that stands for two facts of different members, and a row that leaves a member out
    shared = re.sub(r"(?m)^\| `hold_end` .*\n", "", text).replace("| `hold` |", "| `hold`, `hold_end` |")
    assert documented_facts(shared) == {**members, "hold_end": members["hold"]}
    assert documented_facts(text.replace("`payload_sha256`, the", "its digest, the")) == {
        **members, "reserve": members["reserve"] - {"payload_sha256"}
    }
