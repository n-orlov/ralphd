"""The behavioural sweep over `ralphctl`'s reading commands (PRD B.4).

One run directory holds a file of each family of names that the host reads. Each
file, and each directory, is replaced in turn by a link to a copy elsewhere whose
texts hold `MARKER`, and every command that shows what a run directory holds is
run against it. The sweep fails when the marker is in an answer, and also when
the code under test opens, lists or sizes something in the copy.

The commands run twice. First the run has no endpoint record, so they answer from
the run directory. Then an engine answers at its endpoint, for the reads that a
command does beside the engine's answer: `watch` looks in the run's event log when
the stream names a final state. The commands come from `build_parser`: each one is
run here or stands in `NOT_FOR_DISPLAY`.
"""

from __future__ import annotations

import argparse
import builtins
import importlib
import io
import json
import os
import pkgutil
import shutil
import sys
import threading
from pathlib import Path

import pytest

import ralphd.cli
from ralphd import collapse_index, render_index
from ralphd.cli import callbacks_process
from ralphd.cli import main as cli_main
from ralphd.cli.callbacks_store import ENV_DIR
from ralphd.engine import state
from ralphd.engine.state import DEFAULT_LABEL_PREFIX, RUN_DOCUMENTS, write_run_namespace
from tests.conftest import call_ralphctl_in_process
from tests.docker_boundary import fake_docker_installed
from tests.endpoint_seed import seed_endpoint
from tests.engine_listener import listening

# a module that a command imports on demand is imported before the helpers are
# wrapped, so that no module keeps a wrapper after its test
for _module in pkgutil.iter_modules(ralphd.cli.__path__):
    if _module.name != "__main__":
        importlib.import_module(f"ralphd.cli.{_module.name}")

MARKER = "OUTSIDE-MARKER-b4e1"
RUN = "sweep1"
TS = "2026-01-01T00:00:00Z"
ITERATION = "iterations/0001"
INDEXES = (f"{ITERATION}/render_index.json", f"{ITERATION}/collapse_index.json")


#: what the engine streams: the run's final state, and an event after it
STREAM = ({"id": 10, "ts": TS, "type": "state", "state": "succeeded"},
          {"id": 11, "ts": TS, "type": "log", "message": "after the final state"})
ENGINE = {
    "/events": ("text/event-stream",
                "".join(f"data: {json.dumps(event)}\n\n" for event in STREAM).encode()),
    "/status": ("application/json",
                json.dumps({"runId": RUN, "state": "succeeded"}).encode()),
}


# -- the run directory ----------------------------------------------------------

def _doc(obj: object) -> str:
    return json.dumps(obj) + "\n"


def _lines(*objs: object) -> str:
    return "".join(_doc(o) for o in objs)


def _text(mark: str) -> str:
    return f"{mark} text\n"


def _status(mark: str) -> str:
    return _doc({"runId": RUN, "state": "running", "phase": mark, "model": mark,
                 "abortReason": mark, "approach": 1, "iterationsUsed": 1,
                 "usage": {"totalTokens": 10, "costUSD": 1.0,
                           "byPhase": {mark: {"totalTokens": 10, "costUSD": 1.0}}}})


def _plan(mark: str) -> str:
    return _doc({"tasks": [{"id": "001", "title": mark, "status": "completed"}]})


def _events(mark: str) -> str:
    return _lines(
        {"id": 1, "ts": TS, "type": "task", "taskId": "001", "oldStatus": mark,
         "newStatus": mark},
        {"id": 2, "ts": TS, "type": "amendment.refused", "file": "001-001.md",
         "taskId": "001", "reason": mark},
        {"id": 3, "ts": TS, "type": "infra_retry", "attempt": 1, "error": mark,
         "phase": mark},
    )


def _meta(mark: str) -> str:
    return _doc({"number": 1, "phase": mark, "model": mark, "startedAt": TS, "endedAt": TS,
                 "faultClass": "infra", "error": mark, "assignedTaskId": "001"})


def _said(mark: str) -> str:
    return _doc({"type": "message_end",
                 "message": {"content": [{"type": "text", "text": mark}]}})


def _diff(mark: str) -> str:
    return f"--- a/note.txt\n+++ b/note.txt\n@@ -1 +1 @@\n-old\n+{mark}\n"


