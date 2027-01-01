"""An accepted findings answer stays on record until what it chose is on disk, so
an engine that dies at any point in between carries it out after the restart,
once, and asks nobody again. Once the engine's record says what the answer led to,
it releases no park any more, whatever question the run's own files show. What the
answer writes (waivers, a ruling, its allowances) follows the acceptance, never
precedes it.

Every node runs the whole job in this process (`tests/parklib.py`): the real
loop with scripted hats, the real API, the real `ralphctl`.
"""

from __future__ import annotations

import shutil
import threading

import pytest

from ralphd.engine import findings, pre_review_gate
from ralphd.engine.state import atomic_write_json, read_cure_lineage
from tests.component.engine.test_dead_end_parks import GraphHats, faulty_plan
from tests.covers import covers
from tests.parklib import LeftParked, ParkedRun, completing_worker, ok, task

pytestmark = covers("SPEC §4.2", reference=True)

WAIVE = ("--waive", "F1")
CURE = ("--cure-rounds", "1")
NEXT = ("--replan",)
ANSWERS = {"waive": WAIVE, "cure": CURE, "next": NEXT}

# scope of the rejection, the judge that parks the run, peer gate on
JUDGES = {
    "review": (False, "review", False),
    "review-before-the-gate": (False, "review", True),
    "gate": (False, "verdict_gate", True),
    "phase-review": (True, "review", False),
    "phase-gate": (True, "verdict_gate", True)}


class Job:
    """A parked `run`, its restarted engine, and how often its hats ran."""

    run: ParkedRun
    calls: dict[str, int]

    def park(self) -> None:
        run = self.run
        assert run.drive() is None
        self.kept = run.ctl.registry.parent / "kept"
        shutil.copytree(run.root, self.kept, symlinks=True)
        self.before = dict(self.calls), run.sup.iterations_used
        run.restart()

    def rewind(self) -> None:
        """Back to the restarted engine over the park."""
        shutil.rmtree(self.run.root)
        shutil.copytree(self.kept, self.run.root, symlinks=True)
        calls, self.run.sup.iterations_used = self.before
        self.calls.update(calls)
        self.run.restart()


class Parked(Job):
    """A run parked on a finding of `judge`, whose next verdicts all pass, and
    the restarted engine over it. The approach has no cure round left. With
    `both`, the review's finding is not curable, and the peer gate behind it
    rejects once too, with one cure round left."""

    def __init__(self, tmp_path, monkeypatch, capsys, judge: str,
                 both: bool = False):
        phased, parks, peer = JUDGES[judge]
        self.both = both
        self.rejecting = {"review", "verdict_gate"} if both else {parks}
        self.calls = {"review": 0, "verdict_gate": 0, "planning": 0}
        self.note = tmp_path / "note.md"
        self.note.write_text("the device is not needed\n")
        self.run = run = ParkedRun(
            tmp_path, monkeypatch, capsys, [task("001")],
            {"review": [self.judging("review")],
             "verdict_gate": [self.judging("verdict_gate")],
             "planning": [self.plan], "worker": [self.work]},
            max_approaches=1, cure_pass_ceiling=int(both), peer_verdict_gate=peer,
            pre_review_gate_cmd="true")
        if phased:
            doc = run.sup.run.read_tasks()
            doc["tasks"] = [task("001", phase="a"), task("002", phase="b")]
            doc["phases"] = [
                {"id": pid, "title": pid, "reviewFocus": "f", "gate": "closed",
                 "rounds": 0, "startHead": None, "records": []}
                for pid in "ab"]
            run.sup.run.write_tasks(doc)
        self.park()

    def judging(self, which: str):
        def judge(sup, prompt=""):
            self.calls[which] += 1
            if which not in self.rejecting or self.calls[which] > 1:
                return ok({"verdict": "verified"})
            out = (sup.run.findings_json_file if which == "review"
                   else sup.run.verdict_gate_findings_json_file)
            findings.write_findings_json(out, [{
                "severity": "blocking",
                "curable": not self.both or which == "verdict_gate",
                "clause": "requirement A" if which != "verdict_gate"
                or not self.both else "requirement B", "evidence": "it does not work",
                "cured_when": "A works"}])
            return ok({"verdict": "rejected", "reason": "A is missing",
                       "findings_path": out.name.replace(".json", ".md")})
        return judge

    def plan(self, sup, prompt=""):
        self.calls["planning"] += 1
        atomic_write_json(sup.run.root / "plan-proposal.json", {
            "version": 1, "tasks": [
                {"id": "101", "title": "task 101", "dependsOn": [],
                 "successCriteria": "task 101 works"}]})
        return ok({"proposal_path": "plan-proposal.json",
                   "summary": "planned"})

    @staticmethod
    def work(sup, prompt=""):
        if any(t["status"] == "in-progress"
               for t in sup.run.read_tasks()["tasks"]):
            return completing_worker(sup, prompt)
        return ok({"verdict": "plan_complete"})

    def answer(self, *argv: str):
        return lambda status: self.run.cli(
            "answer", self.run.id, *argv, "--note-file", str(self.note))

    def result(self) -> dict:
        run = self.run
        status, store = run.sup.run.read_status(), run.sup.run
        gates = status.get(pre_review_gate.STATUS_KEY) or {}
        return {
            "approach": status["approach"],
            "archived": (run.root / "approaches" / "01").exists(),
            "tasks": run.statuses(),
            "phases": [(p["gate"], p["rounds"])
                       for p in store.read_tasks().get("phases") or []],
            "rounds": (status.get("curePasses")
                       or status.get("gateCurePasses")),
            "allowance": status.get("cureRoundTopUps"),
            "cures": len(run.events("approach.cure_pass",
                                    "approach.gate_cure_pass")),
            "lineage": len(read_cure_lineage(run.root)["passes"]),
            "gates": [g["state"] for g in gates.values()],
            "waivers": [w["clause"] for w in store.waiver_entries()],
            "rulings": [r["text"] for r in store.ruling_entries()],
            "questions": len(run.events("input.parked")),
            "answers": len(run.events("input.answered")),
            "wakes": [kind for kind, _ in run.wakes()].count("input_needed")}


