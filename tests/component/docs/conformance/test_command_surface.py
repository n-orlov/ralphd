"""Conformance: the command line as the documents state it is the parser's own.

`docs/cli.md`, the tutorial, the README and the agent skill are read as a
promise about `ralphctl`: every `--flag`, every `ralphctl <verb> <action>`
invocation and every option-table row must exist in the real argparse tree
(`cli.main.build_parser`, walked through every sub-subparser). SPEC.md's section
10 tables (10.1 commands and their actions, 10.2 `start` flags, 10.6 sort keys,
11.2 run-list columns, the preamble's module list) and 6.2's `--model-for` row
are derived from the same parser, so a command, flag, action or key added to
one side only fails here.

Each statement is a `Clause` (tests/doc_corpus.py): one parametrised test checks
every clause against the real documents, one plants each clause's drift in an
edited copy of its document and requires the failure to name the clause. A
document's command spans and flag claims are one parse (`_command_doc`), cached
on the session corpus and built from the document's one list of lines, so every
clause reading `docs/cli.md` shares both. The
checkers' own contract (a fake flag is reported, another program's flag is not
read as ralphctl's, a denied flag is still checked where it is claimed) is the
table at the bottom.
"""

from __future__ import annotations

import argparse
import difflib
import functools
import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from ralphd.cli.main import RUN_SORT_KEYS, build_parser
from tests.conftest import RALPHCTL
from tests.doc_corpus import (
    REPO_ROOT, Clause, Corpus, append, assert_clause, drift_failures,
    capturing_stray_reads, drop_lines, ids, observing, repeated_work, replace,
    stray_reads,
)

CLI_DOC = "docs/cli.md"
SPEC = "SPEC.md"
APP_JS = REPO_ROOT / "src" / "ralphd" / "cli" / "web" / "app.js"

# `logsf <id>` is a documented pure alias for `logs <id> -f`, rewritten by
# _preprocess_logs_argv() before argparse ever sees it (src/ralphd/cli/main.py)
# -- it deliberately never appears in argparse's own subcommand choices list.
ALIAS_VERBS = {"logsf"}

REQUIRED_STEPS_IN_ORDER = [
    "install", "doctor", "profile", "start", "watch", "steer",
    "resum",  # "resume" / "Resume"
    "hub",  # web hub / ui
]

# Programs other than ralphctl whose flags legitimately appear in the docs.
# A code span / command line naming one of these (and not `ralphctl`) is
# somebody else's flag vocabulary -- `docker run --rm --label`, `pi --mode
# json`, `pipx install --force` -- and is not ours to validate.
FOREIGN_PROGRAMS = (
    "docker", "podman", "pi", "pipx", "uvx", "uv", "pip", "python", "python3",
    "pytest", "git", "curl", "xargs", "tar", "ssh", "sudo", "systemctl",
    "tailscale", "ralphd-engine", "tools/refresh_bedrock_rates.py",
)
FLAG_RE = re.compile(r"--[A-Za-z][A-Za-z0-9-]*")
# Flags of other programs that the docs also mention *bare*, with no command
# around them to give them away. Only flags ralphctl itself does not and should
# not have belong here.
FOREIGN_FLAGS = {
    "--label", "--rm", "--user", "--filter", "--entrypoint", "--volumes",
    "--mode", "--no-session", "--privileged", "--check", "--cap-add",
}
# Prose that *denies* a flag's existence names it without claiming it ("there
# is no global `--registry`"). Deliberately narrow: only these spellings, and
# only on the flag's own line or the one before it.
NEGATION_MARKERS = (
    "there is no global", "there is no start-time", "is not a flag",
    "never existed", "no longer exists", "there is no `ralphctl",
)
DENIED_TODAY = {"--registry", "--quiet", "--yes", "--prompt-override"}
SECTION_RE = re.compile(r"^### `ralphctl(?: ([a-z][a-z-]*))?")
FENCE_RE = re.compile(r"^ *```")
INVOCATION_RE = re.compile(r"ralphctl +(?:--json +)?([a-z][a-z-]*)((?: +[^`|\n]+)?)")
WORD_RE = re.compile(r"^[a-z][a-z-]*$")
COUNT_WORDS = {5: "five", 6: "six", 7: "seven", 8: "eight", 9: "nine",
               10: "ten", 11: "eleven", 12: "twelve"}


# --------------------------------------------------------------------------
# the parser's own surface (built once per process)
# --------------------------------------------------------------------------

@functools.lru_cache(maxsize=1)
def _parser_flags() -> dict[tuple[str, ...], frozenset[str]]:
    """Every command path in the real parser tree -> its own option strings."""
    tree: dict[tuple[str, ...], frozenset[str]] = {}

    def walk(parser, path: tuple[str, ...]) -> None:
        tree[path] = frozenset(opt for a in parser._actions
                               for opt in a.option_strings)
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                for name, sub in action.choices.items():
                    walk(sub, path + (name,))

    walk(build_parser(), ())
    return tree


def _flags_under(path: tuple[str, ...]) -> set[str]:
    """A command's own flags plus its subcommands' plus the global ones."""
    tree = _parser_flags()
    flags = set(tree.get((), ()))
    for known, opts in tree.items():
        if known[:len(path)] == path:
            flags |= opts
    return flags


@functools.lru_cache(maxsize=1)
def _subcommands() -> dict[str, frozenset[str] | None]:
    """{verb: its action choices, or None when it takes no action}."""
    sub = build_parser()._subparsers._group_actions[0]
    surface: dict[str, frozenset[str] | None] = {}
    for verb, command in sub.choices.items():
        inner = [a for a in command._actions
                 if isinstance(a, argparse._SubParsersAction)]
        surface[verb] = frozenset(inner[0].choices) if inner else None
    return surface


def _start_flags() -> set[str]:
    return set(_parser_flags()[("start",)]) - {"-h", "--help"}


# --------------------------------------------------------------------------
# code spans, flag claims and invocation claims
# --------------------------------------------------------------------------

def _is_foreign(command_text: str) -> bool:
    """True for a command line/span that belongs to another program."""
    if "ralphctl" in command_text:
        return False
    words = re.findall(r"[A-Za-z0-9_./-]+", command_text)
    return any(w in FOREIGN_PROGRAMS for w in words)


