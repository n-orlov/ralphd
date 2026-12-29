"""D.6, E.4: the fake engine's five further kinds and its basic history, which only these tests turn on.

An engine started without them, as a launcher starts it, takes no entry in version 2's form and writes
no history. Its trace of file operations is a1's: history on adds only those that write the history and
make it durable.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from ralphd.dist.protocol import command_records, engine_records, seam
from ralphd.dist.protocol.clock import SystemClock
from ralphd.dist.protocol.durable import Filesystem, is_temporary
from ralphd.testing.distfake import history
from ralphd.testing.distfake.engine import EXIT_FINISHED, FakeEngine, read_oracle
from tests.event_wait import wait_bound

pytestmark = pytest.mark.component

WHO = {"id": "local", "name": "local"}


class _Traced(Filesystem):
    """Every file operation, as (name, the paths it acts on); a descriptor is its file's path."""

    def __init__(self, root) -> None:
        self.root = str(root)
        self.trace: list[tuple[str, str]] = []
        self._open: dict[int, str] = {}

    def _note(self, name: str, path: str) -> None:
        relative = os.path.relpath(path, self.root)
        if is_temporary(os.path.basename(relative)):  # its random name
            relative = os.path.join(os.path.dirname(relative), os.path.basename(relative).rsplit(".", 2)[0])
        self.trace.append((name, relative))

    def make_dir(self, path):
        self._note("make_dir", path)
        super().make_dir(path)

    def create(self, path):
        self._note("create", path)
        fd = super().create(path)
        self._open[fd] = path
        return fd

    def create_temp(self, directory, name):
        fd, path = super().create_temp(directory, name)
        self._open[fd] = path
        self._note("create_temp", path)
        return fd, path

    def write(self, fd, data):
        self._note("write", self._open[fd])
        super().write(fd, data)

    def fsync(self, fd):
        self._note("fsync", self._open[fd])
        super().fsync(fd)

    def close(self, fd):
        self._note("close", self._open.pop(fd))
        super().close(fd)

    def rename(self, source, target):
        self._note("rename", target)
        super().rename(source, target)

    def fsync_dir(self, directory):
        self._note("fsync_dir", directory)
        super().fsync_dir(directory)

    def read(self, path):
        self._note("read", path)
        return super().read(path)


def _engine(run_dir, *, epoch=1, script='{"events":2}', **kwargs):
    return FakeEngine(run_dir, assignment=f"a-{epoch}", epoch=epoch, marker="root-1", payload=script,
                      clock=SystemClock(), **kwargs)


def _run(engine):
    assert engine.start()
    while engine.step():
        pass
    assert engine.done
    return engine


def _send(run_dir, command, kind, *, arguments='{"text":"x"}', epoch=1, principal=WHO):
    command_records.send_command(run_dir, inbox=epoch, command=command, assignment=f"a-{epoch}", epoch=epoch,
                                 kind=kind, arguments=arguments, principal=principal)


def _reply(run_dir, command, epoch=1):
    with open(engine_records.reply_path(run_dir, epoch, command), "rb") as handle:
        found = json.load(handle)
    return found["answer"], found["result"]


def _applied(run_dir):
    return [r for r in read_oracle(run_dir) if r["record"] == "command"]


@pytest.mark.parametrize("kind", command_records.FURTHER_KINDS)
def test_a_further_kind_is_applied_once_with_its_id_arguments_and_author(tmp_path, kind):
    _send(tmp_path, "c-1", kind)
    engine = _engine(tmp_path)
    assert engine.start()
    assert engine.step()
    assert _reply(tmp_path, "c-1") == ("ok", "null")
    applied = [(r["command"], r["kind"], r["arguments"], r["principal"]) for r in _applied(tmp_path)]
    assert applied == [("c-1", kind, '{"text":"x"}', WHO)]
    # delivered again, to an engine that has forgotten the file: answered, not applied again
    engine._taken.clear()
    os.unlink(engine_records.reply_path(tmp_path, 1, "c-1"))
    assert engine.step()
    assert _reply(tmp_path, "c-1") == ("ok", "null")
    assert len(_applied(tmp_path)) == 1
    engine.kill()


