"""H.3: a `PermissionError` on the protected task record is repaired once.

`write_protected_tasks_json` re-asserts the record directory's owner and mode
(root, 0700) and retries the write once; a second failure raises
`RecordWriteFault`, which the engine ends as the resumable `record_write`
infrastructure fault (the engine half is in
tests/component/engine/test_record_write_fault.py).

No root is needed: a fake privilege layer stands in for `setresuid`/`chown`,
and the failure is injected on the `os.replace` that lands the record.
"""

from __future__ import annotations

import json
import stat
from types import SimpleNamespace

import pytest

from ralphd.engine import privsep

AGENT_UID = 1000


@pytest.fixture
def boundary(monkeypatch):
    chowns: list[tuple[str, int, int]] = []
    monkeypatch.setattr(privsep, "separated", lambda: True)
    monkeypatch.setattr(privsep, "agent_identity",
                        lambda: SimpleNamespace(uid=AGENT_UID, gid=AGENT_UID))
    monkeypatch.setattr(privsep.os, "setresuid", lambda r, e, s: None)
    monkeypatch.setattr(privsep.os, "chown",
                        lambda p, u, g: chowns.append((str(p), u, g)))
    return chowns


def _fail_replace(monkeypatch, target, times: int) -> list[int]:
    """Make the record's `os.replace` raise `PermissionError` `times` times."""
    real = privsep.os.replace
    attempts: list[int] = []

    def replace(src, dst, *a, **kw):
        if str(dst) == str(target):
            attempts.append(1)
            if len(attempts) <= times:
                raise PermissionError(13, "Permission denied", str(dst))
        return real(src, dst, *a, **kw)

    monkeypatch.setattr(privsep.os, "replace", replace)
    return attempts


def test_a_first_failure_is_repaired_and_the_write_lands(
        tmp_path, boundary, monkeypatch):
    record_dir = tmp_path / "record"
    protected = record_dir / "tasks.json"
    view = tmp_path / "tasks.json"
    attempts = _fail_replace(monkeypatch, protected, times=1)

    privsep.write_protected_tasks_json(protected, view, {"tasks": [1]})

    assert len(attempts) == 2                      # one failure, one retry
    assert json.loads(protected.read_text()) == {"tasks": [1]}
    assert json.loads(view.read_text()) == {"tasks": [1]}
    # The directory's owner and mode were re-asserted before the retry.
    assert (str(record_dir), 0, 0) in boundary
    assert boundary.count((str(record_dir), 0, 0)) >= 2
    assert stat.S_IMODE(record_dir.stat().st_mode) == 0o700


def test_a_second_failure_raises_the_record_write_fault(
        tmp_path, boundary, monkeypatch):
    protected = tmp_path / "record" / "tasks.json"
    attempts = _fail_replace(monkeypatch, protected, times=2)

    with pytest.raises(privsep.RecordWriteFault) as raised:
        privsep.write_protected_tasks_json(
            protected, tmp_path / "tasks.json", {"tasks": [1]})

    assert len(attempts) == 2                      # exactly one retry
    assert raised.value.path == protected
    assert privsep.RecordWriteFault.FAULT_CLASS == "record_write"
    assert not protected.exists()


def test_the_fault_is_not_an_exception_a_handler_can_swallow():
    # `except Exception` / `except OSError` between the write and the loop
    # must not turn a lost record into a carried-on run.
    assert not issubclass(privsep.RecordWriteFault, Exception)


def test_a_clean_write_never_repairs(tmp_path, boundary, monkeypatch):
    protected = tmp_path / "record" / "tasks.json"
    attempts = _fail_replace(monkeypatch, protected, times=0)
    privsep.write_protected_tasks_json(
        protected, tmp_path / "tasks.json", {"tasks": []})
    assert len(attempts) == 1
    # one chown from the ordinary per-write assertion, none from a repair
    assert boundary.count((str(protected.parent), 0, 0)) == 1


# -- the record of accepted answers, beside the task record ----------------

def test_the_answers_record_is_written_where_only_root_reads_and_writes(
        tmp_path, boundary):
    record = tmp_path / "record" / "answers.json"

    privsep.write_protected_json(record, {"exhausted": []})

    assert json.loads(record.read_text()) == {"exhausted": []}
    assert (str(record.parent), 0, 0) in boundary
    assert stat.S_IMODE(record.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(record.stat().st_mode) == 0o600
    assert list(record.parent.iterdir()) == [record]      # no view copy


@pytest.mark.parametrize("times", [1, 2])
def test_a_refused_answers_write_is_repaired_once_then_faults(
        tmp_path, boundary, monkeypatch, times):
    record = tmp_path / "record" / "answers.json"
    attempts = _fail_replace(monkeypatch, record, times=times)

    if times == 1:
        privsep.write_protected_json(record, {})
        assert record.exists()
    else:
        with pytest.raises(privsep.RecordWriteFault):
            privsep.write_protected_json(record, {})
        assert not record.exists()
    assert len(attempts) == 2
