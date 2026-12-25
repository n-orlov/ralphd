"""Conformance (v0.36, #304): the stop-state sections say what the engine does.

0.36 leaves a run in exactly four non-terminal stop states, each with one
owner -- `paused` (the operator), `awaiting_input` (the engine asking),
`exhausted` (a spent budget) and `running` with `health: degraded` (an infra
outage) -- and retires every pause reason 0.35's engine used to stop a run on.
The sections that describe stop behaviour (SPEC.md 4.1, 4.2, 4.5, 4.6, 5.2,
5.4, 10.4, 11.3 and 12) and the three user docs that restate it
(`docs/cli.md`, `docs/api.md`, `docs/solution-tech-spec.md`) therefore have to:

  * name the four stop states and the three status fields that carry them
    (`inputQuestion`, `exhaustedBudget`, `pausedBy`);
  * mention a retired pause reason (PRD A.1's list, plus the retired state
    `timed_out`) only inside SPEC 5.2's "Loading a 0.35 run directory"
    compatibility text -- nowhere else in that scope, in any role.

Some of those tokens are still written by 0.36 code as other identifiers (an
`ending` value, an event name, a guard name, the park's routing key on
`pauseReason`, an `IterationResult` code). The compatibility text carries the
one table that spells them; every other section and doc in scope calls each by
its role ("the refusal `ending`", "review's park key", "the no-progress
guard"). So the check here is literal: any occurrence of a retired name outside
the compatibility text is a finding, whatever role the sentence gives it.
"""

from __future__ import annotations

import re
import subprocess

import pytest

from tests.doc_corpus import (
    REPO_ROOT, Clause, Corpus, after_heading, append, assert_clause,
    drift_failures, ids, repeated_work, within,
)

SPEC = "SPEC.md"
USER_DOCS = ("docs/cli.md", "docs/api.md", "docs/solution-tech-spec.md")

SPEC_SECTIONS = ("### 4.1 ", "### 4.2 ", "### 4.5 ", "### 4.6 ", "### 5.2 ",
                 "### 5.4 ", "### 10.4 ", "### 11.3 ", "## 12. ")
COMPAT_SECTION = "### 5.2 "
COMPAT_HEADING = "#### Loading a 0.35 run directory"

STOP_STATES = ("paused", "awaiting_input", "exhausted", "degraded")
STATUS_FIELDS = ("inputQuestion", "exhaustedBudget", "pausedBy")

# PRD A.1's list of retired pause reasons (the two without a token of their
# own -- "judge no-verdict" and "commit-secret" -- are prose, not names), plus
# the retired state `timed_out`.
A1_REASONS = (
    "operator_input_needed", "verdict_gate_operator_input_needed",
    "rejected_last_approach", "rejected_incurable", "rejected_repeated_signature",
    "stagnation", "unschedulable_dependency_cycle", "unresolvable_dependency_edge",
    "review_contract_unrepaired", "review_findings_unusable",
    "rate_limit_ceiling", "provider_refused",
)
RETIRED_STATE = "timed_out"
RETIRED = (*A1_REASONS, RETIRED_STATE)

# The tokens 0.36 code still writes as another identifier; the compatibility
# text's identifier table must spell each one.
STILL_WRITTEN = ("operator_input_needed", "verdict_gate_operator_input_needed",
                 "review_contract_unrepaired", "review_findings_unusable",
                 "rate_limit_ceiling", "provider_refused", "stagnation",
                 RETIRED_STATE)

# v0.41 A reuses one retired spelling as a different thing: `stagnation` is also
# the name of a dead-end kind (`engine/dead_end.py`). That use is exempt, and only
# that use: the token is backticked and sits within 60 characters of another of
# the four dead-end kind names. Every other occurrence stays a finding.
DEAD_END_KIND_NEIGHBOURS = re.compile(
    r"`(?:unreachable|no_selectable|validation_exhausted)`")


# v0.41 A also reuses `operator_input_needed` as a live thing: the dead-end park records the
# findings park's key as its `pauseReason`, told apart only by `inputQuestion.kind: "dead_end"`.
# That use is exempt, and only that use: the token sits within 120 characters of that exact
# `inputQuestion.kind` spelling. Every other occurrence stays a finding.
DEAD_END_PARK_KIND = re.compile(r'inputQuestion\.kind:\s*"dead_end"')


# v0.44 C reuses `timed_out` as a live thing: the `stage` of a timeout's
# `notification.escalation`. That use is exempt, and only that use: the token is
# backticked and sits within 60 characters of the sibling stage `reminder`.
# Every other occurrence stays a finding.
SIBLING_STAGE = re.compile(r"`reminder`")