def _code_spans(lines: list[str]) -> list[tuple[str, int, str | None]]:
    """Every code span in a doc (given as its lines), as (span text, line number, section verb).

    Only code spans count as commands: flags and invocations always appear in
    backticks or in a fenced block in these docs, and prose would otherwise be
    read as one. A fenced block is read line by line so a `docker`/`pi` example
    can be told apart from a `ralphctl` one (a wrapped continuation line
    inherits the program of the line that started the command); an inline span
    is read whole, because the docs wrap long commands across source lines.
    """
    spans: list[tuple[str, int, str | None]] = []
    verbs: dict[int, str | None] = {}
    verb: str | None = None
    prose: list[str] = []          # lines outside fenced blocks, fences blanked
    in_fence = False
    fence_program = ""
    for lineno, line in enumerate(lines, start=1):
        if m := SECTION_RE.match(line):
            verb = m.group(1)
        verbs[lineno] = verb
        if FENCE_RE.match(line):
            in_fence = not in_fence
            fence_program = ""
            prose.append("")
            continue
        if in_fence:
            prose.append("")
            stripped = line.strip().lstrip("$").strip()
            head = stripped.split(" ", 1)[0] if stripped else ""
            if head and not head.startswith("-"):
                fence_program = stripped
            command = fence_program if head.startswith("-") else stripped
            if command and not _is_foreign(command):
                spans.append((line.strip(), lineno, verb))
            continue
        prose.append(line)

    body = "\n".join(prose)
    offset = 0
    for i, chunk in enumerate(body.split("`")):
        if i % 2 == 1:
            lineno = body.count("\n", 0, offset) + 1
            span = re.sub(r"\s+", " ", chunk).strip()
            if span and not _is_foreign(span):
                spans.append((span, lineno, verbs.get(lineno)))
        offset += len(chunk) + 1
    return spans


@dataclass(frozen=True)
class CommandDoc:
    """One document's command surface: its code spans, the (flag,
    section-verb, is_option_table_row, line-no) claims they make, and the
    numbers of the span lines that prose denies (a negation marker on that
    line or the one before). Checkers read this record, never the lines."""

    spans: list[tuple[str, int, str | None]]
    claims: list[tuple[str, str | None, bool, int]]
    denied: frozenset[int]


def _command_doc(lines: list[str]) -> CommandDoc:
    """The one parse of a document (its lines) every command-surface clause reads."""
    spans = _code_spans(lines)
    claims: list[tuple[str, str | None, bool, int]] = []
    for span, lineno, verb in spans:
        row = re.match(r"^\| *`(--[A-Za-z][A-Za-z0-9-]*)", lines[lineno - 1])
        for flag in FLAG_RE.findall(span):
            claims.append((flag, verb, bool(row) and flag == row.group(1),
                           lineno))
    denied = frozenset(n for n in {lineno for _s, lineno, _v in spans}
                       if _negated(" ".join(lines[max(0, n - 2):n])))
    return CommandDoc(spans, claims, denied)


def _negated(window: str) -> bool:
    """Whether a window of prose (a span's line and the one before) carries
    a negation marker."""
    low = window.lower()
    return any(m in low for m in NEGATION_MARKERS)


def _flag_problems(doc: CommandDoc) -> list[str]:
    """Documented flags that no command in the real parser tree accepts."""
    everything = _flags_under(())
    problems = []
    for flag, verb, _row, lineno in doc.claims:
        if flag in FOREIGN_FLAGS or lineno in doc.denied:
            continue
        if flag not in everything:
            problems.append(f"line {lineno}: {flag} (documented under "
                            f"{'ralphctl ' + verb if verb else 'global flags'})")
    return problems


def _flag_attribution_problems(doc: CommandDoc) -> list[str]:
    """Option-table rows claiming a flag the section's own command rejects."""
    problems = []
    for flag, verb, row, lineno in doc.claims:
        if not row or verb is None:
            continue
        if flag not in _flags_under((verb,)):
            problems.append(f"line {lineno}: `ralphctl {verb}` has no {flag}")
    return problems


def _command_problems(doc: CommandDoc) -> list[str]:
    """Documented `ralphctl <verb> <action>` invocations nothing implements."""
    tree = _parser_flags()
    verbs = {path[0] for path in tree if len(path) == 1} | ALIAS_VERBS
    problems = []
    for span, lineno, _verb in doc.spans:
        if lineno in doc.denied:
            continue
        for verb, rest in INVOCATION_RE.findall(span):
            if verb not in verbs:
                problems.append(f"line {lineno}: ralphctl {verb}")
                continue
            actions = {path[1] for path in tree
                       if len(path) == 2 and path[0] == verb}
            if not actions:
                continue
            words = [w for w in rest.split() if WORD_RE.match(w)]
            # `ralphctl llm` on its own is a heading, not an invocation; a word
            # list naming none of the real actions is a claim about an action
            # that does not exist (`llm set`).
            if words and not (actions & set(words)):
                problems.append(f"line {lineno}: ralphctl {verb} {' '.join(words)}")
    return problems


# --------------------------------------------------------------------------
# SPEC.md section 10: the tables
# --------------------------------------------------------------------------

def _table_rows(section: str) -> list[list[str]]:
    """Markdown table rows as cell lists, header and separator dropped."""
    rows = []
    for line in section.splitlines():
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if not cells or set(cells[0]) <= set("-: "):
            continue
        rows.append(cells)
    return rows


def _rows(corpus: Corpus, heading: str) -> list[list[str]]:
    """The table rows of one SPEC.md section: one parse per section."""
    return corpus.parsed_section(SPEC, heading, _table_rows)


def _table_verbs(rows: list[list[str]]) -> dict[str, str]:
    """{verb: the whole row text} for section 10.1's command table."""
    found = {}
    for cells in rows:
        m = re.match(r"`([a-z][a-z-]*)", cells[0])
        if m:
            found[m.group(1)] = " ".join(cells)
    return found


def _command_table_problems(rows: list[list[str]]) -> list[str]:
    surface = _subcommands()
    documented = _table_verbs(rows)
    problems = [f"command table has no row for `{verb}`"
                for verb in sorted(set(surface) - set(documented))]
    problems += [f"command table names `{verb}`, which argparse rejects"
                 for verb in sorted(set(documented) - set(surface) - ALIAS_VERBS)]
    return problems


def _action_problems(rows: list[list[str]]) -> list[str]:
    """Each action-taking row claims exactly its subparser's own choices. The
    vocabulary is every action word of *some* command, which is what makes `set`
    in the `llm` row catchable: a real word, of `prompts` and `config`, not of
    `llm`."""
    surface = _subcommands()
    vocabulary: set[str] = set()
    for actions in surface.values():
        vocabulary |= actions or set()
    problems = []
    for verb, row in _table_verbs(rows).items():
        actions = surface.get(verb)
        if not actions:
            continue
        claimed = {word for span in re.findall(r"`([^`]*)`", row)
                   for word in re.findall(r"[a-z]+", span)}
        claimed &= vocabulary
        if claimed != actions:
            problems.append(f"`{verb}` row claims actions {sorted(claimed)}, "
                            f"parser accepts {sorted(actions)}")
    return problems


