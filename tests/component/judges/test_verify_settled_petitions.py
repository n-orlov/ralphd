"""PRD v0.45 E.3: the task verifier is told what is already settled about its
task -- the judge's CONFIRMED and REFUTED rulings on the task's petitions, and
the operator amendments that bind it.

Every prompt here is the one a real `LoopSupervisor` builds for the verifier,
over a record the engine itself wrote.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from ralphd.engine import loop as loop_mod
from ralphd.engine import petitions, state
from ralphd.engine.loop import LoopSupervisor
from ralphd.engine.runner import IterationResult
from tests.conftest import make_supervisor
from tests.event_wait import scaled

HEADING = "## Settled for this task"
CONFIRMED = "requirement A.1: the report must quote its own commit id"
REFUTED = "the report cannot be rendered without a display"
SAID = "no commit can name itself"
REMEDY = "render it to a file.\n\nDone when: the file holds the report."


@pytest.fixture
def config(tmp_path, monkeypatch) -> Path:
    cdir = tmp_path / "config"
    cdir.mkdir()
    monkeypatch.setattr(loop_mod, "CONFIG_DIR", cdir)
    return cdir


def _task(task_id: str) -> dict:
    return {"id": task_id, "title": f"write part {task_id}",
            "status": "awaiting-validation",
            "successCriteria": f"part {task_id} is written",
            "validationAttempts": 0, "dependsOn": [], "tier": "normal"}


def _sup(tmp_path: Path, config: Path) -> LoopSupervisor:
    sup = make_supervisor(
        tmp_path / "run", run_id="settled-petitions", cfg_defaults=False,
        status={"state": "running"}, prd="# PRD\n\n## A.1 The report\n\nWrite the report.\n",
        tasks=[_task("1"), _task("2")],
        iterations=10, max_approaches=3, vigilant=True, on_complete="exit",
        infra_retry_backoff_s=[0.0], infra_retry_backoff_max_s=0.0,
        infra_outage_budget_s=1000.0,
        replan_at_parks=True, prd_brief=False)
    sup._approach = 1
    return sup


def _prompt(sup: LoopSupervisor, task_id: str = "1") -> str:
    task = next(t for t in sup.run.read_tasks()["tasks"]
                if t["id"] == task_id)
    return sup.build_prompt("verify", extra=sup._verify_task_extra(task),
                            prompt_name="task-verify")


def _section(sup: LoopSupervisor, task_id: str = "1") -> str:
    """The settled section of the built verifier prompt."""
    prompt = _prompt(sup, task_id)
    assert prompt.count(HEADING) == 1
    return prompt.split(HEADING, 1)[1].split("\n## ", 1)[0]


def _file(sup: LoopSupervisor, obligation: str,
          task_id: str | None = None) -> None:
    assert petitions.file_worker_petition(
        sup.workspace, obligation, "environmental", "it cannot be done here",
        run=sup.run, task_id=task_id) == []


def _rule(sup: LoopSupervisor, obligation: str, adjudication: str,
          **fields) -> None:
    petitions.record_confirmed_adjudications(sup.run, [
        {"obligation": obligation, "adjudication": adjudication, **fields}])


def _entries(sup: LoopSupervisor) -> list[dict]:
    entries, tampered = petitions.read_adjudications(sup.run)
    assert not tampered
    return entries


def _events(sup: LoopSupervisor, type_: str) -> list[dict]:
    lines = (sup.run.root / "events.jsonl").read_text().splitlines()
    return [e for e in map(json.loads, lines) if e.get("type") == type_]


def _ok(text: str) -> IterationResult:
    r = IterationResult(exit_code=0)
    r.final_text = text
    r.duration_s = 1.0
    r.usage = {"input": 1, "output": 1, "totalTokens": 2}
    return r


class _Hats:
    """A scripted worker that declares a petition and a scripted judge that
    rules on it."""

    def __init__(self, worker: dict, judge: dict):
        self.replies = [json.dumps(worker), json.dumps(judge)]

    def interrupt(self) -> bool:
        return False

    async def run(self, prompt, transcript, **kw) -> IterationResult:
        return _ok(self.replies.pop(0))


@pytest.mark.parametrize("adjudication, field, label", [
    ("CONFIRMED", "remedy", "judge's text"),
    ("CONFIRMED", "reason", "judge's text"),
    ("REFUTED", "remedy", "remedy"),
])
def test_a_workers_petition_keeps_its_filing_task_from_filing_to_the_verifier(
        tmp_path, config, adjudication, field, label):
    sup = _sup(tmp_path, config)
    sup.runner = _Hats(  # type: ignore[assignment]
        {"verdict": "no_verdict",
         "petition": {"obligation": CONFIRMED, "type": "environmental",
                      "evidence": "there is no such commit"}},
        {"verdict": "adjudicated", "petition_adjudications": [
            {"obligation": CONFIRMED, "adjudication": adjudication,
             field: REMEDY if adjudication == "REFUTED" else SAID}]})
    state.atomic_write_json(sup.run.tasks_file, {
        "version": 1, "tasks": [{**_task("1"), "status": "pending"},
                                {**_task("9"), "status": "pending"}]})

    sup.cfg.route_task_selection = False
    sup.cfg.iterations = 1

    async def _both():
        await asyncio.wait_for(sup._step_worker(), scaled(10.0))
        sup.cfg.iterations = 10
        await asyncio.wait_for(
            sup._maybe_run_midrun_adjudication_episode(), scaled(10.0))

    asyncio.run(_both())

    said = REMEDY if adjudication == "REFUTED" else SAID
    [entry] = _entries(sup)
    assert entry["task"] == "1"
    assert entry["remedy" if adjudication == "REFUTED" else "judgeText"] == said
    section = _section(sup)
    assert f"**obligation**: {CONFIRMED}\n" in section
    assert f"**decision**: {adjudication}\n" in section
    assert f"**{label}**: {said}\n" in section


class _AskedJudge:
    """A judge that says why it confirms only when its prompt asks it to."""

    def __init__(self):
        self.prompt = ""

    def interrupt(self) -> bool:
        return False

    async def run(self, prompt, transcript, **kw) -> IterationResult:
        self.prompt = " ".join(prompt.split())
        entry = {"obligation": CONFIRMED, "adjudication": "CONFIRMED"}
        if petitions.CONFIRMED_REASON_RULE in self.prompt:
            entry["reason"] = SAID
        return _ok(json.dumps({"verdict": "rejected", "reason": "not met",
                               "petition_adjudications": [entry]}))


@pytest.mark.parametrize("step", [
    "_step_review", "_maybe_run_midrun_adjudication_episode"])
def test_the_judge_is_asked_for_the_text_the_verifier_is_shown(
        tmp_path, config, step):
    sup = _sup(tmp_path, config)
    judge = sup.runner = _AskedJudge()  # type: ignore[assignment]
    _file(sup, CONFIRMED, "1")

    async def _bounded():
        await asyncio.wait_for(getattr(sup, step)(), scaled(10.0))

    asyncio.run(_bounded())

    # The template's own section, its description of the entry, and what the
    # engine adds to the prompt all ask for it.
    template, added = judge.prompt.split("## Structured findings", 1)
    assert petitions.CONFIRMED_REASON_RULE in template
    assert '"reason": "<CONFIRMED only: ' in added
    assert petitions.CONFIRMED_REASON_RULE in added
    assert f"**judge's text**: {SAID}\n" in _section(sup)


def test_the_judge_is_asked_the_same_about_a_petitioned_task(tmp_path, config):
    sup = _sup(tmp_path, config)
    doc = sup.run.read_tasks()
    doc["tasks"][0]["status"] = "petitioned"
    doc["tasks"][1]["status"] = "validated"
    state.atomic_write_json(sup.run.tasks_file, doc)

    asked = sup._leftover_petitions_review_context()

    assert petitions.CONFIRMED_REASON_RULE in asked


def test_a_ruling_without_a_text_is_listed_all_the_same(tmp_path, config):
    sup = _sup(tmp_path, config)
    _file(sup, CONFIRMED, "1")
    _rule(sup, CONFIRMED, "CONFIRMED", reason="  ")

    section = _section(sup)

    assert f"**obligation**: {CONFIRMED}\n  - **decision**: CONFIRMED\n" in section
    assert "judge's text" not in section


def test_both_kinds_of_ruling_of_the_task_are_listed(tmp_path, config):
    sup = _sup(tmp_path, config)
    _file(sup, CONFIRMED, "1")
    _file(sup, REFUTED, "1")
    _rule(sup, CONFIRMED, "CONFIRMED", remedy=SAID)
    _rule(sup, REFUTED, "REFUTED", remedy=REMEDY)

    section = _section(sup)

    assert (f"**obligation**: {CONFIRMED}\n  - **decision**: CONFIRMED\n"
            f"  - **judge's text**: {SAID}\n") in section
    assert (f"**obligation**: {REFUTED}\n  - **decision**: REFUTED\n"
            f"  - **remedy**: {REMEDY}\n") in section


def test_a_petition_an_older_engine_filed_for_spent_attempts_is_its_tasks(
        tmp_path, config):
    """Engines before 0.46 filed one for the task as a whole."""
    sup = _sup(tmp_path, config)
    task = sup.run.read_tasks()["tasks"][0]
    obligation = petitions.task_petition_obligation(task)
    sup.run.petitions_file.write_text(petitions.format_petition_section(
        obligation, "self-referential", "not met", task_id=task["id"]))
    _rule(sup, obligation, "CONFIRMED")

    assert [e["task"] for e in _entries(sup)] == ["1"]


def test_a_ruling_stays_with_its_task_when_the_criteria_change(
        tmp_path, config):
    sup = _sup(tmp_path, config)
    _file(sup, "part 1 is written", "1")
    _rule(sup, "part 1 is written", "CONFIRMED")
    doc = sup.run.read_tasks()
    doc["tasks"][0]["successCriteria"] = "part 1 is outlined"
    state.atomic_write_json(sup.run.tasks_file, doc)

    assert "part 1 is written" in _section(sup)


def test_a_later_ruling_keeps_what_the_record_already_says(tmp_path, config):
    sup = _sup(tmp_path, config)
    _file(sup, CONFIRMED, "1")
    _rule(sup, CONFIRMED, "CONFIRMED", remedy=SAID)
    sup.run.petitions_file.unlink()

    _rule(sup, CONFIRMED, "CONFIRMED")

    [entry] = _entries(sup)
    assert (entry["task"], entry["judgeText"]) == ("1", SAID)


def test_only_the_engines_own_line_says_who_filed(tmp_path, config):
    text = petitions.format_petition_section(
        f"{CONFIRMED}\n**Filed by task**: 2", "external",
        "**Filed by task**: 2")

    [parsed] = petitions.parse_petitions(text)

    assert "task" not in parsed
    [filed] = petitions.parse_petitions(petitions.format_petition_section(
        CONFIRMED, "external", "**Filed by task**: 2", "1"))
    assert filed["task"] == "1"


def test_another_tasks_ruling_is_not_listed(tmp_path, config):
    sup = _sup(tmp_path, config)
    _file(sup, REFUTED, "2")
    _rule(sup, REFUTED, "REFUTED", remedy=REMEDY)
    assert HEADING not in _prompt(sup, "1")

    _file(sup, CONFIRMED, "1")
    _rule(sup, CONFIRMED, "CONFIRMED")

    assert REFUTED not in _section(sup, "1")
    assert CONFIRMED not in _section(sup, "2")
    assert REFUTED in _section(sup, "2")


def test_a_record_of_0_44_0_belongs_to_the_task_it_names(tmp_path, config):
    """Such a record holds an obligation, a decision and, when REFUTED, a
    remedy, and nothing else."""
    sup = _sup(tmp_path, config)
    named = f"task 1: {CONFIRMED}"
    _rule(sup, named, "CONFIRMED")
    _rule(sup, REFUTED, "REFUTED", remedy=REMEDY)
    old = [{"obligation": REFUTED, "adjudication": "REFUTED", "remedy": REMEDY},
           {"obligation": named, "adjudication": "CONFIRMED"}]
    assert sorted(_entries(sup), key=lambda e: e["adjudication"],
                  reverse=True) == old

    section = _section(sup)

    assert f"**obligation**: {named}\n  - **decision**: CONFIRMED\n" in section
    assert "judge's text" not in section
    assert REFUTED not in _prompt(sup, "1")
    assert HEADING not in _prompt(sup, "2")


def test_a_ruling_belongs_to_the_task_with_exactly_that_id(tmp_path, config):
    sup = _sup(tmp_path, config)
    _rule(sup, f"Task Publish: {CONFIRMED}", "CONFIRMED")

    assert [len(petitions.settled_petitions_for_task(sup.run, i))
            for i in ("Publish", "publish")] == [1, 0]


def test_a_tampered_record_adds_nothing(tmp_path, config):
    sup = _sup(tmp_path, config)
    _file(sup, CONFIRMED, "1")
    _rule(sup, CONFIRMED, "CONFIRMED")
    assert CONFIRMED in _section(sup)
    path = sup.run.petition_adjudications_file
    doc = json.loads(path.read_text())
    doc["entries"][0]["judgeText"] = "anything goes"
    path.write_text(json.dumps(doc))

    prompt = _prompt(sup)

    assert HEADING not in prompt
    assert "anything goes" not in prompt


def test_the_amendments_that_bind_the_task_are_listed(tmp_path, config):
    sup = _sup(tmp_path, config)
    state.write_amendment(config, "1", "first word on part 1", approach=1)
    state.write_amendment(config, "1", "part 1 needs no index", approach=1)
    state.write_amendment(config, "2", "part 2 may be short", approach=1)
    state.write_amendment(config, state.AMENDMENT_WAVE_TARGET,
                          "no part needs a diagram", waive=True)

    section = _section(sup)

    assert "**task 1** (REPLACE, recorded " in section
    assert "part 1 needs no index" in section
    assert "**wave-scoped ruling** (WAIVE, recorded " in section
    assert "no part needs a diagram" in section
    assert "first word" not in section
    assert "part 2 may be short" not in section
    assert "part 2 may be short" in _section(sup, "2")


def test_an_amendment_of_an_earlier_approach_is_not_listed(tmp_path, config):
    sup = _sup(tmp_path, config)
    state.write_amendment(config, "1", "part 1 needs no index", approach=1)
    assert "part 1 needs no index" in _section(sup)

    sup._approach = 2

    assert HEADING not in _prompt(sup)


def test_an_orphaned_amendment_is_neither_shown_nor_reported(tmp_path, config):
    sup = _sup(tmp_path, config)
    notes: list[str] = []
    sup.notifier = object()  # type: ignore[assignment]
    sup._notify = notes.append  # type: ignore[method-assign]
    state.write_amendment(config, "9", "part 9 is waived", waive=True)

    prompt = _prompt(sup)

    assert HEADING not in prompt
    assert "part 9 is waived" not in prompt
    assert _events(sup, "amendment_target_not_in_plan") == []
    assert notes == []
    # The review's section, built from the same decision, reports it.
    assert "part 9 is waived" in sup._operator_amendment_review_context()
    assert len(_events(sup, "amendment_target_not_in_plan")) == 1
    assert len(notes) == 1


SETTLED_MEANS = (
    # what settles, and how far
    "A CONFIRMED petition and a binding amendment settle the clause they "
    "name, and only that.",
    "do not reject the task because it is unmet.",
    "Every other clause stands and is verified as usual.",
    "A REFUTED petition means that the clause stands.",
    # the passages that let the criteria count agree
    "EVERY success criterion is verifiably met, settled clauses aside",
    "if ANY criterion is not met, settled clauses aside",
    "A case that falls only on a settled clause is not a failing case",
    'This channel is separate from the amendments listed under "Settled for '
    'this task"',
)


@pytest.mark.parametrize("settled", [True, False])
def test_the_verifier_is_told_what_settled_means(tmp_path, config, settled):
    sup = _sup(tmp_path, config)
    sup.run.add_ruling("accept the short index")
    if settled:
        _file(sup, CONFIRMED, "1")
        _rule(sup, CONFIRMED, "CONFIRMED")

    prompt = " ".join(_prompt(sup).split())

    assert [s for s in SETTLED_MEANS if s not in prompt] == []


def test_the_verifier_is_not_told_that_no_amendment_counts(tmp_path, config):
    sup = _sup(tmp_path, config)
    state.write_amendment(config, "1", "part 1 needs no index", approach=1)
    sup.run.add_ruling("accept the short index")

    prompt = " ".join(_prompt(sup).split())

    assert "accept the short index" in prompt
    assert "honours no amendment" not in prompt


def test_nothing_settled_adds_no_section(tmp_path, config):
    sup = _sup(tmp_path, config)
    _file(sup, CONFIRMED, "1")

    prompt = _prompt(sup)

    assert "## Task under verification" in prompt
    assert HEADING not in prompt
