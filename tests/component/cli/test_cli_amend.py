"""PRD v0.46 R3.1 and R3.5 to R3.8, the host's half: `ralphctl amend` records
one bound ruling about a task, or refuses and writes nothing.

The run's record is `record/tasks.json` in its config directory; no engine is
up unless a test starts one.
"""

from __future__ import annotations

import concurrent.futures
import io
import json
import os
import shlex
from pathlib import Path

import pytest

from ralphd.cli import main as cli_main
from ralphd.engine import state
from tests.component.cli.test_cli_docker import ctl  # noqa: F401  (fixture)
from tests.component.judges.test_amend_status_at_the_door import _RealEngine
from tests.component.judges.test_operator_ruling import ralphctl
from tests.covers import covers
from tests.endpoint_seed import seed_endpoint

pytestmark = covers("SPEC §10.4")

RUN = "tst-amend"
CRITERIA = ("The export holds  every row of `data.csv`.\n"
            "It opens offline. The file is under 1 MB.")
CLAUSES = ["The export holds every row of `data.csv`", "It opens offline",
           "The file is under 1 MB"]


def petition(pid="P1", task="001", **over) -> dict:
    return {"id": pid, "approach": 1, "task": task, "type": "environmental",
            "obligation": "it opens offline", "evidence": "no viewer here",
            "state": "open", **over}


class AmendedRun:
    def __init__(self, ctl, status="petitioned", *petitions, approach=1,
                 criteria=CRITERIA):
        self.ctl = ctl
        self.cdir = ctl.registry / "configs" / RUN
        self.rdir = ctl.registry / "runs" / RUN
        (self.cdir / "record").mkdir(parents=True)
        self.rdir.mkdir(parents=True)
        self.status(approach=approach)
        self.record(status, *petitions, criteria=criteria)

    def status(self, **fields) -> None:
        state.atomic_write_json(self.rdir / "status.json",
                                {"runId": RUN, "state": "running", **fields})

    def record(self, status, *petitions, criteria=CRITERIA) -> None:
        self.doc = {"version": 1, "petitions": list(petitions), "tasks": [
            {"id": "001", "title": "export", "status": status,
             "successCriteria": criteria},
            {"id": "002", "title": "other", "status": "pending",
             "successCriteria": "It is there."}]}
        for where in (self.cdir / "record", self.rdir):
            state.atomic_write_json(where / "tasks.json", self.doc)

    def event(self, **event) -> None:
        with open(self.rdir / "events.jsonl", "a") as f:
            f.write(json.dumps({"id": 1, "ts": "2026-01-01T00:00:00Z",
                                "source": "operator", **event}) + "\n")

    def amend(self, *argv, task="001"):
        return self.ctl.run("amend", RUN, *([task] if task else []), *argv)

    def files(self) -> list[str]:
        adir = self.cdir / "amendments"
        return sorted(p.name for p in adir.iterdir()) if adir.is_dir() else []

    def entries(self) -> list[dict]:
        return state.amendment_entries(self.cdir)

    def recorded(self, *argv, **kw) -> dict:
        """The one ruling that this command adds."""
        before = self.files()
        res = self.amend(*argv, **kw)
        assert res.returncode == 0, res.stderr
        assert len(self.files()) == len(before) + 1, res.stdout
        return self.entries()[-1]

    def refused(self, *argv, **kw) -> str:
        """What the command says when it refuses and writes nothing."""
        before = self.files()
        res = self.amend(*argv, **kw)
        assert res.returncode == 2, (res.stdout, res.stderr)
        assert self.files() == before
        return res.stderr


@pytest.fixture
def run_of(ctl):  # noqa: F811
    return lambda *a, **kw: AmendedRun(ctl, *a, **kw)


# -- R3.1: the forms ----------------------------------------------------------