def _documented_start_flags(rows: list[list[str]]) -> set[str]:
    flags = set()
    for cells in rows:
        flags.update(re.findall(r"`(--[a-z][a-z-]*)", cells[0]))
    return flags


def _start_flag_problems(rows: list[list[str]]) -> list[str]:
    real, documented = _start_flags(), _documented_start_flags(rows)
    problems = [f"start flag {flag} is in no table row"
                for flag in sorted(real - documented)]
    problems += [f"table documents {flag}, which `start` does not accept"
                 for flag in sorted(documented - real)]
    return problems


@functools.lru_cache(maxsize=1)
def _hub_column_keys() -> frozenset[str]:
    block = re.search(r"const RUN_COLUMNS = \[(.*?)\n\];",
                      APP_JS.read_text(), re.DOTALL)
    assert block, "app.js no longer defines RUN_COLUMNS"
    return frozenset(re.findall(r'key:\s*"([A-Za-z]+)"', block.group(1)))


def _documented_sort_keys(text: str) -> set[str]:
    flat = re.sub(r"\s+", "", text)
    m = re.search(r"--sort\{([A-Za-z,]+)\}", flat)
    return set(m.group(1).split(",")) if m else set()


def _count_word_problems(text: str, expected: int) -> list[str]:
    """Every spelled count in `text` must be the real key count."""
    want = COUNT_WORDS[expected]
    problems = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for word in re.findall(r"\b([a-z]+)\b", line):
            if word in COUNT_WORDS.values() and word != want:
                problems.append(f"line {lineno}: spelled count {word!r}, "
                                f"there are {expected} ({want})")
    return problems


@dataclass(frozen=True)
class SortSection:
    """SPEC 10.6 as the sort-key clause reads it: the `--sort {...}` key set
    and the lines that talk about sorting or columns."""

    keys: frozenset[str]
    sort_lines: str


def _sort_section(section: str) -> SortSection:
    return SortSection(
        frozenset(_documented_sort_keys(section)),
        "\n".join(line for line in section.splitlines()
                  if "sort" in line or "column" in line))


def _sort_key_problems(corpus: Corpus) -> list[str]:
    keys = set(RUN_SORT_KEYS)
    problems = []
    if keys != _hub_column_keys():
        problems.append("CLI and hub sort dialects diverged")
    section = corpus.parsed_section(SPEC, "### 10.6", _sort_section)
    if section.keys != keys:
        problems.append(f"10.6 documents {sorted(section.keys)}, "
                        f"RUN_SORT_KEYS has {sorted(keys)}")
    problems += _count_word_problems(section.sort_lines, len(keys))
    return problems


def _intro(section: str) -> str:
    """A section's first eight lines."""
    return "\n".join(section.splitlines()[:8])


def _run_list_column_problems(corpus: Corpus) -> list[str]:
    intro = corpus.parsed_section(SPEC, "### 11.2", _intro)
    problems = _count_word_problems(intro, len(RUN_SORT_KEYS))
    if "`TASKS`" not in intro:
        problems.append("the run-list column list has no TASKS column")
    return problems


def _preamble_modules(section: str) -> frozenset[str]:
    """The module file names section 10's preamble (before 10.1) names."""
    preamble = section.split("### 10.1")[0]
    named = set(re.findall(r"`([a-z_]+\.py)`", preamble))
    named |= {Path(p).name
              for p in re.findall(r"`(src/[A-Za-z0-9_/]+\.py)`", preamble)}
    return frozenset(named)


def _module_problems(corpus: Corpus) -> list[str]:
    modules = {p.name for p in (REPO_ROOT / "src" / "ralphd" / "cli").glob("*.py")
               if p.name != "__init__.py"}
    named = corpus.parsed_section(SPEC, "## 10. ralphctl", _preamble_modules)
    problems = [f"section 10 names no module {m}" for m in sorted(modules - named)]
    problems += [f"section 10 names {m}, which the cli package does not hold"
                 for m in sorted(named - modules)]
    return problems


def _model_overrides_problems(corpus: Corpus) -> list[str]:
    row = next((" | ".join(r) for r in _rows(corpus, "### 6.2")
                if r and r[0] == "`model_overrides` / `models`"), None)
    if row is None:
        return ["6.2 no longer has a model_overrides/models row"]
    problems = []
    if "--model-for" not in row:
        problems.append("the row does not name the `start` flag --model-for")
    if "--model-for" not in _start_flags():
        problems.append("start dropped --model-for")
    if "no `start` flag sets it" in row or "job.yaml`-only" in row:
        problems.append("the row still calls the key job.yaml-only")
    return problems


# --------------------------------------------------------------------------
# the tutorial
# --------------------------------------------------------------------------

TUTORIAL = "docs/tutorial.md"


@dataclass(frozen=True)
class Tutorial:
    """The tutorial as its clauses read it: its `##` headers, the verbs it
    runs `ralphctl` with, and its text in lower case."""

    headers: tuple[str, ...]
    verbs: frozenset[str]
    low: str


def _tutorial(text: str) -> Tutorial:
    return Tutorial(tuple(re.findall(r"^## .*$", text, re.MULTILINE)),
                    frozenset(re.findall(r"ralphctl\s+([a-z][a-z_-]*)", text)),
                    text.lower())


def _tutorial_problems(corpus: Corpus) -> list[str]:
    tutorial = corpus.parsed(TUTORIAL, _tutorial)
    problems = []
    headers = list(tutorial.headers)
    lowered = [h.lower() for h in headers]
    positions = []
    for step in REQUIRED_STEPS_IN_ORDER:
        idx = next((i for i, h in enumerate(lowered) if step in h), None)
        if idx is None:
            problems.append(f"no step covering {step!r} among {headers}")
        else:
            positions.append(idx)
    if positions != sorted(positions):
        problems.append(f"steps out of order: expected {REQUIRED_STEPS_IN_ORDER} "
                        f"in that relative order among {headers}")
    low = tutorial.low
    if not ("skill" in low and "cred" in low):
        problems.append("it must cover starting a job with skills and credentials")
    if "artifact" not in low:
        problems.append("it must cover collecting artifacts")
    return problems


def _tutorial_verb_problems(corpus: Corpus) -> list[str]:
    known = set(_subcommands()) | ALIAS_VERBS
    referenced = set(corpus.parsed(TUTORIAL, _tutorial).verbs)
    problems = [f"it names `ralphctl {v}`, which --help does not list"
                for v in sorted(referenced - known)]
    if len(referenced & known) < 8:   # a walkthrough names a substantial subset
        problems.append("it names fewer than eight real verbs")
    return problems


