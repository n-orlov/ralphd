"""The behavioural sweep over `ralphctl`'s reading commands (PRD B.4).

Each file, and each directory, of the run directory of `tests/run_dir_sweep.py` is
replaced in turn by a link to a copy elsewhere whose texts hold `MARKER`, and
every command that shows what a run directory holds is run against it. The sweep
fails when the marker is in an answer, and also when the code under test opens,
lists or sizes something in the copy.

The commands run twice. First the run has no endpoint record, so they answer from
the run directory. Then an engine answers at its endpoint, for the reads that a
command does beside the engine's answer: `watch` looks in the run's event log when
the stream names a final state. The commands come from `build_parser`: each one is
run here or stands in `NOT_FOR_DISPLAY`.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import pytest

from ralphd.cli import callbacks_process
from ralphd.cli import main as cli_main
from ralphd.cli.callbacks_store import ENV_DIR
from ralphd.engine.state import RUN_DOCUMENTS
from tests.conftest import call_ralphctl_in_process
from tests.docker_boundary import fake_docker_installed
from tests.engine_listener import listening
from tests.run_dir_sweep import (
    ACCESS_IDS,
    ACCESSES,
    LINKED_DIRS,
    LINKED_FILES,
    MARKER,
    RUN,
    TS,
    RunTree,
    Watch,
)

#: what the engine streams: the run's final state, and an event after it
STREAM = ({"id": 10, "ts": TS, "type": "state", "state": "succeeded"},
          {"id": 11, "ts": TS, "type": "log", "message": "after the final state"})
ENGINE = {
    "/events": ("text/event-stream",
                "".join(f"data: {json.dumps(event)}\n\n" for event in STREAM).encode()),
    "/status": ("application/json",
                json.dumps({"runId": RUN, "state": "succeeded"}).encode()),
}


# -- the commands ---------------------------------------------------------------

def _both(*argv: str):
    return [argv, ("--json", *argv)]


#: every command that shows what a run directory holds
SWEPT = [
    *_both("runs"), *_both("status", RUN),
    *_both("tasks", RUN), *_both("tasks", RUN, "--all"),
    *_both("tasks", RUN, "--approach", "1"),
    ("watch", RUN),
    *_both("logs", RUN), ("logs", RUN, "--iteration", "1"), ("logs", RUN, "--raw"),
    *_both("iteration", RUN, "1"), *_both("fault", RUN), *_both("cost", RUN),
    *_both("docs", RUN), *(("docs", RUN, key) for key, *_ in RUN_DOCUMENTS),
    *_both("steer", RUN, "--list"), *_both("amend", RUN, "--list"),
    *_both("on-event"), *_both("on-event", RUN),
    ("on-event", RUN, "--exec", "true again"),
    *_both("repair", RUN),
    *_both("artifacts", RUN, "ls"),
    *(("artifacts", RUN, "show", name)
      for name in ("report.md", "screens/shot.txt", "bundle.bin", "suggestions")),
    ("artifacts", RUN, "pull", "{dest}"),
    *_both("router", RUN, "ls"), *_both("router", RUN, "show", "1"),
    *_both("suggestions", RUN, "show", "--target", "{tree}"),
    ("suggestions", RUN, "apply", "--target", "{tree}"),
    *_both("doctor"),
]

#: the ones whose answer holds no text of a file -> a name that they read or size
SHOWS_NO_TEXT = {
    **dict.fromkeys(_both("tasks", RUN, "--all"), "approaches/01/tasks.json"),
    ("watch", RUN): "events.jsonl",
    **dict.fromkeys([*_both("docs", RUN), ("docs", RUN, "job")], "notes.md"),
    **dict.fromkeys([*_both("on-event"), *_both("on-event", RUN),
                     ("on-event", RUN, "--exec", "true again")], "events.jsonl"),
    **dict.fromkeys([*_both("repair", RUN), ("doctor",)], "status.json"),
    **dict.fromkeys([*_both("artifacts", RUN, "ls"), ("artifacts", RUN, "show", "bundle.bin"),
                     ("artifacts", RUN, "pull", "{dest}")], "artifacts/bundle.bin"),
    ("--json", "suggestions", RUN, "show", "--target", "{tree}"):
        "artifacts/reflection/suggestions.diff",
}

#: the commands that do not read a run directory for display
NOT_FOR_DISPLAY = (
    "start", "resume", "interrupt", "pause", "unpause", "retry", "undefer", "budget",
    "abort", "stop", "rm", "rule", "answer", "ui",
    "skills ls", "skills get", "skills add", "skills rm", "skills install",
    "creds ls", "creds get", "creds add", "creds rm", "prompts ls", "prompts set",
    "llm profiles", "llm show", "llm test", "config get", "config set",
)


def _subparsers(parser: argparse.ArgumentParser) -> dict:
    return next((a.choices for a in parser._actions
                 if isinstance(a, argparse._SubParsersAction)), {})


def command_names(parser: argparse.ArgumentParser) -> set[str]:
    """Every command of the parser, one name for each of its actions."""
    names: set[str] = set()
    for command, sub in _subparsers(parser).items():
        actions = list(_subparsers(sub)) or next(
            (a.choices for a in sub._actions if a.dest == "action" and a.choices), None)
        names |= {f"{command} {a}" for a in actions} if actions else {command}
    return names


def swept_names() -> set[str]:
    parser = cli_main.build_parser()
    names = set()
    for argv in SWEPT:
        args = parser.parse_args(list(argv))
        action = getattr(args, "action", None)
        names.add(f"{args.command} {action}" if action else args.command)
    return names


# -- the sweep ------------------------------------------------------------------

class Run(RunTree):
    """The run directory, and `ralphctl` run against it."""

    def __init__(self, tmp: Path, capsys, engine):
        super().__init__(tmp)
        self.capsys, self.engine = capsys, engine
        self.tree = tmp / "tree"
        self.tree.mkdir()
        (self.tree / "note.txt").write_text("old\n")
        (tmp / "home").mkdir()
        # an operator's ruling, so that `amend --list` shows why the run refused it
        (self.cdir / "amendments").mkdir()
        (self.cdir / "amendments" / "001-001.md").write_text("task: 001\nmode: waive\n\nwaived\n")
        self.pulls = 0

    def ctl(self, *argv: str):
        if "{dest}" in argv:
            self.pulls += 1
        words = [w.replace("{dest}", str(self.tmp / f"pulled{self.pulls}"))
                 .replace("{tree}", str(self.tree)) for w in argv]
        return call_ralphctl_in_process(
            words, capsys=self.capsys,
            env={**os.environ, "RALPHD_REGISTRY": str(self.registry),
                 ENV_DIR: str(self.tmp / "callbacks"), "HOME": str(self.tmp / "home")})


@pytest.fixture
def run(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(callbacks_process, "start_process", lambda store: None)
    with fake_docker_installed(monkeypatch, tmp_path), listening(RUN, ENGINE) as engine:
        run = Run(tmp_path, capsys, engine)
        registered = run.ctl("on-event", RUN, "--exec", "true")
        assert registered.returncode == 0, registered.stderr
        yield run


def sweep(run: Run, monkeypatch, commands=SWEPT) -> list[tuple]:
    """Run the commands and return what they did wrong."""
    watch = Watch(run.outside)
    wrong: list[tuple] = []
    with monkeypatch.context() as patched:
        watch.install(patched)
        for argv in commands:
            run.relink()
            watch.seen.clear()
            answer = run.ctl(*argv)
            said = answer.stdout + answer.stderr
            if MARKER in said:
                wrong.append(("marker", argv))
            if "Traceback" in said:
                wrong.append(("traceback", argv))
            wrong += [("access", argv, *seen) for seen in dict.fromkeys(watch.seen)]
    return wrong


@pytest.mark.parametrize("name", [*LINKED_FILES, *LINKED_DIRS])
def test_no_reading_command_follows_the_link(run, monkeypatch, name):
    run.link(name)

    assert sweep(run, monkeypatch) == [], "without an engine"
    run.start_engine(run.engine.port)
    assert sweep(run, monkeypatch) == [], "with an engine"


def test_the_commands_do_read_the_run_directory(run, monkeypatch):
    """The same files with the marker in them and no link: the answers show it, so
    a silent sweep is not one over commands that read nothing."""
    Run.write(run.dir, MARKER)

    showing = {argv for kind, argv, *_ in sweep(run, monkeypatch) if kind == "marker"}

    assert set(SWEPT) - showing == set(SHOWS_NO_TEXT)


def test_a_command_that_shows_no_text_reads_the_run_directory(run, monkeypatch):
    run.start_engine(run.engine.port)
    watch = Watch(run.dir)
    reads = {}
    with monkeypatch.context() as patched:
        watch.install(patched)
        for argv in SHOWS_NO_TEXT:
            watch.seen.clear()
            run.ctl(*argv)
            reads[argv] = {path for _what, path in watch.seen}

    assert {argv for argv, name in SHOWS_NO_TEXT.items() if name not in reads[argv]} == set()


@pytest.mark.parametrize("linked", [False, True], ids=["file", "link"])
def test_watch_looks_for_a_later_state_in_the_runs_own_log(run, linked):
    """A later state in the log means that the stream goes on. `watch` finds it in
    the run's own file. In the same log behind a link it does not, and ends."""
    later = json.dumps({"id": STREAM[0]["id"] + 1, "ts": TS, "type": "state", "state": "running"})
    run.start_engine(run.engine.port)
    if linked:
        run.link("events.jsonl")
    (run.dir / "events.jsonl").write_text(later + "\n")

    answer = run.ctl("watch", RUN)

    assert answer.returncode == 0, answer.stderr
    assert '"state": "succeeded"' in answer.stdout
    assert ("after the final state" not in answer.stdout) == linked


