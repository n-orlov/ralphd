"""Conformance: every name a document claims is a name the code has.

A reference doc is read as a promise. A route, a response field, a cited test
file, a dotted code path (`ralphd.engine.state.format_cost`) and a backticked
snake_case identifier each say "the code spells this thing this way"; when the
code renames it, the prose keeps sounding precise. Each claim kind is a clause
over the documents that make it, and each clause plants its own drift. A
document's claims of every kind are one parse (`_name_doc`), cached on the
session corpus and shared by every clause that reads that document.

Found by writing it, all of them documented and none of them real: the global
`--registry`/`--quiet`, `start --prompt-override`, `start --model-<phase>` and
`ralphctl llm set` (see test_command_surface.py), and `max_iterations` for the
shared iteration budget that `job.yaml` spells `iterations`.
"""

from __future__ import annotations

import functools
import importlib
import re
from dataclasses import dataclass

import pytest

from tests.doc_corpus import (
    REPO_ROOT, Clause, Corpus, append, assert_clause, drift_failures, ids,
    repeated_work,
)

API_DOC = "docs/api.md"
CLI_DOC = "docs/cli.md"
ENGINE_API = REPO_ROOT / "src" / "ralphd" / "engine" / "api.py"
HUB_SERVER = REPO_ROOT / "src" / "ralphd" / "cli" / "ui_server.py"

ROUTE_RE = re.compile(r"`((?:GET|POST|PUT|PATCH|DELETE)"
                      r"(?:\s+(?:GET|POST|PUT|PATCH|DELETE))*)"
                      r"\s+(/[A-Za-z0-9_{}<>:/.*-]*)")
JSON_BLOCK_RE = re.compile(r"```json\n(.*?)```", re.DOTALL)
JSON_KEY_RE = re.compile(r'"([A-Za-z_][A-Za-z0-9_]*)"\s*:')
# `tasksSource`, `infraWaitTotalS`, `usage.byPhase` -- a backticked camelCase
# token in the API reference is a field name, not prose.
CAMEL_FIELD_RE = re.compile(r"`([a-z][A-Za-z0-9]*[A-Z][A-Za-z0-9]*)`")
# Field names the code never spells literally, with the reason:
GENERATED_FIELDS = {
    # ui_server._with_local_times() appends "Local" to each of its fields
    "startedAtLocal", "endedAtLocal", "updatedAtLocal",
    # pi's own model-config keys, quoted in docs/llm-profiles.md's shape
    "baseUrl", "apiKey",
    # written by engines before 0.46 only, and served as their status.json has it
    "deadEndResolutions", "planningDeathSignature", "planningDeathDetail",
}
TEST_PATH_RE = re.compile(
    r"tests/((?:(?:unit|e2e|component(?:/[a-z_]+)+)/)?test_[a-z0-9_]+\.py)")
DOTTED_RE = re.compile(r"`(ralphd\.[A-Za-z_][A-Za-z0-9_.]*)`")
IDENTIFIER_RE = re.compile(r"`([a-z][a-z0-9]*(?:_[a-z0-9]+)+)`")
# A handful of SPEC.md's names belong to *pi*'s stream vocabulary rather than to
# this repo, and no amount of grepping src/ will find them.
PI_STREAM_EVENTS = {"turn_start", "turn_end", "agent_start", "agent_end"}
# The conformance family quotes the *wrong* wording it exists to catch, so
# reading it into the corpus would make every caught name look real.
CORPUS_EXCLUDED_DIRS = {"conformance"}
CORPUS_EXCLUDED_FILES = {"test_docs_semantics.py", "test_spec_state_surface.py"}
# Text the repo actually ships or runs. Compiled caches are skipped.
CORPUS_SUFFIXES = {".py", ".js", ".css", ".html", ".md", ".json", ".yaml",
                   ".yml", ".toml", ".txt", ".sh", ".cfg", ""}


# --------------------------------------------------------------------------
# routes
# --------------------------------------------------------------------------

def _normalize_route(path: str) -> str:
    """`/iterations/{n}` and `/iterations/<n>` are the same route."""
    return "/" + re.sub(r"\{[^}]*\}|<[^>]*>", "*", path).strip("/")


@functools.lru_cache(maxsize=1)
def _engine_routes() -> frozenset[tuple[str, str]]:
    return frozenset((m.upper(), _normalize_route(p)) for m, p in re.findall(
        r'@app\.(get|post|put|patch|delete)\("([^"]+)"', ENGINE_API.read_text()))