def _name(n: str) -> str:
    """The bare token, any case: `input.timed_out` and
    `rate_limit_ceiling_reached` are other identifiers (an event name each)
    that merely contain it, and are not the retired name."""
    return rf"(?i)(?<![\w.]){re.escape(n)}(?!\w)"


def _is_the_dead_end_kind(m: re.Match) -> bool:
    text = m.string
    if m.group(0).lower() != "stagnation":
        return False
    if text[max(0, m.start() - 1):m.start()] != "`" or text[m.end():m.end() + 1] != "`":
        return False
    return bool(DEAD_END_KIND_NEIGHBOURS.search(
        text[max(0, m.start() - 60):m.end() + 60]))


def _is_the_dead_end_park_key(m: re.Match) -> bool:
    if m.group(0).lower() != "operator_input_needed":
        return False
    text = m.string
    return bool(DEAD_END_PARK_KIND.search(
        text[max(0, m.start() - 120):m.end() + 120]))


def _is_the_escalation_stage(m: re.Match) -> bool:
    text = m.string
    if m.group(0) != "timed_out":
        return False
    if text[max(0, m.start() - 1):m.start()] != "`" or text[m.end():m.end() + 1] != "`":
        return False
    return bool(SIBLING_STAGE.search(text[max(0, m.start() - 60):m.end() + 60]))


def retired_wording(text: str) -> list[str]:
    """Every occurrence of a retired name in `text`, as "<name>: <context>"."""
    found = []
    for name in RETIRED:
        for m in re.finditer(_name(name), text):
            if (_is_the_dead_end_kind(m) or _is_the_dead_end_park_key(m)
                    or _is_the_escalation_stage(m)):
                continue
            ctx = " ".join(text[max(0, m.start() - 60):m.end() + 40].split())
            found.append(f"{name}: ...{ctx}...")
    return found


def _without_compat(text: str) -> str:
    """The text with SPEC 5.2's compatibility subsection cut out."""
    out, skipping = [], False
    for line in text.splitlines():
        if line.startswith(COMPAT_HEADING):
            skipping = True
            continue
        if skipping and re.match(r"#{1,4} ", line):
            skipping = False
        if not skipping:
            out.append(line)
    return "\n".join(out)


def _label(heading: str) -> str:
    return f"SPEC {heading.strip('# ').strip()}"


def _retired_outside_compat_text(section: str) -> list[str]:
    """SPEC 5.2's retired names, its compatibility subsection cut out."""
    return retired_wording(_without_compat(section))


def _sections_name_the_states(corpus: Corpus, heading: str) -> list[str]:
    text = corpus.section(SPEC, heading)
    return [f"{_label(heading)} never names `{s}`"
            for s in ("awaiting_input", "exhausted") if s not in text]


def _spec_names_four_states_and_fields(corpus: Corpus) -> list[str]:
    problems = [f"no stop-state section of SPEC.md names `{t}`"
                for t in (*STOP_STATES, *STATUS_FIELDS)
                if not any(t in corpus.section(SPEC, h) for h in SPEC_SECTIONS)]
    if "four" not in corpus.section(SPEC, "### 4.1 "):
        problems.append("SPEC 4.1 no longer says there are four stop states")
    return problems


def _doc_names_states_and_fields(corpus: Corpus, rel: str) -> list[str]:
    text = corpus.text(rel)
    return [f"{rel} never names `{t}`" for t in (*STOP_STATES, *STATUS_FIELDS)
            if t not in text]


def _retired_outside_compat(corpus: Corpus, label: str) -> list[str]:
    """Each text of the scope with only SPEC 5.2's own compatibility text cut:
    a doc, or another section, that grew a heading of the same name is not the
    compatibility text and is checked whole. Each text's findings are one
    parse of it, cached on the corpus."""
    if label.startswith("docs/"):
        return corpus.parsed(label, retired_wording)
    heading = next(h for h in SPEC_SECTIONS if _label(h) == label)
    if heading == COMPAT_SECTION:
        return corpus.parsed_section(SPEC, heading, _retired_outside_compat_text)
    return corpus.parsed_section(SPEC, heading, retired_wording)


def _compat_text(section: str) -> str | None:
    """SPEC 5.2's compatibility subsection, or None when it has none."""
    if COMPAT_HEADING not in section:
        return None
    return "\n".join(_after(section, COMPAT_HEADING))