def expected(judge: str, answer: str) -> dict:
    """What one undisturbed answer leads to."""
    phased = JUDGES[judge][0]
    cured = answer == "cure"
    tasks = (["101"] if answer == "next" else
             ["001", "002"] if phased else ["001"])
    return {
        "approach": 2 if answer == "next" else 1, "archived": answer == "next",
        "tasks": dict.fromkeys(tasks + ["cure-01-01"] * cured, "completed"),
        "phases": ([("passed", int(cured)), ("closed", 0)]
                   if phased and answer != "next" else []),
        "rounds": {"1": 1} if cured else None,
        "allowance": {"1": 1} if cured else None,
        "cures": int(cured), "lineage": int(cured),
        "gates": ["passed"] * cured,
        "waivers": ["requirement A"] if answer == "waive" else [],
        "rulings": ["the device is not needed"],
        "questions": 1, "answers": 1, "wakes": 1}


def hats_called(answer: str) -> dict:
    """How often one undisturbed answer to the review's finding has the judges
    and the planner run, the review that raised the finding included."""
    return {"review": 1 if answer == "waive" else 2, "verdict_gate": 0,
            "planning": int(answer == "next")}


@pytest.fixture
def parked(tmp_path, monkeypatch, capsys):
    return lambda judge: Parked(tmp_path, monkeypatch, capsys, judge)


class DeadEnd(Job):
    """A run parked on its second graph fault, and the restarted engine over
    it: a bare answer replans the approach once more, and `--replan` plans the
    next."""

    def __init__(self, tmp_path, monkeypatch, capsys):
        self.calls = {"planning": 0}
        hats = GraphHats("cycle")

        def plan(sup, prompt=""):
            self.calls["planning"] += 1
            return hats.plan(sup, prompt)

        self.run = ParkedRun(
            tmp_path, monkeypatch, capsys, faulty_plan("cycle"),
            {**hats.script(), "planning": [plan]})
        self.park()

    def answer(self, *argv: str):
        return lambda status: self.run.cli("answer", self.run.id, *argv)

    def result(self) -> dict:
        run = self.run
        return {"approach": run.sup.run.read_status()["approach"],
                "archived": (run.root / "approaches" / "01").exists(),
                "tasks": run.statuses(),
                "questions": len(run.events("input.parked")),
                "answers": len(run.events("input.answered"))}


def replanned(answer: str) -> dict:
    """What one undisturbed answer to the dead end leads to."""
    return {"approach": 2 if answer == "next" else 1,
            "archived": answer == "next",
            "questions": 1, "answers": 1,
            "tasks": {"001": "completed", "002": "completed"}}


