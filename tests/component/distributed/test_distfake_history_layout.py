"""E.4: the history a fake engine's script shapes, and the 0.x run-directory layout it is written in."""

from __future__ import annotations

import json
import os

import pytest

from ralphd.dist.lock import LockState, lock_path, read_lock
from ralphd.dist.protocol import engine_records
from ralphd.dist.protocol.durable import read_record
from ralphd.engine.state import DOC_IN_RUN, RUN_DOCUMENTS
from ralphd.testing.distfake import history
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.engine import FakeEngine, ScriptError, parse_script
from ralphd.testing.distfake.fs import RecordingFilesystem

pytestmark = pytest.mark.component

SHAPED = {
    "events": 7,
    "iterations": 3,
    "log_bytes": 1000,
    "line_bytes": [30, 200],
    "artifacts": {"report.bin": 4096, "deep/er/empty": 0, "deep/note.txt": 17},
    "documents": {"notes.md": 300, "review-findings.md": 0, "composite-prd.md": 81, "debt.md": 5},
    "seed": 7,
}
LOGS = [os.path.join("iterations", f"{number:04d}", "output.jsonl") for number in (1, 2, 3)]


def test_the_state_documents_are_those_0x_keeps_in_a_run_directory() -> None:
    assert history.DOCUMENTS == tuple(name for _, name, where, _ in RUN_DOCUMENTS if where == DOC_IN_RUN)


def _engine(run_dir, script=None, *, epoch: int = 1, **kwargs) -> FakeEngine:
    return FakeEngine(
        run_dir, assignment=f"a-{epoch}", epoch=epoch, marker="root-1",
        payload=json.dumps(SHAPED if script is None else script), clock=FakeClock(), history=True, **kwargs,
    )


def _run(engine: FakeEngine) -> None:
    assert engine.start()
    while engine.step():
        pass
    assert engine.done


def _files(run_dir, *under: str) -> dict[str, bytes]:
    """Every file under `under`, by its path in the run directory."""
    found = {}
    for one in under:
        path = run_dir / one
        for member in [path] if path.is_file() else sorted(path.rglob("*")):
            if member.is_file():
                found[str(member.relative_to(run_dir))] = member.read_bytes()
    return found


def _sized(run_dir) -> dict[str, bytes]:
    logs = {name: (run_dir / name).read_bytes() for name in LOGS}
    return {**logs, **_files(run_dir, "artifacts", *SHAPED["documents"])}


def _json(path):
    return json.loads(path.read_bytes())


def test_the_script_sets_iterations_log_and_line_lengths_artifacts_and_documents(tmp_path):
    _run(_engine(tmp_path))
    assert sorted(os.listdir(tmp_path / "iterations")) == ["0001", "0002", "0003"]
    logs = [(tmp_path / name).read_bytes() for name in LOGS]
    assert [len(log) for log in logs] == [1000] * 3
    assert len(set(logs)) == 3, "each iteration's log is its own"
    for log in logs:  # lines of 30 and 200 in turn, newline included, and the last one cut
        lines = log.split(b"\n")
        assert [len(line) + 1 for line in lines[:-1]] == [30, 200] * 4 + [30]
        assert len(lines[-1]) == 50 and log.decode("ascii")
    sizes = {name: len(data) for name, data in _files(tmp_path, "artifacts").items()}
    assert sizes == {f"artifacts/{name}": size for name, size in SHAPED["artifacts"].items()}
    assert {name: (tmp_path / name).stat().st_size for name in SHAPED["documents"]} == SHAPED["documents"]


def test_the_same_script_and_seed_give_the_same_bytes_and_another_seed_others(tmp_path):
    for name, script in (("one", SHAPED), ("same", SHAPED), ("other", {**SHAPED, "seed": 8})):
        _run(_engine(tmp_path / name, script))
    one, same, other = (_sized(tmp_path / name) for name in ("one", "same", "other"))
    assert one == same
    assert one.keys() == other.keys()
    assert [name for name in one if one[name] == other[name]] == [
        "artifacts/deep/er/empty", "review-findings.md",  # the empty ones
    ]


def test_a_sized_log_grows_with_the_events_of_its_iteration(tmp_path):
    engine = _engine(tmp_path)
    assert engine.start()
    lengths = []
    for _ in range(SHAPED["events"]):
        assert engine.step()
        lengths.append([(tmp_path / name).stat().st_size for name in LOGS if (tmp_path / name).exists()])
    # events 1-3 are the first iteration's, 4-5 the second's, 6-7 the third's
    assert lengths == [
        [333], [666], [1000], [1000, 500], [1000, 1000], [1000, 1000, 500], [1000, 1000, 1000],
    ]
    engine.kill()


def test_without_log_bytes_each_iteration_holds_its_events_lines(tmp_path):
    _run(_engine(tmp_path, {"events": 5, "iterations": 2}))
    logs = [[json.loads(line) for line in (tmp_path / name).read_bytes().splitlines()] for name in LOGS[:2]]
    assert [[(one["iteration"], one["n"]) for one in log] for log in logs] == [
        [(1, 1), (1, 2), (1, 3)], [(2, 4), (2, 5)],
    ]
    usage = [_json(tmp_path / "iterations" / f"000{n}" / "meta.json")["usage"]["input"] for n in (1, 2)]
    assert usage == [30, 20]


