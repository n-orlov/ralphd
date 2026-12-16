"""The documents the conformance family checks, read once per session.

`tests/component/docs/conformance/` holds the document-against-code checks as named
clauses. A clause is a statement a document makes about the code (or about
another document), a check that returns the ways the statement is false, and --
where the statement can be broken by an edit -- the edit that breaks it. The
session-scoped `corpus` fixture (conformance/conftest.py) is the one `Corpus`
every clause reads: each document is read from disk once, and each parse of it
(its lines, its flattened text, its heading index, a surface's own extraction
such as the command spans of `docs/cli.md`, or a section's table rows) runs
once, through `Corpus.parsed` or `Corpus.parsed_section`, however many clauses
ask for it. `Corpus.reads` and `Corpus.parses` count both, and `repeated_work`
is the check that holds every surface's clauses to it: besides those counters it
watches every text the corpus serves (a document or a section) and every
document's shared line list (`Corpus.lines`), and counts each time a function of
the test tree is handed one (as any argument of the call: each watched argument
is a handoff of its own), or a library call or a `str`/`list` method runs on
one outside such a function. A parse that runs outside the cache,
or a helper that two cached parses both run on the same section, is counted
twice and reported. A document read from disk by a test of the family itself
(`Path.read_text`, `read_bytes` or `open` on README.md, SPEC.md or a docs/*.md,
made by anything but `Corpus.text`) is a read the corpus never saw, and it is
reported too: `repeated_work` names it, and the family's autouse watch
(conformance/conftest.py) fails the test that made it.

A clause's failure message always begins with its id and the documents it
reads, so a drifted document fails a test that names the sentence it broke.
`Corpus.drifted` is how a test plants such a drift without touching the tree:
it returns a corpus that serves an edited copy of one document and shares every
other cached read with its parent.
"""

from __future__ import annotations

import inspect
import re
import sys
import weakref
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


T = TypeVar("T")
S = TypeVar("S", str, list)


def _heading_level(heading: str) -> int:
    return len(heading) - len(heading.lstrip("#"))


def _split_lines(text: str) -> list[str]:
    return text.splitlines()


def _flatten(text: str) -> str:
    return " ".join(text.split())


def _lower(text: str) -> str:
    return text.lower()


def _heading_index(lines: list[str]) -> list[tuple[int, int, str]]:
    """Every line that opens with `#`s and a space: (line index, level, line)."""
    return [(i, _heading_level(line), line)
            for i, line in enumerate(lines) if re.match(r"#+ ", line)]


