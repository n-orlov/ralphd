"""PRD v0.46 R8.5, R1 row 9, R4.9: a planning step sends a plan back at most
`contract_retry_max` times and runs a cut session again at most twice in a row.
Then the run parks as `plan_not_accepted`, and a bare `answer` plans again with
a fresh bound.

Every node runs the whole job in this process (`tests/parklib.py`): the real
loop with scripted hats, the real API, the real `ralphctl`.
"""

from __future__ import annotations

import json

import pytest

from ralphd.engine import dead_end
from ralphd.engine.runner import IterationResult
from ralphd.engine.state import atomic_write_json
from tests.component.engine.test_answers_survive_a_death import (
    Job, dies_after, put_back, stands)
from tests.component.engine.test_petition_filing import Died
from tests.covers import covers
from tests.parklib import (LeftParked, ParkedRun, commands_of,
                           completing_worker, ok, reply, task)

pytestmark = covers("SPEC §4.6", reference=True)

ANSWER = "ralphctl answer parked-run"
WAKE = ("input_needed", "plan_not_accepted")


def proposal(sup, criteria: str) -> IterationResult:
    atomic_write_json(sup.run.root / "plan-proposal.json", {
        "version": 1, "tasks": [
            {"id": "001", "title": "t", "successCriteria": criteria}]})
    return ok({"proposal_path": "plan-proposal.json", "summary": "planned"})


def good(sup, prompt=""):
    return proposal(sup, "`a.txt` says hello")


def bad(name: str):
    """A plan that the lint sends back, whose finding quotes `name`."""
    return lambda sup, prompt="": proposal(sup, f"Every {name} is fixed.")


def no_answer(sup, prompt=""):
    """A session that ran to its end and named no plan."""
    return ok({"done": True})


def cut(**how):
    """A session that the engine cut short, or that died."""
    def step(sup, prompt=""):
        result = IterationResult(**{"exit_code": None, **how})
        result.final_text, result.duration_s = "cut mid-plan", 30.0
        result.usage = {"input": 4, "output": 2, "totalTokens": 6}
        return result
    return step


timed_out, interrupted, crashed = (
    cut(timed_out=True), cut(interrupted=True), cut(exit_code=3))


def dies(sup, prompt=""):
    """The engine goes with the session: nothing of it is recorded."""
    raise Died


@pytest.fixture
def planned(tmp_path, monkeypatch, capsys):
    """A run without a plan, whose planning sessions are `sessions`."""
    def make(*sessions, **cfg):
        script = {"planning": list(sessions), **cfg.pop("script", {})}
        return ParkedRun(tmp_path, monkeypatch, capsys, None, script,
                         iterations_used=0, **cfg)
    return make


def sessions(run) -> int:
    return run.hats.calls.get("planning", 0)


def planning_prompts(run) -> list[str]:
    return [prompt for phase, prompt in zip(
        run.hats.phases_seen, run.hats.prompts, strict=True)
        if phase == "planning"]


def drive_through_deaths(run, *supervisors):
    """Drive the run, with a new engine whenever one died with its session."""
    while True:
        try:
            return run.drive(*supervisors)
        except Died:
            run.restart()


# -- the bound ---------------------------------------------------------------

def test_two_rejected_plans_and_then_a_good_one_need_nobody(planned):
    run = planned(bad("first leak"), no_answer, good)

    assert run.drive() == "succeeded"

    assert sessions(run) == 3
    assert run.parks == [] and not run.events("input.parked")
    assert run.statuses() == {"001": "completed"}
    assert run.sup.run.read_status()["approach"] == 1
    _, second, third = planning_prompts(run)
    assert "Every first leak is fixed." in second
    assert "proposal_path" in third and "first leak" not in third
    assert "planningStep" not in run.sup.run.read_answers()


