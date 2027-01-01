"""No module of the distributed product reads a clock but `protocol/clock.py` (P.1.6) and those that did
before the controller had a journal. What needs a time takes the clock, or `ControllerTime`, from there."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests.component.distributed.item_cpu import cpu_time  # noqa: F401

DIST = Path(__file__).resolve().parents[2] / "src" / "ralphd" / "dist"

CLOCK = "protocol/clock.py"
# the modules that read a clock at 3b4c327e, each for an interval or a time an operator reads
BEFORE = {
    "client/connection.py", "controller/admin_server.py", "controller/api.py", "controller/commands.py",
    "controller/delivery.py", "controller/enrolment.py", "controller/first_admin.py", "controller/following.py",
    "controller/history.py", "controller/links.py", "controller/refusals.py", "controller/streaming.py",
    "controller/tokens.py", "controller/writes.py", "launcher/launcher.py", "worker/link.py", "worker/reading.py",
}

# names that read a clock wherever they come from
READINGS = frozenset(
    "monotonic monotonic_ns boottime_ns time_ns perf_counter perf_counter_ns process_time process_time_ns"
    " thread_time thread_time_ns clock_gettime clock_gettime_ns utcnow today".split()
)
# the functions of `time` that read the clock when they are given no time, with how many arguments that is
UNGIVEN = {"gmtime": 0, "localtime": 0, "ctime": 0, "asctime": 0, "strftime": 1}


def reads(source: str) -> list[int]:
    """The lines of `source` that read a clock: the system's, the event loop's or a `Clock`."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.module == "time":
            if any(one.name in READINGS | {"time", "*"} | set(UNGIVEN) for one in node.names):
                found.append(node.lineno)
        elif isinstance(node, ast.Attribute):
            holder = getattr(node.value, "attr", getattr(node.value, "id", ""))
            if (
                node.attr in READINGS
                or (node.attr == "time" and holder == "time")
                or (node.attr == "now" and holder in ("datetime", "date"))
            ):
                found.append(node.lineno)
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", None)
            holder = getattr(getattr(node.func, "value", None), "id", "")
            if name == "time" and holder != "time":  # a clock's or a loop's
                found.append(node.lineno)
            elif holder == "time" and UNGIVEN.get(name, -1) == len(node.args):
                found.append(node.lineno)
    return sorted(set(found))


def readers(sources: dict[str, str]) -> set[str]:
    return {name for name, source in sources.items() if reads(source)}


def dist_sources() -> dict[str, str]:
    return {path.relative_to(DIST).as_posix(): path.read_text(encoding="utf-8") for path in DIST.rglob("*.py")}


def test_no_other_module_reads_a_clock():
    assert readers(dist_sources()) - BEFORE == {CLOCK}


def test_the_list_of_the_earlier_readers_names_no_module_that_reads_none():
    assert BEFORE <= readers(dist_sources())


@pytest.mark.parametrize(
    "source",
    [
        "import time\ntime.time()",
        "import time\ntime.monotonic()",
        "import time as t\nt.monotonic_ns()",
        "import time\ntime.clock_gettime_ns(time.CLOCK_BOOTTIME)",
        "import time\nnow = time.time",
        "from time import monotonic",
        "from time import time",
        "import time\ntime.strftime('%Y')",
        "import time\ntime.gmtime()",
        "from datetime import datetime\ndatetime.now()",
        "import datetime\ndatetime.datetime.utcnow()",
        "loop.time()",
        "self.clock.time()",
        "self.clock.monotonic()",
        "self.clock.boottime_ns()",
    ],
)
def test_a_planted_reading_is_reported(source):
    sources = dist_sources() | {"store/a_new_module.py": source}
    assert readers(sources) - BEFORE == {CLOCK, "store/a_new_module.py"}


@pytest.mark.parametrize(
    "source",
    [
        "import time\ntime.sleep(1)",
        "import time\ntime.strftime('%Y', given)",
        "import time\ntime.gmtime(given)",
        "controller_time.now()",
        "controller_time.call_at(expiry, callback)",
        "clock.call_later(1, callback)",
        "entry.time",
    ],
)
def test_what_reads_no_clock_is_not_reported(source):
    assert reads(source) == []
