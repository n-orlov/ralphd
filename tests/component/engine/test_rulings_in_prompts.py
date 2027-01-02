"""PRD v0.46 R3.3 and R2.7: every hat is shown a ruling, in the words of one
function, and a petition about what was answered "as written" is not filed.

Every ruling here is recorded by the real `ralphctl amend`.
"""

from __future__ import annotations

import pytest

from ralphd.engine import state
from ralphd.engine.state import VALIDATION_ATTEMPT_LIMIT
from tests.component.engine.test_rulings_applied import (CRITERIA, NEW, Ruled,
                                                         petition)
from tests.covers import covers
from tests.parklib import ok, reply

pytestmark = covers("SPEC §5.3")

OLD = "The export opens offline"
ONLINE = "It opens online"
HATS = ("worker", "verify", "review", "verdict_gate")


@pytest.fixture
def run_of(tmp_path, monkeypatch, capsys):
    def make(*petitions, **kw) -> Ruled:
        return Ruled(tmp_path, monkeypatch, capsys, "petitioned",
                     *(petitions or (petition(),)), **kw)
    return make


def built(run: Ruled) -> dict[str, str]:
    """The first prompt of each hat."""
    first: dict[str, str] = {}
    for phase, prompt in zip(run.hats.phases_seen, run.hats.prompts):
        first.setdefault(phase, prompt)
    return first


def judged() -> dict:
    """All four hats, each content with what it is shown."""
    return {"cfg": {"vigilant": True, "peer_verdict_gate": True}, "script": {
        "worker": [lambda sup, prompt="": ok(_done(sup))],
        "verify": [lambda sup, prompt="": ok({"verdict": "verified", "task_id": next(
            t["id"] for t in sup.run.read_tasks()["tasks"]
            if t["status"] == "awaiting-validation")})],
        "verdict_gate": [reply(verdict="verified")],
        "review": [reply(verdict="verified")]}}


def _done(sup) -> dict:
    claimed = [t["id"] for t in sup.run.read_tasks()["tasks"]
               if t["status"] == "in-progress"]
    return ({"verdict": "complete", "task_id": claimed[0]} if claimed
            else {"verdict": "no_verdict"})


def ruling_in(run: Ruled, prompt: str) -> str:
    """The ruling as `prompt` shows it: the one function's text."""
    [entry] = state.amendment_entries(run.config)
    text = state.ruling_text(entry, run.doc)
    assert prompt.count(text) == 1, text
    return text


def fail_again(run: Ruled) -> None:
    """The task failed again since a ruling, and can be ruled on again."""
    doc = run.doc
    doc["tasks"][0]["status"] = "failed"
    run.sup.run.write_tasks(doc)


# the command, the text of the ruling, and what it does to the old text
FORMS = {
    "new text": ([NEW], "REPLACE", NEW),
    "clause": (["--clause", OLD, ONLINE],
               f'REPLACE ONE CLAUSE, "{OLD}"', ONLINE),
    "clause waived": (["--clause", OLD, "--waive", "there is no viewer"],
                      f'WAIVE ONE CLAUSE, "{OLD}"', "there is no viewer"),
    "as written": (["--reopen", "there is a viewer"], "AS WRITTEN",
                   "there is a viewer"),
}


@pytest.mark.parametrize("argv,effect,said", FORMS.values(), ids=FORMS)
def test_the_four_hats_read_one_text_of_a_ruling(run_of, argv, effect, said):
    run = run_of(**judged())
    run.amend(*argv)

    assert run.drive() == "succeeded"

    prompts = built(run)
    texts = {hat: ruling_in(run, prompts[hat]) for hat in HATS}
    assert len(set(texts.values())) == 1
    text = texts["worker"]
    assert f"**task 001** ({effect}, recorded " in text and said in text
    assert "answers petition P1** (environmental) about: " + OLD in text
    assert "the evidence it gave: no viewer" in text
    criteria = run.row["successCriteria"]
    assert (criteria == CRITERIA) == (effect == "AS WRITTEN")
    for hat in ("worker", "verify"):
        assert f"**successCriteria**: {criteria}" in prompts[hat]
    if criteria != CRITERIA:
        # the replaced text is nowhere held up as the criteria
        assert [hat for hat, text in prompts.items() if CRITERIA in text] == []


@pytest.mark.parametrize("argv", [["--waive", "not needed"],
                                  ["--status", "validated", "not needed"]],
                         ids=["waive", "status"])
def test_the_judges_read_a_ruling_that_leaves_the_task_no_work(run_of, argv):
    run = run_of(**judged())
    run.amend(*argv)

    assert run.drive() == "succeeded"

    prompts = built(run)
    for hat in ("review", "verdict_gate"):
        text = ruling_in(run, prompts[hat])
        assert "not needed" in text and "answers petition P1" in text


def test_a_text_that_a_later_ruling_changed_is_marked(run_of):
    run = run_of(**judged())
    first = run.amend("It opens offline. It holds every row of `data.csv`.")
    run.boundary()
    fail_again(run)
    run.amend("--clause", "It opens offline", ONLINE, petition=None)

    assert run.drive() == "succeeded"

    for prompt in built(run).values():
        entries = {e["file"]: state.ruling_text(e, run.doc)
                   for e in state.amendment_entries(run.config)}
        assert all(text in prompt for text in entries.values())
        assert "**changed since**" in entries.pop(first)
        assert "**changed since**" not in entries.popitem()[1]