class Corpus:
    """Documents of one checkout, each read and each parse of it run at most once."""

    def __init__(self, root: Path = REPO_ROOT,
                 overrides: dict[str, str] | None = None,
                 watched: bool = True) -> None:
        self.root = root
        self._overrides = dict(overrides or {})
        self._text: dict[str, str] = {}
        self._parsed: dict[tuple, object] = {}
        self._sections: dict[tuple[str, str], str] = {}
        self._docs: tuple[str, ...] | None = None
        # every text this corpus has handed out, and every document's shared
        # line list, by id: (its label, the object itself)
        self._served: dict[int, tuple[str, object]] = {}
        self._whole: set[str] = set()   # the labels that are whole documents
        self._parent: Corpus | None = None
        self.reads: Counter[str] = Counter()
        self.parses: Counter[tuple[str, str]] = Counter()
        # what `observing()` saw: per served text and function, each handoff
        # (see `_observe`), and per whole document, each split into lines
        self.handed: Counter[tuple[str, str]] = Counter()
        self.line_splits: Counter[str] = Counter()
        if watched:
            _LIVE.add(self)

    def _serve(self, label: str, text: S) -> S:
        self._served[id(text)] = (label, text)
        return text

    def text(self, rel: str) -> str:
        self._whole.add(rel)
        if rel in self._overrides:
            return self._serve(rel, self._overrides[rel])
        if rel not in self._text:
            self.reads[rel] += 1
            self._text[rel] = (self.root / rel).read_text(encoding="utf-8")
        return self._serve(rel, self._text[rel])

    def parsed(self, rel: str, parse: Callable[[str], T]) -> T:
        """`parse(text)` of `rel`, computed once per corpus. `parse` must be a
        module-level function: it is the cache key, so a fresh lambda per call
        would parse again every time."""
        key = (rel, parse)
        if key not in self._parsed:
            self.parses[(rel, parse.__qualname__)] += 1
            self._parsed[key] = parse(self.text(rel))
        return self._parsed[key]  # type: ignore[return-value]

    def lines(self, rel: str) -> list[str]:
        """The document's lines: the one line representation every
        line-based extractor of it is handed (`parsed_lines`). The list is
        served and watched like a text (label `<rel> lines`), so an extractor
        handed it twice outside `parsed_lines` is a repeat the guard reports."""
        return self._serve(f"{rel} lines", self.parsed(rel, _split_lines))

    def parsed_lines(self, rel: str, parse: Callable[[list[str]], T]) -> T:
        """`parse(lines)` of `rel`, computed once per corpus. A line-based
        extractor of a whole document takes the shared `lines(rel)` rather
        than the text, so the document is split into lines once, whichever
        and however many extractors read it."""
        key = (rel, "lines", parse)
        if key not in self._parsed:
            lines = self.lines(rel)
            self.parses[(rel, parse.__qualname__)] += 1
            self._parsed[key] = parse(lines)
        return self._parsed[key]  # type: ignore[return-value]

    def flat(self, rel: str) -> str:
        """The document with every run of whitespace collapsed to one space."""
        return self.parsed(rel, _flatten)

    def lower(self, rel: str) -> str:
        """The document in lower case."""
        return self.parsed(rel, _lower)

    def parsed_section(self, rel: str, heading: str, parse: Callable[[str], T]) -> T:
        """`parse(self.section(rel, heading))`, computed once per corpus: a
        section's table rows, or any other structure read out of one section,
        is a parse of its own and is cached like a whole document's. A drifted
        corpus reuses its parent's parse of a section the drift left unchanged."""
        key = (rel, heading, parse)
        if key not in self._parsed:
            section = self.section(rel, heading)
            parent = self._parent
            if parent is not None and key in parent._parsed \
                    and parent._sections.get((rel, heading)) == section:
                self._parsed[key] = parent._parsed[key]
            else:
                self.parses[(f"{rel} {heading.strip()}", parse.__qualname__)] += 1
                self._parsed[key] = parse(section)
        return self._parsed[key]  # type: ignore[return-value]

    def section(self, rel: str, heading: str) -> str:
        """The section opened by the first heading line starting with `heading`,
        up to the next heading of the same or a shallower level."""
        key = (rel, heading)
        if key not in self._sections:
            assert heading.startswith("#"), f"not a heading: {heading!r}"
            index = self.parsed_lines(rel, _heading_index)
            at = next(n for n, (_i, _lvl, line) in enumerate(index)
                      if line.startswith(heading))
            level = _heading_level(heading)
            start = index[at][0]
            end = next((i for i, lvl, _l in index[at + 1:] if lvl <= level),
                       len(self.lines(rel)))
            self._sections[key] = "\n".join(self.lines(rel)[start:end])
        return self._serve(f"{rel} {heading.strip()}", self._sections[key])

    def docs(self) -> tuple[str, ...]:
        """README.md, SPEC.md and every docs/*.md, by repo-relative path."""
        if self._docs is None:
            extra = sorted(p.relative_to(self.root).as_posix()
                           for p in (self.root / "docs").glob("*.md"))
            self._docs = ("README.md", "SPEC.md", *extra)
        return self._docs

    def drifted(self, rel: str, edit: Callable[[str], str]) -> Corpus:
        """A corpus serving `edit(text)` for `rel`; the edit must change it.
        Every read and parse of the other documents is shared with this one,
        and so is every section parse of `rel` whose section the edit left as
        it was."""
        before = self.text(rel)
        # the edit works on a copy: its own splitting is not the document's
        after = edit(before.encode("utf-8").decode("utf-8"))
        assert after != before, f"the planted drift left {rel} unchanged"
        child = Corpus(self.root, {**self._overrides, rel: after}, watched=False)
        child._text = {k: v for k, v in self._text.items() if k != rel}
        child._parsed = {k: v for k, v in self._parsed.items() if k[0] != rel}
        child._sections = {k: v for k, v in self._sections.items() if k[0] != rel}
        child._docs = self._docs
        child._parent = self
        return child


_CORPUS_CODE = frozenset(f.__code__ for f in vars(Corpus).values()
                        if inspect.isfunction(f))
_TEST_TREE = str(REPO_ROOT / "tests")


_ARGNAMES: dict[object, tuple[str, ...]] = {}


def _handed(frame, served: dict[int, tuple[str, object]]) -> list[tuple[str, object]]:
    """Every served text or line list a frame was called with as an argument,
    each once: by position, by keyword, inside `*args` or inside `**kwargs`,
    and whichever argument it is -- a call handed two watched lists counts as
    a handoff of each."""
    code = frame.f_code
    names = _ARGNAMES.get(code)
    if names is None:
        names = _ARGNAMES[code] = code.co_varnames[
            :code.co_argcount + code.co_kwonlyargcount
            + bool(code.co_flags & inspect.CO_VARARGS)
            + bool(code.co_flags & inspect.CO_VARKEYWORDS)]
    if not names:
        return []
    local = frame.f_locals
    found: dict[int, tuple[str, object]] = {}
    for name in names:
        values = local.get(name)
        if isinstance(values, tuple):
            pass
        elif isinstance(values, dict) and code.co_flags & inspect.CO_VARKEYWORDS \
                and name == names[-1]:
            values = tuple(values.values())
        else:
            values = (values,)
        for value in values:
            if isinstance(value, (str, list)) and id(value) in served \
                    and served[id(value)][1] is value:
                found[id(value)] = served[id(value)]
    return list(found.values())