# --------------------------------------------------------------------------
# substantive: the extractors above must be reading something
# --------------------------------------------------------------------------

def _substantive_problems(corpus: Corpus) -> list[str]:
    claims = corpus.parsed_lines(CLI_DOC, _command_doc).claims
    flags = {flag for flag, *_ in claims}
    rows = {(flag, verb) for flag, verb, row, _l in claims if row}
    verbs = {verb for _f, verb, _r, _l in claims if verb}
    problems = []
    if len(flags) < 50:
        problems.append(f"docs/cli.md yields {len(flags)} flag claims, expected 50+")
    if len(rows) < 40:
        problems.append(f"docs/cli.md yields {len(rows)} option rows, expected 40+")
    if len(verbs) < 15:
        problems.append(f"docs/cli.md yields {len(verbs)} command sections, expected 15+")
    surface = _subcommands()
    if len(surface) < 25:
        problems.append(f"the parser has {len(surface)} subcommands, expected 25+")
    if len(_table_verbs(_rows(corpus, "### 10.1"))) != len(surface):
        problems.append("10.1's verb table does not read as one row per subcommand")
    if not (surface["llm"] and surface["skills"]):
        problems.append("the parser's llm/skills actions were not read")
    table = _documented_start_flags(_rows(corpus, "### 10.2"))
    if len(table) < 30 or not {"--prd", "--no-detach"} <= table:
        problems.append(f"10.2 yields {len(table)} start flags, expected 30+")
    if "tasks" not in RUN_SORT_KEYS or len(RUN_SORT_KEYS) != 9:
        problems.append(f"RUN_SORT_KEYS reads as {sorted(RUN_SORT_KEYS)}")
    return problems


# --------------------------------------------------------------------------
# the clauses
# --------------------------------------------------------------------------

_FAKE_FLAG_ROW = ("\n\n### `ralphctl start`\n\n"
                  "| `--no-such-flag <x>` | — | invented |\n")
_WRONG_COMMAND_ROW = ("\n\n### `ralphctl start`\n\n"
                      "| `--tail <n>` | — a real flag, of another command |\n")
_FAKE_INVOCATION = "\n```bash\nralphctl llm set <run> --profile p\n```\n"

FLAG_DOCS = (CLI_DOC, "README.md", "docs/tutorial.md", "skills/ralphd/SKILL.md")
INVOCATION_DOCS = (CLI_DOC, "docs/api.md", "docs/llm-profiles.md",
                   "docs/tutorial.md", "README.md")


def _on(rel: str, edit):
    return lambda corpus: corpus.drifted(rel, edit)


def _negation_problems(corpus: Corpus) -> list[str]:
    doc = corpus.parsed_lines(CLI_DOC, _command_doc)
    denied = {flag for flag, _v, _r, n in doc.claims if n in doc.denied}
    return [f"{flag} is denied in prose but is not one of {sorted(DENIED_TODAY)}"
            for flag in sorted(denied - DENIED_TODAY)]


CLAUSES: list[Clause] = [
    Clause("tutorial.steps-in-order", ("docs/tutorial.md",), _tutorial_problems,
           _on("docs/tutorial.md",
               lambda t: re.sub(r"^## .*doctor.*$", "## Something else", t,
                                count=1, flags=re.M | re.I))),
    Clause("tutorial.verbs-exist-in-help", ("docs/tutorial.md",),
           _tutorial_verb_problems,
           _on("docs/tutorial.md", append("\n`ralphctl nosuchverb <run-id>`\n"))),
    *(Clause(f"cli.flags-exist[{rel}]", (rel,),
             lambda c, rel=rel: _flag_problems(c.parsed_lines(rel, _command_doc)),
             _on(rel, append(_FAKE_FLAG_ROW)))
      for rel in FLAG_DOCS),
    *(Clause(f"cli.invocations-exist[{rel}]", (rel,),
             lambda c, rel=rel: _command_problems(c.parsed_lines(rel, _command_doc)),
             _on(rel, append(_FAKE_INVOCATION)))
      for rel in INVOCATION_DOCS),
    Clause("cli.option-rows-name-their-own-command", (CLI_DOC,),
           lambda c: _flag_attribution_problems(c.parsed_lines(CLI_DOC, _command_doc)),
           _on(CLI_DOC, append(_WRONG_COMMAND_ROW))),
    Clause("cli.negation-hatch-stays-narrow", (CLI_DOC,), _negation_problems,
           _on(CLI_DOC, append("\nThere is no global `--no-such-flag`.\n"))),
    Clause("spec-10.1.command-table-is-the-parser", (SPEC,),
           lambda c: _command_table_problems(_rows(c, "### 10.1")),
           _on(SPEC, drop_lines("| `iteration"))),
    Clause("spec-10.1.action-lists-are-the-parsers-choices", (SPEC,),
           lambda c: _action_problems(_rows(c, "### 10.1")),
           _on(SPEC, replace(
               "| `llm …` | `profiles`/`show`/`test` LLM profiles on the host |",
               "| `llm …` | `profiles`/`show`/`test` LLM profiles, `set` to "
               "rotate a live job |"))),
    Clause("spec-10.2.start-flag-table-is-the-parsers", (SPEC,),
           lambda c: _start_flag_problems(_rows(c, "### 10.2")),
           _on(SPEC, drop_lines("| `--price-strategy"))),
    Clause("spec-10.6.sort-keys-are-the-cli-and-hub-set", (SPEC,),
           _sort_key_problems,
           _on(SPEC, replace("Those nine keys are exactly the hub's nine",
                             "Those seven keys are exactly the hub's seven"))),
    Clause("spec-11.2.run-list-columns-are-the-sort-keys", (SPEC,),
           _run_list_column_problems,
           _on(SPEC, replace("Its nine columns", "Its seven columns"))),
    Clause("spec-10.preamble-names-the-cli-modules", (SPEC,), _module_problems,
           _on(SPEC, replace("### 10.1 Command surface",
                             "It is `no_such_module.py` alone.\n\n"
                             "### 10.1 Command surface"))),
    Clause("spec-6.2.model-overrides-row-names-model-for", (SPEC,),
           _model_overrides_problems,
           _on(SPEC, lambda t: re.sub(
               r"^(\| `model_overrides` / `models`.*)$",
               lambda m: m.group(1).replace("--model-for", "--model-x"),
               t, count=1, flags=re.M))),
    Clause("cli.extractors-are-substantive", (CLI_DOC, SPEC), _substantive_problems),
]


