"""E.4: with the history on, every old fault of the fake engine keeps its outcome, the guard on and off.

Each test of ``test_distfake_engine`` is collected here again, run with engines that write a history of
two sized iterations with an artifact and a document. The history's own file operations are kept off
the engine's filesystem seam, so that the traces those tests assert are a1's; what history adds to the
trace is ``test_distfake_engine_history``'s subject.

Two tests there assert what the guard gives: the order of the records, and that an engine refused over
its source leaves the identity record alone. Without the guard their outcome is another with no history
at all, so what they assert cannot be asserted there. `COMPARED` runs the scenario of each with and
without history instead, the guard on and off: the outcome is pinned and history leaves it alone.
"""

from __future__ import annotations

import json
import sys

import pytest

from ralphd.dist.lock import LockState
from ralphd.dist.protocol import engine_records, seam
from ralphd.dist.protocol.durable import Filesystem
from ralphd.testing.distfake.engine import ScriptError, parse_script
from ralphd.testing.distfake.fs import RecordingFilesystem
from tests.component.distributed import test_distfake_engine as old
from tests.event_wait import wait_for_event

pytestmark = pytest.mark.component

SHAPE = {"iterations": 2, "log_bytes": 200, "artifacts": {"a/b": 10}, "documents": {"debt.md": 10}}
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
    guards = ["on"] if metafunc.function.__name__ in COMPARED else ["on", "off"]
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


def _records(run_dir):
    """What the run directory holds of a1's records, without what names each directory's own file."""
    identity, mark = old.identity(run_dir), old.mark(run_dir)
    for one in (mark, (identity["exit"] or {}).get("mark", {})):
        for own in ("device", "inode"):
            one.pop(own, None)
    return {
        "identity": identity, "mark": mark, "source": old.source_lines(run_dir), "lock": old.read_lock(run_dir),
        "oracle": [(record["record"], record["epoch"]) for record in old.read_oracle(run_dir)],
    }


def _history(run_dir):
    paths = [*run_dir.glob("iterations/*/*"), run_dir / "status.json", run_dir / "tasks.json"]
    return {path: path.read_bytes() for path in paths if path.is_file()}


def _in_order(run_dir, *, history: bool):
    """The steps on the seam and the records after the start and after each step up to the exit."""
    fs = RecordingFilesystem()
    engine = make(run_dir, _shaped('{"events":2}'), history=history, fs=fs)
    if history:
        engine.history.fs = Filesystem()
    outcome = [(engine.start(), engine.done, old.steps(fs, run_dir), _records(run_dir))]
    for _ in range(4):  # two events, the exit, and nothing after it
        outcome.append((engine.step(), engine.done, old.steps(fs, run_dir), _records(run_dir)))
    assert bool(_history(run_dir)) == history
    return outcome


def _check_in_order(outcome, guard: str) -> None:
    source, identity = old.CREATE_SOURCE, old.replaced("identity.json")
    started = [("lock", "."), *(source + identity if guard == "on" else identity + source)]
    first, second = started + old.EMIT, started + old.EMIT * 2
    ended = second + old.EXIT
    assert [seen[:3] for seen in outcome] == [
        (True, False, started), (True, False, first), (True, False, second), (True, True, ended), (False, True, ended),
    ]


def _restarted(run_dir, *, history: bool):
    """What an engine started over another's source comes to, and the records before and after it."""
    first = make(run_dir, _shaped('{"events":2}'), history=history, pid=1, start_time=5)
    assert first.start()
    old.drive(first)
    before, written = _records(run_dir), _history(run_dir)
    assert bool(written) == history
    again = make(run_dir, _shaped('{"events":2}'), history=history)
    started = again.start()
    assert _history(run_dir) == written, "a refused engine writes no history"
    return started, again.done, before, _records(run_dir)


def _check_restarted(outcome, guard: str) -> None:
    started, done, before, after = outcome
    assert (started, done, after["lock"]) == (False, True, LockState.FREE)
    assert after["oracle"] == [*before["oracle"], ("start", 1), ("lock", 1), ("source_exists", 1)]
    assert (after["mark"], after["source"]) == (before["mark"], before["source"])
    # without the guard the refused engine has put its own identity over the first's
    assert (after["identity"] == before["identity"]) == (guard == "on")


# the old tests that assert what the guard gives: the scenario of each, and what it comes to
COMPARED = {
    "test_the_records_are_written_in_order_through_the_filesystem_seam": (_in_order, _check_in_order),
    "test_an_engine_is_never_restarted_over_its_source": (_restarted, _check_restarted),
}


@pytest.mark.parametrize("guard", ["on", "off"])
@pytest.mark.parametrize("name", COMPARED)
def test_what_the_guard_gives_comes_to_the_same_with_and_without_history(tmp_path, name, guard):
    scenario, check = COMPARED[name]
    with seam.disabled(*(["source_before_identity"] if guard == "off" else [])):
        plain, written = (scenario(tmp_path / str(history), history=history) for history in (False, True))
    check(plain, guard)
    assert written == plain
