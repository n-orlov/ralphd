"""`ralphctl`'s own reads in a run directory follow no link (PRD B.1, B.3).

The run has a namespace record and no endpoint record, so every command answers
from the run directory. A file of it is replaced by a link to a copy elsewhere
whose texts hold `MARKER`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from ralphd.cli import main as cli_main
from ralphd.engine import privsep
from ralphd.engine.state import DEFAULT_LABEL_PREFIX, write_run_namespace
from tests.conftest import call_ralphctl_in_process
from tests.docker_boundary import fake_docker_installed
from tests.linked_log_run import outside_opens
from tests.linked_reader_run import FILES, RUN, link_outside, seed

MARKER = "OUTSIDE-MARKER-4c9e"
DIFF_NAME = "artifacts/reflection/suggestions.diff"
OTHER = "linked2"


def _diff(new: str) -> str:
    return f"--- a/note.txt\n+++ b/note.txt\n@@ -1 +1 @@\n-old\n+{new}\n"


def _namespace(registry: Path, run_id: str) -> None:
    cdir = registry / "configs" / run_id
    cdir.mkdir(parents=True, exist_ok=True)
    write_run_namespace(cdir, DEFAULT_LABEL_PREFIX, None)


class Run:
    def __init__(self, tmp: Path, capsys, docker):
        self.tmp, self.capsys, self.docker = tmp, capsys, docker
        self.registry = tmp / "registry"
        self.dir = seed(self.registry)
        _namespace(self.registry, RUN)
        self.tree = tmp / "tree"
        self.tree.mkdir()
        (self.tree / "note.txt").write_text("old\n")
        (self.dir / DIFF_NAME).parent.mkdir(parents=True)
        (self.dir / DIFF_NAME).write_text(_diff("inside"))

    def ctl(self, *argv: str):
        return call_ralphctl_in_process(
            list(argv), capsys=self.capsys,
            env={**os.environ, "RALPHD_REGISTRY": str(self.registry)})

    def link(self, name: str, content: str | None = None) -> None:
        link_outside(self.tmp, self.dir, name, content)


@pytest.fixture
def run(tmp_path, capsys, monkeypatch):
    with fake_docker_installed(monkeypatch, tmp_path) as docker:
        yield Run(tmp_path, capsys, docker)


#: the commands that show what a run directory holds
SHOWING = (
    ("status", RUN), ("--json", "status", RUN), ("runs",), ("--json", "runs"),
    ("tasks", RUN), ("--json", "tasks", RUN), ("tasks", RUN, "--all"),
    ("tasks", RUN, "--approach", "1"), ("logs", RUN), ("repair", RUN),
    ("--json", "repair", RUN),
)

#: name below the run directory -> what the outside copy holds (None: the marked text)
LINKED = {
    "status.json": json.dumps({"runId": RUN, "state": MARKER, "verdict": MARKER,
                               "iterationsUsed": MARKER, "model": MARKER}),
    "tasks.json": None,
    "host.json": json.dumps({"image": MARKER, "imageId": MARKER, "imageHash": MARKER}),
    "events.jsonl": None,
    "approaches/01/tasks.json": None,
    "auto-resume.json": json.dumps({"attempts": 1, "reason": MARKER, "gaveUp": True}),
}


@pytest.mark.parametrize("name", LINKED)
def test_the_commands_show_nothing_of_what_a_linked_run_file_leads_to(
        run, monkeypatch, name):
    run.link(name, LINKED[name])
    opened = outside_opens(monkeypatch, run.tmp / "outside")

    for argv in SHOWING:
        answer = run.ctl(*argv)
        said = answer.stdout + answer.stderr
        assert MARKER not in said, argv
        assert "Traceback" not in said, argv

    assert opened == []


def test_a_linked_startup_failure_record_is_not_shown(run, monkeypatch):
    (run.dir / "status.json").unlink()
    (run.dir / "startup-failure.json").write_text("{}")
    run.link("startup-failure.json",
             json.dumps({"exitCode": 1, "logTail": [MARKER], "recordedAt": MARKER}))
    opened = outside_opens(monkeypatch, run.tmp / "outside")

    answer = run.ctl("--json", "status", RUN)

    assert answer.returncode == 0, answer.stderr
    assert MARKER not in answer.stdout + answer.stderr
    assert opened == []


@pytest.mark.parametrize("action", ["show", "apply"])
def test_suggestions_read_no_linked_diff(run, monkeypatch, action):
    run.link(DIFF_NAME, _diff(MARKER))
    opened = outside_opens(monkeypatch, run.tmp / "outside")

    answer = run.ctl("suggestions", RUN, action, "--target", str(run.tree))

    assert answer.returncode == 1
    assert "link" in answer.stderr
    assert MARKER not in answer.stdout + answer.stderr
    assert opened == []
    assert (run.tree / "note.txt").read_text() == "old\n"


def test_suggestions_read_nothing_linked_of_another_run(run, monkeypatch):
    """Another run's linked diff is no conflict, and its linked `host.json` ties
    it to no tree."""
    other = run.registry / "runs" / OTHER
    (other / DIFF_NAME).parent.mkdir(parents=True)
    (other / "status.json").write_text(json.dumps({"runId": OTHER, "state": "running"}))
    _namespace(run.registry, OTHER)
    run.docker.live.add(cli_main.job_container_name(OTHER))
    link_outside(run.tmp, other, DIFF_NAME, _diff(MARKER))
    link_outside(run.tmp, other, "host.json", json.dumps({"workspace": str(run.tree)}))
    opened = outside_opens(monkeypatch, run.tmp / "outside")

    answer = run.ctl("--json", "suggestions", RUN, "--target", str(run.tree))

    assert answer.returncode == 0, answer.stderr
    said = json.loads(answer.stdout)
    assert not said["conflicts"] and not said["liveRuns"], said
    assert MARKER not in answer.stdout
    assert opened == []


@pytest.mark.parametrize(("present", "code"), [("a link", 5), ("nothing", 0)])
def test_rm_refuses_a_linked_status_file_and_not_an_absent_one(run, present, code):
    if present == "a link":
        run.link("status.json", json.dumps({"runId": RUN, "state": "succeeded"}))
    else:
        (run.dir / "status.json").unlink()

    answer = run.ctl("rm", RUN)

    assert answer.returncode == code, answer.stderr
    assert run.dir.exists() == (present == "a link")
    assert ("unreadable" in answer.stderr) == (present == "a link")


def test_stop_does_not_take_the_state_from_a_linked_status_file(run):
    run.link("status.json", json.dumps({"runId": RUN, "state": "succeeded"}))

    answer = run.ctl("stop", RUN)

    assert answer.returncode == 5, answer.stderr
    assert "still running" in answer.stderr


@pytest.mark.parametrize("name", ["status.json", "tasks.json", "host.json"])
def test_repair_calls_a_linked_file_unreadable(run, name):
    run.link(name)

    issues = json.loads(run.ctl("--json", "repair", RUN).stdout)["issues"]

    assert [i for i in issues if i.startswith(f"{name}: unreadable")], issues
    assert f"{name}: missing" not in issues


@pytest.mark.parametrize("name", ["status.json", "host.json"])
def test_repair_calls_an_absent_file_missing(run, name):
    (run.dir / name).unlink()

    issues = json.loads(run.ctl("--json", "repair", RUN).stdout)["issues"]

    assert f"{name}: missing" in issues
    assert not [i for i in issues if "unreadable" in i], issues


def test_repair_reads_no_linked_status_file_before_it_sets_the_state(run, monkeypatch):
    run.link("status.json")
    opened = outside_opens(monkeypatch, run.tmp / "outside")

    answer = run.ctl("repair", RUN, "--set-state", "aborted")

    assert answer.returncode == 0, answer.stderr
    assert not (run.dir / "status.json").is_symlink()
    assert json.loads((run.dir / "status.json").read_text()) == {"state": "aborted"}
    assert opened == []


def test_repair_sets_no_state_where_status_json_is_a_directory(run):
    (run.dir / "status.json").unlink()
    (run.dir / "status.json").mkdir()

    answer = run.ctl("repair", RUN, "--set-state", "aborted")

    assert answer.returncode == 1
    assert "status.json cannot be written" in answer.stderr


def test_doctor_calls_a_linked_status_file_unreadable(run, monkeypatch):
    run.link("status.json", json.dumps({"schemaVersion": 987654}))
    opened = outside_opens(monkeypatch, run.tmp / "outside")

    answer = run.ctl("--json", "doctor")

    assert f"unreadable status.json for run {RUN}" in answer.stdout
    assert "987654" not in answer.stdout + answer.stderr
    assert opened == []


@pytest.mark.parametrize("name", [
    "tasks.json", f"{privsep.PROTECTED_TASKS_DIRNAME}/{privsep.TASK_RECORD_FILENAME}",
])
def test_an_amendment_reads_a_linked_task_file_as_unreadable(run, monkeypatch, name):
    monkeypatch.setenv("RALPHD_REGISTRY", str(run.registry))
    (run.dir / name).parent.mkdir(exist_ok=True)
    (run.dir / name).write_text(FILES["tasks.json"][0])
    assert cli_main._amend_authoritative_task(RUN, "001")[0] == "ok"
    link_outside(run.tmp, run.dir, name, FILES["tasks.json"][1])
    opened = outside_opens(monkeypatch, run.tmp / "outside")

    assert cli_main._amend_authoritative_task(RUN, "001") == ("unreadable", None)
    assert opened == []


def test_the_verdict_events_and_budget_reads_follow_no_link(run, monkeypatch):
    monkeypatch.setenv("RALPHD_REGISTRY", str(run.registry))
    run.link("status.json", json.dumps(
        {"state": "succeeded", "verdict": "verified", "iterationsBudget": 999}))
    run.link("events.jsonl", json.dumps({"id": 9, "type": "state"}) + "\n")
    opened = outside_opens(monkeypatch, run.tmp / "outside")

    assert cli_main._persisted_verdict(run.dir) is None
    assert cli_main._has_later_state_event(RUN, 1) is False
    assert cli_main._effective_budget_base({"iterations": 7}, run.dir) == 7
    assert opened == []


@pytest.mark.parametrize("run_id", ["/abs/run", "..", "../linked1", "linked1/../x"])
@pytest.mark.parametrize("argv", [
    ("status",), ("rm",), ("repair",), ("logs",), ("resume",), ("start", "--run-id"),
], ids=" ".join)
def test_a_run_id_that_leaves_the_registry_is_refused_before_any_path(
        run, monkeypatch, argv, run_id):
    def looked():
        raise AssertionError("the registry was looked at")

    monkeypatch.setattr(cli_main, "registry", looked)

    answer = run.ctl(*argv, run_id)

    assert answer.returncode == 2, answer.stderr
    assert f"run id {run_id!r} is refused" in answer.stderr


@pytest.mark.parametrize("run_id", ["/abs/part-of-a-command", "../part-of-a-command"])
def test_on_event_refuses_such_a_run_id_without_showing_it(run, run_id):
    answer = run.ctl("on-event", run_id)

    assert answer.returncode == 3, answer.stderr
    assert "part-of-a-command" not in answer.stdout + answer.stderr