@pytest.mark.parametrize("clause", CLAUSES, ids=ids)
def test_the_documents_state_what_the_parser_accepts(clause, corpus):
    assert_clause(clause, corpus)


def test_a_drifted_document_fails_naming_the_clause(corpus):
    """Each clause's planted drift, served from an edited copy of its document,
    fails `assert_clause` with a message that names the clause."""
    assert not drift_failures([c for c in CLAUSES if c.drift], corpus)


def _table_verb_count(section: str) -> int:
    return len(_table_verbs(_table_rows(section)))


# What the parse-once guard must catch: a section's table re-split by a check
# outside the cache, and one helper run on the same section by two cached parses.
_REPARSES = [
    Clause("planted.rows-read-outside-the-cache", (SPEC,),
           lambda c: _command_table_problems(_table_rows(c.section(SPEC, "### 10.1")))),
    Clause("planted.two-parses-split-one-table", (SPEC,),
           lambda c: [] if c.parsed_section(SPEC, "### 10.1", _table_rows)
           and c.parsed_section(SPEC, "### 10.1", _table_verb_count) else ["x"]),
]


def _split_again(text: str) -> list[str]:
    return text.splitlines()


def _heading_lines(lines: list[str]) -> list[str]:
    return [line for line in lines if line.startswith("#")]


def _fence_lines(lines: list[str]) -> list[str]:
    return [line for line in lines if line.startswith("```")]


def _table_once(c: Corpus) -> None:
    _table_rows(c.section(SPEC, "### 10.1"))


def _split_section_once(c: Corpus) -> None:
    c.section(SPEC, "### 10.1").splitlines()


def _find_in_text_once(c: Corpus) -> None:
    re.findall(r"start", c.text(SPEC))


def _cleanup_scan_once(c: Corpus) -> None:
    _run_label_only_cleanups(c.lines("README.md"))


def _headings_once(c: Corpus) -> None:
    _heading_lines(c.lines(SPEC))


def _fences_by_keyword_once(c: Corpus) -> None:
    _fence_lines(lines=c.lines(CLI_DOC))


def _count_in_lines_once(c: Corpus) -> None:
    c.lines(SPEC).count("")


def _split_document_once(c: Corpus) -> None:
    _split_again(c.text(SPEC))


def _compare_heading_counts(reference: list[str], candidate: list[str]) -> int:
    return (sum(line.startswith("#") for line in reference)
            - sum(line.startswith("#") for line in candidate))


def _heading_totals(*documents: list[str]) -> list[int]:
    return [sum(line.startswith("#") for line in lines) for lines in documents]


def _headings_by_name(**documents: list[str]) -> dict[str, int]:
    return {name: sum(line.startswith("#") for line in lines)
            for name, lines in documents.items()}


def _cli_against_readme(c: Corpus) -> None:
    _compare_heading_counts(c.lines("README.md"), c.lines(CLI_DOC))


def _cli_against_spec(c: Corpus) -> None:
    _compare_heading_counts(c.lines(SPEC), c.lines(CLI_DOC))


def _cli_by_keyword_against_readme(c: Corpus) -> None:
    _compare_heading_counts(reference=c.lines("README.md"), candidate=c.lines(CLI_DOC))


def _cli_by_keyword_against_spec(c: Corpus) -> None:
    _compare_heading_counts(candidate=c.lines(CLI_DOC), reference=c.lines(SPEC))


def _spec_totalled_after_readme(c: Corpus) -> None:
    _heading_totals(c.lines("README.md"), c.lines(SPEC))


def _spec_totalled_after_cli(c: Corpus) -> None:
    _heading_totals(c.lines(CLI_DOC), c.lines(SPEC))


def _cli_named_with_readme(c: Corpus) -> None:
    _headings_by_name(readme=c.lines("README.md"), cli=c.lines(CLI_DOC))


def _cli_named_with_spec(c: Corpus) -> None:
    _headings_by_name(spec=c.lines(SPEC), cli=c.lines(CLI_DOC))


def _cli_matched_against_readme(c: Corpus) -> None:
    difflib.SequenceMatcher(None, c.lines("README.md"), c.lines(CLI_DOC))


def _cli_matched_against_spec(c: Corpus) -> None:
    difflib.SequenceMatcher(None, c.lines(SPEC), c.lines(CLI_DOC))


# Repeats made BEFORE the guard is called, outside any clause: each pair of
# calls runs in two separate `observing()` blocks, and what the guard reports
# of it (a single call is run twice). The shared line list of a document
# (`Corpus.lines`) is watched like a text, so an extractor handed it twice is
# a repeat -- by position or keyword, inside `*args` or `**kwargs`, and
# whichever argument it is: two calls that share only their second list
# still hand that list twice.
_BEFORE_THE_GUARD = [
    ((_table_once,), "SPEC.md ### 10.1 handed to _table_rows 2 times"),
    ((_split_section_once,), "SPEC.md ### 10.1 handed to str.splitlines 2 times"),
    ((_find_in_text_once,), "SPEC.md handed to findall 2 times"),
    ((_split_document_once,), "SPEC.md handed to _split_again 2 times"),
    ((_cleanup_scan_once,),
     "README.md lines handed to _run_label_only_cleanups 2 times"),
    ((_headings_once,), "SPEC.md lines handed to _heading_lines 2 times"),
    ((_fences_by_keyword_once,), "docs/cli.md lines handed to _fence_lines 2 times"),
    ((_count_in_lines_once,), "SPEC.md lines handed to list.count 2 times"),
    ((_cli_against_readme, _cli_against_spec),
     "docs/cli.md lines handed to _compare_heading_counts 2 times"),
    ((_cli_by_keyword_against_readme, _cli_by_keyword_against_spec),
     "docs/cli.md lines handed to _compare_heading_counts 2 times"),
    ((_spec_totalled_after_readme, _spec_totalled_after_cli),
     "SPEC.md lines handed to _heading_totals 2 times"),
    ((_cli_named_with_readme, _cli_named_with_spec),
     "docs/cli.md lines handed to _headings_by_name 2 times"),
    ((_cli_matched_against_readme, _cli_matched_against_spec),
     "docs/cli.md lines handed to SequenceMatcher.__init__ 2 times"),
]
_PLANTED_SPEC = "### 10.1 Commands\n\n| `start` | starts |\n"


