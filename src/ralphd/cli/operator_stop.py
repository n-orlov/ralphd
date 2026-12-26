"""The host's record of an operator's stop (`SPEC.md` §3.2): `operator-stop.json` in the run's
control directory, which only the host writes and no container mounts."""

from __future__ import annotations

from pathlib import Path

from ..engine.state import atomic_write_json, utcnow

OPERATOR_STOP_FILE = "operator-stop.json"
OPERATOR_STOP_SCHEMA = 1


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