@pytest.mark.parametrize("retries", [0, 2])
def test_only_bad_plans_park_the_run_once_exactly_at_the_bound(
        planned, retries):
    run = planned(bad("first leak"), bad("second leak"), bad("third leak"),
                  contract_retry_max=retries)
    printed = []

    def look(status):
        printed.append(run.cli("status", run.id))
        raise LeftParked

    assert run.drive(look) is None

    newest = ["first", "second", "third"][retries]
    assert sessions(run) == retries + 1
    status = run.sup.run.read_status()
    question = status["inputQuestion"]
    assert (status["state"], question["kind"], question["deadEndKind"]) == (
        "awaiting_input", "dead_end", "plan_not_accepted")
    assert (question["approach"], question["tasks"]) == (1, [])
    assert question["expiresAt"] is None
    assert f"{retries + 1} plan" in question["saw"]
    # the newest findings, and the newest only
    [finding] = question["planFindings"]
    assert f"Every {newest} leak is fixed." in finding
    assert "unenumerated-quantifier" in finding
    assert commands_of(question) == [ANSWER, f"{ANSWER} --note-file <file>"]
    for said in (finding, *commands_of(question)):
        assert said in question["text"]
        assert said in printed[0]
    assert run.wakes() == [WAKE]
    assert [e["kind"] for e in run.events("dead_end.detected")] == [
        "plan_not_accepted"]
    # nothing was archived or replanned, and the run is not over
    assert status["approach"] == 1
    assert not any((run.root / "approaches").rglob("*"))


@pytest.mark.parametrize("session,because", [
    (timed_out, "ran into the iteration timeout"),
    (interrupted, "was interrupted"), (crashed, "ended with exit code 3")])
def test_a_third_cut_session_in_a_row_parks(planned, session, because):
    run = planned(session)

    assert run.drive() is None

    assert sessions(run) == 3
    question = run.parks[0]["inputQuestion"]
    assert question["deadEndKind"] == "plan_not_accepted"
    assert "the last 3 planning sessions brought no plan" in question["saw"]
    assert because in question["saw"]
    assert question["planFindings"] == []
    assert run.wakes() == [WAKE]
    # a cut session is no rejected plan
    assert not run.events("contract.violation")


@pytest.mark.parametrize("dead_at", [(), (0,), (1,), (2,), (3,), (4,), (5,),
                                     (6,), (1, 2, 3, 4, 5, 6)])
def test_bad_plans_and_cut_sessions_keep_both_counts_over_a_restart(
        planned, dead_at):
    """Seven sessions reach the bound: the third rejected plan, with never more
    than two cut sessions in a row. An engine that dies changes nothing."""
    plan = [timed_out, bad("first leak"), crashed, interrupted,
            bad("second leak"), timed_out, bad("third leak")]
    script = []
    for n, session in enumerate(plan):
        script += [dies] * (n in dead_at) + [session]
    run = planned(*script)

    assert drive_through_deaths(run) is None

    assert sessions(run) == len(plan) + len(dead_at)
    question = run.parks[0]["inputQuestion"]
    assert "3 plans were rejected" in question["saw"]
    assert "third leak" in question["planFindings"][0]
    assert run.wakes() == [WAKE]


@pytest.mark.parametrize("dead_at", [1, 2])
def test_cut_sessions_in_a_row_are_counted_over_a_restart(planned, dead_at):
    script = [bad("first leak"), timed_out, timed_out, timed_out]
    script.insert(dead_at + 1, dies)
    run = planned(*script)

    assert drive_through_deaths(run) is None

    assert sessions(run) == 5
    question = run.parks[0]["inputQuestion"]
    assert "the last 3 planning sessions brought no plan" in question["saw"]
    assert "first leak" in question["planFindings"][0]
    assert run.wakes() == [WAKE]


def test_a_restarted_planner_is_still_told_what_was_wrong(planned):
    run = planned(bad("first leak"), dies, good)

    assert drive_through_deaths(run) == "succeeded"

    assert "Every first leak is fixed." in planning_prompts(run)[-1]


