"""Observe every file a test's code opens: by `Path.open`, and by the run directory
helpers, which open beneath a directory descriptor."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import IO

from ralphd.engine import state


def observe_opens(monkeypatch, seen: Callable[[Path, IO], None]) -> None:
    """Call `seen(path, file)` for each opened file; `seen` may wrap the file's methods."""
    real_path_open = Path.open
    real_helper_open = state.open_in_run_dir

    def path_open(self, *args, **kwargs):
        f = real_path_open(self, *args, **kwargs)
        seen(self, f)
        return f

    def helper_open(run_dir, name, **kwargs):
        f = real_helper_open(run_dir, name, **kwargs)
        seen(Path(run_dir) / name, f)
        return f

    monkeypatch.setattr(Path, "open", path_open)
    monkeypatch.setattr(state, "open_in_run_dir", helper_open)
