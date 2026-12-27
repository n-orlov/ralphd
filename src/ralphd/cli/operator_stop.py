"""The host's record of an operator's stop (`SPEC.md` §3.2): `operator-stop.json` in the run's
control directory, which only the host writes and no container mounts."""

from __future__ import annotations

import json
from pathlib import Path

from ..engine.state import atomic_write_json, open_in_run_dir, utcnow

OPERATOR_STOP_FILE = "operator-stop.json"
OPERATOR_STOP_SCHEMA = 1
# above what a `--reason` of the longest argument a command line takes comes to
OPERATOR_STOP_MAX_BYTES = 1024 * 1024


def write_operator_stop(cdir: Path, run_id: str, container: str | None, action: str,
                        reason: str) -> None:
    """Replace the record in the control directory `cdir`, atomically. `container` is the full id
    of the job container that the command acted on, None when there was none; a later stop
    replaces an earlier one."""
    cdir = Path(cdir)
    cdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_write_json(cdir / OPERATOR_STOP_FILE,
                      {"schema": OPERATOR_STOP_SCHEMA, "runId": run_id, "container": container,
                       "action": action, "reason": reason, "at": utcnow()})


def read_operator_stop(cdir: Path, run_id: str) -> dict | None:
    """The valid record of run `run_id` in the control directory `cdir`, else None: a regular
    file of the known schema that names this run, with the container as a text or null."""
    try:
        with open_in_run_dir(cdir, OPERATOR_STOP_FILE) as opened:
            data = opened.read(OPERATOR_STOP_MAX_BYTES + 1)
        if len(data) > OPERATOR_STOP_MAX_BYTES:
            return None
        doc = json.loads(data.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    # `type`, not `==`: a boolean is no number here
    if not (isinstance(doc, dict) and type(doc.get("schema")) is int
            and doc["schema"] == OPERATOR_STOP_SCHEMA and doc.get("runId") == run_id
            and isinstance(doc.get("container", 0), (str, type(None)))):
        return None
    return doc