def dies_after(sup, count: int) -> list[str]:
    """The engine process dies right after the `count`-th write that follows
    from an accepted answer, its acceptance being the first: neither the loop
    nor the API does anything more. Returns the writes made so far."""
    made: list[str] = []

    def gone():
        if threading.current_thread() is threading.main_thread():
            raise LeftParked
        raise RuntimeError("the engine is gone")

    def dying(name: str):
        real = getattr(sup.run, name)

        def write(*args, **kwargs):
            if len(made) >= count:
                gone()
            if made or kwargs.get("answered"):
                made.append(name)
            result = real(*args, **kwargs)
            if len(made) >= count:
                gone()
            return result

        return write

    for name in ("write_tasks", "update_status", "emit", "update_answers",
                 "add_waiver", "add_ruling"):
        setattr(sup.run, name, dying(name))
    return made


def put_back(run, parked: dict) -> None:
    """The job writes the question that was answered into `status.json`."""
    atomic_write_json(run.root / "status.json", {
        **run.sup.run.read_status(),
        **{k: parked[k] for k in ("state", "pauseReason", "inputQuestion")}})


def stands(job, parked: dict) -> None:
    """A restart leaves that question parked and dispatches nothing."""
    calls, tasks = dict(job.calls), job.run.statuses()
    seen = len(job.run.hats.phases_seen)
    job.run.restart()
    assert job.run.drive() is None
    status = job.run.sup.run.read_status()
    assert (status["state"], status["inputQuestion"]) == (
        "awaiting_input", parked["inputQuestion"])
    assert (job.calls, job.run.statuses()) == (calls, tasks)
    assert len(job.run.hats.phases_seen) == seen
    assert "answered" not in job.run.sup.run.read_answers()


@pytest.mark.parametrize("question", ["gone", "put back"])
@pytest.mark.parametrize("judge,answer", [
    ("review", "waive"), ("review", "cure"), ("review", "next"),
    ("dead-end", "bare"), ("dead-end", "next")])
def test_an_answer_takes_effect_once_wherever_the_engine_dies(
        tmp_path, monkeypatch, capsys, judge, answer, question):
    """The engine dies after each write in turn, from the acceptance of the
    answer to its removal from the record. Over the files as they are, the
    restarted engine carries the answer out once. With the original question
    put back it does so only as long as its own record does not say what the
    answer led to: after that the park stands, a recorded cure counts once,
    and only a fresh answer goes on. No judge and no planner runs again for it,
    except that a plan which died with the engine is made anew."""
    dead_end = judge == "dead-end"
    job = (DeadEnd(tmp_path, monkeypatch, capsys) if dead_end
           else Parked(tmp_path, monkeypatch, capsys, judge))
    once = replanned(answer) if dead_end else expected(judge, answer)
    calls = {"planning": 2} if dead_end else hats_called(answer)
    argv = ANSWERS.get(answer, ())
    run, parked = job.run, job.run.sup.run.read_status()
    stood = count = 0
    pending = True
    while pending:
        count += 1
        job.rewind()
        made = dies_after(run.sup, count)

        def supervisor(status):
            try:
                job.answer(*argv)(status)
            except AssertionError:
                raise LeftParked from None
            if len(made) >= count:
                raise LeftParked

        assert run.drive(supervisor) is None
        pending = "answered" in run.sup.run.read_answers()
        ended = run.sup.run.read_status()["state"] == "succeeded"
        effective = (not pending or ended
                     or "carriedOutAnswer" in run.sup.run.read_tasks())
        at_death = dict(job.calls)
        if question == "put back":
            put_back(run, parked)
        if question == "gone" or not effective:
            run.restart()
            assert run.drive() == "succeeded", (count, made)
            assert job.result() == once, (count, made)
            assert "answered" not in run.sup.run.read_answers()
            due = dict(calls)
            if answer == "next" and not effective:
                # a planner that had run by then left no plan in the record
                due["planning"] += (at_death["planning"]
                                    - job.before[0]["planning"])
            if ended:       # a run started again after its end is reviewed
                due["review"] += 1
            assert job.calls == due, (count, made)
            continue

        stood += 1
        stands(job, parked)
        if not dead_end:
            assert job.calls == {**calls, "review": 1}, (count, made)
        if answer == "cure":
            result = job.result()
            assert {k: result[k] for k in (
                "rounds", "allowance", "cures", "lineage")} == {
                k: once[k] for k in (
                    "rounds", "allowance", "cures", "lineage")}, (count, made)
            assert result["gates"] == ["pending"]
        if answer == "next":
            assert not (run.root / "approaches" / "02").exists()
            continue
        run.restart()
        assert run.drive(job.answer(*(() if dead_end else WAIVE))) == (
            "succeeded")
        again = {"answers": 2}
        if not dead_end:
            again |= {"waivers": once["waivers"] + ["requirement A"],
                      "rulings": once["rulings"] * 2}
        assert job.result() == {**once, **again}, (count, made)
        assert job.calls == calls, (count, made)
    assert count > 5
    assert stood or question == "gone"


