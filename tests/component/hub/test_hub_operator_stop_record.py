"""The hub's delete records the operator's stop in the run's control directory as
`rm --force` does (PRD C; `tests/component/cli/test_cli_operator_stop_record.py`)."""

from __future__ import annotations

import json
import shutil
import types

import pytest

from ralphd.cli import main as cli
from tests.docker_boundary import job_container_id

RUN = "r1"
CID = job_container_id(f"ralphd-{RUN}")
RECORD, MARKER = "operator-stop.json", "operator-termination.json"


def _record_path(hub):
    return hub.registry / "control" / RUN / RECORD


def _state(hub) -> tuple[dict | None, dict | None]:
    """`(record, marker)` as they are now."""
    paths = (_record_path(hub), hub.run_dir(RUN) / MARKER)
    return tuple(json.loads(p.read_text()) if p.is_file() else None for p in paths)


def _delete(hub, monkeypatch) -> tuple[dict | None, dict | None]:
    """Delete the run; `(record, marker)` as they are when the removal deletes its first directory."""
    seen: list[tuple] = []

    def rmtree(path, *args, **kwargs):
        if not seen and str(path).startswith(str(hub.registry / "runs")):
            seen.append(_state(hub))
        return shutil.rmtree(path, *args, **kwargs)

    monkeypatch.setattr(cli, "shutil", types.SimpleNamespace(**{**vars(shutil), "rmtree": rmtree}))
    code, body = hub.delete(RUN)
    assert code == 200, body
    return seen[0]


def test_delete_records_the_inspected_container_and_removes_the_record_with_the_run(make_hub, monkeypatch):
    hub = make_hub(container=True)
    hub.seed(RUN)

    record, marker = _delete(hub, monkeypatch)

    assert record.pop("at")
    assert record == {"schema": 1, "runId": RUN, "container": CID, "action": "stop",
                      "reason": marker["reason"]}
    assert not _record_path(hub).exists()


def test_delete_without_a_container_records_null(make_hub, monkeypatch):
    """A sibling docker will not remove keeps the run's state."""
    hub = make_hub(siblings=("sib1",))
    hub.seed(RUN)
    remove = hub.fake._rm
    monkeypatch.setattr(hub.fake, "_rm",
                        lambda args: ("", 1, "device is busy") if args[-1] == "sib1" else remove(args))

    code, body = hub.delete(RUN)

    assert code == 500, body
    record, _ = _state(hub)
    assert record["container"] is None and record["runId"] == RUN


def test_delete_writes_the_record_before_the_marker(make_hub, monkeypatch):
    hub = make_hub(container=True)
    hub.seed(RUN)
    held: list[bool] = []
    write = cli.record_operator_termination

    def marking(*args, **kwargs):
        held.append(_record_path(hub).is_file())
        return write(*args, **kwargs)

    monkeypatch.setattr(cli, "record_operator_termination", marking)

    _delete(hub, monkeypatch)

    assert held == [True]


@pytest.mark.parametrize("failing", ["marker", "record"])
def test_delete_goes_on_when_one_write_fails(make_hub, monkeypatch, capsys, failing):
    """A directory at the name of the marker, or of the record."""
    hub = make_hub(container=True)
    hub.seed(RUN)
    path = hub.run_dir(RUN) / MARKER if failing == "marker" else _record_path(hub)
    path.mkdir(parents=True)

    record, marker = _delete(hub, monkeypatch)

    assert (record is None, marker is None) == (failing == "record", failing == "marker")
    stderr = capsys.readouterr().err
    assert "warning" in stderr and str(path) in stderr
    assert not hub.run_dir(RUN).exists()
