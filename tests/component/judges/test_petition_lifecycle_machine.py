"""The petition lifecycle as a stateful property test (E.5).

A petition is FILED once per obligation (a worker's declaration or the engine's own exhaustion
filing), then ADJUDICATED at most once (CONFIRMED or REFUTED, written back into its own section),
and every reader (`parse_petitions`, `open_petitions`, `filed_petition_for_obligation`) must see
exactly what that history says. The hand-enumerated cases that used to pin this one transition
at a time (a duplicate filing, a write-back into the matching section only, a second
adjudication that never overwrites the first, an invalid adjudication value, an obligation
nothing filed) are rules of one `RuleBasedStateMachine` here: Hypothesis chooses their order and
their arguments, and the model below is the specification each step is checked against.

The seed is pinned: every run derives its examples from the test's own source
(`derandomize=True`, no example database), so a CI run replays what a laptop run saw. A
counterexample that shrinks out of a rule is saved as an explicit `@example` on the property
tests below, or as a named case of `LEGAL_SEQUENCES`, never only as a database entry.

The plant tests prove the machine bites: a lifecycle with one illegal transition planted in
(a second adjudication that overwrites the first, a duplicate filing that is accepted) makes it
fail.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest
from hypothesis import HealthCheck, Phase, example, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)

from ralphd.engine import petitions
from ralphd.engine.state import RunDir

# One pinned configuration for every Hypothesis test of this module: `derandomize` fixes the seed
# (it is derived from the test's own source, the same on every host), `database=None` keeps a
# counterexample out of a per-host directory.
PINNED = settings(
    derandomize=True,
    database=None,
    deadline=None,
    max_examples=80,
    stateful_step_count=16,
    print_blob=True,
    suppress_health_check=[HealthCheck.too_slow],
)

# Words, digits and the punctuation a real obligation carries; no heading hash, no `**` field
# marker and no newline, so a generated text is always one parseable line.
_ALPHABET = st.sampled_from(list("abcdefgXYZ0123456789 .,()'/_"))
_TEXT = st.text(_ALPHABET, min_size=1, max_size=24).map(str.strip).filter(bool)
_OBLIGATIONS = st.lists(st.sampled_from(["Req A", "Req  b", "task 5: c", "D.1 e", "f"]),
                        min_size=1, max_size=2).map(" ".join)
_OBLIGATION = st.one_of(_OBLIGATIONS, _TEXT)
_EVIDENCE = st.one_of(st.just(""), _TEXT)
_REMEDY = st.one_of(st.just(""), st.just("  "), _TEXT)
_VERDICT = st.sampled_from(["CONFIRMED", "REFUTED", "MAYBE", "", "confirmed"])
_TASK = st.builds(lambda i, t: {"id": i, "title": t}, st.integers(1, 9).map(str),
                  st.one_of(st.just(""), _TEXT))


def _key(obligation: str) -> str:
    return " ".join(obligation.split()).lower()


def _remedy_text(remedy: str) -> str:
    return remedy.strip() or "Petition REFUTED with no remedy stated."


# The run's petitions file starts with sections that are not petitions: a title and a prose section
# with no `Type` field. Every write-back the machine makes has to pass over both to reach the
# petition it names, and no reader may take either for a petition.
NOT_A_PETITION = (
    "# Petitions filed by this run\n\nKept by the engine.\n"
    "\n## Context\n\n**Evidence**: prose, not a petition\n"
)


class PetitionLifecycle(RuleBasedStateMachine):
    """Model: `filed` maps an obligation's key to the petition the run's own file must hold,
    in filing order; `foreign` holds the keys a workspace petitions file already carries (a
    filing of an older engine build, which the run never edits)."""

    def __init__(self):
        super().__init__()
        self._dir = tempfile.TemporaryDirectory(prefix="petition-lifecycle-")
        base = Path(self._dir.name)
        self.workspace = base / "workspace"
        reports = self.workspace / "artifacts" / "reports"
        reports.mkdir(parents=True)
        self.foreign_file = reports / "v0.0-petitions.md"
        run_root = base / "run"
        run_root.mkdir()
        self.run = RunDir(root=run_root)
        self.run.petitions_file.write_text(NOT_A_PETITION)
        self.filed: dict[str, dict] = {}
        self.foreign: set[str] = set()
        self.names: list[str] = []

    def teardown(self):
        self._dir.cleanup()

    # -- helpers ------------------------------------------------------------

    def _run_text(self) -> str:
        path = self.run.petitions_file
        return path.read_text() if path.exists() else ""

    def _pick(self, obligation: str, reuse: bool, variant: int) -> str:
        """An obligation already seen, spelled with other case and whitespace, or the fresh one."""
        if reuse and self.names:
            seen = self.names[variant % len(self.names)]
            return "  " + seen.upper().replace(" ", "   ") + " " if variant % 2 else seen
        return obligation

    def _expect_filed(self, obligation: str, ptype: str, evidence: str) -> None:
        self.filed[_key(obligation)] = {
            "obligation": obligation.strip(), "type": ptype, "evidence": evidence.strip(),
            "adjudication": None, "remedy": "",
        }
        self.names.append(obligation.strip())

    # -- filing -------------------------------------------------------------

    @rule(obligation=_OBLIGATION, ptype=st.sampled_from(petitions.PETITION_TYPES),
          evidence=_EVIDENCE, reuse=st.booleans(), variant=st.integers(0, 7))
    def file_a_declaration(self, obligation, ptype, evidence, reuse, variant):
        obligation = self._pick(obligation, reuse, variant)
        before = self._run_text()
        errors = petitions.file_worker_petition(
            self.workspace, obligation, ptype, evidence, run=self.run)
        if _key(obligation) in self.filed or _key(obligation) in self.foreign:
            assert errors, "a second filing of one obligation is refused, whichever file holds it"
            assert "already has a filed petition" in errors[0]
            assert self._run_text() == before, "a refused filing writes nothing"
        else:
            assert errors == []
            self._expect_filed(obligation, ptype, evidence)

    @rule(task=_TASK, notes=st.one_of(st.just(""), _TEXT))
    def file_the_exhaustion_petition(self, task, notes):
        before = self._run_text()
        task = {**task, "validationNotes": notes}
        obligation = petitions.task_petition_obligation(task)
        errors = petitions.file_exhaustion_petition(self.workspace, task, run=self.run)
        if _key(obligation) in self.filed or _key(obligation) in self.foreign:
            assert errors
            assert self._run_text() == before
        else:
            assert errors == []
            self._expect_filed(
                obligation, petitions.PETITION_TYPE_EXHAUSTION_DEFAULT,
                notes.strip() or (f"Task {task['id']} exhausted its validation ladder with no "
                                  "verifier reason recorded on the last attempt."))

    @rule()
    def file_without_a_run_handle(self):
        before = self._run_text()
        assert petitions.file_worker_petition(
            self.workspace, "never filed anywhere", "external", "e", run=None)
        assert petitions.file_exhaustion_petition(
            self.workspace, {"id": "99", "title": "never filed"}, run=None)
        assert self._run_text() == before
        written = {p.name for p in (self.workspace / "artifacts" / "reports").glob("*.md")}
        assert written == ({self.foreign_file.name} if self.foreign else set())

    @precondition(lambda self: not self.foreign)
    @rule(obligation=_OBLIGATION, ptype=st.sampled_from(petitions.PETITION_TYPES))
    def an_older_build_filed_one_in_the_workspace(self, obligation, ptype):
        if _key(obligation) in self.filed:
            return
        self.foreign_file.write_text(petitions.format_petition_section(obligation, ptype, "old"))
        self.foreign.add(_key(obligation))
        self.names.append(obligation.strip())

    # -- adjudication -------------------------------------------------------

    @rule(obligation=_OBLIGATION, verdict=_VERDICT, remedy=_REMEDY, reuse=st.booleans(),
          variant=st.integers(0, 7))
    def adjudicate(self, obligation, verdict, remedy, reuse, variant):
        obligation = self._pick(obligation, reuse, variant)
        before = self._run_text()
        written = petitions.write_back_petition_adjudication(
            self.workspace, obligation, verdict, remedy, run=self.run)
        entry = self.filed.get(_key(obligation))
        if verdict not in ("CONFIRMED", "REFUTED"):
            assert written is None, "only CONFIRMED and REFUTED are adjudications"
        elif entry is None:
            assert written is None, "no petition of the run's own file names this obligation"
        elif entry["adjudication"] is not None:
            assert written is None, "an adjudicated petition is never adjudicated again"
        else:
            assert written == self.run.petitions_file
            entry["adjudication"] = verdict
            entry["remedy"] = _remedy_text(remedy) if verdict == "REFUTED" else ""
            return
        assert self._run_text() == before, "a write-back that wrote nothing changed the file"

    @precondition(lambda self: bool(self.names))
    @rule(verdict=_VERDICT, remedy=_REMEDY, variant=st.integers(0, 7))
    def adjudicate_one_already_filed(self, verdict, remedy, variant):
        """An obligation the run already filed, in any spelling: the step that reaches a second
        adjudication of one petition, whatever order the other rules ran in."""
        self.adjudicate(obligation=self.names[0], verdict=verdict, remedy=remedy, reuse=True,
                        variant=variant)

    @rule(obligation=_OBLIGATION, verdict=st.sampled_from(["CONFIRMED", "REFUTED"]),
          remedy=_REMEDY)
    def adjudicate_without_a_run_handle(self, obligation, verdict, remedy):
        before = self._run_text()
        assert petitions.write_back_petition_adjudication(
            self.workspace, obligation, verdict, remedy, run=None) is None
        assert self._run_text() == before

    # -- what every reader sees ----------------------------------------------

    @invariant()
    def the_run_file_reads_back_as_the_model(self):
        got = petitions.parse_petitions(self._run_text())
        want = list(self.filed.values())
        assert [(p["obligation"], p["type"], p["evidence"], p["adjudication"], p["remedy"])
                for p in got] == [(p["obligation"], p["type"], p["evidence"], p["adjudication"],
                                   p["remedy"]) for p in want]

    @invariant()
    def open_petitions_are_the_unadjudicated_ones(self):
        got = [p["obligation"] for p in petitions.open_petitions(self._run_text())]
        assert got == [p["obligation"] for p in self.filed.values() if p["adjudication"] is None]

    @invariant()
    def every_filing_is_found_whichever_file_holds_it(self):
        for key in [*self.filed, *self.foreign]:
            found = petitions.filed_petition_for_obligation(self.workspace, key, run=self.run)
            assert found is not None and _key(found["obligation"]) == key
        absent = petitions.filed_petition_for_obligation(
            self.workspace, "an obligation nothing ever filed", run=self.run)
        assert absent is None

    @invariant()
    def no_obligation_is_filed_twice(self):
        assert petitions.duplicate_petition_obligations(self.workspace, run=self.run) == []

    @invariant()
    def the_older_builds_file_is_never_edited(self):
        if self.foreign:
            assert petitions.parse_petitions(self.foreign_file.read_text())[0]["adjudication"] is None


# --- the sequences the machine found, and the hand-written ones it replaces, kept explicit -------


def _replay(*steps) -> None:
    machine = PetitionLifecycle()
    try:
        for name, kwargs in steps:
            getattr(machine, name)(**kwargs)
        for invariant_ in machine.invariants:
            invariant_.function(machine)
    finally:
        machine.teardown()


_FILE = {"obligation": "Requirement E.2 cannot be met", "ptype": "environmental",
         "evidence": "no network", "reuse": False, "variant": 0}
_OTHER = {**_FILE, "obligation": "Task 5: a second, unrelated obligation", "ptype": "temporal"}
_REUSED_OTHER_SPELLING = {**_FILE, "reuse": True, "variant": 1}
_ADJ = {"obligation": _FILE["obligation"], "reuse": False, "variant": 0, "remedy": "do X instead"}

LEGAL_SEQUENCES = {
    "a duplicate filing in another case and spacing is refused": [
        ("file_a_declaration", _FILE), ("file_a_declaration", _REUSED_OTHER_SPELLING)],
    "a confirmation lands in its own section only": [
        ("file_a_declaration", _FILE), ("file_a_declaration", _OTHER),
        ("adjudicate", {**_ADJ, "verdict": "CONFIRMED"})],
    "a refutation without a remedy still states one": [
        ("file_a_declaration", _FILE), ("adjudicate", {**_ADJ, "verdict": "REFUTED",
                                                        "remedy": "  "})],
    "a refutation carries its remedy": [
        ("file_a_declaration", _FILE), ("file_a_declaration", _OTHER),
        ("adjudicate", {**_ADJ, "obligation": _OTHER["obligation"], "verdict": "REFUTED"})],
    "an adjudicated petition is never overwritten": [
        ("file_a_declaration", _FILE), ("adjudicate", {**_ADJ, "verdict": "CONFIRMED"}),
        ("adjudicate", {**_ADJ, "verdict": "REFUTED"})],
    "an invalid adjudication value writes nothing": [
        ("file_a_declaration", _FILE), ("adjudicate", {**_ADJ, "verdict": "MAYBE"})],
    "an obligation nothing filed is a no-op": [
        ("adjudicate", {**_ADJ, "verdict": "CONFIRMED"})],
    "an obligation an older build filed is neither refiled nor edited": [
        ("an_older_build_filed_one_in_the_workspace",
         {"obligation": _FILE["obligation"], "ptype": "external"}),
        ("file_a_declaration", _FILE), ("adjudicate", {**_ADJ, "verdict": "CONFIRMED"})],
    "an exhaustion filing and the same task's second one": [
        ("file_the_exhaustion_petition", {"task": {"id": "3", "title": "T"}, "notes": "spent"}),
        ("file_the_exhaustion_petition", {"task": {"id": "3", "title": "T"}, "notes": "again"})],
    "no run handle, no write": [
        ("file_a_declaration", _FILE), ("file_without_a_run_handle", {}),
        ("adjudicate_without_a_run_handle",
         {"obligation": _FILE["obligation"], "verdict": "CONFIRMED", "remedy": ""})],
}


def _replay_named(name, steps):
    """One named checkpoint: whatever goes wrong in it -- a broken invariant, or a bare error out of a
    step whose field is missing or whose event never came -- fails as `checkpoint '<name>': ...`."""
    try:
        _replay(*steps)
    except Exception as failure:
        raise AssertionError(f"checkpoint {name!r}: {type(failure).__name__}: {failure}") from failure


def test_every_explicit_sequence_keeps_the_model_and_the_files_in_step():
    for name, steps in LEGAL_SEQUENCES.items():
        _replay_named(name, steps)
    # the checkpoint is named for a bare error as well as for a failed assertion
    with pytest.raises(AssertionError, match=r"^checkpoint 'a step missing its field': TypeError"):
        _replay_named("a step missing its field", [("file_a_declaration", {})])


def test_the_lifecycle_machine_holds_for_every_generated_order_of_steps():
    run_state_machine_as_test(PetitionLifecycle, settings=PINNED)


# --- the machine bites: one illegal transition planted into the lifecycle -------------------------


def _overwrites_a_second_adjudication(text: str, obligation_key: str, line: str):
    """The planted transition: an adjudicated section is adjudicated again, its old line left in."""
    for p in petitions.parse_petitions(text):
        if petitions._normalize_obligation(p["obligation"]) == obligation_key:
            return text + "\n" + line + "\n"
    return None


def _accepts_a_duplicate_filing(workspace, obligation, run=None):
    """The planted transition: the duplicate check never finds an earlier filing."""
    return None


def test_a_planted_illegal_transition_fails_the_machine(monkeypatch):
    plants = {
        "a second adjudication is written": ("_append_adjudication_to_section",
                                             _overwrites_a_second_adjudication),
        "a duplicate is filed": ("filed_petition_for_obligation", _accepts_a_duplicate_filing),
    }
    # No shrinking: a plant only has to be found, and a shrunk report adds nothing here.
    found = settings(PINNED, phases=[Phase.generate])
    for plant, (attribute, replacement) in plants.items():
        with monkeypatch.context() as patched:
            patched.setattr(petitions, attribute, replacement)
            with pytest.raises(BaseException) as failure:  # noqa: PT011 - an assertion or a group
                run_state_machine_as_test(PetitionLifecycle, settings=found)
        assert not isinstance(failure.value, (KeyboardInterrupt, SystemExit)), plant


# --- the pure helpers the lifecycle stands on ------------------------------------------------------


@PINNED
@given(obligation=_OBLIGATION, ptype=st.sampled_from(petitions.PETITION_TYPES), evidence=_EVIDENCE)
@example(obligation="Req  b", ptype="temporal", evidence="")
@example(obligation="  padded  ", ptype="external", evidence="  padded evidence ")
def test_a_rendered_section_parses_back_to_what_it_was_rendered_from(obligation, ptype, evidence):
    (parsed,) = petitions.parse_petitions(
        petitions.format_petition_section(obligation, ptype, evidence))
    assert (parsed["obligation"], parsed["type"], parsed["evidence"]) == (
        obligation.strip(), ptype, evidence.strip())
    assert parsed["adjudication"] is None and parsed["remedy"] == ""


@PINNED
@given(obligation=_OBLIGATION, spaces=st.integers(1, 4), upper=st.booleans())
@example(obligation="Req A", spaces=3, upper=True)
def test_an_obligation_is_matched_by_its_words_not_its_case_or_spacing(obligation, spaces, upper):
    respelled = (" " * spaces).join(obligation.split())
    respelled = respelled.upper() if upper else respelled
    assert petitions._normalize_obligation(respelled) == petitions._normalize_obligation(obligation)

