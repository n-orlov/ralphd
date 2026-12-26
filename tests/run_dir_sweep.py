"""The run directory of the behavioural link sweeps (PRD B.4), and what watches
the copies outside it. The sweep over `ralphctl`'s reading commands and the one
over the hub's GET routes both use it.

`RunTree` holds a file of each family of names that the host reads. `link`
replaces a file, or a directory, by a link to a copy elsewhere whose texts hold
`MARKER`. `Watch` records what the code of this process opens, lists or sizes in
that copy. `ACCESSES` are accesses to it that either sweep has to report.
"""

from __future__ import annotations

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

import ralphd.cli
from ralphd import collapse_index, render_index
from ralphd.engine import state
from ralphd.engine.state import DEFAULT_LABEL_PREFIX, write_run_namespace
from tests.endpoint_seed import seed_endpoint

# a module that is imported on demand is imported before the helpers are
# wrapped, so that no module keeps a wrapper after its test
for _module in pkgutil.iter_modules(ralphd.cli.__path__):
    if _module.name != "__main__":
        importlib.import_module(f"ralphd.cli.{_module.name}")
for _name in ("petitions", "spend_caps"):
    importlib.import_module(f"ralphd.engine.{_name}")

MARKER = "OUTSIDE-MARKER-b4e1"
RUN = "sweep1"
TS = "2026-01-01T00:00:00Z"
ITERATION = "iterations/0001"
INDEXES = (f"{ITERATION}/render_index.json", f"{ITERATION}/collapse_index.json")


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


class RunTree:
    """The fixture run directory under a registry of its own."""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.registry = tmp / "registry"
        self.dir = self.registry / "runs" / RUN
        self.outside = tmp / "outside"
        self.outside.mkdir()
        self.write(self.dir, "inside")
        render_index.write_index(self.dir / ITERATION)
        collapse_index.write_index(self.dir / ITERATION)
        self.cdir = self.registry / "configs" / RUN
        self.cdir.mkdir(parents=True)
        write_run_namespace(self.cdir, DEFAULT_LABEL_PREFIX, None)
        self.linked: str | None = None

    @staticmethod
    def write(root: Path, mark: str, names=FILES) -> None:
        for name in names:
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(FILES[name](mark))

    def start_engine(self, port: int) -> None:
        """Record the engine's address, so that the engine is asked from now on."""
        seed_endpoint(self.registry, RUN, port)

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


# -- accesses that a sweep reports ----------------------------------------------

#: (what is linked, what is done with the run directory, what it is seen as)
ACCESSES = [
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
]
ACCESS_IDS = ["read", "stat", "getsize", "listdir", "iterdir", "scandir", "exists",
              "helper-list", "helper-read"]