NEW = "The export holds the first ten rows."
FORMS = {
    "text": ([NEW], "replace", NEW, None),
    "file": (["--file", "{file}"], "replace", NEW, None),
    "stdin": ([], "replace", NEW, None),
    "clause": (["--clause", "It opens\n offline.", "It opens online."],
               "clause", "It opens online.", "It opens offline."),
    "clause-file": (["--clause", "It opens offline", "--file", "{file}"],
                    "clause", NEW, "It opens offline"),
    "clause-waive": (["--clause", "It opens offline", "--waive", "no viewer"],
                     "clause-waive", "no viewer", "It opens offline"),
    "waive": (["--waive", "not needed"], "waive", "not needed", None),
    "reopen": (["--reopen", "there is a viewer"], "as-written",
               "there is a viewer", None),
    "reopen-file": (["--reopen", "--file", "{file}"], "reopen", NEW, None),
}


@pytest.mark.parametrize("status", ["petitioned", "failed", "skipped"])
@pytest.mark.parametrize("form", list(FORMS))
def test_each_form_is_recorded_with_what_it_is_bound_to(
        run_of, tmp_path, monkeypatch, form, status):
    argv, mode, text, clause = FORMS[form]
    ruling = tmp_path / "ruling.md"
    ruling.write_text(NEW + "\n")
    asked = [petition("P3")] if status == "petitioned" else []
    run = run_of(status, *asked, approach=2)
    monkeypatch.setattr("sys.stdin", io.StringIO(NEW if form == "stdin" else ""))
    got = run.recorded(*(a.format(file=ruling) for a in argv),
                       *(["--petition", "P3"] if asked else []))

    assert (got["taskId"], got["approach"], got["mode"], got["text"]) == (
        "001", 2, mode, text)
    assert (got.get("petition"), got.get("clause")) == (
        "P3" if asked else None, clause)
    assert got["waive"] is (form == "waive")
    head = (run.cdir / "amendments" / got["file"]).read_text().split("\n\n")[0]
    wanted = [f"task: 001\nmode: {mode}\napproach: 2\n"]
    wanted += ["petition: P3\n"] if asked else []
    wanted += [f"clause: {clause}\n"] if clause else []
    assert head.startswith("".join(wanted) + "ts: ")


@pytest.mark.parametrize("target", ["validated", "skipped"])
def test_status_is_for_a_petitioned_task_only(run_of, target):
    run = run_of("petitioned", petition())
    got = run.recorded("--status", target, "--petition", "P1", "as agreed")
    assert (got["mode"], got["status"], got["petition"]) == (
        "status", target, "P1")
    for status in ("failed", "skipped", "pending", "in-progress", "validated"):
        run.record(status)
        assert "petitioned" in run.refused("--status", target, "as agreed")


@pytest.mark.parametrize("status", [
    "pending", "in-progress", "awaiting-validation", "validated"])
def test_a_task_in_another_state_takes_new_criteria_and_no_reopen(run_of, status):
    run = run_of(status)
    assert run.recorded(NEW)["mode"] == "replace"
    assert run.recorded("--clause", CLAUSES[1], "It opens.")["mode"] == "clause"
    assert run.recorded("--clause", CLAUSES[2], "--waive", "why")[
        "mode"] == "clause-waive"
    assert run.recorded("--waive", "why")["mode"] == "waive"
    for argv in (["a reason"], ["--file", __file__]):
        assert f"'{status}'" in run.refused("--reopen", *argv)


@pytest.mark.parametrize("argv", [
    ["--reopen"], ["--reopen", "--waive", "x"], ["--reopen", "--clause", "x", "y"],
    ["--reopen", "--file", __file__, "and a reason"],
    ["--clause", "x", "--status", "skipped"], ["--clause", "x", "--wave", "y"],
    ["--clause", "x", "--force", "y"], ["--clause", " ", "y"],
    ["--list", "--clause", "x"], ["--list", "--petition", "P1"],
], ids=" ".join)
def test_options_that_do_not_go_together_record_nothing(run_of, argv):
    assert run_of("failed").refused(*argv)


# -- R3.5: a ruling is bound to its petition ----------------------------------