def test_the_last_iteration_of_the_budget_parks_before_it_is_exhausted(planned):
    run = planned(bad("leak"), iterations=3)

    assert run.drive(lambda status: run.cli("answer", run.id)) == "exhausted"

    assert sessions(run) == 3
    assert [p["state"] for p in run.parks] == ["awaiting_input"]


def test_a_run_that_0_45_was_about_to_end_plans_on(planned):
    """0.45 ended the run on a second failure that was equal to the one it had
    recorded. The record means nothing any more."""
    run = planned(bad("leak"), good)
    errors = ("task '001': unenumerated-quantifier", "x")
    run.sup.run.update_status(planningDeathSignature=errors[0],
                              planningDeathDetail=errors[1])

    assert run.drive() == "succeeded"

    assert sessions(run) == 2 and run.parks == []


# -- a revision ----------------------------------------------------------------

@pytest.mark.parametrize("accepted", [True, False])
def test_a_revision_has_the_whole_bound_again(planned, accepted):
    """A rejected plan and a cut session before a plan that the peer objects to:
    the revision may still send two back and run two cut ones again."""
    revision = [timed_out, timed_out, bad("red leak"), timed_out, timed_out,
                bad("blue leak"), good if accepted else bad("green leak")]
    run = planned(
        bad("leak"), timed_out, good, *revision, good, peer_plan_review=True,
        script={"plan_review": [
            reply(verdict="objected", reason="name the port"),
            reply(verdict="approved")]})

    def look(status):
        assert "3 plans were rejected" in status["inputQuestion"]["saw"]
        run.restart()       # the objection outlives the engine too
        raise LeftParked

    if accepted:
        assert run.drive() == "succeeded"
        assert run.parks == []
    else:
        assert run.drive(look) is None
        assert sessions(run) == 10
        assert run.drive(lambda status: run.cli("answer", run.id)) == (
            "succeeded")
        assert run.wakes().count(WAKE) == 1

    prompts = planning_prompts(run)
    assert all("name the port" not in p for p in prompts[:3])
    assert all("name the port" in p for p in prompts[3:])
    assert run.hats.calls["plan_review"] == 2


def test_a_plan_accepted_as_the_engine_died_leaves_no_count_behind(planned):
    """The engine dies between the write of the plan and the removal of the
    step's record: the plan stands and nothing is planned again."""
    run = planned(bad("leak"), good)
    write, patch = run.sup.run.write_tasks, run.sup.run.update_answers

    def planned_and_gone(**change):
        if change == {"planningStep": None}:
            raise Died
        patch(**change)

    run.sup.run.update_answers = planned_and_gone
    with pytest.raises(Died):
        run.drive()
    assert run.sup.run.read_answers()["planningStep"]["rejected"] == 1
    assert run.sup.run.write_tasks == write

    run.restart()
    assert run.drive() == "succeeded"

    assert sessions(run) == 2


# -- the answer ------------------------------------------------------------------

@pytest.mark.parametrize("note", [None, "keep to one file"])
def test_an_answer_plans_again_with_a_fresh_bound(planned, tmp_path, note):
    run = planned(*[bad("leak")] * 5, good)

    def supervisor(status):
        command = commands_of(status["inputQuestion"])[bool(note)]
        (tmp_path / "note.md").write_text(note or "")
        said = run.run_printed(command, file=str(tmp_path / "note.md"))
        assert "plans again, with a fresh bound" in said

    assert run.drive(supervisor) == "succeeded"

    assert sessions(run) == 6 and len(run.parks) == 1
    told = planning_prompts(run)[3:]
    assert all("Every leak is fixed." in prompt for prompt in told)
    assert all(("keep to one file" in prompt) == bool(note)
               for prompt in told)
    assert [e["outcome"] for e in run.events("input.answered")] == [
        "dead_end_released"]
    status = run.sup.run.read_status()
    assert "deadEnd" not in status and status["approach"] == 1