def _inside_a_function_handed(frame, text: object, served) -> bool:
    """Whether `frame` or a caller of it is a function that was handed `text`."""
    while frame is not None:
        if frame.f_code not in _CORPUS_CODE:
            if any(got[1] is text for got in _handed(frame, served)):
                return True
        frame = frame.f_back
    return False


_LIVE: weakref.WeakSet[Corpus] = weakref.WeakSet()
_observing = 0


_PATH_READERS = frozenset(f.__code__ for f in (Path.read_text, Path.read_bytes))
_PATH_OPEN = Path.open.__code__
_STRAY: list[Counter[str]] = [Counter()]


@contextmanager
def capturing_stray_reads() -> Iterator[Counter[str]]:
    """Collect, instead of leaving them on the session's tally, the documents
    read from disk outside the corpus while the block runs: how a guard's own
    test plants such a read and reads what the guard says about it."""
    seen: Counter[str] = Counter()
    _STRAY.append(seen)
    try:
        yield seen
    finally:
        _STRAY.pop()


def stray_reads() -> Counter[str]:
    """What the session has read from disk outside the corpus so far."""
    return Counter(_STRAY[0])


def _document_of(path: object) -> str | None:
    """The repo-relative name of the document `path` is, if it is one."""
    try:
        rel = Path(path).resolve().relative_to(REPO_ROOT)  # type: ignore[arg-type]
    except (OSError, ValueError, TypeError, RuntimeError):
        return None
    name = rel.as_posix()
    if name in ("README.md", "SPEC.md") or (rel.parent.as_posix() == "docs"
                                            and rel.suffix == ".md"):
        return name
    return None


def _on_path_read(frame) -> None:
    """A `Path` read of a document: stray unless the corpus itself made it."""
    caller = frame.f_back
    if caller is not None and (caller.f_code in _CORPUS_CODE
                               or caller.f_code in _PATH_READERS):
        return
    document = _document_of(frame.f_locals.get("self"))
    if document is not None:
        _STRAY[-1][document] += 1


def _on_call(frame) -> None:
    code = frame.f_code
    if code in _PATH_READERS or code is _PATH_OPEN:
        _on_path_read(frame)
        return
    if code in _CORPUS_CODE:
        return
    for corpus in tuple(_LIVE):
        served = corpus._served
        in_tests = code.co_filename.startswith(_TEST_TREE)
        for label, value in _handed(frame, served):
            if in_tests or \
                    not _inside_a_function_handed(frame.f_back, value, served):
                corpus.handed[(label, code.co_qualname)] += 1


def _on_c_call(frame, name: str, owner: object) -> None:
    if not isinstance(owner, (str, list)):
        return
    for corpus in tuple(_LIVE):
        served = corpus._served
        if id(owner) not in served or served[id(owner)][1] is not owner:
            continue
        label = served[id(owner)][0]
        if name == "splitlines" and isinstance(owner, str) and label in corpus._whole:
            corpus.line_splits[label] += 1
        if frame.f_code in _CORPUS_CODE or \
                _inside_a_function_handed(frame, owner, served):
            continue
        corpus.handed[(label, f"{type(owner).__name__}.{name}")] += 1


def _hook(frame, event, arg):
    if event == "call":
        _on_call(frame)
    elif event == "c_call":
        _on_c_call(frame, arg.__name__, getattr(arg, "__self__", None))


@contextmanager
def observing() -> Iterator[None]:
    """Watch every corpus alive, for as long as the block runs: on each
    served text (a document or a section) and each document's shared line list
    it counts, in `Corpus.handed`, each time a function of the test tree is
    handed it as an argument and each time a library function or a `str` or
    `list` method is called on it by code that was not itself handed it (a check that reads the text instead of a parse of it);
    on each whole document it counts, in `Corpus.line_splits`, every
    `splitlines`. The corpus's own methods are not counted: `Corpus.parsed`
    handing a text to its parse is the one sanctioned handoff, and that parse,
    being a test-tree function, is counted like any other.

    The counts accumulate on the corpus, so a call made before a guard reads
    them is still in them: the conformance family observes every one of its
    tests (conformance/conftest.py), not only the guard's own run."""
    global _observing
    outer = _observing
    previous = sys.getprofile()
    if outer == 0:
        sys.setprofile(_hook)
    _observing += 1
    try:
        yield
    finally:
        _observing -= 1
        if outer == 0:
            sys.setprofile(previous)