@pytest.mark.parametrize("argv,text", [
    (["a 'quoted' text"], "a 'quoted' text"), (["--waive", "why"], "why"),
    (["--reopen", "why"], "why"), (["--status", "skipped"], ""),
    (["--clause", "It opens offline", "It opens."], "It opens."),
    (["--clause", "It opens offline", "--waive", "why", "--approach", "1"], "why"),
    (["--reopen", "--file", __file__], Path(__file__).read_text().strip()),
], ids=["text", "waive", "reopen", "status", "clause", "clause-waive", "file"])
def test_a_command_without_the_petition_prints_itself_with_the_id(
        run_of, argv, text):
    run = run_of("petitioned", petition("P1", state="closed"), petition("P2"),
                 petition("P3", task="002"))
    said = run.refused(*argv)
    printed = [ln.strip() for ln in said.splitlines()
               if ln.strip().startswith("ralphctl amend")]
    assert len(printed) == 1, said

    words = shlex.split(printed[0])[1:]
    res = run.ctl.run(*words)

    assert res.returncode == 0, res.stderr
    [got] = run.entries()
    assert (got["petition"], got["text"]) == ("P2", text)


def test_an_older_task_with_two_open_petitions_gets_a_command_for_each(run_of):
    run = run_of("petitioned", petition("P1"), petition("P2"))
    said = run.refused("--waive", "why")
    assert "--petition P1 why" in said and "--petition P2 why" in said
    assert run.recorded("--waive", "why", "--petition", "P2")["petition"] == "P2"


@pytest.mark.parametrize("named,why", [
    ("P9", "not one of this run's"), ("P2", "about task 002")])
def test_a_petition_of_another_task_or_of_none_is_refused(run_of, named, why):
    run = run_of("petitioned", petition("P1"), petition("P2", task="002"))
    assert why in run.refused(NEW, "--petition", named)


# -- R3.1: one whole clause, once ---------------------------------------------

@pytest.mark.parametrize("clause", [
    "It opens", "opens offline", "It opens offline. The file is under 1 MB",
    "it opens offline", "It opens online",
])
def test_what_is_no_whole_clause_is_refused_with_the_clauses(run_of, clause):
    said = run_of("failed").refused("--clause", clause, "x")
    assert "is not one whole clause" in said
    for n, one in enumerate(CLAUSES, 1):
        assert f"  {n}. {one}\n" in said


def test_a_clause_that_stands_there_twice_is_refused(run_of):
    run = run_of("failed", criteria="1. It runs.\n2. It stops.\n3. It  runs")
    said = run.refused("--clause", "It runs", "--waive", "why")
    assert "stands 2 times" in said and "  2. It stops\n" in said
    assert run.recorded("--clause", "It stops", "It halts.")["clause"] == "It stops"


def test_the_clause_itself_is_no_new_clause(run_of):
    said = run_of("failed").refused("--clause", CLAUSES[1], "It  opens offline.")
    assert "--reopen" in said


# -- R3.6: mistakes -----------------------------------------------------------

def test_a_ruling_on_a_closed_petition_is_refused(run_of):
    run = run_of("pending", petition("P1", state="waived", ruling="004-001.md"))
    said = run.refused("--reopen", "why", "--petition", "P1")
    assert "P1" in said and "waived" in said and "004-001.md" in said


@pytest.mark.parametrize("force", [[], ["--force"]], ids=["plain", "force"])
def test_a_ruling_for_an_older_approach_is_refused(run_of, force):
    run = run_of("failed", approach=3)
    said = run.refused(NEW, "--approach", "2", *force)
    assert "approach 2 is over" in said and "approach 3" in said
    assert run.recorded(NEW, "--approach", "3")["approach"] == 3


def test_a_task_outside_the_plan_takes_only_text_by_force(run_of):
    run = run_of("failed")
    for argv in ([NEW], ["--waive", "why"]):
        assert "not in this run's current plan" in run.refused(*argv, task="009")
        assert run.recorded(*argv, "--force", task="009")["taskId"] == "009"
    for argv in (["--reopen", "why"], ["--status", "skipped"],
                 [NEW, "--petition", "P1"]):
        assert "not in this run's current plan" in run.refused(
            *argv, "--force", task="009")


# -- R3.6: repeats ------------------------------------------------------------