def test_a_steer_sent_to_the_parked_run_reaches_planning(planned):
    run = planned(*[bad("leak")] * 3, good)

    def supervisor(status):
        run.cli("steer", run.id, "use two tasks at most")
        assert run.sup.run.read_status()["state"] == "awaiting_input"
        run.cli("answer", run.id)

    assert run.drive(supervisor) == "succeeded"

    assert "use two tasks at most" in planning_prompts(run)[3]


def test_a_park_on_the_way_to_the_next_approach_never_goes_back(planned):
    """The supervisor replanned, and planning the next approach parks. Its old
    plan is still on disk: neither a restart over the park nor one after the
    answer works on it, and no approach is counted twice."""
    run = planned(bad("leak"), bad("leak"), bad("leak"), dies, good)
    run.sup.run.write_tasks({"version": 1, "tasks": [
        task("dead", "failed"), task("old", "pending", "dead")]})

    def replans(status):
        assert status["inputQuestion"]["deadEndKind"] == "unreachable"
        run.cli("answer", run.id, "--replan")

    run.sup.iterations_used = 1
    assert run.drive(replans) is None
    assert run.parks[-1]["approach"] == 2
    run.restart()
    assert drive_through_deaths(
        run, lambda status: run.cli("answer", run.id)) == "succeeded"

    assert run.hats.phases_seen[:6] == ["planning"] * 5 + ["worker"]
    assert run.statuses() == {"001": "completed"}
    assert run.sup.run.read_status()["approach"] == 2
    assert [d.name for d in (run.root / "approaches").iterdir()] == ["01"]


@pytest.mark.parametrize("option", [
    ("--replan",), ("--cure-rounds", "1"), ("--waive", "F1"),
    ("--secret-handled",)])
def test_there_is_nothing_to_archive_or_to_waive(planned, option):
    run = planned(bad("leak"))

    def supervisor(status):
        done = run.ctl.run("answer", run.id, *option)
        assert done.returncode != 0
        assert f"run `{ANSWER}`" in done.stderr
        raise LeftParked

    assert run.drive(supervisor) is None
    assert run.sup.run.read_status()["state"] == "awaiting_input"


def test_an_abort_ends_the_parked_run(planned):
    run = planned(bad("leak"))
    assert run.drive(lambda status: run.cli("abort", run.id)) == "aborted"
    assert sessions(run) == 3


class Unplanned(Job):
    """A run parked before any plan exists, and the restarted engine over it.
    Every plan it makes is bad."""

    def __init__(self, tmp_path, monkeypatch, capsys):
        self.calls = {"planning": 0}
        self.note = tmp_path / "note.md"
        self.note.write_text("keep to one file\n")

        def plan(sup, prompt=""):
            self.calls["planning"] += 1
            return bad("leak")(sup, prompt)

        self.run = ParkedRun(tmp_path, monkeypatch, capsys, None,
                             {"planning": [plan]}, iterations_used=0)
        self.park()

    def answer(self, status):
        self.run.cli("answer", self.run.id, "--note-file", str(self.note))


def test_a_park_before_any_plan_survives_a_restart(
        tmp_path, monkeypatch, capsys):
    job = Unplanned(tmp_path, monkeypatch, capsys)
    parked = job.run.sup.run.read_status()
    assert not job.run.sup.run.read_tasks().get("tasks")

    stands(job, parked)
    stands(job, parked)

    assert job.run.wakes() == [WAKE]