def test_each_document_is_read_and_parsed_once(corpus):
    """Every clause of this surface -- and the cleanup clauses below -- run
    twice on the session corpus: each document is read from disk once, and no
    document or section reaches a parse (its command spans, 10.1's and 10.2's
    table rows, the tutorial's headers) more than once, however many clauses
    read it. The guard itself is held to the reparse it exists to catch, each
    whole document is split into lines once, and an extractor handed that
    shared line list twice -- even by two calls made before the guard runs --
    is reported."""
    assert not repeated_work([*CLAUSES, *CLEANUP_CLAUSES], corpus)
    planted_spec = Corpus(overrides={SPEC: _PLANTED_SPEC})
    for planted in _REPARSES:
        found = repeated_work([planted], planted_spec)
        assert any(f.startswith("SPEC.md ### 10.1 handed to _table_rows")
                   for f in found), (planted.id, found)

    # one line list for every extractor of a document: SPEC.md and
    # docs/cli.md are each split once, whichever clauses read them
    fresh = Corpus()
    with observing():
        for clause in [*CLAUSES, *CLEANUP_CLAUSES]:
            clause.check(fresh)
        fresh.section(SPEC, "### 10.1")
        fresh.parsed_lines(SPEC, _fence_lines)
        fresh.parsed_lines(CLI_DOC, _fence_lines)
    assert fresh.line_splits[SPEC] == 1 and fresh.line_splits[CLI_DOC] == 1
    assert not {rel: n for rel, n in fresh.line_splits.items() if n != 1}
    shared = Corpus(overrides={SPEC: "# T\n\n## A\n\n```\nx\n```\n"})
    with observing():
        for extract in (_heading_lines, _fence_lines):
            shared.parsed_lines(SPEC, extract)
        shared.section(SPEC, "## A")
    assert shared.line_splits == {SPEC: 1}
    assert not [f for f in repeated_work([], shared) if "split into lines" in f]
    # an extractor handed the text instead splits again, and the guard says so
    split_twice = Corpus(overrides={SPEC: "# T\n\n## A\n"})
    with observing():
        split_twice.lines(SPEC)
        split_twice.parsed(SPEC, _split_again)
    assert "SPEC.md split into lines 2 times" in repeated_work([], split_twice)

    # both calls happen before `repeated_work` is called, outside any clause,
    # each in its own watch: the counts accumulate on the corpus, so the guard
    # still sees the pair; one call alone is no repeat
    for calls, reported in _BEFORE_THE_GUARD:
        first, second = calls * 2 if len(calls) == 1 else calls
        planted = Corpus(overrides={SPEC: _PLANTED_SPEC})
        for call in (first, second):
            with observing():
                call(planted)
        found = repeated_work([], planted)
        assert any(f.startswith(reported) for f in found), (reported, found)
        # the list the two calls do not share is handed once: no repeat
        assert len([f for f in found if "handed" in f]) == 1, (reported, found)
        once = Corpus(overrides={SPEC: _PLANTED_SPEC})
        with observing():
            first(once)
        assert not [f for f in repeated_work([], once) if "handed" in f], first
    # one call handed the same two lists twice hands each of them twice
    both = Corpus(overrides={SPEC: _PLANTED_SPEC})
    for _ in range(2):
        with observing():
            _cli_against_spec(both)
    assert {f for f in repeated_work([], both) if "handed" in f} >= {
        "SPEC.md lines handed to _compare_heading_counts 2 times outside one cached parse",
        "docs/cli.md lines handed to _compare_heading_counts 2 times outside one cached parse"}
    # a direct extraction from the line list on top of the cached parse is
    # the same repeat: the parse's own handoff is counted once, this is twice
    cached = Corpus()
    with observing():
        cached.parsed_lines("README.md", _run_label_only_cleanups)
        _run_label_only_cleanups(cached.lines("README.md"))
    assert any(f.startswith("README.md lines handed to _run_label_only_cleanups 2")
               for f in repeated_work([], cached))
    _a_document_read_outside_the_corpus_is_reported()


def _own_read_text(_c: Corpus) -> list[str]:
    (REPO_ROOT / SPEC).read_text(encoding="utf-8")
    return []


def _own_read_bytes(_c: Corpus) -> list[str]:
    (REPO_ROOT / CLI_DOC).read_bytes()
    return []


def _own_open(_c: Corpus) -> list[str]:
    with (REPO_ROOT / "README.md").open(encoding="utf-8") as handle:
        handle.read()
    return []


def _own_read_of_code(_c: Corpus) -> list[str]:
    (REPO_ROOT / "tests" / "doc_corpus.py").read_text(encoding="utf-8")
    return []


def _a_document_read_outside_the_corpus_is_reported() -> None:
    """A conformance module that reads SPEC.md, README.md or a docs/*.md itself
    (`read_text`, `read_bytes`, `open`) instead of through the session corpus is
    named by the parse-once guard (`test_each_document_is_read_and_parsed_once`, which runs this), the document and the count; a read of code
    is not a document read, and a read the corpus made is not stray."""
    before = stray_reads()
    corpus = Corpus(overrides={SPEC: _PLANTED_SPEC})
    for read, document in ((_own_read_text, SPEC), (_own_read_bytes, CLI_DOC),
                           (_own_open, "README.md")):
        found = repeated_work([Clause("planted.reads-itself", (document,), read)], corpus)
        assert f"{document} read from disk outside the corpus 2 times" in found, (
            read.__name__, found)
    found = repeated_work([Clause("planted.reads-code", (SPEC,), _own_read_of_code)], corpus)
    assert not [f for f in found if "outside the corpus" in f], found
    through_the_corpus = Corpus()
    found = repeated_work(
        [Clause("planted.reads-through-the-corpus", (SPEC,),
                lambda c: [] if c.text(SPEC) else ["x"])], through_the_corpus)
    assert not [f for f in found if "outside the corpus" in f], found
    # a guard's own plant is not left on the session's tally
    assert stray_reads() == before
    with capturing_stray_reads() as seen, observing():
        _own_read_text(corpus)
    assert seen == {SPEC: 1} and stray_reads() == before


# --------------------------------------------------------------------------
# the checkers' own contract, on planted text
# --------------------------------------------------------------------------

_REAL_START = ("### `ralphctl start`\n\n"
               "| Option | Default | Meaning |\n"
               "|--------|---------|---------|\n"
               "| `--prd <file>` | required | the PRD |\n")
_FOREIGN = ("### `ralphctl llm`\n\n"
            "```bash\n"
            "docker run --rm --label ralphd.llm-test=x \\\n"
            "  --entrypoint pi <image> -p --mode json --no-session\n"
            "ralphctl llm test host --no-ping\n"
            "```\n"
            "Prose: `docker rm -f --volumes` and `pipx install --force`.\n")

def _parsing(checker):
    """A `CommandDoc` checker, run on planted text."""
    def run(text: str) -> list[str]:
        return checker(_command_doc(text.splitlines()))
    run.__name__ = checker.__name__
    return run