def test_the_effect_is_recorded_before_the_reply(tmp_path, monkeypatch):
    _send(tmp_path, "c-1", "steer")
    engine = _engine(tmp_path)
    assert engine.start()
    seen = []
    monkeypatch.setattr(engine, "_reply", lambda *args: seen.append([r["command"] for r in _applied(tmp_path)]))
    assert engine.step()
    assert seen == [["c-1"]]
    engine.kill()


@pytest.mark.parametrize("kind", command_records.FURTHER_KINDS)
def test_an_a1_entry_of_a_further_kind_stays_unknown(tmp_path, kind):
    engine_records.send_command(tmp_path, inbox=1, command="c-1", assignment="a-1", epoch=1, kind=kind)
    engine = _engine(tmp_path)
    assert engine.start()
    assert engine.step()
    assert _reply(tmp_path, "c-1") == ("refused", '"unknown_kind"')
    assert _applied(tmp_path) == []
    engine.kill()


def _run_child(run_dir):
    launch = engine_records.launch_argument(run_dir=str(run_dir), assignment="a-1", epoch=1, marker="root-1",
                                            payload='{"events":2}')
    child = subprocess.run([sys.executable, "-m", "ralphd.testing.distfake.engine", launch],
                           timeout=wait_bound(), check=False)
    assert child.returncode == EXIT_FINISHED


def _run_in_process(run_dir):
    _run(_engine(run_dir))


@pytest.mark.parametrize("run", [_run_child, _run_in_process], ids=["as-launched", "in-process"])
def test_an_engine_takes_version_2s_form_beside_a1s_and_writes_no_history_unasked(tmp_path, run):
    _send(tmp_path, "c-steer", "steer")
    engine_records.send_command(tmp_path, inbox=1, command="c-a1", assignment="a-1", epoch=1, kind="note")
    run(tmp_path)
    assert sorted((r["command"], r["kind"]) for r in _applied(tmp_path)) == [("c-a1", "note"), ("c-steer", "steer")]
    assert not [name for name in os.listdir(tmp_path) if name in _HISTORY]


def test_a_note_in_version_2s_form_counts_and_names_its_author(tmp_path):
    _send(tmp_path, "c-1", "note", arguments="{}", principal=None)
    _run(_engine(tmp_path))
    assert _reply(tmp_path, "c-1") == ("ok", "1")
    assert [(r["count"], r["arguments"], r["principal"]) for r in _applied(tmp_path)] == [(1, "{}", None)]


def test_an_a1_note_records_what_it_did_in_a1(tmp_path):
    engine_records.send_command(tmp_path, inbox=1, command="c-1", assignment="a-1", epoch=1, kind="note")
    _run(_engine(tmp_path))
    assert [set(r) for r in _applied(tmp_path)] == [{"record", "assignment", "epoch", "at", "command", "kind", "count"}]


def _trace(tmp_path, name, **kwargs):
    run_dir = tmp_path / name / "run-1"
    engine_records.send_command(run_dir, inbox=1, command="c-1", assignment="a-1", epoch=1, kind="note")
    fs = _Traced(run_dir)
    _run(_engine(run_dir, fs=fs, **kwargs))
    return run_dir, fs.trace


_HISTORY = ("iterations", "artifacts", "status.json", "tasks.json", *history.DOCUMENTS)


def _of_history(step):
    return step[1].split(os.sep)[0].lstrip(".").startswith(_HISTORY)


def test_history_is_off_unless_asked_for_and_adds_only_its_own_operations(tmp_path):
    plain_dir, plain = _trace(tmp_path, "plain")
    assert not [name for name in os.listdir(plain_dir) if name in _HISTORY]
    assert not [step for step in plain if _of_history(step)]
    _, written = _trace(tmp_path, "written", history=True)
    # what history adds: its own files', and the sync of the run dir that holds their names
    added = list(written)
    for step in plain:
        added.remove(step)
    assert added and all(_of_history(step) or step == ("fsync_dir", ".") for step in added), added
    kept = iter(written)
    assert all(step in kept for step in plain), "a1's operations keep their order"