def test_the_sweep_covers_the_log_read_of_watch(run, monkeypatch):
    """With a reader that follows links in its place the sweep reports `watch`."""
    monkeypatch.setattr(cli_main, "open_in_run_dir",
                        lambda run_dir, name: (run_dir / name).open("rb"))
    run.link("events.jsonl")
    run.start_engine(run.engine.port)

    assert ("access", ("watch", RUN), "open", "events.jsonl") in sweep(
        run, monkeypatch, [("watch", RUN)])


# -- the two checks fire --------------------------------------------------------

def _plant_fault(monkeypatch, body) -> None:
    """`ralphctl fault` does `body(run directory)` and nothing else."""
    monkeypatch.setattr(cli_main, "cmd_fault",
                        lambda args: body(cli_main.run_root(args.run_id)))


def test_the_marker_in_an_answer_is_reported(run, monkeypatch):
    _plant_fault(monkeypatch, lambda run_dir: print(MARKER))

    assert sweep(run, monkeypatch, [("fault", RUN)]) == [("marker", ("fault", RUN))]


@pytest.mark.parametrize(("linked", "body", "expected"), ACCESSES, ids=ACCESS_IDS)
def test_an_access_to_the_outside_copy_is_reported(run, monkeypatch, linked, body, expected):
    run.link(linked)
    _plant_fault(monkeypatch, body)

    wrong = sweep(run, monkeypatch, [("fault", RUN)])

    assert {kind for kind, *_ in wrong} == {"access"}
    assert expected in {what for _kind, _argv, what, _path in wrong}


