"""A run directory for the link tests of the shared readers (PRD B.1, B.3, B.4).

`seed` lays out one file for each shared reader of `engine/state.py` that opens one.
`link_outside` replaces a file, or a directory, by a link to a copy elsewhere whose
files hold `MARKER`: a reader that follows the link shows it.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

RUN = "linked1"
MARKER = "OUTSIDE-MARKER-4c9e"
TS = "2026-01-01T00:00:00Z"


def _doc(obj: object) -> str:
    return json.dumps(obj) + "\n"


def _lines(*objs: object) -> str:
    return "".join(_doc(o) for o in objs)


def _status(mark: str) -> str:
    return _doc({"runId": RUN, "state": "succeeded", "model": mark, "abortReason": mark,
                 "approach": 1,
                 "usage": {"totalTokens": 10, "costUSD": 1.0,
                           "byPhase": {mark: {"totalTokens": 10, "costUSD": 1.0}}}})


def _meta(mark: str) -> str:
    return _doc({"number": 1, "phase": mark, "model": mark, "startedAt": TS, "endedAt": TS,
                 "faultClass": "infra", "error": mark, "assignedTaskId": "001"})


def _plan(mark: str) -> str:
    return _doc({"tasks": [{"id": "001", "title": mark, "status": "completed"}]})


def _events(mark: str) -> str:
    return _lines(
        {"ts": mark, "type": "task", "taskId": "001", "oldStatus": mark, "newStatus": mark},
        {"ts": TS, "type": "router.decision", "state": "task_selection", "chosenTaskId": mark,
         "model": mark},
        {"ts": TS, "type": "amendment.refused", "file": "001-001.md", "taskId": "001",
         "reason": mark},
        {"ts": TS, "type": "infra_retry", "attempt": 1, "error": mark, "phase": mark},
    )


#: name below the run directory -> (what the run holds, what the outside copy holds)
FILES: dict[str, tuple[str, str]] = {
    name: (content("inside"), content(MARKER))
    for name, content in {
        "status.json": _status,
        "tasks.json": _plan,
        "events.jsonl": _events,
        "host.json": lambda mark: _doc({"image": mark}),
        "notes.md": "{}\n".format,
        "review-findings.md": "{}\n".format,
        "composite-prd.md": "{}\n".format,
        "prd.md": "{}\n".format,
        "debt.md": "{}\n".format,
        "artifacts/run-record.md": "{}\n".format,
        "artifacts/router/decisions.jsonl":
            lambda mark: _lines({"ts": TS, "state": mark, "model": mark, "chosenTarget": mark}),
        "iterations/0001/meta.json": _meta,
        "iterations/0001/prompt.md": "{}\n".format,
        "approaches/01/tasks.json": _plan,
        "approaches/01/notes.md": "{}\n".format,
        "steering/001-note.md": "{}\n".format,
        "steering/.ledger.json":
            lambda mark: _doc({"001-note.md": {"settled": True, "notes": mark}}),
    }.items()
}


def seed(registry: Path) -> Path:
    """The run directory of `RUN` under `registry`, every file of `FILES` in it."""
    run_dir = registry / "runs" / RUN
    for name, (inside, _outside) in FILES.items():
        (run_dir / name).parent.mkdir(parents=True, exist_ok=True)
        (run_dir / name).write_text(inside)
    return run_dir


def link_outside(tmp_path: Path, run_dir: Path, name: str, content: str | None = None) -> None:
    """Replace `run_dir/name` by a link to an outside copy: of a file, holding
    `content` or its marked text; of a directory, with every file marked."""
    path, copy = run_dir / name, tmp_path / "outside" / name
    copy.parent.mkdir(parents=True, exist_ok=True)
    if path.is_dir():
        shutil.copytree(path, copy)
        for file in (p for p in copy.rglob("*") if p.is_file()):
            file.write_text(FILES[file.relative_to(tmp_path / "outside").as_posix()][1])
        shutil.rmtree(path)
    else:
        copy.write_text(FILES[name][1] if content is None else content)
        path.unlink(missing_ok=True)
    path.symlink_to(copy)