@pytest.mark.parametrize("events", [0, 1])
def test_iterations_that_have_no_event_are_written_whole(tmp_path, events):
    _run(_engine(tmp_path, {"events": events, "iterations": 3, "log_bytes": 100}))
    assert [(tmp_path / name).stat().st_size for name in LOGS] == [100] * 3
    assert all(_json(tmp_path / name.replace("output.jsonl", "meta.json"))["endedAt"] is not None for name in LOGS)


def test_iteration_numbers_go_on_across_a_resume_and_a_finished_log_never_changes(tmp_path):
    _run(_engine(tmp_path, {**SHAPED, "outcome": "failed"}))
    first = _files(tmp_path, "iterations")
    killed = _engine(tmp_path, epoch=2)
    assert killed.start()
    for _ in range(4):
        assert killed.step()
    killed.kill()
    second = _files(tmp_path, "iterations")
    _run(_engine(tmp_path, epoch=3))

    third = _files(tmp_path, "iterations")
    assert sorted(os.listdir(tmp_path / "iterations")) == [f"{n:04d}" for n in range(1, 9)]
    assert {name: third[name] for name in first} == first
    # the killed engine's iterations, the finished and the unfinished one, are left as they were
    assert {name: third[name] for name in second} == second
    epochs = [_json(tmp_path / "iterations" / f"{n:04d}" / "meta.json")["epoch"] for n in range(1, 9)]
    assert epochs == [1, 1, 1, 2, 2, 3, 3, 3]
    assert _json(tmp_path / "status.json") == {"state": "succeeded", "iteration": 8, "epoch": 3}


def test_the_layout_stands_beside_a1s_records(tmp_path):
    _run(_engine(tmp_path))
    assert sorted(os.listdir(tmp_path)) == sorted([
        "artifacts", "events", "iterations", "oracle.jsonl",
        "composite-prd.md", "debt.md", "notes.md", "review-findings.md", "status.json", "tasks.json",
        "identity.json", os.path.basename(lock_path(tmp_path)),
    ])
    for number in (1, 2, 3):
        assert sorted(os.listdir(tmp_path / "iterations" / f"{number:04d}")) == ["meta.json", "output.jsonl"]
    assert _json(tmp_path / "tasks.json")["tasks"][0]["status"] == "completed"


class Killed(Exception):
    """The process dies where it is raised."""


class _KillBeforeTheExitRecord(RecordingFilesystem):
    """Keeps what each file held when it was last synced; dies as the exit record is begun."""

    def __init__(self) -> None:
        super().__init__()
        self.synced: dict[str, int] = {}
        self.identities = 0

    def fsync(self, fd):
        super().fsync(fd)
        self.synced[self._open[fd]] = os.fstat(fd).st_size

    def create_temp(self, directory, name):
        if name == "identity.json":
            self.identities += 1
            if self.identities == 2:
                raise Killed
        return super().create_temp(directory, name)


def test_every_log_is_durable_when_the_engine_is_killed_before_its_exit_record(tmp_path):
    _run(_engine(tmp_path / "whole"))
    run = tmp_path / "killed"
    fs = _KillBeforeTheExitRecord()
    engine = _engine(run, fs=fs)
    assert engine.start()
    with pytest.raises(Killed):
        while engine.step():
            pass
    engine.kill()

    for name in LOGS:  # as after a power cut: what was not synced is gone
        os.truncate(run / name, fs.synced[str(run / name)])
        assert (run / name).read_bytes() == (tmp_path / "whole" / name).read_bytes()
    identity = read_record(engine_records.identity_path(run), engine_records.IDENTITY_FIELDS)
    assert identity["exit"] is None and read_lock(run) is LockState.FREE


def test_every_logs_sync_is_in_the_trace_before_the_exit_record(tmp_path):
    fs = RecordingFilesystem()
    _run(_engine(tmp_path, fs=fs))
    trace = [(op.op, op.path, op.target) for op in fs.ops]
    exit_record = max(
        i for i, (op, _, target) in enumerate(trace) if op == "rename" and target.endswith("identity.json")
    )
    for name in LOGS:
        path = str(tmp_path / name)
        steps = [op for op, at, _ in trace[:exit_record] if at == path]
        assert steps[0] == "create" and steps[-2:] == ["fsync", "close"], steps
        directory = os.path.dirname(path)
        assert ("fsync_dir", directory, None) in trace[:exit_record]
        assert ("fsync_dir", os.path.dirname(directory), None) in trace[:exit_record]


BAD = {
    "no_iteration": {"iterations": 0},
    "a_size_of_text": {"log_bytes": "10"},
    "lines_without_a_log": {"line_bytes": 10},
    "no_line_length": {"log_bytes": 10, "line_bytes": []},
    "an_empty_line": {"log_bytes": 10, "line_bytes": [3, 0]},
    "artifacts_as_a_list": {"artifacts": ["a"]},
    "a_negative_size": {"artifacts": {"a": -1}},
    "an_absolute_artifact": {"artifacts": {"/a": 1}},
    "a_climbing_artifact": {"artifacts": {"a/../b": 1}},
    "a_hidden_artifact": {"artifacts": {".a": 1}},
    "an_artifact_inside_another": {"artifacts": {"a": 1, "a/b": 1}},
    "no_state_document": {"documents": {"identity.json": 1}},
    "a_seed_below_zero": {"seed": -1},
}


@pytest.mark.parametrize("name", BAD)
def test_a_shape_that_cannot_be_written_is_no_script(name):
    with pytest.raises(ScriptError):
        parse_script(json.dumps({"events": 1, **BAD[name]}))