def test_a_ruling_that_still_waits_reaches_the_worker_too(run_of):
    """One on a task in another state is applied later (R3.2); no hat is to
    take the old text for the criteria meanwhile."""
    run = run_of()
    run.amend(NEW)
    doc = run.doc
    doc["tasks"][0]["status"] = "in-progress"
    run.sup.run.write_tasks(doc)

    prompt = run.sup._worker_assignment_extra(run.row)

    assert ruling_in(run, prompt)
    assert "binds no longer, also where the successCriteria above" in prompt


# -- R2.7 ----------------------------------------------------------------------

def petitioning(obligation: str | None):
    """A worker that petitions about `obligation`, None for the whole task."""
    def worker(sup, prompt=""):
        if obligation is None:
            return ok({"verdict": "unsatisfiable", "task_id": "001",
                       "reason": "it cannot be done"})
        return ok({"verdict": "complete", "task_id": "001", "petition": {
            "obligation": obligation, "type": "environmental",
            "evidence": "still no viewer"}})
    return worker


WHOLE = "Task 001: task 001"
# the first petition's obligation, the rulings after it, and the second one's
ANSWERED = {
    "a clause": (OLD, [["--reopen", "there is a viewer"]], OLD),
    "the whole task": (WHOLE, [["--reopen", "there is a viewer"]], None),
    "the same text again": (OLD, [["--reopen", "--file", "{same}"]], OLD),
    "a clause, another one replaced": (
        "task 001: The export opens offline",
        [["--reopen", "there is a viewer"],
         ["--clause", "It holds every row of `data.csv`", "It holds ten rows"]],
        "task 001: The export opens offline"),
}


@pytest.mark.parametrize("vigilant", [False, True])
@pytest.mark.parametrize("first,rulings,second", ANSWERED.values(),
                         ids=ANSWERED)
def test_what_was_answered_as_written_is_not_petitioned_again(
        run_of, tmp_path, first, rulings, second, vigilant):
    run = run_of(petition(obligation=first), cfg={"vigilant": vigilant},
                 script={"worker": [petitioning(second)]})
    (tmp_path / "same").write_text(CRITERIA)
    for number, argv in enumerate(rulings):
        if number:
            fail_again(run)
        run.amend(*[a.replace("{same}", str(tmp_path / "same")) for a in argv],
                  petition=None if number else "P1")
        run.boundary()
    answered_in = run.doc["rulings"][0]["file"]

    assert run.drive() is None

    assert [p["id"] for p in run.doc["petitions"]] == ["P1"]
    assert run.events("petition.filed") == []
    row = run.row
    assert (row["status"], row["failureKind"], row["validationAttempts"]) == (
        "failed", "validation-exhausted", VALIDATION_ATTEMPT_LIMIT)
    assert run.parks[0]["inputQuestion"]["deadEndKind"] == "validation_exhausted"
    assert run.hats.phases_seen == ["worker"] * VALIDATION_ATTEMPT_LIMIT
    # each next prompt quotes the ruling that answered
    for prompt in run.hats.prompts[1:]:
        notes = prompt.split("## Why the previous attempt was rejected")[1]
        assert "petition P1" in notes and answered_in in notes
    for prompt in run.hats.prompts:
        assert "## Rulings of the operator on this task" in prompt
        assert "answers petition P1" in prompt


# the first petition's obligation, the ruling, and the second one's
NEW_TEXT = {
    "the new clause": (OLD, ["--clause", OLD, ONLINE], f"task 001: {ONLINE}"),
    "the whole task again": (WHOLE, [NEW], None),
    "the whole task, a clause waived": (
        WHOLE, ["--clause", OLD, "--waive", "no viewer"], None),
    "the same words for new criteria": (OLD, [NEW], OLD),
}


@pytest.mark.parametrize("first,ruling,second", NEW_TEXT.values(), ids=NEW_TEXT)
def test_a_petition_about_new_text_is_filed_with_a_new_id(
        run_of, first, ruling, second):
    run = run_of(petition(obligation=first),
                 script={"worker": [petitioning(second)]})
    run.amend(*ruling)

    assert run.drive() is None

    assert [(p["id"], p["state"] == "open") for p in run.doc["petitions"]] == [
        ("P1", False), ("P2", True)]
    assert run.row["status"] == "petitioned"
    assert run.row["validationAttempts"] == 0
    assert [e["petitionId"] for e in run.events("petition.filed")] == ["P2"]


def test_an_open_petition_is_still_not_filed_twice(run_of):
    run = run_of()
    assert run.sup._apply_worker_petition_declaration(
        {"verdict": "no_verdict", "petition": {
            "obligation": OLD, "type": "external", "evidence": "x"}}, "001")
    assert run.row["validationAttempts"] == 3     # as seeded: nothing changed
    assert len(run.doc["petitions"]) == 1