def _action_problems_in(text: str) -> list[str]:
    return _action_problems(_table_rows(text))


def _denial(text: str) -> list[str]:
    return ["denied"] if _negated(text) else []


_command_problems_in = _parsing(_command_problems)
_flag_problems_in = _parsing(_flag_problems)
_flag_attribution_problems_in = _parsing(_flag_attribution_problems)

CHECKER_CASES = [
    # (checker, text, whether it must report something)
    (_command_problems_in, "rotate with `ralphctl llm set <run> --profile p`", True),
    (_command_problems_in, "inspect with `ralphctl llm show <profile>`", False),
    (_command_problems_in, "`ralphctl llm` manages profiles", False),
    (_command_problems_in, "`ralphctl artifacts brisk-otter-1408 ls`", False),
    (_command_problems_in, "`ralphctl nosuchverb <run-id>`", True),
    (_flag_problems_in, _REAL_START + "| `--no-such-flag <x>` | - | invented |\n", True),
    (_flag_problems_in, _REAL_START + "| `--reflect` | - | real |\n", False),
    # a real flag under the wrong command is the attribution check's business
    (_flag_problems_in, _REAL_START + "| `--tail <n>` | - | real, elsewhere |\n", False),
    (_flag_attribution_problems_in,
     _REAL_START + "| `--tail <n>` | - | real, elsewhere |\n", True),
    # another program's flags are not ralphctl's, but a ralphctl line in the
    # same block still is
    (_flag_problems_in, _FOREIGN, False),
    (_flag_problems_in, _FOREIGN.replace("--no-ping", "--no-such-flag"), True),
    # a denial is per mention: it does not license documenting the flag as real
    (_flag_problems_in, "There is no global `--no-such-flag`.\n\n" + _REAL_START
     + "| `--no-such-flag` | - | invented |\n", True),
    (_flag_problems_in, "There is no global `--no-such-flag`.\n", False),
    (lambda t: _count_word_problems(t, 9),
     "**Those seven keys are exactly the hub's seven sortable columns**", True),
    (lambda t: _count_word_problems(t, 9),
     "**Those nine keys are exactly the hub's nine sortable columns**", False),
    # a denial is the narrow wording only, never a generic sentence about a flag
    (_denial, "with `host` there is no port publishing -- the engine "
              "itself listens on `--port`", False),
    (_denial, "There is no global `--no-such-flag`.", True),
    # an action list naming a real word of *another* command (`set`) is reported
    (_action_problems_in, "| `llm …` | `profiles`/`show`/`test`, `set` to rotate |", True),
]


def test_the_checkers_report_what_they_are_meant_to():
    wrong = [(getattr(checker, "__name__", "count"), text, flagged)
             for checker, text, flagged in CHECKER_CASES
             if bool(checker(text)) is not flagged]
    assert not wrong, wrong
    # the action case above is about a word real elsewhere in the parser
    surface = _subcommands()
    assert "set" not in surface["llm"] and "set" in (surface["prompts"] | surface["config"])
    problems = _action_problems_in(
        "| `llm …` | `profiles`/`show`/`test`, `set` to rotate |")
    assert "llm" in problems[0]

# --------------------------------------------------------------------------
# the sibling-only cleanup rule, in every document that teaches it
#
# The job container carries `ralphd.run=<run-id>` exactly like the siblings the
# agent starts, so a cleanup command filtered on that label alone deletes the
# container the agent is running in (run `deck-phase1` did exactly that: the run
# died mid-verify and the iteration's work and transcript were lost). The prompt
# carries the safe two-filter form; this holds every *documented* duplicate of
# the idiom -- docs, examples and the rendered prompt -- to the same bar.
# `docs/prds/` is not read on purpose: those are frozen historical specs that
# quote the destructive command verbatim as the incident report.
# --------------------------------------------------------------------------

SKILL = "examples/skills/toolchain-sibling/SKILL.md"
RUN_SH = "examples/skills/toolchain-sibling/run.sh"
TEACHING = ("docs/cli.md", "docs/architecture.md", "README.md", SKILL, RUN_SH)
WARNING = ("docs/cli.md", "docs/architecture.md", SKILL)

SIBLING_FILTER = "--filter label=ralphd.role=sibling"
# the example skill and its wrapper write every label with the run's own prefix
PREFIX_EXPRESSION = "${RALPHD_RUN_LABEL_PREFIX:-ralphd}"
# Verbs that make an occurrence of the run label a *query over containers*
# rather than a plain `--label` on something being created.
CLEANUP_VERBS = ("docker rm", "docker ps", "docker stop", "docker kill", "xargs")
# A one-filter example is allowed only where the surrounding prose marks it as
# the thing never to do.
PROHIBITION_MARKERS = (
    "never clean up by the run label alone",
    "never remove containers by",
    "run label only, deliberately",   # host-side ralphctl stop/rm, on purpose
    "filter on the run label alone on purpose",
)


def _run_label_only_cleanups(lines: list[str]) -> list[str]:
    """Lines (of a document, given as its lines) that query containers by
    ralphd.run without the role filter."""
    bad = []
    for i, line in enumerate(lines):
        if "label=ralphd.run" not in line:
            continue
        if not any(v in line for v in CLEANUP_VERBS):
            continue
        # a wrapped command continues on the next line(s); the safe form must
        # carry the role filter *in the same command*, not merely nearby
        if "ralphd.role=sibling" in "\n".join(lines[i:i + 3]).lower():
            continue
        # a one-filter example is allowed where the prose (possibly the heading
        # of a numbered rule a few lines up) marks it as the thing never to do
        window = "\n".join(lines[max(0, i - 4):i + 3]).lower()
        if any(m in window for m in PROHIBITION_MARKERS):
            continue
        bad.append(f"line {i + 1}: {line.strip()}")
    return bad


def _run_label_only_cleanups_under_any_prefix(lines: list[str]) -> list[str]:
    """The same, with the example skill's prefix expression read as the default."""
    return _run_label_only_cleanups(
        [line.replace(PREFIX_EXPRESSION, "ralphd") for line in lines])


def _teaches_the_role_filter(corpus) -> list[str]:
    problems = []
    for rel in TEACHING:
        text = corpus.text(rel)
        run = "ralphd.run" in text or f"{PREFIX_EXPRESSION}.run" in text
        role = ("ralphd.role=sibling" in text
                or f"{PREFIX_EXPRESSION}.role=sibling" in text)
        if run and not role:
            problems.append(f"{rel} labels siblings with the run label but never "
                            "mentions ralphd.role=sibling")
    for rel in WARNING:
        low = corpus.lower(rel)
        if ("ralphd.role=sibling" not in low
                and f"{PREFIX_EXPRESSION.lower()}.role=sibling" not in low):
            problems.append(f"{rel} never shows the role-filtered form")
        if not any(m in low for m in PROHIBITION_MARKERS[:2]):
            problems.append(f"{rel} must warn against the run-label-only cleanup "
                            "form, not just show the safe one")
    return problems


