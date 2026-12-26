"""E.4: with the history on, every old fault of the fake engine keeps its outcome, the guard on and off.

Each test of ``test_distfake_engine`` is collected here again, run with engines that write a history of
two sized iterations with an artifact and a document. The history's own file operations are kept off
the engine's filesystem seam, so that the traces those tests assert are a1's; what history adds to the
trace is ``test_distfake_engine_history``'s subject.

Two tests there assert what the guard gives, the order of the records and that an engine refused over
its source leaves the identity record alone. Without the guard their outcome is another with no history
at all, so they run here with the guard on; the second is compared with and without history below.
"""

from __future__ import annotations

import json
import sys

import pytest

from ralphd.dist.protocol import engine_records, seam
from ralphd.dist.protocol.durable import Filesystem
from ralphd.testing.distfake.engine import ScriptError, parse_script
from tests.component.distributed import test_distfake_engine as old
from tests.event_wait import wait_for_event

pytestmark = pytest.mark.component

SHAPE = {"iterations": 2, "log_bytes": 200, "artifacts": {"a/b": 10}, "documents": {"debt.md": 10}}
GUARDED = {
    "test_the_records_are_written_in_order_through_the_filesystem_seam",
    "test_an_engine_is_never_restarted_over_its_source",
}

UNGUARDED = """
import sys
from ralphd.dist.protocol import seam
from ralphd.testing.distfake import engine

with seam.disabled("source_before_identity"):
    sys.exit(engine.main(sys.argv[1:]))
"""

globals().update({name: value for name, value in vars(old).items() if name.startswith("test_")})


def _counted(run_dir, count: int) -> None:
    """Until a child engine's mark says it has emitted `count` events. Without the guard the identity
    record is there before the mark, so the mark is waited for by itself."""

    def emitted() -> bool | None:
        found = old.mark(run_dir)
        return True if found is not None and found["count"] == count else None

    wait_for_event(emitted, what=f"the child's event {count}")


def pytest_generate_tests(metafunc):
    if metafunc.function.__module__ != old.__name__:  # this module's own
        return
    guards = ["on"] if metafunc.function.__name__ in GUARDED else ["on", "off"]
    metafunc.parametrize("history_guard", guards, indirect=True)


def _shaped(payload: str) -> str:
    try:
        parse_script(payload)
    except ScriptError:
        return payload  # what is no script stays as it was
    return json.dumps({**json.loads(payload), **SHAPE})


make = old.make_engine


@pytest.fixture(autouse=True)
def history_guard(request, monkeypatch):
    """Every engine of an old test writes a history; `off` disables `source_before_identity`."""
    if not hasattr(request, "param"):  # this module's own test
        yield
        return
    argument = engine_records.launch_argument

    def made(run_dir, payload, **kwargs):
        engine = make(run_dir, _shaped(payload), history=True, **kwargs)
        engine.history.fs = Filesystem()
        return engine

    def launched(**kwargs):
        kwargs["payload"] = _shaped(kwargs["payload"])
        return argument(history=True, **kwargs)

    monkeypatch.setattr(old, "make_engine", made)
    monkeypatch.setattr(engine_records, "launch_argument", launched)
    if request.param == "on":
        yield
        return
    monkeypatch.setattr(old, "ENGINE", [sys.executable, "-c", UNGUARDED])  # for the child engines
    monkeypatch.setattr(old, "wait_for_count", _counted)
    with seam.disabled("source_before_identity"):
        yield


def _restarted(run_dir, *, history: bool):
    """What an engine started over another's source comes to, and what it leaves of a1's records."""
    first = make(run_dir, '{"events":2}', history=history, pid=1, start_time=5)
    assert first.start()
    old.drive(first)
    before = _history(run_dir)
    again = make(run_dir, '{"events":2}', history=history)
    started = again.start()
    assert _history(run_dir) == before, "a refused engine writes no history"
    identity = old.identity(run_dir)
    mark = old.mark(run_dir)
    for one in (mark, (identity["exit"] or {}).get("mark", {})):
        for own in ("device", "inode"):  # each run directory's own file
            one.pop(own, None)
    return (
        started, again.done, identity, mark, old.source_lines(run_dir), old.read_lock(run_dir),
        [record["record"] for record in old.read_oracle(run_dir)],
    )


def _history(run_dir):
    paths = [*run_dir.glob("iterations/*/*"), run_dir / "status.json", run_dir / "tasks.json"]
    return {path: path.read_bytes() for path in paths if path.is_file()}


@pytest.mark.parametrize("guard", ["on", "off"])
def test_a_restart_over_the_source_comes_to_the_same_with_and_without_history(tmp_path, guard):
    with seam.disabled(*(["source_before_identity"] if guard == "off" else [])):
        outcomes = [_restarted(tmp_path / str(history), history=history) for history in (False, True)]
    assert outcomes[0] == outcomes[1]
    assert outcomes[0][:2] == (False, True)