# -- every command is accounted for ---------------------------------------------

def test_every_command_is_swept_or_listed():
    commands = command_names(cli_main.build_parser())
    swept, listed = swept_names(), set(NOT_FOR_DISPLAY)

    assert commands - swept - listed == set(), "neither swept nor listed"
    assert swept & listed == set(), "both swept and listed"
    assert listed - commands == set(), "listed, and no command"


@pytest.mark.parametrize("under", [None, "router"], ids=["command", "action"])
def test_an_added_command_fails_until_it_is_covered_or_listed(monkeypatch, under):
    real = cli_main.build_parser

    def build_parser():
        parser = real()
        commands = _subparsers(parser)
        if under is None:
            next(a for a in parser._actions
                 if isinstance(a, argparse._SubParsersAction)).add_parser("peek")
        else:
            next(a for a in commands[under]._actions if a.dest == "action").choices.append(
                "peek")
        return parser

    monkeypatch.setattr(cli_main, "build_parser", build_parser)

    with pytest.raises(AssertionError, match="neither swept nor listed"):
        test_every_command_is_swept_or_listed()
    monkeypatch.setattr(sys.modules[__name__], "NOT_FOR_DISPLAY",
                        (*NOT_FOR_DISPLAY, f"{under} peek" if under else "peek"))
    test_every_command_is_swept_or_listed()