def repeated_work(clauses: Iterable[Clause], corpus: Corpus | None = None,
                  root: Path = REPO_ROOT) -> list[str]:
    """Run every clause's check twice on one corpus (the session's, when given)
    and name each document read from disk, or parsed by the same parse, more
    than once, and each served text (a document or a section) or line list that
    a function was handed, or a library, `str` or `list` call ran on, more than
    once outside a cached parse. An empty result with nothing parsed at all is reported too:
    the clauses must go through `Corpus.parsed` for the count to mean anything."""
    corpus = corpus if corpus is not None else Corpus(root)
    _LIVE.add(corpus)
    clauses = list(clauses)

    def run() -> None:
        for _ in range(2):
            for clause in clauses:
                clause.check(corpus)

    with capturing_stray_reads() as stray, observing():
        run()
    found = [f"{rel} read from disk outside the corpus {n} times"
             for rel, n in sorted(stray.items())]
    found += [f"{rel} read from disk {n} times" for rel, n in corpus.reads.items() if n > 1]
    found += [f"{rel} split into lines {n} times"
              for rel, n in sorted(corpus.line_splits.items()) if n > 1]
    found += [f"{rel} parsed by {parse} {n} times"
              for (rel, parse), n in corpus.parses.items() if n > 1]
    found += [f"{label} handed to {name} {n} times outside one cached parse"
              for (label, name), n in sorted(corpus.handed.items()) if n > 1]
    if not corpus.parses:
        found.append("no clause parsed a document through Corpus.parsed")
    return found


def append(extra: str) -> Callable[[str], str]:
    """A drift that adds `extra` at the end of a document."""
    return lambda text: text + extra


def replace(old: str, new: str) -> Callable[[str], str]:
    """A drift that rewrites the one wording a clause pins."""
    def edit(text: str) -> str:
        assert old in text, f"planted drift: {old!r} is no longer in the document"
        return text.replace(old, new, 1)
    return edit


def drop_lines(prefix: str) -> Callable[[str], str]:
    """A drift that removes every line starting with `prefix`."""
    return lambda text: "\n".join(
        line for line in text.splitlines() if not line.startswith(prefix)) + "\n"


def after_heading(heading: str, extra: str) -> Callable[[str], str]:
    """A drift that adds a paragraph right under a heading line."""
    def edit(text: str) -> str:
        lines = text.splitlines()
        at = next(i for i, line in enumerate(lines) if line.startswith(heading))
        lines[at + 1:at + 1] = ["", extra, ""]
        return "\n".join(lines) + "\n"
    return edit


def within(heading: str, edit: Callable[[str], str]) -> Callable[[str], str]:
    """A drift confined to the section opened by `heading`."""
    def go(text: str) -> str:
        lines = text.splitlines()
        start = next(i for i, line in enumerate(lines) if line.startswith(heading))
        level = _heading_level(heading)
        end = next((i for i in range(start + 1, len(lines))
                    if re.match(rf"#{{1,{level}}} ", lines[i])), len(lines))
        body = edit("\n".join(lines[start:end]))
        return "\n".join([*lines[:start], *body.splitlines(), *lines[end:]]) + "\n"
    return go


@dataclass(frozen=True)
class Clause:
    """One checked statement: its id, its documents, the check and a drift."""

    id: str
    docs: tuple[str, ...]
    check: Callable[[Corpus], list[str]]
    drift: Callable[[Corpus], Corpus] | None = None


def _message(clause: Clause, problems: list[str]) -> str:
    return (f"conformance clause [{clause.id}] ({', '.join(clause.docs)}): "
            + "; ".join(problems))


def assert_clause(clause: Clause, corpus: Corpus) -> None:
    problems = clause.check(corpus)
    assert not problems, _message(clause, problems)


def assert_drift_is_named(clause: Clause, corpus: Corpus) -> None:
    """Planting the clause's drift makes `assert_clause` fail, naming the clause."""
    assert clause.drift is not None, f"clause [{clause.id}] plants no drift"
    drifted = clause.drift(corpus)
    with pytest.raises(AssertionError) as caught:
        assert_clause(clause, drifted)
    assert f"[{clause.id}]" in str(caught.value)


def drift_failures(clauses: list[Clause], corpus: Corpus) -> list[str]:
    """The clauses whose planted drift does NOT fail a test naming them."""
    failed = []
    for clause in clauses:
        try:
            assert_drift_is_named(clause, corpus)
        except (AssertionError, pytest.fail.Exception) as exc:
            failed.append(f"[{clause.id}]: {str(exc).splitlines()[0]}")
    return failed


def ids(clause: Clause) -> str:
    return clause.id
