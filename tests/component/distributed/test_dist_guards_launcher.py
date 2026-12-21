"""F.2 rows of the launcher: each scenario passes on the real code and reaches its guard."""

from __future__ import annotations

from collections import Counter

import pytest

from ralphd.dist.launcher.launcher import Launcher
from ralphd.dist.protocol import engine_records, seam
from ralphd.dist.protocol.durable import write_record
from ralphd.testing.distfake.clock import FakeClock

pytestmark = pytest.mark.component


class Died(BaseException):
    """The launcher process ends here; nothing in it handles this."""


@pytest.fixture(autouse=True)
def fresh_hits():
    seam.reset_hits()


def open_launcher(root, spawn) -> Launcher:
    launcher = Launcher(
        run_root=root, engine_command=["engine"], launch_timeout=10, clock=FakeClock(), spawn=spawn
    )
    launcher.open()
    return launcher


@pytest.mark.parametrize("variant", ["no_wal_double_spawn"])
def test_guard_starting_before_spawn(tmp_path, variant: str) -> None:
    """J1: the launcher dies as its spawn returns, before the engine has the run's lock, and the
    worker asks the restarted launcher to start again: the assignment is spawned once."""
    write_record(engine_records.run_root_marker_path(tmp_path), {"identity": "install-1"})
    spawned: Counter[str] = Counter()

    def spawn(argv):
        spawned[engine_records.read_launch_argument(argv[-1])["assignment"]] += 1
        raise Died

    def answer(argv):
        spawned[engine_records.read_launch_argument(argv[-1])["assignment"]] += 1
        return object()

    request = {"verb": "start", "run": "run-1", "assignment": "a-1", "epoch": 1, "payload": '{"events":1}'}
    first = open_launcher(tmp_path, spawn)
    with pytest.raises(Died):
        first.handle(request)
    first.close()  # its death frees its lock
    assert spawned == {"a-1": 1}

    open_launcher(tmp_path, answer).handle(request)

    assert spawned == {"a-1": 1}, "J1: the assignment was spawned twice"
    assert seam.hits()["starting_before_spawn"] > 0