@pytest.mark.parametrize("question", ["gone", "put back"])
def test_an_answer_renews_the_bound_once_wherever_the_engine_dies(
        tmp_path, monkeypatch, capsys, question):
    """The engine dies after each write in turn that follows from the answer,
    its acceptance first. The restarted one plans three times more, with the
    note, and asks again: it neither forgets the answer nor counts it twice.
    With the question put back after the answer was spent, the park stands."""
    job = Unplanned(tmp_path, monkeypatch, capsys)
    run, parked = job.run, job.run.sup.run.read_status()
    stood = count = 0
    pending = True
    while pending:
        count += 1
        job.rewind()
        made = dies_after(run.sup, count)

        def supervisor(status):
            try:
                job.answer(status)
            except AssertionError:
                raise LeftParked from None
            if len(made) >= count:
                raise LeftParked

        assert run.drive(supervisor) is None
        pending = "answered" in run.sup.run.read_answers()
        assert job.calls == {"planning": 3}, (count, made)
        if question == "put back":
            put_back(run, parked)
            if not pending:
                stands(job, parked)
                stood += 1
                continue
        run.restart()
        assert run.drive() is None
        assert job.calls == {"planning": 6}, (count, made)
        asked = run.sup.run.read_status()["inputQuestion"]
        assert asked["questionId"] != parked["inputQuestion"]["questionId"]
        assert run.wakes() == [WAKE, WAKE], (count, made)
        assert len(run.events("input.answered")) == 1, (count, made)
        assert [r["text"] for r in run.sup.run.ruling_entries()] == [
            "keep to one file"]
        for prompt in planning_prompts(run)[-3:]:
            assert prompt.count("keep to one file") == 1, (count, made)
    assert count > 4
    assert stood or question == "gone"


def test_a_question_put_back_replaces_no_accepted_plan(planned):
    """The job writes the answered question into `status.json` once a plan is
    being worked on. The park stands, and the next answer goes on with that
    plan: nothing is planned again."""
    run = planned(*[bad("leak")] * 3, good, script={"worker": [
        reply(verdict="no_verdict"), dies, completing_worker]})

    def supervisor(status):
        run.cli("answer", run.id)

    with pytest.raises(Died):
        run.drive(supervisor)
    put_back(run, run.parks[0])
    run.restart()
    assert run.drive(supervisor) == "succeeded"

    assert len(run.parks) == 2
    assert sessions(run) == 4
    assert run.statuses() == {"001": "completed"}


# characters that JSON writes in one, two, six and twelve bytes
WIDTHS = pytest.mark.parametrize("char", ["x", '"', "\u0436", "\U0001f600"],
                                 ids=["ascii", "quote", "cyrillic", "emoji"])


@WIDTHS
def test_a_long_finding_wakes_the_supervisor_in_any_script(planned, char):
    """The callbacks skip a line over 1 MiB: the event of this park never is
    one, whatever the rejected plan is written in."""
    run = planned(bad(char * 200_000), contract_retry_max=0)

    assert run.drive() is None

    assert run.wakes() == [WAKE]
    [finding, *_] = run.parks[0]["inputQuestion"]["planFindings"]
    assert char * 4_000 in finding
    assert ANSWER in run.cli("status", run.id)


@WIDTHS
def test_a_question_holds_a_bounded_part_of_the_findings(char):
    """However much the lint found, in however many findings, the question
    says how much of it is left out."""
    for size, count in ((1, 200_000), (4_000, 400), (100_000, 3)):
        findings = [char * size] * count
        question = dead_end.planning_question(
            "parked-run", rejected=3, cut=0, last_cut="", findings=findings,
            plans=3)
        *kept, rest = question["planFindings"]
        assert kept and f"{count - len(kept)} more" in rest
        if size < 100_000:
            assert kept == findings[:len(kept)]
        else:
            [one] = kept
            assert one == char * (len(one) - 3) + "..." and len(one) > 4_000
        assert len(json.dumps(question)) < 1024 * 1024 / 4


def test_a_question_holds_findings_that_fit_as_they_are():
    findings = ["\U0001f600 first", "y" * 50_000, ""]
    assert dead_end.planning_question(
        "parked-run", rejected=1, cut=0, last_cut="", findings=findings,
        plans=1)["planFindings"] == findings