@pytest.mark.parametrize("question", ["gone", "put back"])
@pytest.mark.parametrize("judge", ["review-before-the-gate", "phase-gate"])
def test_a_cure_of_the_gate_an_answer_led_to_is_counted_once(
        tmp_path, monkeypatch, capsys, judge, question):
    """The answer waived the review's finding, and the peer gate behind it
    rejected on one of its own. The engine dies with that cure in the task
    record and nothing else of it done."""
    job = Parked(tmp_path, monkeypatch, capsys, judge, both=True)
    run, parked = job.run, job.run.sup.run.read_status()
    assert parked["inputQuestion"]["judge"] == "review"
    real = run.sup.run.write_tasks

    def write_tasks(data):
        real(data)
        if "taskIds" in data.get("carriedOutAnswer", {}):
            raise LeftParked

    run.sup.run.write_tasks = write_tasks
    assert run.drive(job.answer(*WAIVE)) is None
    assert job.result()["cures"] == 0

    once = {**expected(judge, "cure"), "allowance": None,
            "waivers": ["requirement A"]}
    if question == "put back":
        put_back(run, parked)
        stands(job, parked)
        once.update(answers=2, rulings=once["rulings"] * 2,
                    waivers=["requirement A"] * 2)
    run.restart()
    assert run.drive(*[job.answer(*WAIVE)] * (question == "put back")) == (
        "succeeded")
    assert job.result() == once
    # both judges once before the cure and once after it, and in a phased run
    # once more at the end
    judged = 3 if judge == "phase-gate" else 2
    assert job.calls == {
        "review": judged, "verdict_gate": judged, "planning": 0}


@pytest.mark.parametrize("judge,answer", [
    ("review", "cure"), ("review-before-the-gate", "cure"),
    ("review", "waive")])
def test_open_work_comes_before_the_judge_whose_question_was_answered(
        parked, judge, answer):
    """The engine dies right after it dropped the answer, before any work that
    the answer led to. The judge saw that work open already: it is asked again
    once the work is done, not before."""
    job = parked(judge)
    run = job.run
    if answer == "waive":       # a task that holds the end of the run back
        data = run.sup.run.read_tasks()
        data["tasks"].append(task("002", origin="steer"))
        run.sup.run.write_tasks(data)
    forget = run.sup.run.forget_answer

    def dropped(seal):
        forget(seal)
        raise LeftParked

    run.sup.run.forget_answer = dropped
    assert run.drive(job.answer(*ANSWERS[answer])) is None
    seen = len(run.hats.phases_seen)
    assert job.calls["review"] == 1

    run.restart()
    assert run.drive() == "succeeded"

    assert run.hats.phases_seen[seen] == "worker"
    assert job.calls == {
        "review": 2, "planning": 0,
        "verdict_gate": int(judge == "review-before-the-gate")}
    assert set(run.statuses().values()) == {"completed"}
    assert job.result()["cures"] == int(answer == "cure")


def dies_at(owner, name: str, when=lambda *args, **kwargs: True) -> None:
    """The engine process dies as it enters `owner.name`."""
    real = getattr(owner, name)

    def enter(*args, **kwargs):
        if when(*args, **kwargs):
            raise LeftParked
        return real(*args, **kwargs)

    setattr(owner, name, enter)


def counts_a_round(**patch) -> bool:
    return bool({"curePasses", "gateCurePasses"} & set(patch))


def halfway(sup, answer: str) -> None:
    """The engine dies between two writes of the outcome itself."""
    if answer == "cure":        # the tasks are written, the round is not
        dies_at(sup.run, "update_status", counts_a_round)
    elif answer == "next":      # archived, and planning has started
        dies_at(sup, "_one_planning_attempt")
    else:
        dies_at(sup, "_finish")
        dies_at(sup, "_mark_answer")


@pytest.mark.parametrize("answer", sorted(ANSWERS))
@pytest.mark.parametrize("judge", sorted(JUDGES))
def test_the_outcome_of_an_answer_survives_the_death_of_the_engine(
        parked, judge, answer):
    """First before anything of the outcome is done, then halfway through."""
    job = parked(judge)
    run = job.run
    dies_at(run.sup, "_carry_out_phase_input_answer" if JUDGES[judge][0]
            else "_carry_out_input_answer")
    assert run.drive(job.answer(*ANSWERS[answer])) is None
    run.restart()
    halfway(run.sup, answer)
    assert run.drive() is None
    assert "answered" in run.sup.run.read_answers()

    run.restart()
    assert run.drive() == "succeeded"

    assert job.result() == expected(judge, answer)
    assert job.calls["planning"] == int(answer == "next")
    assert "answered" not in run.sup.run.read_answers()