def _compat_text_problems(corpus: Corpus) -> list[str]:
    compat = corpus.parsed_section(SPEC, COMPAT_SECTION, _compat_text)
    if compat is None:
        return [f"SPEC 5.2 has no `{COMPAT_HEADING}` subsection"]
    problems = []
    if "exhausted" not in compat or "awaiting_input" not in compat:
        problems.append("the compatibility text does not say what the old states load as")
    # the identifier table: every token the code still writes is spelled here,
    # each beside the role the rest of the scope calls it by
    problems += [f"the compatibility text's identifier table has no row for `{n}`"
                 for n in STILL_WRITTEN
                 if not re.search(rf"\| `{re.escape(n)}` \|", compat)]
    if not re.search(_name(RETIRED_STATE), compat):
        problems.append(f"the compatibility text never spells `{RETIRED_STATE}`")
    return problems


def _after(section: str, heading: str) -> list[str]:
    """The lines of the `####` subsection that starts at `heading`."""
    lines = section.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(heading))
    end = next((i for i in range(start + 1, len(lines))
                if re.match(r"#{1,4} ", lines[i])), len(lines))
    return lines[start:end]


def _retire(name: str):
    return f"A run stops on `{name}` and waits."


CLAUSES: list[Clause] = [
    *(Clause(f"stop-states.spec-section-names-the-states[{_label(h)}]", (SPEC,),
             lambda c, h=h: _sections_name_the_states(c, h),
             lambda c, h=h: c.drifted(SPEC, within(h, lambda body: body.replace(
                 "awaiting_input", "awaiting_x").replace("exhausted", "spent"))))
      for h in SPEC_SECTIONS),
    Clause("stop-states.spec-names-four-states-and-fields", (SPEC,),
           _spec_names_four_states_and_fields,
           lambda c: c.drifted(SPEC, lambda t: t.replace("pausedBy", "pausedWho"))),
    *(Clause(f"stop-states.user-doc-names-them[{rel}]", (rel,),
             lambda c, rel=rel: _doc_names_states_and_fields(c, rel),
             lambda c, rel=rel: c.drifted(rel, lambda t: t.replace(
                 "exhaustedBudget", "spentBudget")))
      for rel in USER_DOCS),
    *(Clause(f"stop-states.no-retired-name-outside-compat[{_label(h)}]", (SPEC,),
             lambda c, h=h: _retired_outside_compat(c, _label(h)),
             lambda c, h=h: c.drifted(SPEC, after_heading(h, _retire("rejected_incurable"))))
      for h in SPEC_SECTIONS),
    *(Clause(f"stop-states.no-retired-name-outside-compat[docs/{n}]", (n,),
             lambda c, rel=rel: _retired_outside_compat(c, rel),
             lambda c, rel=rel: c.drifted(rel, append("\n" + _retire("provider_refused") + "\n")))
      for rel in USER_DOCS for n in [rel.split("/")[-1]]),
    Clause("stop-states.compat-text-is-where-the-retired-names-live", (SPEC,),
           _compat_text_problems,
           lambda c: c.drifted(SPEC, lambda t: t.replace("| `provider_refused` |",
                                                         "| `provider_gone` |"))),
]


@pytest.mark.parametrize("clause", CLAUSES, ids=ids)
def test_the_stop_state_sections_say_what_the_engine_does(clause, corpus):
    assert_clause(clause, corpus)


def test_a_drifted_document_fails_naming_the_clause(corpus):
    """Each clause's planted drift, served from an edited copy of its document,
    fails `assert_clause` with a message that names the clause."""
    assert not drift_failures([c for c in CLAUSES if c.drift], corpus)


def test_each_document_is_read_and_parsed_once(corpus):
    """Every clause runs twice on the session corpus: SPEC.md and each user doc
    are read from disk once, SPEC.md's heading index is built once however many
    of its sections the clauses cut, and each section's and doc's retired-name
    scan runs once."""
    assert not repeated_work(CLAUSES, corpus)


# --------------------------------------------------------------------------
# the checker's own contract, on planted text
# --------------------------------------------------------------------------