def _no_one_filter_command(corpus) -> list[str]:
    return [f"{rel}: {line}" for rel in TEACHING
            for line in corpus.parsed_lines(rel, _run_label_only_cleanups_under_any_prefix)]


def _example_skill_names_the_runs_prefix(corpus) -> list[str]:
    return [f"{rel} names a label with the default prefix instead of {PREFIX_EXPRESSION}"
            for rel in (SKILL, RUN_SH)
            if any(f"ralphd.{name}" in corpus.text(rel) for name in ("run", "role", "reap"))]


def _wrapper_labels_siblings(corpus) -> list[str]:
    if f"{PREFIX_EXPRESSION}.role=sibling" in corpus.text(RUN_SH):
        return []
    return [f"{RUN_SH} must apply the role label, otherwise the documented "
            "cleanup filter matches nothing"]


CLEANUP_CLAUSES = [
    Clause("cleanup.docs-teach-the-role-filter-and-warn", WARNING,
           _teaches_the_role_filter,
           lambda c: c.drifted("docs/cli.md", lambda t: t.replace(
               "ralphd.role=sibling", "ralphd.role=other"))),
    Clause("cleanup.no-run-label-only-command", TEACHING, _no_one_filter_command,
           lambda c: c.drifted("README.md", append(
               "\n```bash\ndocker rm -f $(docker ps -aq --filter "
               "label=ralphd.run=$ID)\n```\n"))),
    Clause("cleanup.example-wrapper-labels-siblings-with-the-role", (RUN_SH,),
           _wrapper_labels_siblings,
           lambda c: c.drifted(RUN_SH, lambda t: t.replace(".role=sibling", ".role=other"))),
    Clause("cleanup.example-skill-names-the-runs-prefix", (SKILL, RUN_SH),
           _example_skill_names_the_runs_prefix,
           lambda c: c.drifted(SKILL, lambda t: t.replace(PREFIX_EXPRESSION, "ralphd"))),
]


@pytest.mark.parametrize("clause", CLEANUP_CLAUSES, ids=ids)
def test_the_documents_teach_the_sibling_only_cleanup_filter(clause, corpus):
    assert_clause(clause, corpus)


def test_a_drifted_cleanup_document_fails_naming_the_clause(corpus):
    assert not drift_failures(CLEANUP_CLAUSES, corpus)


def test_rendered_prompt_has_no_run_label_only_cleanup_command(monkeypatch):
    """The prompt is the fourth copy of the idiom -- hold it to the same bar."""
    from ralphd.engine.loop import LoopSupervisor

    for k, v in {"RALPHD_HOST_WORKSPACE": "/host/ws",
                 "RALPHD_HOST_RUN_DIR": "/host/run",
                 "RALPHD_RUN_ID": "doc-check",
                 "RALPHD_SELF_CONTAINER_ID": "ralphd-doc-check"}.items():
        monkeypatch.setenv(k, v)
    note = LoopSupervisor._docker_siblings_note()
    assert SIBLING_FILTER in note
    assert not _run_label_only_cleanups(note.splitlines())

# --------------------------------------------------------------------------
# 10.1 / 10.5 / 10.6, empirically: the four detail commands need no container
# --------------------------------------------------------------------------

DETAIL_COMMANDS = [("iteration", ("1",)), ("fault", ()), ("cost", ()),
                   ("docs", ())]


@pytest.fixture
def dead_run(tmp_path):
    """A registry holding one finished run: no container, no host.json."""
    run_id = "spec-surface"
    run = tmp_path / "runs" / run_id
    (run / "iterations" / "0001").mkdir(parents=True)
    (run / "status.json").write_text(json.dumps({
        "runId": run_id, "state": "succeeded", "verdict": "verified",
        "phase": "review", "approach": 2, "maxApproaches": 3,
        "iterationsUsed": 4, "iterationsBudget": 25,
        "startedAt": "2026-08-19T09:14:02Z",
        "endedAt": "2026-08-19T10:26:02Z",
        "usage": {"totalTokens": 4200, "costUSD": 0.5, "costPriced": True,
                  "byPhase": {"worker": {"totalTokens": 4200, "costUSD": 0.5,
                                         "costPriced": True}}},
        "tasks": {"total": 2, "completed": 2},
    }))
    (run / "tasks.json").write_text(json.dumps(
        {"version": 1, "tasks": [{"id": "001", "title": "t", "status": "completed"}]}))
    (run / "notes.md").write_text("handoff notes\n")
    (run / "iterations" / "0001" / "meta.json").write_text(json.dumps({
        "number": 1, "phase": "worker", "startedAt": "2026-08-19T09:14:02Z",
        "endedAt": "2026-08-19T09:20:02Z", "exitCode": 0,
        "usage": {"totalTokens": 4200, "costUSD": 0.5, "costPriced": True},
    }))
    (run / "iterations" / "0001" / "output.jsonl").write_text(json.dumps(
        {"type": "message_end",
         "message": {"content": [{"type": "text", "text": "hello"}]}}) + "\n")
    return tmp_path, run_id


def _ctl(registry: Path, *argv: str):
    env = {**os.environ, "RALPHD_REGISTRY": str(registry)}
    return subprocess.run([str(RALPHCTL), *argv], env=env,
                          capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("verb,extra", DETAIL_COMMANDS)
def test_a_detail_command_answers_from_the_run_dir_alone(dead_run, verb, extra):
    registry, run_id = dead_run
    res = _ctl(registry, verb, run_id, *extra)
    assert res.returncode == 0, res.stderr
    assert run_id in res.stdout
    # No container, no `apiUrl` anywhere -- so a command that needed the API
    # would have said so. These four never mention one (SPEC 10.1).
    assert "unreachable" not in (res.stdout + res.stderr)
    assert "snapshot" not in (res.stdout + res.stderr)


@pytest.mark.parametrize("verb,extra", DETAIL_COMMANDS)
def test_a_detail_command_honours_the_global_json_flag(dead_run, verb, extra):
    registry, run_id = dead_run
    res = _ctl(registry, "--json", verb, run_id, *extra)
    assert res.returncode == 0, res.stderr
    payload = json.loads(res.stdout)  # raises if 10.6's claim is false
    assert isinstance(payload, (dict, list)) and payload
