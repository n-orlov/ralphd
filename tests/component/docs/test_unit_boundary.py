"""The unit boundary (PRD A.3), proven by `pytester`: a test under tests/unit/ that starts a
subprocess, opens a socket, sleeps, reads the wall clock or writes outside its temp dir
fails with a message naming the breach. One node per breach kind, each plants the breach in a
temp module under tests/unit/ and runs it through the real plugin (tests/unit_boundary.py).

The same module carries the nodes that keep the boundary honest: the clock adapter is
allowlisted, what a unit test may do (an in-process socketpair, a write under its temp dir,
a sleep or a clock read made by library code) still passes, a swallowed breach still fails,
and a module outside tests/unit/ is not guarded at all.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests import unit_boundary

pytest_plugins = ["pytester"]

REPO = Path(__file__).resolve().parents[3]

CONFTEST = (
    "import sys\n"
    f"sys.path.insert(0, {str(REPO)!r})\n"
    "from tests.unit_boundary import pytest_runtest_call  # noqa: F401\n")
BASE = ["-p", "no:cacheprovider", "-p", "no:xdist", "-p", "no:rerunfailures"]


def _run(pytester, body: str, where: str = "tests/unit/test_planted.py"):
    pytester.makeconftest(CONFTEST)
    target = pytester.path / where
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")
    return pytester.runpytest_inprocess(*BASE, where)


def _breach(result, kind: str, *mentions: str) -> None:
    result.assert_outcomes(failed=1)
    text = result.stdout.str()
    assert "UnitBoundaryBreach" in text, text
    assert f"unit boundary breach ({kind})" in text, text
    for mention in mentions:
        assert mention in text, text


# --- one node per breach kind -----------------------------------------------

def test_a_subprocess_in_a_unit_test_fails_naming_the_subprocess(pytester):
    result = _run(pytester, (
        "import subprocess, sys\n\n"
        "def test_x():\n"
        "    subprocess.run([sys.executable, '-c', 'print(1)'], check=True)\n"))
    _breach(result, "subprocess", "subprocess.Popen")


def test_a_socket_in_a_unit_test_fails_naming_the_socket(pytester):
    result = _run(pytester, (
        "import socket\n\n"
        "def test_x():\n"
        "    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:\n"
        "        s.bind(('127.0.0.1', 0))\n"))
    _breach(result, "socket", "opened a socket")


def test_a_sleep_in_a_unit_test_fails_naming_the_sleep(pytester):
    result = _run(pytester, (
        "from time import sleep\n\n"
        "def test_x():\n"
        "    sleep(0.01)\n"))
    _breach(result, "sleep", "time.sleep")


def test_a_wall_clock_read_in_a_unit_test_fails_naming_the_clock(pytester):
    result = _run(pytester, (
        "import time\n\n"
        "def test_x():\n"
        "    time.time()\n"))
    _breach(result, "wall clock", "time")


def test_a_write_outside_the_temp_dir_in_a_unit_test_fails_naming_the_write(pytester):
    leak = pytester.path / "outside" / "leak.txt"
    result = _run(pytester, (
        "from pathlib import Path\n\n"
        "def test_x():\n"
        f"    Path({str(leak)!r}).parent.mkdir(exist_ok=True)\n"
        f"    Path({str(leak)!r}).write_text('x')\n"))
    _breach(result, "write outside the temp dir")
    assert not leak.exists()


# --- the other clock reads and the other ways to start a process -------------

@pytest.mark.parametrize("expression", [
    "datetime.datetime.now()", "datetime.datetime.utcnow()", "datetime.date.today()",
    "time.time_ns()"])
def test_every_wall_clock_form_is_caught(pytester, expression):
    result = _run(pytester, (
        "import datetime, time, warnings\n\n"
        "def test_x():\n"
        "    warnings.simplefilter('ignore')\n"
        f"    {expression}\n"))
    _breach(result, "wall clock")


@pytest.mark.parametrize("statement", [
    "os.system('true')", "os.fork()", "os.posix_spawn('/bin/true', ['true'], os.environ)"])
def test_the_os_level_process_starts_are_caught(pytester, statement):
    result = _run(pytester, f"import os\n\n\ndef test_x():\n    {statement}\n")
    _breach(result, "subprocess")


def test_an_open_for_writing_and_an_os_level_write_outside_the_temp_dir_are_caught(pytester):
    outside = pytester.path / "outside"
    outside.mkdir()
    for index, statement in enumerate((
            f"open({str(outside / 'a')!r}, 'w').close()",
            f"os.close(os.open({str(outside / 'b')!r}, os.O_CREAT | os.O_WRONLY))",
            f"os.remove({str(outside / 'a')!r})")):
        (outside / "a").write_text("kept")
        result = _run(pytester, f"import os\n\n\ndef test_x():\n    {statement}\n",
                      f"tests/unit/test_planted_{index}.py")
        _breach(result, "write outside the temp dir")
    assert (outside / "a").read_text() == "kept"
    assert not (outside / "b").exists()


# --- what stays legal -------------------------------------------------------

def test_in_process_work_under_the_temp_dir_passes(pytester):
    result = _run(pytester, (
        "import asyncio, os, socket, tempfile\n"
        "from pathlib import Path\n\n"
        "def test_files(tmp_path):\n"
        "    (tmp_path / 'sub').mkdir()\n"
        "    (tmp_path / 'sub' / 'f.txt').write_text('x')\n"
        "    os.rename(tmp_path / 'sub' / 'f.txt', tmp_path / 'g.txt')\n"
        "    with tempfile.TemporaryDirectory() as d:\n"
        "        (Path(d) / 'h').write_text('y')\n"
        "        assert Path(d).is_relative_to(tmp_path.parent)\n"
        "    with open(os.devnull, 'w') as sink:\n"
        "        sink.write('discarded')\n\n"
        "def test_socketpair_and_asyncio_loop():\n"
        "    a, b = socket.socketpair()\n"
        "    a.close(); b.close()\n"
        "    async def go():\n"
        "        await asyncio.sleep(0)\n"
        "        return 1\n"
        "    assert asyncio.run(go()) == 1\n\n"
        "def test_reading_a_file_anywhere_is_fine():\n"
        "    assert open(__file__).read()\n"))
    result.assert_outcomes(passed=3)


def test_the_clock_adapter_may_sleep_and_a_library_may_read_the_clock(pytester):
    result = _run(pytester, (
        "import logging\n"
        "from tests.event_wait import settle\n\n"
        "def test_adapter():\n"
        "    settle(0.01)\n\n"
        "def test_a_logging_record_is_stamped_by_the_library():\n"
        "    logging.getLogger('planted').warning('stamped')\n"))
    result.assert_outcomes(passed=2)
    assert unit_boundary.CLOCK_ADAPTER_MODULES == ("tests/event_wait.py",)


def test_a_swallowed_breach_still_fails_the_test(pytester):
    result = _run(pytester, (
        "import time\n\n"
        "def test_x():\n"
        "    try:\n"
        "        time.sleep(0)\n"
        "    except BaseException:\n"
        "        pass\n"))
    result.assert_outcomes(failed=1)
    assert "swallowed" in result.stdout.str()
    assert "unit boundary breach (sleep)" in result.stdout.str()


def test_only_tests_under_tests_unit_are_guarded(pytester):
    body = "import time\n\n\ndef test_x():\n    time.sleep(0)\n"
    for where in ("tests/component/engine/test_planted.py", "tests/e2e/test_planted.py"):
        _run(pytester, body, where).assert_outcomes(passed=1)


def test_the_patches_are_gone_once_the_body_ends(pytester):
    import os
    import socket
    import subprocess
    import sys

    before = (subprocess.Popen.__init__, socket.socket.__init__, os.mkdir, os.open, sys.getprofile())
    _run(pytester, "import time\n\n\ndef test_x():\n    time.sleep(0)\n").assert_outcomes(failed=1)
    assert (subprocess.Popen.__init__, socket.socket.__init__, os.mkdir, os.open,
            sys.getprofile()) == before