REPEATED = [["--waive", "why"], [NEW], ["--clause", CLAUSES[1], "It opens."],
            ["--clause", CLAUSES[1], "--waive", "why"], ["--reopen", "why"],
            ["--reopen", "--file", __file__], ["--status", "skipped", "why"]]


def _closed(run: AmendedRun, status: str, **criteria) -> str:
    """What the engine leaves once it applied the newest ruling."""
    file = run.entries()[-1]["file"]
    run.record(status, petition(state="ruled", ruling=file), **criteria)
    return file


@pytest.mark.parametrize("argv", REPEATED, ids=" ".join)
def test_a_repeated_command_says_that_the_ruling_was_applied(run_of, argv):
    run = run_of("petitioned", petition())
    argv = [*argv, "--petition", "P1"]
    run.recorded(*argv)

    waiting = run.amend(*argv)
    assert waiting.returncode == 0, waiting.stderr
    assert "already recorded: 001-001.md" in waiting.stdout

    _closed(run, "pending", criteria="Nothing of it is left.")
    again = run.amend(*argv)
    assert again.returncode == 0, again.stderr
    assert "already applied: 001-001.md" in again.stdout
    assert run.files() == ["001-001.md"]
    said = json.loads(run.ctl.run("--json", "amend", RUN, "001", *argv).stdout)
    assert (said["file"], said["alreadyApplied"]) == ("001-001.md", True)


def test_a_recorded_ruling_that_something_else_forestalled_is_no_repeat(run_of):
    run = run_of("petitioned", petition())
    run.recorded("--waive", "why", "--petition", "P1")
    run.record("pending", petition(state="replanned"))
    assert "replanned" in run.refused("--waive", "why", "--petition", "P1")


def test_another_ruling_on_the_applied_petition_is_no_repeat(run_of):
    run = run_of("petitioned", petition())
    run.recorded("--waive", "why", "--petition", "P1")
    _closed(run, "skipped")
    assert "001-001.md" in run.refused("--waive", "other", "--petition", "P1")


def test_the_same_words_are_a_new_ruling_once_the_task_failed_again(run_of):
    run = run_of("failed")
    run.recorded("--reopen", "why")
    run.event(type="task.reopened", taskId="001", file="001-001.md")
    run.record("pending")
    assert "already applied" in run.amend("--reopen", "why").stdout

    run.record("failed")
    assert run.recorded("--reopen", "why")["file"] == "002-001.md"


def test_an_earlier_change_of_a_clause_is_a_repeat_after_a_later_one(run_of):
    run = run_of("failed")
    first = ["--clause", CLAUSES[1], "It opens."]
    run.recorded(*first)
    run.recorded("--clause", CLAUSES[2], "The file is small.")
    run.event(type="task.reopened", taskId="001", file="001-001.md")
    run.record("pending", criteria="It opens. The file is small.")
    res = run.amend(*first)
    assert res.returncode == 0, res.stderr
    assert "already applied: 001-001.md" in res.stdout and len(run.files()) == 2


@pytest.mark.parametrize("status", ["pending", "failed"])
@pytest.mark.parametrize("new", [["It opens."], ["--waive", "why"]], ids=" ".join)
def test_an_applied_change_of_a_clause_stays_a_repeat_once_the_clause_is_gone(
        run_of, new, status):
    run = run_of("failed")
    change = ["--clause", CLAUSES[1], *new]
    run.recorded(*change)
    run.event(type="task.reopened", taskId="001", file="001-001.md")
    run.record(status, criteria="It opens. The file is small.")
    res = run.amend(*change)
    assert res.returncode == 0, res.stderr
    assert "already applied: 001-001.md" in res.stdout and len(run.files()) == 1