CHECKER_CASES = [
    ("A `paused` run whose `pauseReason` is `stagnation` waits for `resume`.", True),
    ("The edge `rejected_last_approach` holds the run for the operator.", True),
    ("`rejected_incurable` is held in memory only.", True),
    ("A repeated signature parks on `rejected_repeated_signature`.", True),
    ("`unschedulable_dependency_cycle` pauses the run until a steer lands.", True),
    ("`unresolvable_dependency_edge` is waited out.", True),
    ("The run is `paused` with `pauseReason: \"operator_input_needed\"`.", True),
    ("The park key `verdict_gate_operator_input_needed` never reaches `awaiting_input`.", True),
    ("| `pauseReason` | `rate_limit_ceiling` -- the wait would pass the cap |", True),
    ("A provider refusal pauses: `pauseReason: provider_refused`.", True),
    ("A deadline hold is recorded `state: \"timed_out\"`.", True),
    ("The run is held on `review_contract_unrepaired` until resumed.", True),
    ("`review_findings_unusable` waits for the operator.", True),
    ("The run stops on Stagnation and waits.", True),
    # each of the roles an earlier attempt exempted is a finding too:
    # confinement is literal
    ("The run is `awaiting_input` with `pauseReason: operator_input_needed`.", True),
    ("A refusal ends the run `failed` with `ending: provider_refused`.", True),
    ("| `provider_refused` | `phase`, `iteration` | an iteration was classified `refused` |", True),
    ("`IterationResult` ends `timed_out` or `no_traffic_timeout`.", True),
    ("The stagnation guard archives the approach and replans.", True),
    ("Review is retried (`review.retry`, `reason: review_contract_unrepaired`).", True),
    # other identifiers that merely contain a retired name, and role names
    ("The run is `awaiting_input`; `pauseReason` carries review's park key.", False),
    ("A refusal ends the run `failed` with the refusal `ending`.", False),
    ("The wait does not start; `rate_limit_ceiling_reached` is emitted.", False),
    ("`input.timed_out` is emitted when the input timeout fires.", False),
    ("The no-progress guard archives the approach and replans.", False),
    # `timed_out` as an escalation event's `stage` is exempt, and only that use
    ("`stage` is `raised`, `reminder` or `timed_out`.", False),
    ("The `stage` of the event is `timed_out`.", True),
    ("After the `reminder` the run is held timed_out.", True),
    ("Review is retried (`review.retry`, its `reason` naming the guard).", False),
    ("`--no-operator-input-needed-pause` resolves the park at once.", False),
    # `stagnation` as the dead-end kind vocabulary is exempt, and only that use
    ("A dead end is one of `unreachable`, `no_selectable`, `stagnation` or "
     "`validation_exhausted`.", False),
    ("`no_selectable` and `stagnation` behave as on 0.40 either way.", False),
    # `operator_input_needed` as the dead-end park's own `pauseReason` is exempt, and only that use
    ("A dead-end park records `pauseReason: \"operator_input_needed\"` with "
     "`inputQuestion.kind: \"dead_end\"`.", False),
    ("The findings park records `pauseReason: \"operator_input_needed\"` and waits.", True),
    ("`inputQuestion.kind: \"dead_end\"` is far from the token." + " " * 200
     + "The run is `awaiting_input` with `pauseReason: operator_input_needed`.", True),
    ("The dead end handler: the run stops on `stagnation` and waits.", True),
    ("`stagnation` alone, in a list of one.", True),
]


def test_the_checker_flags_retired_names_and_only_those():
    wrong = [text for text, flagged in CHECKER_CASES
             if bool(retired_wording(text)) is not flagged]
    assert not wrong, wrong
    # only SPEC 5.2's own compatibility text is cut before the check
    spec = ("### 5.2 x\nkeep `timed_out` here\n\n#### Loading a 0.35 run directory\n"
            "`timed_out` loads as exhausted\n\n### 5.3 y\nafter\n")
    cut = _without_compat(spec)
    assert "keep" in cut and "after" in cut and "loads as exhausted" not in cut
    # a doc's own heading of the same name must not hide a retired name
    doc = Corpus(overrides={
        "docs/api.md": "#### Loading a 0.35 run directory\n`provider_refused` ends it\n"})
    assert _retired_outside_compat(doc, "docs/api.md")
    assert len(retired_wording(cut)) == 1


# The 0.35.0 release commit ("bump to 0.35.0", #303).
RELEASE_035 = "49e7954d1d8a3f280fd0fd7013e9169a0f99f30d"


def _git_show(path: str) -> str:
    old = subprocess.run(["git", "-C", str(REPO_ROOT), "show", f"{RELEASE_035}:{path}"],
                         capture_output=True, text=True)
    if old.returncode != 0:
        pytest.skip("the 0.35.0 release commit is not in this checkout (shallow clone)")
    return old.stdout


def test_the_checker_fails_on_the_0_35_spec():
    """The 0.35.0 text of the same scope is flagged in every section and doc
    that described an engine pause."""
    spec = Corpus(overrides={SPEC: _git_show("SPEC.md")})
    flagged = {h for h in SPEC_SECTIONS if retired_wording(spec.section(SPEC, h))}
    assert flagged >= {"### 4.2 ", "### 4.5 ", "### 4.6 ", "### 5.2 ", "### 5.4 ",
                       "### 10.4 ", "### 11.3 "}
    for rel in USER_DOCS:
        assert retired_wording(_git_show(rel)), rel