@pytest.mark.parametrize("judge,answer", [
    ("gate", "cure"), ("phase-review", "cure"), ("phase-review", "waive"),
    ("phase-gate", "waive")])
def test_an_outcome_on_disk_is_not_taken_twice(parked, judge, answer):
    """The engine dies after the last write of the outcome, before it drops
    the answer from the record."""
    job = parked(judge)
    run = job.run
    dies_at(run.sup, "_spend_answer")
    assert run.drive(job.answer(*ANSWERS[answer])) is None
    assert "answered" in run.sup.run.read_answers()

    run.restart()
    assert run.drive() == "succeeded"

    assert job.result() == expected(judge, answer)
    assert job.calls["planning"] == int(answer == "next")
    assert "answered" not in run.sup.run.read_answers()


@pytest.mark.parametrize("step", ["_archive_approach", "_write_composite_prd",
                                  "_step_replan"])
def test_a_replan_an_answer_chose_is_archived_whole(parked, step):
    job = parked("review")
    run = job.run
    dies_at(run.sup, step)
    assert run.drive(job.answer(*NEXT)) is None

    run.restart()
    assert run.drive() == "succeeded"

    assert job.result() == expected("review", "next")
    assert list((run.root / "approaches" / "01").glob("*findings*.json"))
    assert "requirement A" in run.sup.run.composite_prd_file.read_text()


def test_a_peer_gate_whose_verdict_died_with_the_engine_judges_again(parked):
    """The waiver sent the run on to the peer gate. Its verdict was noted and
    lost: the gate runs again, and nobody is asked about it."""
    job = parked("review-before-the-gate")
    run = job.run
    dies_at(run.sup, "_verdict_gate_approved_edge")
    assert run.drive(job.answer(*WAIVE)) is None

    run.restart()
    assert run.drive() == "succeeded"

    assert job.calls["verdict_gate"] == 2
    assert job.result() == expected("review-before-the-gate", "waive")


@pytest.mark.parametrize("answer", sorted(ANSWERS))
def test_an_answer_that_was_not_accepted_leaves_nothing_behind(parked, answer):
    """The engine dies as it accepts the answer: no waiver, no ruling and no
    allowance is there, and the question stands."""
    job = parked("review")
    run = job.run
    before = run.sup.run.read_status()

    def supervisor(status):
        def dies(**patch):
            raise RuntimeError("the engine is gone")

        run.sup.run.update_answers = dies
        run.ctl.run("answer", run.id, *ANSWERS[answer],
                    "--note-file", str(job.note))
        raise LeftParked

    assert run.drive(supervisor) is None
    status = run.sup.run.read_status()
    assert run.sup.run.waiver_entries() == run.sup.run.ruling_entries() == []
    for key in ("inputQuestion", "cureRoundTopUps", "maxApproaches"):
        assert status.get(key) == before.get(key)

    run.restart()
    assert run.drive(job.answer(*ANSWERS[answer])) == "succeeded"
    assert job.result() == expected("review", answer)


@pytest.mark.parametrize("done", [0, 1])
def test_the_writes_of_an_accepted_answer_are_made_up_for_once(parked, done):
    """The engine dies after it accepted the answer: before its waiver, or
    after the waiver and before the ruling."""
    job = parked("review")
    run = job.run

    def supervisor(status):
        def dies(*args, **kwargs):
            raise RuntimeError("the engine is gone")

        setattr(run.sup.run, ("add_waiver", "add_ruling")[done], dies)
        run.ctl.run("answer", run.id, *WAIVE, "--note-file", str(job.note))
        raise LeftParked

    assert run.drive(supervisor) is None
    assert len(run.sup.run.waiver_entries()) == done

    run.restart()
    assert run.drive() == "succeeded"

    assert job.result() == expected("review", "waive")
    answered = run.events("input.answered")[0]
    assert len(answered["waiverFiles"]) == 1
    assert answered["rulingFile"]


def test_an_answer_to_a_later_question_is_not_dropped_with_the_earlier(parked):
    """The loop drops the answer it carried out, whatever the API has accepted
    since."""
    run = parked("review").run
    run.sup.run.update_answers(answered={"seal": "the later one"})
    run.sup._carrying_out = "the earlier one"

    run.sup._spend_answer()

    assert run.sup.run.read_answers()["answered"] == {"seal": "the later one"}