@pytest.mark.parametrize("named", [[], ["--petition", "P1"]], ids=["plain", "petition"])
@pytest.mark.parametrize("argv,left,says", [
    (["--clause", CLAUSES[1], "It opens."], ("petitioned", "It is there."),
     "1. It is there"),
    (["--clause", CLAUSES[1], "--waive", "why"], ("failed", "It is there."),
     "1. It is there"),
    (["--clause", CLAUSES[1], "It opens."],
     ("petitioned", "It opens offline. It opens offline."), "stands 2 times"),
    (["--status", "skipped", "as agreed"], ("failed", CRITERIA),
     "task 001 is 'failed'"),
    (["--status", "validated", "as agreed"], ("pending", CRITERIA),
     "task 001 is 'pending'"),
    (["--reopen", "why"], ("running", CRITERIA), "task 001 is 'running'"),
    (["--reopen", "--file", __file__], ("validated", CRITERIA),
     "task 001 is 'validated'"),
], ids=["clause", "clause-waive", "clause-twice", "skipped", "validated",
        "reopen", "reopen-file"])
def test_a_repeat_that_waits_is_checked_against_the_task_as_it_is_now(
        run_of, argv, left, says, named):
    waits = [petition()] if named else []
    run = run_of("petitioned", *waits)
    run.recorded(*argv, *named)
    status, criteria = left
    run.record(status, *waits, criteria=criteria)
    said = run.refused(*argv, *named)
    assert says in said and "nothing was recorded" in said


def test_the_same_criteria_are_a_new_ruling_after_others(run_of):
    run = run_of("failed")
    for text in (NEW, "Something else.", NEW):
        run.recorded(text)


def test_what_the_engine_refused_can_be_ruled_again(run_of):
    run = run_of("failed")
    run.recorded("--reopen", "why")
    run.event(type="amendment.refused", taskId="001", file="001-001.md",
              reason="it was running", mode="reopen")
    assert run.recorded("--reopen", "why")["file"] == "002-001.md"


def test_writers_at_the_same_time_get_a_file_each(tmp_path):
    texts = [f"ruling {n}" for n in range(24)]
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        files = list(pool.map(
            lambda text: state.write_amendment(tmp_path, "001", text), texts))
    assert sorted(files) == [f"{n:03d}-001.md" for n in range(1, 25)]
    assert sorted(e["text"] for e in state.amendment_entries(tmp_path)) == sorted(texts)


def test_commands_at_the_same_time_get_a_file_each(run_of):
    run = run_of("failed")
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        done = list(pool.map(lambda n: ralphctl(
            run.ctl.registry, "amend", RUN, "001", f"It holds {n} rows."), range(4)))
    assert [r.returncode for r in done] == [0] * 4
    assert run.files() == [f"{n:03d}-001.md" for n in range(1, 5)]


# -- R3.7: the supervisor's text is not linted into a refusal -----------------

@pytest.mark.parametrize("argv", [
    ["Every file is fine."], ["--clause", CLAUSES[1], "Every file is fine."]],
    ids=["whole", "clause"])
def test_text_that_breaks_a_lint_rule_is_recorded_with_a_note(run_of, argv):
    run = run_of("failed")
    res = run.amend(*argv)
    assert res.returncode == 0, res.stderr
    assert "note:" in res.stderr and "unenumerated-quantifier" in res.stderr
    assert run.entries()[-1]["text"] == "Every file is fine."


@pytest.mark.parametrize("argv", [
    [NEW], ["--waive", "Every file is fine."], ["--reopen", "Every file is fine."],
    ["--clause", CLAUSES[1], "It opens."]], ids=" ".join)
def test_a_reason_and_a_sound_text_get_no_note(run_of, argv):
    res = run_of("failed").amend(*argv)
    assert res.returncode == 0 and "note:" not in res.stderr


# -- the kept options ---------------------------------------------------------

def _applied_by_event(run):
    run.event(type="task.reopened", taskId="001", file="001-001.md")


def _applied_by_petition(run):
    _closed(run, "pending")


@pytest.mark.parametrize("apply,argv", [
    (_applied_by_event, ["--reopen", "--file", __file__]),
    (_applied_by_petition, [NEW, "--petition", "P1"])], ids=["event", "petition"])