@functools.lru_cache(maxsize=1)
def _hub_routes() -> frozenset[str]:
    """The hub dispatches on path segments, so its vocabulary is the set of
    segment literals compared against `segs` in ui_server.Handler."""
    leaves: set[str] = set()
    for line in HUB_SERVER.read_text().splitlines():
        if "segs" in line:
            leaves |= set(re.findall(r'"([a-z][a-z-]*)"', line))
    return frozenset(leaves)


def _documented_routes(text: str) -> set[tuple[str, str]]:
    flat = re.sub(r"\s+", " ", text)
    return {(method, _normalize_route(path))
            for methods, path in ROUTE_RE.findall(flat)
            for method in methods.split()}


def _route_problems(doc: NameDoc) -> list[str]:
    engine, hub = _engine_routes(), _hub_routes()
    problems = []
    for method, path in sorted(doc.routes):
        if (method, path) in engine:
            continue
        segs = [s for s in path.split("/") if s]
        if segs and segs[0] == "api":
            # hub route: every non-wildcard segment must be one the hub's
            # dispatcher compares against -- `GET /api/version` is a bare
            # `/api/<leaf>` route with no `runs` segment at all.
            unknown = [s for s in segs if s != "*" and s not in hub]
            if not unknown:
                continue
            problems.append(f"{method} {path} (hub knows no {unknown})")
            continue
        problems.append(f"{method} {path}: no route serves it")
    return problems


# --------------------------------------------------------------------------
# response fields
# --------------------------------------------------------------------------

def _field_claims(text: str) -> set[str]:
    fields: set[str] = set()
    for block in JSON_BLOCK_RE.findall(text):
        fields |= set(JSON_KEY_RE.findall(block))
    return fields | set(CAMEL_FIELD_RE.findall(text))


@functools.lru_cache(maxsize=1)
def _served_field_names() -> str:
    """Everything the shipped code could spell a field name in."""
    return "\n".join(path.read_text() for pattern in ("*.py", "*.js")
                     for path in sorted((REPO_ROOT / "src").rglob(pattern)))


def _field_problems(doc: NameDoc) -> list[str]:
    source = _served_field_names()
    return [f"{field}: the code never produces it"
            for field in sorted(doc.fields)
            if field not in GENERATED_FIELDS and not any(
                s in source for s in (f'"{field}"', f"'{field}'", f"{field}=",
                                      f".{field}", f"{field}:"))]


# --------------------------------------------------------------------------
# cited tests, dotted paths, identifiers
# --------------------------------------------------------------------------

def _missing_cited_tests(doc: NameDoc) -> list[str]:
    return sorted(name for name in doc.cited_tests
                  if not (REPO_ROOT / "tests" / name).is_file())


def _import_or_none(name: str):
    """The module, or None when that dotted prefix is not importable. A doc may
    write `ralphd.engine.state.format_cost` (module + attribute) or
    `ralphd.iteration` (not Python at all), so a failure is an answer."""
    try:
        return importlib.import_module(name)
    except Exception:
        return None


def _resolves(dotted: str) -> bool:
    parts = dotted.split(".")
    for depth in range(len(parts), 1, -1):
        module = _import_or_none(".".join(parts[:depth]))
        if module is None:
            continue
        obj = module
        for attr in parts[depth:]:
            if not hasattr(obj, attr):
                return False
            obj = getattr(obj, attr)
        return True
    return False


def _dotted_claims(text: str) -> set[str]:
    """Dotted names that are claims about *Python*. `ralphd.iteration` (an event
    type) and `ralphd.run`/`ralphd.role` (docker label namespaces) share the
    prefix and are excluded by requiring the two-segment prefix to import."""
    return {dotted for dotted in DOTTED_RE.findall(text)
            if _import_or_none(".".join(dotted.split(".")[:2])) is not None}


@functools.lru_cache(maxsize=1)
def _code_tokens() -> frozenset[str]:
    """Every whole `\\w+` run of the text the repo ships or runs, plus the tests
    (a doc may point at a fixture that exists nowhere else), tokenised once:
    `\\bname\\b` matches iff `name` is one of those maximal runs, so a set
    lookup is the same test as a regex scan per name."""
    parts = []
    for base in ("src", "tests"):
        for path in sorted((REPO_ROOT / base).rglob("*")):
            if (not path.is_file() or path.name in CORPUS_EXCLUDED_FILES
                    or CORPUS_EXCLUDED_DIRS & set(path.parts)
                    or path.suffix not in CORPUS_SUFFIXES
                    or "__pycache__" in path.parts):
                continue
            parts.append(path.read_text(errors="replace"))
    return frozenset(re.findall(r"\w+", "\n".join(parts)))


