"""A run with one finished iteration and its indexes, for the link tests of the log
readers (PRD B.1, B.3).

`link_outside` replaces one of `LINKS` by a link to a copy elsewhere, whose texts
hold `MARKER`. `outside_opens` records each file of that copy that is opened.
"""

from __future__ import annotations

import builtins
import io
import json
import os
import shutil
import uuid
from pathlib import Path

from ralphd import collapse_index, render_index

MARKER = "OUTSIDE-MARKER-7b21"
TS = "2026-01-01T00:00:00Z"
ITERATION = "iterations/0001"

LINKS = (
    f"{ITERATION}/output.jsonl",
    ITERATION,
    "iterations",
    f"{ITERATION}/meta.json",
    f"{ITERATION}/render_index.json",
    f"{ITERATION}/collapse_index.json",
    "events.jsonl",
)


def _said(text: str) -> str:
    return json.dumps({"type": "message_end",
                       "message": {"content": [{"type": "text", "text": text}]}}) + "\n"


def seed(registry: Path) -> tuple[str, Path]:
    """A fresh run under `registry`: its id (no cache of the hub knows it) and directory."""
    run_id = f"logs-{uuid.uuid4().hex[:8]}"
    run_dir = registry / "runs" / run_id
    itdir = run_dir / ITERATION
    itdir.mkdir(parents=True)
    (run_dir / "status.json").write_text(json.dumps({"runId": run_id, "state": "succeeded"}))
    (run_dir / "events.jsonl").write_text(json.dumps({"ts": TS, "type": "task"}) + "\n")
    (itdir / "meta.json").write_text(json.dumps(
        {"number": 1, "phase": "worker", "model": "inside-model", "startedAt": TS,
         "endedAt": TS}))
    (itdir / "output.jsonl").write_text(_said("inside words"))
    render_index.write_index(itdir)
    collapse_index.write_index(itdir)
    return run_id, run_dir


def _mark(path: Path) -> None:
    """Put the marker into a file of the outside copy; an index stays as it was,
    so that a reader that follows the link would accept it."""
    if path.name == "output.jsonl":
        path.write_text(_said(MARKER))
    elif path.name == "meta.json":
        path.write_text(json.dumps({**json.loads(path.read_text()), "model": MARKER}))
    elif path.name == "events.jsonl":
        path.write_text(json.dumps({"ts": MARKER, "type": "task"}) + "\n")


def link_outside(tmp_path: Path, run_dir: Path, name: str) -> Path:
    """Replace `run_dir/name` by a link to a marked copy; return the outside directory."""
    outside = tmp_path / "outside"
    path, copy = run_dir / name, outside / name
    copy.parent.mkdir(parents=True, exist_ok=True)
    if path.is_dir():
        shutil.copytree(path, copy)
        for file in sorted(p for p in copy.rglob("*") if p.is_file()):
            _mark(file)
        shutil.rmtree(path)
    else:
        shutil.copy2(path, copy)
        _mark(copy)
        path.unlink()
    path.symlink_to(copy)
    return outside


def outside_opens(monkeypatch, outside: Path) -> list[str]:
    """The files below `outside` that code of this process opens from here on."""
    opened: list[str] = []
    root = os.path.realpath(outside) + os.sep

    def note(fd: int) -> None:
        target = os.readlink(f"/proc/self/fd/{fd}")
        if target.startswith(root):
            opened.append(target[len(root):])

    real_open, real_os_open = io.open, os.open

    def watched_open(file, *args, **kwargs):
        f = real_open(file, *args, **kwargs)
        note(f.fileno())
        return f

    def watched_os_open(path, flags, *args, **kwargs):
        fd = real_os_open(path, flags, *args, **kwargs)
        note(fd)
        return fd

    monkeypatch.setattr(io, "open", watched_open)
    monkeypatch.setattr(builtins, "open", watched_open)
    monkeypatch.setattr(os, "open", watched_os_open)
    return opened