SHAPED = json.dumps({
    "events": 2, "iterations": 2, "log_bytes": 100, "artifacts": {"a/b": 10},
    "documents": {name: 10 for name in history.DOCUMENTS},
})


def test_without_the_guard_a_shaped_history_still_adds_only_its_own_operations(tmp_path):
    with seam.disabled("source_before_identity"):
        _, plain = _trace(tmp_path, "plain", script=SHAPED)
        _, written = _trace(tmp_path, "written", script=SHAPED, history=True)
    assert not [step for step in plain if _of_history(step)]
    added = list(written)
    for step in plain:
        added.remove(step)
    assert added and all(_of_history(step) or step == ("fsync_dir", ".") for step in added), added
    kept = iter(written)
    assert all(step in kept for step in plain), "a1's operations keep their order"


def test_the_log_and_every_document_are_durable_before_the_exit_record(tmp_path):
    _, trace = _trace(tmp_path, "run", history=True)
    exit_record = max(i for i, step in enumerate(trace) if step == ("rename", "identity.json"))
    log = os.path.join("iterations", "0001", "output.jsonl")
    last_write = max(i for i, step in enumerate(trace) if step == ("write", log))
    assert last_write < trace.index(("close", log)) < exit_record
    assert ("fsync", log) in trace[last_write:exit_record]
    assert trace.index(("fsync_dir", os.path.join("iterations", "0001"))) < exit_record
    for document in ("status.json", "tasks.json", os.path.join("iterations", "0001", "meta.json")):
        renamed = max(i for i, step in enumerate(trace) if step == ("rename", document))
        assert renamed < exit_record
        assert trace[renamed + 1] == ("fsync_dir", os.path.dirname(document) or ".")


def _json(path):
    return json.loads(path.read_text())


def test_the_basic_layout_of_a_run_and_its_resume(tmp_path):
    _run(_engine(tmp_path, history=True, script='{"events":2,"outcome":"failed"}'))
    first = tmp_path / "iterations" / "0001"
    log = (first / "output.jsonl").read_bytes()
    assert [json.loads(one)["n"] for one in log.splitlines()] == [1, 2]
    assert log.endswith(b"\n")
    assert _json(first / "meta.json")["usage"] == {"input": 20, "output": 10, "cost": {"total": 0.00003}}
    assert _json(tmp_path / "status.json") == {"state": "failed", "iteration": 1, "epoch": 1}
    assert _json(tmp_path / "tasks.json")["tasks"][0]["status"] == "failed"
    finished = {path.name: path.read_bytes() for path in first.iterdir()}
    _run(_engine(tmp_path, history=True, epoch=2))
    assert {path.name: path.read_bytes() for path in first.iterdir()} == finished
    assert sorted(path.name for path in (tmp_path / "iterations").iterdir()) == ["0001", "0002"]
    assert _json(tmp_path / "iterations" / "0002" / "meta.json")["epoch"] == 2
    assert _json(tmp_path / "status.json") == {"state": "succeeded", "iteration": 2, "epoch": 2}
    assert (tmp_path / "notes.md").read_text().endswith("Iteration 2.\n")
    assert os.listdir(tmp_path / history.ARTIFACTS_DIR) == ["summary.txt"]


def test_an_engine_that_is_killed_leaves_an_unfinished_iteration(tmp_path):
    engine = _engine(tmp_path, history=True)
    assert engine.start()
    assert engine.step()
    engine.kill()
    assert _json(tmp_path / "iterations" / "0001" / "meta.json")["endedAt"] is None
    assert _json(tmp_path / "status.json")["state"] == "running"
    assert (tmp_path / "iterations" / "0001" / "output.jsonl").read_bytes().count(b"\n") == 1