def _absent_identifiers(doc: NameDoc) -> list[str]:
    tokens = _code_tokens()
    return sorted(name for name in doc.identifiers
                  if name not in PI_STREAM_EVENTS and name not in tokens)


def _dotted_problems(doc: NameDoc) -> list[str]:
    return sorted(d for d in doc.dotted if not _resolves(d))


# --------------------------------------------------------------------------
# the one parse of a document
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class NameDoc:
    """Every name one document claims, by kind."""

    routes: frozenset[tuple[str, str]]
    fields: frozenset[str]
    cited_tests: frozenset[str]
    dotted: frozenset[str]
    identifiers: frozenset[str]


def _name_doc(text: str) -> NameDoc:
    return NameDoc(
        routes=frozenset(_documented_routes(text)),
        fields=frozenset(_field_claims(text)),
        cited_tests=frozenset(TEST_PATH_RE.findall(text)),
        dotted=frozenset(_dotted_claims(text)),
        identifiers=frozenset(IDENTIFIER_RE.findall(text)),
    )


def _names(corpus: Corpus, rel: str) -> NameDoc:
    return corpus.parsed(rel, _name_doc)


def _per_doc(corpus: Corpus, check) -> list[str]:
    return [f"{rel}: {item}" for rel in corpus.docs()
            for item in check(_names(corpus, rel))]


def _union(corpus: Corpus, kind: str, rels) -> set:
    return set().union(*(getattr(_names(corpus, rel), kind) for rel in rels))


# --------------------------------------------------------------------------
# substantive: the extractors must be reading something
# --------------------------------------------------------------------------

def _substantive_problems(corpus: Corpus) -> list[str]:
    api = _names(corpus, API_DOC)
    prose = [rel for rel in corpus.docs() if rel.startswith("docs/")]
    counts = {
        "routes in api.md": (len(api.routes), 25),
        "fields in api.md": (len(api.fields), 80),
        "engine routes the code serves": (len(_engine_routes()), 30),
        "cited test files in docs/": (len(_union(corpus, "cited_tests", prose)), 15),
        "dotted code paths in docs/": (len(_union(corpus, "dotted", prose)), 20),
        "identifiers across the docs": (len(_union(corpus, "identifiers", corpus.docs())), 40),
        "identifiers in SPEC.md": (len(_names(corpus, "SPEC.md").identifiers), 40),
    }
    problems = [f"{what}: {n} found, expected {need}+"
                for what, (n, need) in counts.items() if n < need]
    if "iterations" not in _hub_routes():
        problems.append("the hub's segment vocabulary lacks `iterations`")
    # the identifier hatch is exactly pi's stream vocabulary, and nothing else
    tokens = _code_tokens()
    problems += [f"pi's `{n}` is a name of this repo too" for n in sorted(PI_STREAM_EVENTS)
                 if n in tokens]
    return problems


CLAUSES = [
    Clause("api.routes-in-api-md-are-served", (API_DOC,),
           lambda c: _route_problems(_names(c, API_DOC)),
           lambda c: c.drifted(API_DOC, append("\nSee `GET /no-such-route`.\n"))),
    Clause("api.routes-in-cli-md-are-served", (CLI_DOC,),
           lambda c: _route_problems(_names(c, CLI_DOC)),
           lambda c: c.drifted(CLI_DOC, append(
               "\nThe hub serves `GET /api/runs/<id>/nonsense`.\n"))),
    Clause("api.fields-in-api-md-exist-in-the-code", (API_DOC,),
           lambda c: _field_problems(_names(c, API_DOC)),
           lambda c: c.drifted(API_DOC, append(
               '\n```json\n{"state": "running", "noSuchField": 3}\n```\n'))),
    Clause("names.cited-test-files-exist", ("README.md", "SPEC.md", "docs/*.md"),
           lambda c: _per_doc(c, _missing_cited_tests),
           lambda c: c.drifted("README.md", append(
               "\npinned by tests/test_no_such_thing.py\n"))),
    Clause("names.dotted-code-paths-resolve", ("README.md", "SPEC.md", "docs/*.md"),
           lambda c: _per_doc(c, _dotted_problems),
           lambda c: c.drifted("README.md", append(
               "\n`ralphd.engine.state.no_such_function`\n"))),
    Clause("names.backticked-identifiers-exist-in-the-code",
           ("README.md", "SPEC.md", "docs/*.md"),
           lambda c: _per_doc(c, _absent_identifiers),
           lambda c: c.drifted("README.md", append(
               "\none shared iteration budget (`max_iterations`)\n"))),
    Clause("names.extractors-are-substantive", (API_DOC, "SPEC.md", "docs/*.md"),
           _substantive_problems),
]