@pytest.mark.parametrize("target", [["--to", "002"], ["--wave"]], ids=" ".join)
def test_an_applied_ruling_cannot_be_repointed(run_of, apply, argv, target):
    run = run_of("petitioned", *([petition()] if "--petition" in argv else []))
    run.recorded(*argv)
    apply(run)
    assert "already applied" in run.refused("--repoint", "1", *target, task=None)


@pytest.mark.parametrize("target,file", [
    (["--to", "002"], "001-002.md"), (["--wave"], "001-WAVE.md")],
    ids=["task", "wave"])
@pytest.mark.parametrize("form", list(FORMS))
def test_a_ruling_that_waits_is_repointed_whatever_it_is(
        run_of, tmp_path, monkeypatch, form, target, file):
    argv, mode, text, clause = FORMS[form]
    ruling = tmp_path / "ruling.md"
    ruling.write_text(NEW)
    run = run_of("petitioned", petition())
    for where in (run.cdir / "record", run.rdir):
        run.doc["tasks"][1]["successCriteria"] = CRITERIA
        state.atomic_write_json(where / "tasks.json", run.doc)
    monkeypatch.setattr("sys.stdin", io.StringIO(NEW if form == "stdin" else ""))
    was = run.recorded(*(a.format(file=ruling) for a in argv),
                       "--petition", "P1")

    res = run.amend("--repoint", "1", *target, task=None)

    assert res.returncode == 0, res.stderr
    assert run.files() == [file]
    [got] = run.entries()
    assert (got["mode"], got["text"], got.get("clause")) == (mode, text, clause)
    assert (got["approach"], got["ts"]) == (was["approach"], was["ts"])
    # It answers P1 no more: that is a petition of the task it left.
    assert "petition" not in got
    assert "petition P1 of task 001 is still open" in res.stdout


def test_a_ruling_is_repointed_onto_an_open_petition_by_naming_it(run_of):
    run = run_of("petitioned", petition(), petition("P2", task="002"))
    run.recorded("Text for a task that is gone.", "--force", task="009")
    run.recorded(NEW, "--petition", "P1")
    for seq, task, pid in (("1", "001", "P1"), ("2", "002", "P2")):
        said = run.refused("--repoint", seq, "--to", task, task=None)
        [printed] = [ln.strip() for ln in said.splitlines()
                     if ln.strip().startswith("ralphctl amend")]
        assert "stdin" not in printed
        res = run.ctl.run(*shlex.split(printed)[1:])
        assert res.returncode == 0, res.stderr
        got = run.entries()[int(seq) - 1]
        assert (got["taskId"], got["petition"]) == (task, pid)
    assert run.files() == ["001-001.md", "002-002.md"]


def test_a_ruling_repointed_to_its_own_task_keeps_its_petition(run_of):
    run = run_of("petitioned", petition())
    got = run.recorded(NEW, "--petition", "P1")
    res = run.amend("--repoint", "1", "--to", "001", task=None)
    assert res.returncode == 0, res.stderr
    assert run.entries() == [got]

    run.record("pending", petition(state="replanned"))
    assert "replanned" in run.refused("--repoint", "1", "--to", "001", task=None)


def test_a_ruling_is_not_repointed_to_what_no_ruling_may_name(run_of):
    run = run_of("failed", petition("P1", state="waived"),
                 petition("P2", task="002"))
    run.recorded(NEW)
    for argv, why in (
            (["--to", "009"], "not in this run's current plan"),
            (["--to", "001", "--petition", "P1"], "waived"),
            (["--to", "001", "--petition", "P2"], "about task 002"),
            (["--wave", "--petition", "P2"], "--wave has none")):
        assert why in run.refused("--repoint", "1", *argv, task=None)
    assert "seq 7" in run.refused("--repoint", "7", "--to", "001", task=None)


def test_a_clause_is_repointed_only_to_a_task_that_has_it(run_of):
    run = run_of("failed")
    run.recorded("--clause", CLAUSES[1], "It opens.")
    said = run.refused("--repoint", "1", "--to", "002", task=None)
    assert CLAUSES[1] in said and "  1. It is there\n" in said