#: name below the run directory -> its content with a given mark
FILES = {
    # the fixed names
    "status.json": _status,
    "tasks.json": _plan,
    ".tasks-last-good.json": _plan,
    "events.jsonl": _events,
    "host.json": lambda mark: _doc({"image": mark, "imageId": mark, "imageHash": mark}),
    "auto-resume.json": lambda mark: _doc({"attempts": 1, "reason": mark, "gaveUp": True}),
    "startup-failure.json":
        lambda mark: _doc({"exitCode": 1, "logTail": [mark], "recordedAt": mark}),
    "operator-termination.json":
        lambda mark: _doc({"action": "abort", "reason": mark, "ts": TS}),
    "petition-adjudications.json": lambda mark: _doc({"adjudications": [{"note": mark}]}),
    "cure-lineage.json": lambda mark: _doc({"note": mark}),
    "notes.md": _text,
    "review-findings.md": _text,
    "review-findings.json": lambda mark: _doc({"findings": [{"title": mark}]}),
    "verdict-gate-findings.md": _text,
    "composite-prd.md": _text,
    "prd.md": _text,
    "debt.md": _text,
    "debt.json": lambda mark: _doc({"items": [{"title": mark}]}),
    "standing-rules.md": _text,
    "steering/001-note.md": _text,
    "steering/.ledger.json":
        lambda mark: _doc({"001-note.md": {"settled": True, "notes": mark}}),
    "steering/.consumed.json": lambda mark: _doc(["001-note.md", mark]),
    "waivers/001-note.json": lambda mark: _doc({"reason": mark}),
    # one iteration
    f"{ITERATION}/meta.json": _meta,
    f"{ITERATION}/prompt.md": _text,
    f"{ITERATION}/output.jsonl": _said,
    # one archived approach
    "approaches/01/tasks.json": _plan,
    "approaches/01/notes.md": _text,
    "approaches/01/approach-metadata.json": lambda mark: _doc({"note": mark}),
    # one attachment, which the hub only ever hands out as a download
    "artifacts/bundle.bin": lambda mark: f"\0\1{mark}\n",
    # artifacts at the top and in subdirectories
    "artifacts/report.md": _text,
    "artifacts/screens/shot.txt": _text,
    "artifacts/run-record.md": _text,
    "artifacts/run-record.json": lambda mark: _doc({"note": mark}),
    "artifacts/router/decisions.jsonl":
        lambda mark: _lines({"ts": TS, "state": mark, "model": mark, "chosenTarget": mark}),
    "artifacts/reflection/suggestions.diff": _diff,
}

LINKED_FILES = (*FILES, *INDEXES)
LINKED_DIRS = tuple(sorted(
    {parent.as_posix() for name in LINKED_FILES for parent in Path(name).parents} - {"."}))