@pytest.mark.parametrize("clause", CLAUSES, ids=ids)
def test_every_name_a_document_claims_is_a_name_the_code_has(clause, corpus):
    assert_clause(clause, corpus)


def test_a_drifted_document_fails_naming_the_clause(corpus):
    """Each clause's planted drift, served from an edited copy of its document,
    fails `assert_clause` with a message that names the clause."""
    assert not drift_failures([c for c in CLAUSES if c.drift], corpus)


def test_each_document_is_read_and_parsed_once(corpus):
    """Every clause runs twice on the session corpus: each document is read
    from disk once and its names are extracted once, however many clauses
    read it."""
    assert not repeated_work(CLAUSES, corpus)


# --------------------------------------------------------------------------
# the checkers' own contract, on planted text
# --------------------------------------------------------------------------

def _parsing(checker):
    """A `NameDoc` checker, run on planted text."""
    def run(text: str) -> list[str]:
        return checker(_name_doc(text))
    run.__name__ = checker.__name__
    return run


_route_problems_in = _parsing(_route_problems)
_field_problems_in = _parsing(_field_problems)
_missing_cited_tests_in = _parsing(_missing_cited_tests)
_dotted_problems_in = _parsing(_dotted_problems)
_absent_identifiers_in = _parsing(_absent_identifiers)

CHECKER_CASES = [
    (_route_problems_in, "See `GET /no-such-route` for details.", True),
    (_route_problems_in, "See `GET /status` and `GET /iterations/{n}`.", False),
    (_route_problems_in, "The hub serves `GET /api/runs/<id>/nonsense`.", True),
    (_route_problems_in, "The hub serves `GET /api/runs/<id>/cost`.", False),
    # a bare `/api/<leaf>` hub route with no `runs` segment at all
    (_route_problems_in, "The hub serves `GET /api/nonsense`.", True),
    (_route_problems_in, "The hub serves `GET /api/version`.", False),
    (_field_problems_in, '```json\n{"state": "running", "noSuchField": 3}\n```\n', True),
    (_field_problems_in, '```json\n{"state": "running", "tasksSource": 3}\n```\n', False),
    (_field_problems_in, "prose about `noSuchField` counts too", True),
    (_missing_cited_tests_in, "pinned by tests/test_no_such_thing.py", True),
    (_missing_cited_tests_in,
     "pinned by tests/component/docs/conformance/test_name_claims.py", False),
    (_dotted_problems_in, "`ralphd.engine.state.no_such_function`", True),
    (_dotted_problems_in, "`ralphd.engine.state.format_cost`", False),
    (_dotted_problems_in, "`ralphd.log_merge.NO_TRANSCRIPT`", False),
    # an event type and a docker label namespace are not code paths
    (_dotted_problems_in, "the `ralphd.iteration` boundary event", False),
    (_absent_identifiers_in, "`read_tasks_docs`", True),
    (_absent_identifiers_in, "`read_tasks_doc`", False),
    (_absent_identifiers_in, "`turn_start` `agent_end`", False),
    # the wording the verification of 043b caught, and the wording that replaced it
    (_absent_identifiers_in, "one shared iteration budget (`max_iterations`)", True),
    (_absent_identifiers_in,
     "one shared iteration budget (`iterations` in `job.yaml`, published as "
     "`budgets.iterations`)", False),
    # a tests-only fixture name is a real name; dotted spellings are the dotted
    # check's business, not this one's
    (_absent_identifiers_in, "`engine_factory`", False),
    (_absent_identifiers_in, "`ralphd.engine.state.format_cost`", False),
    # a cited test in a nested component directory is checked too
    (_missing_cited_tests_in, "see tests/component/docs/conformance/test_no_such_rule.py", True),
]


def test_the_checkers_report_what_they_are_meant_to():
    wrong = [(checker.__name__, text) for checker, text, flagged in CHECKER_CASES
             if bool(checker(text)) is not flagged]
    assert not wrong, wrong