def test_a_status_ruling_is_repointed_only_to_a_petitioned_task(run_of):
    run = run_of("petitioned", petition(), petition("P2", task="002"))
    run.recorded("--status", "skipped", "--petition", "P1", "as agreed")
    repoint = ["--repoint", "1", "--to", "002"]
    for where in (run.cdir / "record", run.rdir):
        run.doc["tasks"][1]["status"] = "petitioned"
        state.atomic_write_json(where / "tasks.json", run.doc)
    res = run.amend(*repoint, "--petition", "P2", task=None)
    assert res.returncode == 0, res.stderr
    [got] = run.entries()
    assert (got["taskId"], got["status"], got["petition"]) == (
        "002", "skipped", "P2")

    run.record("failed")
    assert "'failed'" in run.refused("--repoint", "1", "--to", "001", task=None)


def test_list_names_the_petition_and_the_clause(run_of):
    run = run_of("petitioned", petition())
    run.recorded("--clause", CLAUSES[1], "It opens.", "--petition", "P1")
    run.recorded("Wave text.", "--wave", task=None)
    shown = run.amend("--list", task=None).stdout.splitlines()
    assert 'P1: "It opens offline" -> It opens.' in shown[1]
    assert shown[2].endswith("Wave text.") and " wave " in shown[2]
    listed = json.loads(run.ctl.run("--json", "amend", RUN, "--list").stdout)
    assert [(e.get("petition"), e.get("clause"), e["scope"])
            for e in listed["entries"]] == [
        ("P1", CLAUSES[1], "task"), (None, None, "wave")]


# -- where the plan is read from ----------------------------------------------

@pytest.fixture
def locked(run_of):
    """A run whose record this user cannot read, as a live engine holds it."""
    made = []

    def make(*a, **kw):
        if os.geteuid() == 0:
            pytest.skip("root reads through mode 000")
        run = run_of(*a, **kw)
        (run.cdir / "record").chmod(0)
        made.append(run)
        return run
    yield make
    for run in made:
        (run.cdir / "record").chmod(0o700)


def test_a_live_engine_tells_the_petition_and_the_clauses(locked, tmp_path):
    run = locked("petitioned", petition("P7"))
    tasks = run.doc["tasks"]
    # the run dir's copy is the job's to write: it names another petition
    state.atomic_write_json(run.rdir / "tasks.json", {
        "tasks": [{**tasks[0], "successCriteria": "Forged."}], "petitions": []})
    engine = _RealEngine(tmp_path, tasks)
    try:
        state.atomic_write_json(engine.run.tasks_file, run.doc)
        (run.rdir / "host.json").write_text(json.dumps(
            {"runId": RUN, "port": engine.port,
             "apiUrl": f"http://127.0.0.1:{engine.port}"}))
        seed_endpoint(run.ctl.registry, RUN, engine.port)
        assert "--petition P7" in run.refused("--waive", "why")
        assert CLAUSES[0] in run.refused(
            "--clause", "Forged", "x", "--petition", "P7")
        assert run.recorded("--clause", CLAUSES[0], "--waive", "why",
                            "--petition", "P7")["petition"] == "P7"
        assert "not in this run's" in run.refused("--waive", "why", task="009")
    finally:
        engine.stop()


def test_a_killed_engine_leaves_the_copy_to_check_against(locked):
    """The record stays locked until the resume: the ruling is recorded and
    waits for it."""
    run = locked("petitioned", petition("P7"))
    assert "--petition P7" in run.refused("--waive", "why")
    res = run.amend("--reopen", "why", "--petition", "P7")
    assert res.returncode == 0, res.stderr
    assert "by the engine when it applies it" in res.stderr
    assert "waits: it is applied when the run is resumed" in res.stdout
    assert f"`ralphctl resume {RUN}`" in res.stdout
    assert run.entries()[-1]["petition"] == "P7"


def test_the_help_names_every_form():
    parser = cli_main.build_parser()
    text = next(a for a in parser._actions
                if getattr(a, "choices", None) and "amend" in a.choices
                ).choices["amend"].format_help()
    for word in ("--clause OLD", "--petition ID", "--waive", "--reopen",
                 "--status", "stdin"):
        assert word in text
