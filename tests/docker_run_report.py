"""Why a docker e2e run did not end verified, said by the run itself.

The docker tier's tests start a real job and wait for its terminal status. When that status is
not the one the test wants, `assert ..., status` used to be the whole evidence: pytest shortens
the dict, and the test's teardown removes the run dir and the container right after, so the run's
own reason for ending was gone before anyone could read it.

`assert_run_verified` fails with what the run recorded instead: the status's `reason`, the run
dir's whole `status.json`, the tail of its `events.jsonl` and, when the container still exists,
the tail of its logs. The report is printed (the junit's captured output keeps it) and is the
failure's message (`pytest.fail` is never shortened). Every read is best effort: a missing file
or container is named, never a second error that hides the first.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path

import pytest

from tests.event_wait import scaled

EVENTS_TAIL_LINES = 40
LOG_TAIL_LINES = 60
DOCKER = shutil.which("docker") or "docker"


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"<unreadable: {exc}>"


def _tail(text: str, lines: int) -> str:
    return "\n".join(text.splitlines()[-lines:])


def run_report(status: Mapping | None, run_dir: Path | None, *, container: str | None = None,
               docker: str = DOCKER) -> str:
    """Everything the run left about how it ended, as one text block."""
    status = dict(status or {})
    parts = [f"run state={status.get('state')!r} verdict={status.get('verdict')!r}",
             f"reason: {status.get('reason')!r}"]
    if run_dir is None:
        parts.append("run dir: not given")
    else:
        run_dir = Path(run_dir)
        parts.append(f"run dir: {run_dir}")
        status_file = run_dir / "status.json"
        parts.append("--- status.json ---")
        parts.append(_read(status_file) if status_file.is_file() else "<absent>")
        events = run_dir / "events.jsonl"
        parts.append(f"--- events.jsonl (last {EVENTS_TAIL_LINES} lines) ---")
        parts.append(_tail(_read(events), EVENTS_TAIL_LINES) if events.is_file() else "<absent>")
    if container:
        try:
            res = subprocess.run([docker, "logs", "--tail", str(LOG_TAIL_LINES), container],
                                 capture_output=True, text=True, timeout=scaled(30))
            logs = (res.stdout + res.stderr) if res.returncode == 0 else f"<docker logs: {res.stderr.strip()}>"
        except (OSError, subprocess.TimeoutExpired) as exc:
            logs = f"<docker logs: {exc}>"
        parts.append(f"--- docker logs {container} (last {LOG_TAIL_LINES} lines) ---")
        parts.append(logs.rstrip())
    parts.append("--- status from the API ---")
    parts.append(json.dumps(status, indent=1, sort_keys=True, default=str))
    return "\n".join(parts)


def assert_run_verified(status: Mapping, run_dir: Path | None, *, container: str | None = None,
                        require_succeeded: bool = True, docker: str = DOCKER) -> None:
    """Pass when the run's verdict is `verified` (and, by default, its state `succeeded`); else
    fail with `run_report`, printed as well so the junit keeps it."""
    ok = status.get("verdict") == "verified"
    if require_succeeded:
        ok = ok and status.get("state") == "succeeded"
    if ok:
        return
    report = run_report(status, run_dir, container=container, docker=docker)
    print(report)
    pytest.fail("the run did not end verified:\n" + report, pytrace=True)