#: a name that is only read when another file of the run is missing or broken
BEFORE_LINKING = {
    "startup-failure.json": lambda run_dir: (run_dir / "status.json").unlink(),
    ".tasks-last-good.json": lambda run_dir: (run_dir / "tasks.json").write_text("{"),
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


# -- watching the outside copy --------------------------------------------------

HELPERS = ("open_in_run_dir", "list_run_dir", "stat_in_run_dir", "stat_dir_in_run_dir",
           "run_dir_kind")


class Watch:
    """What the code of this process opens, lists or sizes below `outside`."""

    def __init__(self, outside: Path):
        self.root = os.path.realpath(outside)
        self.seen: list[tuple[str, str]] = []
        self._busy = threading.local()

    def note(self, what: str, path, *, follow: bool = True, dir_fd: int | None = None) -> None:
        if getattr(self._busy, "on", False):
            return
        self._busy.on = True
        try:
            full = self._resolved(path, follow, dir_fd)
            if full == self.root or full.startswith(self.root + os.sep):
                self.seen.append((what, os.path.relpath(full, self.root)))
        finally:
            self._busy.on = False

    @staticmethod
    def _resolved(path, follow: bool, dir_fd: int | None) -> str:
        if isinstance(path, int):
            return os.readlink(f"/proc/self/fd/{path}")
        path = os.fsdecode(os.fspath(path))
        if dir_fd is not None:
            path = os.path.join(os.readlink(f"/proc/self/fd/{dir_fd}"), path)
        if follow:
            return os.path.realpath(path)
        parent, name = os.path.split(os.path.abspath(path))
        return os.path.join(os.path.realpath(parent), name)

    def install(self, monkeypatch) -> None:
        self._wrap_library(monkeypatch)
        self._wrap_helpers(monkeypatch)

    def _wrap_library(self, monkeypatch) -> None:
        real_open, real_os_open = io.open, os.open
        real_stat, real_lstat, real_access = os.stat, os.lstat, os.access
        real_listdir, real_scandir = os.listdir, os.scandir

        def opened(file, *args, **kwargs):
            f = real_open(file, *args, **kwargs)
            self.note("open", f.fileno())
            return f

        def os_opened(path, flags, *args, **kwargs):
            fd = real_os_open(path, flags, *args, **kwargs)
            self.note("open", fd)
            return fd

        def stat(path, *, dir_fd=None, follow_symlinks=True):
            found = real_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
            self.note("size", path, follow=follow_symlinks, dir_fd=dir_fd)
            return found

        def lstat(path, *, dir_fd=None):
            found = real_lstat(path, dir_fd=dir_fd)
            self.note("size", path, follow=False, dir_fd=dir_fd)
            return found

        def access(path, mode, **kwargs):
            answer = real_access(path, mode, **kwargs)
            if answer:
                self.note("size", path, follow=kwargs.get("follow_symlinks", True),
                          dir_fd=kwargs.get("dir_fd"))
            return answer

        def listdir(path="."):
            names = real_listdir(path)
            self.note("list", path)
            return names

        def scandir(path="."):
            entries = real_scandir(path)
            self.note("list", path)
            return _Entries(self, path, entries)

        for module, name, wrapper in (
                (io, "open", opened), (builtins, "open", opened), (os, "open", os_opened),
                (os, "stat", stat), (os, "lstat", lstat), (os, "access", access),
                (os, "listdir", listdir), (os, "scandir", scandir)):
            monkeypatch.setattr(module, name, wrapper)

    def _wrap_helpers(self, monkeypatch) -> None:
        for name in HELPERS:
            real = getattr(state, name)
            wrapper = self._helper(name, real)
            for module_name, module in list(sys.modules.items()):
                if module_name.startswith("ralphd") and getattr(module, name, None) is real:
                    monkeypatch.setattr(module, name, wrapper)

    def _helper(self, name: str, real):
        what = {"open_in_run_dir": "open", "list_run_dir": "list"}.get(name, "size")

        def helper(run_dir, below="", **kwargs):
            found = real(run_dir, below, **kwargs) if below else real(run_dir, **kwargs)
            # a link or nothing at all is an answer about the run directory itself
            if found not in (None, state.RUN_DIR_LINK):
                self.note(what, os.path.join(run_dir, below))
            return found

        return helper


class _Entries:
    """`os.scandir`'s answer, with each entry watched."""

    def __init__(self, watch: Watch, path, entries):
        self._entries = entries
        self._watch = watch
        self._base = (os.readlink(f"/proc/self/fd/{path}") if isinstance(path, int)
                      else os.fsdecode(os.fspath(path)))

    def __iter__(self):
        return self

    def __next__(self):
        return _Entry(self._watch, self._base, next(self._entries))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._entries.close()

    def close(self):
        self._entries.close()


class _Entry:
    def __init__(self, watch: Watch, base: str, entry):
        self._watch, self._entry = watch, entry
        self._full = os.path.join(base, entry.name)
        self.name, self.path = entry.name, entry.path

    def __fspath__(self):
        return self.path

    def stat(self, *, follow_symlinks=True):
        found = self._entry.stat(follow_symlinks=follow_symlinks)
        self._watch.note("size", self._full, follow=follow_symlinks)
        return found

    def is_dir(self, *, follow_symlinks=True):
        return self._entry.is_dir(follow_symlinks=follow_symlinks)

    def is_file(self, *, follow_symlinks=True):
        return self._entry.is_file(follow_symlinks=follow_symlinks)

    def is_symlink(self):
        return self._entry.is_symlink()

    def inode(self):
        return self._entry.inode()


# -- the sweep ------------------------------------------------------------------

class Run:
    def __init__(self, tmp: Path, capsys, engine):
        self.tmp, self.capsys, self.engine = tmp, capsys, engine
        self.registry = tmp / "registry"
        self.dir = self.registry / "runs" / RUN
        self.outside = tmp / "outside"
        self.outside.mkdir()
        self.tree = tmp / "tree"
        self.tree.mkdir()
        (self.tree / "note.txt").write_text("old\n")
        (tmp / "home").mkdir()
        self.write(self.dir, "inside")
        render_index.write_index(self.dir / ITERATION)
        collapse_index.write_index(self.dir / ITERATION)
        cdir = self.registry / "configs" / RUN
        cdir.mkdir(parents=True)
        write_run_namespace(cdir, DEFAULT_LABEL_PREFIX, None)
        # an operator's ruling, so that `amend --list` shows why the run refused it
        (cdir / "amendments").mkdir()
        (cdir / "amendments" / "001-001.md").write_text("task: 001\nmode: waive\n\nwaived\n")
        self.linked: str | None = None
        self.pulls = 0

    @staticmethod
    def write(root: Path, mark: str, names=FILES) -> None:
        for name in names:
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(FILES[name](mark))

    def ctl(self, *argv: str):
        if "{dest}" in argv:
            self.pulls += 1
        words = [w.replace("{dest}", str(self.tmp / f"pulled{self.pulls}"))
                 .replace("{tree}", str(self.tree)) for w in argv]
        return call_ralphctl_in_process(
            words, capsys=self.capsys,
            env={**os.environ, "RALPHD_REGISTRY": str(self.registry),
                 ENV_DIR: str(self.tmp / "callbacks"), "HOME": str(self.tmp / "home")})

    def start_engine(self) -> None:
        """Record the engine's address, so that the commands ask it from now on."""
        seed_endpoint(self.registry, RUN, self.engine.port)

    def link(self, name: str) -> None:
        """Replace `name`, a file or a directory of the run, by a link to a copy
        outside it that holds `MARKER`."""
        BEFORE_LINKING.get(name, lambda run_dir: None)(self.dir)
        below = [n for n in LINKED_FILES if n == name or n.startswith(name + "/")]
        self.write(self.outside, MARKER, [n for n in below if n in FILES])
        for index in (n for n in below if n in INDEXES):
            # as it was, so that a reader that follows the link would accept it
            (self.outside / index).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(self.dir / index, self.outside / index)
        self.linked = name
        self.relink()

    def relink(self) -> None:
        """Put the link (back): a command that writes may have replaced it."""
        if self.linked is None:
            return
        path = self.dir / self.linked
        if path.is_symlink():
            return
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
        path.symlink_to(self.outside / self.linked)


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
    run.start_engine()
    assert sweep(run, monkeypatch) == [], "with an engine"


def test_the_commands_do_read_the_run_directory(run, monkeypatch):
    """The same files with the marker in them and no link: the answers show it, so
    a silent sweep is not one over commands that read nothing."""
    Run.write(run.dir, MARKER)

    showing = {argv for kind, argv, *_ in sweep(run, monkeypatch) if kind == "marker"}

    assert set(SWEPT) - showing == set(SHOWS_NO_TEXT)


def test_a_command_that_shows_no_text_reads_the_run_directory(run, monkeypatch):
    run.start_engine()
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
    later = _doc({"id": STREAM[0]["id"] + 1, "ts": TS, "type": "state", "state": "running"})
    run.start_engine()
    if linked:
        run.link("events.jsonl")
    (run.dir / "events.jsonl").write_text(later)

    answer = run.ctl("watch", RUN)

    assert answer.returncode == 0, answer.stderr
    assert '"state": "succeeded"' in answer.stdout
    assert ("after the final state" not in answer.stdout) == linked


def test_the_sweep_covers_the_log_read_of_watch(run, monkeypatch):
    """With a reader that follows links in its place the sweep reports `watch`."""
    monkeypatch.setattr(cli_main, "open_in_run_dir",
                        lambda run_dir, name: (run_dir / name).open("rb"))
    run.link("events.jsonl")
    run.start_engine()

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


@pytest.mark.parametrize(("linked", "body", "expected"), [
    ("notes.md", lambda d: (d / "notes.md").read_text(), "open"),
    ("notes.md", lambda d: (d / "notes.md").stat().st_size, "size"),
    ("notes.md", lambda d: os.path.getsize(d / "notes.md"), "size"),
    ("artifacts", lambda d: os.listdir(d / "artifacts"), "list"),
    ("artifacts", lambda d: list((d / "artifacts").iterdir()), "list"),
    ("artifacts", lambda d: list(os.scandir(d / "artifacts")), "list"),
    ("artifacts", lambda d: (d / "artifacts" / "report.md").exists(), "size"),
    # through a helper that is handed the linked directory as its own
    ("artifacts", lambda d: state.list_run_dir(d / "artifacts"), "list"),
    ("artifacts", lambda d: state.read_in_run_dir(d / "artifacts", "report.md"), "open"),
], ids=["read", "stat", "getsize", "listdir", "iterdir", "scandir", "exists",
        "helper-list", "helper-read"])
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

