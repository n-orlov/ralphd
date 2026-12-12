"""The documents the conformance family checks, read once per session.

`tests/component/docs/conformance/` holds the document-against-code checks as named
clauses. A clause is a statement a document makes about the code (or about
another document), a check that returns the ways the statement is false, and --
where the statement can be broken by an edit -- the edit that breaks it. The
session-scoped `corpus` fixture (conformance/conftest.py) is the one `Corpus`
every clause reads: each document is read from disk once, and each parse of it
(its lines, its flattened text, its heading index, a surface's own extraction
such as the command spans of `docs/cli.md`) runs once, through
`Corpus.parsed`, however many clauses ask for it. `Corpus.reads` and
`Corpus.parses` count both, and `repeated_work` is the check that holds every
surface's clauses to it.

A clause's failure message always begins with its id and the documents it
reads, so a drifted document fails a test that names the sentence it broke.
`Corpus.drifted` is how a test plants such a drift without touching the tree:
it returns a corpus that serves an edited copy of one document and shares every
other cached read with its parent.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


T = TypeVar("T")


def _heading_level(heading: str) -> int:
    return len(heading) - len(heading.lstrip("#"))


def _split_lines(text: str) -> list[str]:
    return text.splitlines()


def _flatten(text: str) -> str:
    return " ".join(text.split())


def _heading_index(text: str) -> list[tuple[int, int, str]]:
    """Every line that opens with `#`s and a space: (line index, level, line)."""
    return [(i, _heading_level(line), line)
            for i, line in enumerate(text.splitlines())
            if re.match(r"#+ ", line)]


class Corpus:
    """Documents of one checkout, each read and each parse of it run at most once."""

    def __init__(self, root: Path = REPO_ROOT,
                 overrides: dict[str, str] | None = None) -> None:
        self.root = root
        self._overrides = dict(overrides or {})
        self._text: dict[str, str] = {}
        self._parsed: dict[tuple[str, Callable], object] = {}
        self._sections: dict[tuple[str, str], str] = {}
        self._docs: tuple[str, ...] | None = None
        self.reads: Counter[str] = Counter()
        self.parses: Counter[tuple[str, str]] = Counter()

    def text(self, rel: str) -> str:
        if rel in self._overrides:
            return self._overrides[rel]
        if rel not in self._text:
            self.reads[rel] += 1
            self._text[rel] = (self.root / rel).read_text(encoding="utf-8")
        return self._text[rel]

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
        return self.parsed(rel, _split_lines)

    def flat(self, rel: str) -> str:
        """The document with every run of whitespace collapsed to one space."""
        return self.parsed(rel, _flatten)

    def section(self, rel: str, heading: str) -> str:
        """The section opened by the first heading line starting with `heading`,
        up to the next heading of the same or a shallower level."""
        key = (rel, heading)
        if key not in self._sections:
            assert heading.startswith("#"), f"not a heading: {heading!r}"
            index = self.parsed(rel, _heading_index)
            at = next(n for n, (_i, _lvl, line) in enumerate(index)
                      if line.startswith(heading))
            level = _heading_level(heading)
            start = index[at][0]
            end = next((i for i, lvl, _l in index[at + 1:] if lvl <= level),
                       len(self.lines(rel)))
            self._sections[key] = "\n".join(self.lines(rel)[start:end])
        return self._sections[key]

    def docs(self) -> tuple[str, ...]:
        """README.md, SPEC.md and every docs/*.md, by repo-relative path."""
        if self._docs is None:
            extra = sorted(p.relative_to(self.root).as_posix()
                           for p in (self.root / "docs").glob("*.md"))
            self._docs = ("README.md", "SPEC.md", *extra)
        return self._docs

    def drifted(self, rel: str, edit: Callable[[str], str]) -> Corpus:
        """A corpus serving `edit(text)` for `rel`; the edit must change it.
        Every read and parse of the other documents is shared with this one."""
        before = self.text(rel)
        after = edit(before)
        assert after != before, f"the planted drift left {rel} unchanged"
        child = Corpus(self.root, {**self._overrides, rel: after})
        child._text = {k: v for k, v in self._text.items() if k != rel}
        child._parsed = {k: v for k, v in self._parsed.items() if k[0] != rel}
        child._sections = {k: v for k, v in self._sections.items() if k[0] != rel}
        child._docs = self._docs
        return child


def repeated_work(clauses: Iterable[Clause], root: Path = REPO_ROOT) -> list[str]:
    """Run every clause's check twice on one fresh corpus and name each document
    read from disk, or parsed by the same parse, more than once. An empty
    result with nothing parsed at all is reported too: the clauses must go
    through `Corpus.parsed` for the count to mean anything."""
    corpus = Corpus(root)
    clauses = list(clauses)
    for _ in range(2):
        for clause in clauses:
            clause.check(corpus)
    found = [f"{rel} read from disk {n} times" for rel, n in corpus.reads.items() if n > 1]
    found += [f"{rel} parsed by {parse} {n} times"
              for (rel, parse), n in corpus.parses.items() if n > 1]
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
