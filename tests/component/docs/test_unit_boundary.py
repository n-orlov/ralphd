"""The unit boundary (PRD A.3), proven by `pytester`: a test under tests/unit/ that starts a
subprocess, opens a socket, sleeps (`time.sleep` or an `asyncio.sleep` outside the two legal forms), reads the wall
clock or writes outside its temp dir (also through a `dir_fd`, on an outside directory
entry a symlink names, through a descriptor given in place of a path, through a function bound
before the body ran, or below the os module) fails with a message naming the breach. One node
per breach kind, each plants the breach in a temp module under tests/unit/ and runs it through
the real plugin (tests/unit_boundary.py).

The boundary is fail closed (steer 004): an `asyncio.sleep` is legal only as an exact zero
`int`/`float` or on a loop in the fake-clock registry, and a write argument only as an exact
`str`/`bytes`, a stdlib pathlib path, an exact `int` descriptor or an absent/None/exact-int
`dir_fd`. A table-driven node per side plants one unit test for each form outside those sets.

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


# --- the fail-closed table: one planted unit test per form outside the accepted sets ---------

_SLEEP_PRELUDE = (
    "import asyncio\n"
    "from decimal import Decimal\n"
    "from fractions import Fraction\n"
    "import time\n\n"
    "class IntLike(int):\n"
    "    pass\n\n"
    "class FloatLike(float):\n"
    "    pass\n\n"
    "class Number:\n"
    "    def __eq__(self, other):\n"
    "        return True\n"
    "    def __gt__(self, other):\n"
    "        return False\n"
    "    def __bool__(self):\n"
    "        return False\n"
    "    __hash__ = None\n\n"
    "class Raising:\n"
    "    def __eq__(self, other):\n"
    "        raise RuntimeError('no comparison')\n"
    "    __hash__ = None\n\n"
    "class LikeFloat(type):\n"
    "    def __eq__(cls, other):\n"
    "        return other is float or type.__eq__(cls, other)\n"
    "    def __hash__(cls):\n"
    "        return hash(float)\n\n"
    "class MetaFloat(float, metaclass=LikeFloat):\n"
    "    pass\n\n"
    "class MetaRaising(float, metaclass=LikeFloat):\n"
    "    def __eq__(self, other):\n"
    "        raise RuntimeError('no comparison')\n"
    "    __hash__ = float.__hash__\n\n"
    "class TickLoop(asyncio.SelectorEventLoop):\n"
    "    def __init__(self):\n"
    "        super().__init__()\n"
    "        self.now = 0.0\n"
    "    def time(self):\n"
    "        self.now += 0.025\n"
    "        return self.now\n\n"
    "class MonotonicTickLoop(asyncio.SelectorEventLoop):\n"
    "    def time(self):\n"
    "        return int(time.monotonic() / 0.025) * 0.025\n\n"
    "class OffsetLoop(asyncio.SelectorEventLoop):\n"
    "    def time(self):\n"
    "        return time.monotonic() + 1000.0\n\n"
    "class DelegatingLoop(asyncio.SelectorEventLoop):\n"
    "    def call_later(self, delay, callback, *args, context=None):\n"
    "        return self.call_at(self.time() + delay, callback, *args, context=context)\n\n"
    "async def delegate():\n"
    "    await asyncio.sleep(0.005)\n\n"
    "def delegated_on(loop_type):\n"
    "    loop = loop_type()\n"
    "    try:\n"
    "        loop.run_until_complete(delegate())\n"
    "    finally:\n"
    "        loop.close()\n\n"
    "def on(loop_type):\n"
    "    loop = loop_type()\n"
    "    try:\n"
    "        loop.run_until_complete(asyncio.sleep(0.001))\n"
    "    finally:\n"
    "        loop.close()\n\n")

# row id -> (statement the planted test runs, what the breach message names)
SLEEP_ROWS = {
    "a bool delay": ("asyncio.run(asyncio.sleep(False))", "asyncio.sleep(<bool>)"),
    "an int subclass": ("asyncio.run(asyncio.sleep(IntLike(0)))", "asyncio.sleep(<IntLike>)"),
    "a float subclass": ("asyncio.run(asyncio.sleep(FloatLike(0.0)))", "asyncio.sleep(<FloatLike>)"),
    "a Decimal": ("asyncio.run(asyncio.sleep(Decimal(0)))", "asyncio.sleep(<Decimal>)"),
    "a Fraction": ("asyncio.run(asyncio.sleep(Fraction(0)))", "asyncio.sleep(<Fraction>)"),
    "a custom number": ("asyncio.run(asyncio.sleep(Number()))", "asyncio.sleep(<Number>)"),
    "a delay whose comparison raises": ("asyncio.run(asyncio.sleep(Raising()))", "asyncio.sleep(<Raising>)"),
    "a float subclass whose metaclass compares equal to float": (
        "asyncio.run(asyncio.sleep(MetaFloat(0.0)))", "asyncio.sleep(<MetaFloat>)"),
    "a metaclass-equal float subclass whose comparison raises": (
        "asyncio.run(asyncio.sleep(MetaRaising(0.0)))", "asyncio.sleep(<MetaRaising>)"),
    "an unregistered 25 ms tick loop clock": ("on(TickLoop)", "asyncio.sleep(0.001)"),
    "a delegated positive sleep on a 25 ms tick monotonic clock": (
        "delegated_on(MonotonicTickLoop)", "asyncio.sleep(0.005)"),
    "a delegated positive sleep on a counting tick clock": ("delegated_on(TickLoop)", "asyncio.sleep(0.005)"),
    "an offset loop clock": ("on(OffsetLoop)", "asyncio.sleep(0.001)"),
    "a delegating loop clock": ("on(DelegatingLoop)", "asyncio.sleep(0.001)"),
}

_WRITE_PRELUDE = (
    "import io, os\n\n"
    "DIRECTORY = {directory!r}\n"
    "OUTSIDE = {outside!r}\n"
    "OUTSIDE_FD = os.open(OUTSIDE, os.O_RDWR)\n"
    "DIRECTORY_FD = os.open(DIRECTORY, os.O_RDONLY)\n\n"
    "def teardown_module():\n"
    "    os.close(OUTSIDE_FD)\n"
    "    os.close(DIRECTORY_FD)\n\n"
    "class StrLike(str):\n"
    "    def __index__(self):\n"
    "        return OUTSIDE_FD\n\n"
    "class IntLike(int):\n"
    "    pass\n\n"
    "class BytesLike(bytes):\n"
    "    pass\n\n"
    "class Index:\n"
    "    def __index__(self):\n"
    "        return OUTSIDE_FD\n\n"
    "class DirIndex:\n"
    "    def __index__(self):\n"
    "        return DIRECTORY_FD\n\n"
    "class Fspath:\n"
    "    def __fspath__(self):\n"
    "        return OUTSIDE\n\n"
    "class Both(Index, Fspath):\n"
    "    pass\n\n"
    "class LikeStr(type):\n"
    "    def __eq__(cls, other):\n"
    "        return other is str or type.__eq__(cls, other)\n"
    "    def __hash__(cls):\n"
    "        return hash(str)\n\n"
    "class MetaStr(str, metaclass=LikeStr):\n"
    "    pass\n\n"
    "def opener(path, flags):\n"
    "    return os.open(path, flags)\n\n")

WRITE_ROWS = {
    "a str subclass with __index__": ("os.truncate(StrLike(OUTSIDE), 0)", "StrLike as the path of os.truncate"),
    "a write-mode builtins.open on a str subclass with __index__": (
        "open(StrLike(OUTSIDE), 'w').write('oops')", "StrLike as the path of open"),
    "a write-mode io.FileIO on a str subclass with __index__": (
        "io.FileIO(StrLike(OUTSIDE), 'w').write(b'oops')", "StrLike as the path of open"),
    "an int subclass": ("os.ftruncate(IntLike(OUTSIDE_FD), 0)", "IntLike as the path of os.ftruncate"),
    "a bool descriptor": ("os.ftruncate(True, 0)", "bool as the path of os.ftruncate"),
    "an __index__ object": ("os.ftruncate(Index(), 0)", "Index as the path of os.ftruncate"),
    "an __fspath__ object": ("os.truncate(Fspath(), 0)", "Fspath as the path of os.truncate"),
    "an object with __index__ and __fspath__": ("os.truncate(Both(), 0)", "Both as the path of os.truncate"),
    "a bytes subclass": ("os.truncate(BytesLike(OUTSIDE.encode()), 0)", "BytesLike as the path of os.truncate"),
    "a write-mode open with an opener": ("open(OUTSIDE, 'w', opener=opener)", "called open with an opener"),
    "an io.FileIO with an opener": ("io.FileIO(OUTSIDE, 'w', opener=opener)", "called open with an opener"),
    "a non-int dir_fd": (
        "os.open('kept.txt', os.O_WRONLY | os.O_TRUNC, dir_fd=DirIndex())", "DirIndex as the dir_fd of os.open"),
    "a str subclass whose metaclass compares equal to str": (
        "os.truncate(MetaStr(OUTSIDE), 0)", "MetaStr as the path of os.truncate"),
    "an __fspath__ symlink source": (
        "os.symlink(Fspath(), os.path.join(DIRECTORY, 'ln'))", "Fspath as the source of os.symlink"),
    "an __fspath__ link source": (
        "os.link(Fspath(), os.path.join(DIRECTORY, 'hl'))", "Fspath as the source of os.link"),
}


@pytest.mark.parametrize("row", sorted(SLEEP_ROWS))
def test_an_asyncio_sleep_outside_the_two_legal_forms_is_a_breach(pytester, row):
    statement, mention = SLEEP_ROWS[row]
    result = _run(pytester, _SLEEP_PRELUDE + f"def test_x():\n    {statement}\n")
    _breach(result, "sleep", mention)


@pytest.mark.parametrize("row", sorted(WRITE_ROWS))
def test_a_write_argument_outside_the_accepted_set_is_a_breach_before_the_target_changes(pytester, row):
    statement, mention = WRITE_ROWS[row]
    directory = pytester.path / "outside"
    directory.mkdir()
    target = directory / "kept.txt"
    target.write_text("kept")
    result = _run(pytester, _WRITE_PRELUDE.format(directory=str(directory), outside=str(target)) + (
        f"def test_x():\n    {statement}\n"))
    _breach(result, "write outside the temp dir", mention)
    assert target.read_text() == "kept"


@pytest.mark.parametrize("statement", [
    "open(StrLike(INSIDE), 'w').write('oops')",
    "io.FileIO(StrLike(INSIDE), 'w').write(b'oops')",
    "open(StrLike(INSIDE), 'wb').write(b'oops')",
    "open(StrLike(INSIDE), 'w', closefd=False).write('oops')",
    "io.FileIO(StrLike(INSIDE), 'w', closefd=False).write(b'oops')",
])
def test_an_indexed_str_subclass_opened_for_writing_names_open_and_the_resolved_path(pytester, statement):
    # The text names a file inside the session's temp dir, the descriptor `__index__` gives names
    # the outside one: open and io.FileIO write through the descriptor, so the message names the
    # descriptor's file, and the text's path never appears.
    directory = pytester.path / "outside"
    directory.mkdir()
    target = directory / "kept.txt"
    target.write_text("kept")
    result = _run(pytester, _WRITE_PRELUDE.format(directory=str(directory), outside=str(target)) + (
        "import tempfile\n\n"
        "def test_x():\n"
        "    INSIDE = os.path.join(tempfile.gettempdir(), 'inside-text.txt')\n"
        "    assert os.path.realpath(INSIDE) != os.path.realpath(OUTSIDE)\n"
        f"    {statement}\n"))
    _breach(result, "write outside the temp dir", "StrLike as the path of open",
            f"resolved path {str(target.resolve())!r}")
    text = result.stdout.str()
    assert "inside-text.txt" not in text.split("unit boundary breach", 1)[1].split("\n", 1)[0]
    assert target.read_text() == "kept"


def test_an_indexed_str_subclass_given_to_a_path_first_call_names_the_text_it_holds(pytester):
    # os.truncate takes the text of a str before a descriptor, so its message names the text.
    directory = pytester.path / "outside"
    directory.mkdir()
    target = directory / "kept.txt"
    target.write_text("kept")
    other = directory / "other.txt"
    other.write_text("kept")
    result = _run(pytester, _WRITE_PRELUDE.format(directory=str(directory), outside=str(target)) + (
        "def test_x():\n"
        f"    os.truncate(StrLike({str(other)!r}), 0)\n"))
    _breach(result, "write outside the temp dir", "StrLike as the path of os.truncate",
            f"resolved path {str(other.resolve())!r}")
    assert (target.read_text(), other.read_text()) == ("kept", "kept")


def test_the_fail_closed_table_has_a_row_for_every_form_the_criteria_name():
    assert set(SLEEP_ROWS) >= {
        "a bool delay", "an int subclass", "a float subclass", "a Decimal", "a Fraction", "a custom number",
        "an unregistered 25 ms tick loop clock", "an offset loop clock", "a delegating loop clock",
        "a delegated positive sleep on a 25 ms tick monotonic clock",
        "a delegated positive sleep on a counting tick clock",
        "a delay whose comparison raises"}
    assert set(WRITE_ROWS) >= {
        "a str subclass with __index__", "an int subclass", "an __index__ object", "an __fspath__ object",
        "a write-mode builtins.open on a str subclass with __index__",
        "a write-mode io.FileIO on a str subclass with __index__",
        "an object with __index__ and __fspath__", "a bytes subclass", "a write-mode open with an opener",
        "an io.FileIO with an opener", "a non-int dir_fd",
        "a str subclass whose metaclass compares equal to str", "an __fspath__ symlink source",
        "an __fspath__ link source"}
    assert set(SLEEP_ROWS) >= {
        "a float subclass whose metaclass compares equal to float",
        "a metaclass-equal float subclass whose comparison raises"}


@pytest.mark.parametrize("statement, label", [
    ("os.symlink(Fspath(), tmp_path / 'ln')", "Fspath as the source of os.symlink"),
    ("posix.symlink(Fspath(), str(tmp_path / 'ln'))", "Fspath as the source of os.symlink"),
    ("os.symlink(StrLike(OUTSIDE), str(tmp_path / 'ln'))", "StrLike as the source of os.symlink"),
    ("os.link(Fspath(), tmp_path / 'ln')", "Fspath as the source of os.link"),
    ("posix.link(Fspath(), str(tmp_path / 'ln'))", "Fspath as the source of os.link"),
    ("os.link('kept.txt', tmp_path / 'ln', src_dir_fd=DirIndex())", "DirIndex as the dir_fd of os.link"),
])
def test_a_link_source_outside_the_accepted_set_is_refused_before_an_inside_link_is_made(
        pytester, statement, label):
    directory = pytester.path / "outside"
    directory.mkdir()
    target = directory / "kept.txt"
    target.write_text("kept")
    result = _run(pytester, "import posix\n" + _WRITE_PRELUDE.format(
        directory=str(directory), outside=str(target)) + (
        "def test_x(tmp_path):\n"
        "    try:\n"
        f"        {statement}\n"
        "    finally:\n"
        "        assert not os.path.lexists(tmp_path / 'ln')\n"))
    _breach(result, "write outside the temp dir", label)
    assert "AssertionError: assert not" not in result.stdout.str()
    assert target.read_text() == "kept"


def test_a_plain_link_source_into_the_temp_dir_stays_legal(pytester):
    outside = pytester.path / "outside.txt"
    outside.write_text("kept")
    result = _run(pytester, (
        "import os\n"
        "from pathlib import Path\n\n"
        "def test_x(tmp_path):\n"
        f"    os.symlink({str(outside)!r}, tmp_path / 'a')\n"
        f"    os.symlink(Path({str(outside)!r}), str(tmp_path / 'b'))\n"
        f"    os.symlink({str(outside)!r}.encode(), os.fsencode(tmp_path / 'c'))\n"
        "    (tmp_path / 'f').write_text('f')\n"
        "    os.link(tmp_path / 'f', tmp_path / 'g')\n"
        "    assert (tmp_path / 'a').read_text() == 'kept'\n"))
    result.assert_outcomes(passed=1)


def test_the_accepted_forms_stay_legal(pytester):
    outside = pytester.path / "outside.txt"
    outside.write_text("kept")
    result = _run(pytester, (
        "import asyncio, os\n"
        "from pathlib import Path\n"
        "from tests.unit_boundary import FakeClockLoop\n\n"
        "def test_zero_delays():\n"
        "    async def go():\n"
        "        await asyncio.sleep(0)\n"
        "        await asyncio.sleep(0.0)\n"
        "    asyncio.run(go())\n\n"
        "def test_a_positive_sleep_on_a_registered_fake_clock_loop():\n"
        "    loop = FakeClockLoop()\n"
        "    try:\n"
        "        loop.run_until_complete(asyncio.sleep(60))\n"
        "    finally:\n"
        "        loop.close()\n\n"
        "def test_in_tree_writes_with_a_str_and_a_path(tmp_path):\n"
        "    (tmp_path / 'a').write_text('a')\n"
        "    with open(str(tmp_path / 'b'), 'w') as handle:\n"
        "        handle.write('b')\n"
        "    os.mkdir(os.fspath(tmp_path / 'd'), dir_fd=None)\n"
        "    fd = os.open(tmp_path / 'c', os.O_WRONLY | os.O_CREAT)\n"
        "    os.ftruncate(fd, 0)\n"
        "    os.close(fd)\n\n"
        "def test_read_only_opens():\n"
        f"    assert open({str(outside)!r}).read() == 'kept'\n"
        f"    assert Path({str(outside)!r}).read_text() == 'kept'\n"))
    result.assert_outcomes(passed=4)
    assert outside.read_text() == "kept"


def test_the_docs_list_both_accepted_sets_and_the_registry():
    text = (REPO / "docs" / "testing.md").read_text(encoding="utf-8")
    section = text[text.index("The unit boundary"):]
    for phrase in ("FAKE_CLOCK_LOOP_TYPES", "register_fake_clock_loop", "exact `str` or exact `bytes`",
                   "pathlib", "exact `int`", "`dir_fd`", "opener", "unprovable"):
        assert phrase in section, phrase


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


# --- the asynchronous sleep and the descriptor-relative writes -----------------

def test_a_real_async_sleep_in_a_unit_test_fails_naming_the_sleep(pytester):
    result = _run(pytester, (
        "import asyncio\n"
        "import pytest\n\n"
        "@pytest.mark.asyncio\n"
        "async def test_x():\n"
        "    await asyncio.sleep(0.001)\n"))
    _breach(result, "sleep", "asyncio.sleep(0.001)")


@pytest.mark.parametrize("statement", [
    "await sleep(0.01)", "await sleep(delay=0.01)",
    "await asyncio.gather(sleep(0.01), asyncio.sleep(0.02))",
    "await asyncio.wait_for(sleep(0.01), timeout=5)"])
def test_an_async_sleep_is_caught_however_it_is_spelled(pytester, statement):
    result = _run(pytester, (
        "import asyncio\n"
        "from asyncio import sleep\n\n"
        "def test_x():\n"
        "    async def go():\n"
        f"        {statement}\n"
        "    asyncio.run(go())\n"))
    _breach(result, "sleep", "asyncio.sleep(")


def test_a_swallowed_async_sleep_breach_still_fails_the_test(pytester):
    result = _run(pytester, (
        "import asyncio\n\n"
        "def test_x():\n"
        "    async def go():\n"
        "        try:\n"
        "            await asyncio.sleep(0.01)\n"
        "        except BaseException:\n"
        "            pass\n"
        "    asyncio.run(go())\n"))
    result.assert_outcomes(failed=1)
    assert "swallowed" in result.stdout.str()
    assert "unit boundary breach (sleep)" in result.stdout.str()


def test_a_zero_delay_yield_and_a_registered_fake_clock_loop_stay_legal(pytester):
    result = _run(pytester, (
        "import asyncio\n\n"
        "def test_zero_delay_yields():\n"
        "    async def go():\n"
        "        for _ in range(3):\n"
        "            await asyncio.sleep(0)\n"
        "        await asyncio.sleep(0.0)\n"
        "        return 1\n"
        "    assert asyncio.run(go()) == 1\n\n"
        "from tests.unit_boundary import FakeClockLoop, register_fake_clock_loop\n\n"
        "class VirtualLoop(asyncio.SelectorEventLoop):\n"
        "    def __init__(self):\n"
        "        super().__init__()\n"
        "        self.now = 0.0\n"
        "    def time(self):\n"
        "        return self.now\n"
        "    def _run_once(self):\n"
        "        if not self._ready and self._scheduled:\n"
        "            self.now = max(self.now, self._scheduled[0]._when)\n"
        "        super()._run_once()\n\n"
        "def test_a_registered_fake_clock_loop_runs_a_long_sleep_instantly():\n"
        "    loop = register_fake_clock_loop(VirtualLoop())\n"
        "    async def go():\n"
        "        await asyncio.sleep(3600)\n"
        "        return loop.now\n"
        "    try:\n"
        "        assert loop.run_until_complete(go()) >= 3600\n"
        "    finally:\n"
        "        loop.close()\n\n"
        "def test_the_fake_clock_loop_of_the_registry_runs_a_long_sleep_instantly():\n"
        "    loop = FakeClockLoop()\n"
        "    try:\n"
        "        loop.run_until_complete(asyncio.sleep(3600))\n"
        "        assert loop.time() >= 3600\n"
        "    finally:\n"
        "        loop.close()\n\n"
        "def test_a_faked_sleep_function_is_not_a_real_sleep(monkeypatch):\n"
        "    slept = []\n"
        "    async def fake(delay, result=None):\n"
        "        slept.append(delay)\n"
        "    monkeypatch.setattr(asyncio, 'sleep', fake)\n"
        "    asyncio.run(asyncio.sleep(30))\n"
        "    assert slept == [30]\n"))
    result.assert_outcomes(passed=4)


def test_a_dir_fd_that_is_none_does_not_exempt_a_write_outside_the_temp_dir(pytester):
    outside = pytester.path / "outside"
    outside.mkdir()
    for index, statement in enumerate((
            f"os.close(os.open({str(outside / 'a')!r}, os.O_WRONLY | os.O_CREAT, dir_fd=None))",
            f"os.mkdir({str(outside / 'd')!r}, dir_fd=None)",
            f"os.unlink({str(outside / 'k')!r}, dir_fd=None)",
            f"os.rename({str(outside / 'k')!r}, {str(outside / 'm')!r}, src_dir_fd=None, dst_dir_fd=None)")):
        (outside / "k").write_text("kept")
        result = _run(pytester, f"import os\n\n\ndef test_x():\n    {statement}\n",
                      f"tests/unit/test_planted_{index}.py")
        _breach(result, "write outside the temp dir", str(outside))
    assert (outside / "k").read_text() == "kept"
    assert not (outside / "a").exists() and not (outside / "d").exists() and not (outside / "m").exists()


@pytest.mark.parametrize("statement", [
    "os.close(os.open('a', os.O_WRONLY | os.O_CREAT, dir_fd=fd))",
    "os.mkdir('d', dir_fd=fd)",
    "os.unlink('k', dir_fd=fd)",
    "os.rename('k', 'm', src_dir_fd=fd, dst_dir_fd=fd)",
    "os.symlink('k', 'ln', dir_fd=fd)",
    "os.link('k', 'hl', src_dir_fd=fd, dst_dir_fd=fd)"])
def test_a_relative_path_is_resolved_against_a_dir_fd_outside_the_temp_dir(pytester, statement):
    outside = pytester.path / "outside"
    outside.mkdir()
    (outside / "k").write_text("kept")
    result = _run(pytester, (
        "import os\n\n"
        "def test_x():\n"
        f"    fd = os.open({str(outside)!r}, os.O_RDONLY)\n"
        "    try:\n"
        f"        {statement}\n"
        "    finally:\n"
        "        os.close(fd)\n"))
    _breach(result, "write outside the temp dir", "dir_fd=")
    assert sorted(path.name for path in outside.iterdir()) == ["k"]
    assert (outside / "k").read_text() == "kept"


def test_a_destination_given_with_a_dir_fd_outside_the_temp_dir_is_caught_with_keywords(pytester):
    outside = pytester.path / "outside"
    outside.mkdir()
    result = _run(pytester, (
        "import os\n\n"
        "def test_x(tmp_path):\n"
        "    (tmp_path / 'k').write_text('x')\n"
        f"    fd = os.open({str(outside)!r}, os.O_RDONLY)\n"
        "    try:\n"
        "        os.rename(src=str(tmp_path / 'k'), dst='moved', dst_dir_fd=fd)\n"
        "    finally:\n"
        "        os.close(fd)\n"))
    _breach(result, "write outside the temp dir", "moved")
    assert not (outside / "moved").exists()


@pytest.mark.parametrize("statement", [
    "os.truncate({t!r}, 0)", "os.chmod({t!r}, 0o600)", "os.utime({t!r}, (1, 1))",
    "os.mkfifo({t!r} + '.fifo')"])
def test_the_other_filesystem_writes_outside_the_temp_dir_are_caught(pytester, statement):
    target = pytester.path / "outside.txt"
    target.write_text("kept")
    before = target.stat()
    result = _run(pytester, "import os\n\n\ndef test_x():\n    " + statement.format(t=str(target)) + "\n")
    _breach(result, "write outside the temp dir", "os.")
    assert target.read_text() == "kept"
    assert (target.stat().st_mode, target.stat().st_mtime) == (before.st_mode, before.st_mtime)
    assert not (pytester.path / "outside.txt.fifo").exists()


# An outside symlink pointing at a file inside the temp dir: the call acts on the outside
# directory entry, so it is judged by that entry and not by the target the link names.
_ENTRY_FIXTURE = (
    "import os, pytest\n\n"
    "@pytest.fixture\n"
    "def link(tmp_path):\n"
    "    (tmp_path / 'inside').write_text('kept')\n"
    "    os.symlink(tmp_path / 'inside', {outside!r} + '/outside-link')\n"
    "    fd = os.open({outside!r}, os.O_RDONLY)\n"
    "    yield fd, tmp_path\n"
    "    os.close(fd)\n\n")


@pytest.mark.parametrize("statement", [
    "os.unlink('outside-link', dir_fd=fd)",
    "os.remove('outside-link', dir_fd=fd)",
    "os.unlink({outside!r} + '/outside-link')",
    "os.rename('outside-link', str(tmp_path / 'moved'), src_dir_fd=fd)",
    "os.replace({outside!r} + '/outside-link', tmp_path / 'moved')",
    "os.chown('outside-link', os.getuid(), os.getgid(), dir_fd=fd, follow_symlinks=False)",
    "os.lchown({outside!r} + '/outside-link', os.getuid(), os.getgid())",
    "os.utime('outside-link', ns=(1, 1), dir_fd=fd, follow_symlinks=False)"])
def test_a_call_on_an_outside_directory_entry_is_judged_by_the_entry_not_the_symlink_target(
        pytester, statement):
    outside = pytester.path / "outside"
    outside.mkdir()
    result = _run(pytester, _ENTRY_FIXTURE.format(outside=str(outside)) + (
        "def test_x(link):\n"
        "    fd, tmp_path = link\n"
        f"    {statement.format(outside=str(outside))}\n"))
    _breach(result, "write outside the temp dir", "outside-link", "the directory entry itself")
    entry = outside / "outside-link"
    assert entry.is_symlink() and entry.read_text() == "kept"
    assert entry.lstat().st_mtime > 1


@pytest.mark.parametrize("statement", [
    "os.utime(fd, ns=(1, 1))",
    "os.utime(fd, (1, 1))",
    "os.chmod(fd, 0o600)",
    "os.fchmod(fd, 0o600)",
    "os.chown(fd, os.getuid(), os.getgid())",
    "os.fchown(fd, os.getuid(), os.getgid())",
    "os.truncate(fd, 0)",
    "os.ftruncate(fd, 0)",
    "os.setxattr(fd, 'user.planted', b'x')"])
def test_a_descriptor_in_place_of_a_path_is_judged_by_the_file_it_names(pytester, statement):
    target = pytester.path / "outside.txt"
    target.write_text("kept")
    target.chmod(0o644)
    before = target.stat()
    result = _run(pytester, (
        "import os\n\n"
        "def test_x():\n"
        f"    fd = os.open({str(target)!r}, os.O_RDONLY)\n"
        "    try:\n"
        f"        {statement}\n"
        "    finally:\n"
        "        os.close(fd)\n"))
    _breach(result, "write outside the temp dir", "through descriptor", str(target))
    after = target.stat()
    assert target.read_text() == "kept"
    assert (after.st_mode, after.st_mtime_ns) == (before.st_mode, before.st_mtime_ns)


def test_entries_and_descriptors_inside_the_temp_dir_stay_legal(pytester):
    outside = pytester.path / "outside"
    outside.mkdir()
    (outside / "o").write_text("kept")
    result = _run(pytester, (
        "import os\n\n"
        "def test_an_inside_symlink_to_an_outside_file_may_be_removed(tmp_path):\n"
        f"    os.symlink({str(outside / 'o')!r}, tmp_path / 'in-link')\n"
        "    fd = os.open(tmp_path, os.O_RDONLY)\n"
        "    try:\n"
        "        os.symlink('in-link', 'second', dir_fd=fd)\n"
        "        os.unlink('in-link', dir_fd=fd)\n"
        "        os.rename('second', 'third', src_dir_fd=fd, dst_dir_fd=fd)\n"
        "        os.lchown(tmp_path / 'third', os.getuid(), os.getgid())\n"
        "        os.unlink(tmp_path / 'third')\n"
        "    finally:\n"
        "        os.close(fd)\n"
        "    assert list(tmp_path.iterdir()) == []\n\n"
        "def test_a_descriptor_of_a_file_inside_tmp_path_may_be_changed(tmp_path):\n"
        "    (tmp_path / 'f').write_text('x')\n"
        "    fd = os.open(tmp_path / 'f', os.O_RDWR)\n"
        "    try:\n"
        "        os.fchmod(fd, 0o600)\n"
        "        os.chmod(fd, 0o640)\n"
        "        os.fchown(fd, os.getuid(), os.getgid())\n"
        "        os.ftruncate(fd, 0)\n"
        "        os.truncate(fd, 0)\n"
        "        os.utime(fd, ns=(1, 1))\n"
        "    finally:\n"
        "        os.close(fd)\n"
        "    assert (tmp_path / 'f').stat().st_mtime_ns == 1\n\n"
        "def test_a_pipe_and_a_wrapped_descriptor_are_in_no_tree():\n"
        "    r, w = os.pipe()\n"
        "    os.fchmod(w, 0o600)\n"
        "    with open(w, 'w') as writer:\n"
        "        writer.write('x')\n"
        "    with open(r) as reader:\n"
        "        assert reader.read() == 'x'\n"))
    result.assert_outcomes(passed=3)
    assert sorted(path.name for path in outside.iterdir()) == ["o"]


def test_a_dir_fd_under_the_temp_dir_and_a_tree_removal_stay_legal(pytester):
    result = _run(pytester, (
        "import os, shutil\n\n"
        "def test_descriptor_relative_work_inside_tmp_path(tmp_path):\n"
        "    fd = os.open(tmp_path, os.O_RDONLY)\n"
        "    try:\n"
        "        os.mkdir('d', dir_fd=fd)\n"
        "        os.close(os.open('d/f', os.O_WRONLY | os.O_CREAT, dir_fd=fd))\n"
        "        os.rename('d/f', 'g', src_dir_fd=fd, dst_dir_fd=fd)\n"
        "        os.symlink('g', 'ln', dir_fd=fd)\n"
        "        os.unlink('ln', dir_fd=fd)\n"
        "    finally:\n"
        "        os.close(fd)\n"
        "    assert (tmp_path / 'g').exists()\n\n"
        "def test_rmtree_and_chmod_and_utime_under_tmp_path(tmp_path):\n"
        "    (tmp_path / 'tree' / 'sub').mkdir(parents=True)\n"
        "    (tmp_path / 'tree' / 'sub' / 'f').write_text('x')\n"
        "    os.chmod(tmp_path / 'tree' / 'sub' / 'f', 0o600)\n"
        "    os.utime(tmp_path / 'tree' / 'sub' / 'f', (1, 1))\n"
        "    os.truncate(tmp_path / 'tree' / 'sub' / 'f', 0)\n"
        "    shutil.rmtree(tmp_path / 'tree')\n"
        "    assert not (tmp_path / 'tree').exists()\n\n"
        "def test_an_absolute_path_with_a_dir_fd_is_judged_as_given(tmp_path):\n"
        "    fd = os.open('/', os.O_RDONLY)\n"
        "    try:\n"
        "        os.close(os.open(tmp_path / 'abs', os.O_WRONLY | os.O_CREAT, dir_fd=fd))\n"
        "    finally:\n"
        "        os.close(fd)\n"
        "    assert (tmp_path / 'abs').exists()\n"))
    result.assert_outcomes(passed=3)


# --- a write reached around the module attribute, a descriptor object, a real-time loop clock ---

@pytest.mark.parametrize("binding, statement", [
    ("_open = os.open", "os.close(_open('made', os.O_WRONLY | os.O_CREAT, dir_fd=fd))"),
    ("from os import open as os_open", "os.close(os_open('made', os.O_WRONLY | os.O_CREAT, dir_fd=fd))"),
    ("from os import mkfifo", "mkfifo('made', dir_fd=fd)"),
    ("from os import mkdir as make", "make('made', dir_fd=fd)"),
    ("rename = os.rename", "rename('k', 'made', src_dir_fd=fd, dst_dir_fd=fd)"),
    ("from os import utime", "utime('k', (1, 1), dir_fd=fd)")])
def test_a_function_bound_at_collection_time_is_still_guarded_with_its_dir_fd(pytester, binding,
                                                                                  statement):
    outside = pytester.path / "outside"
    outside.mkdir()
    (outside / "k").write_text("kept")
    before = (outside / "k").stat().st_mtime_ns
    result = _run(pytester, (
        "import os\n"
        f"{binding}\n\n"
        "def test_x():\n"
        f"    fd = os.open({str(outside)!r}, os.O_RDONLY)\n"
        "    try:\n"
        f"        {statement}\n"
        "    finally:\n"
        "        os.close(fd)\n"))
    _breach(result, "write outside the temp dir", "dir_fd=")
    assert sorted(path.name for path in outside.iterdir()) == ["k"]
    assert (outside / "k").stat().st_mtime_ns == before


@pytest.mark.parametrize("statement", [
    "os.close(posix.open(OUT + '/made', os.O_WRONLY | os.O_CREAT))",
    "io.FileIO(OUT + '/made', 'w').close()",
    "_io.open(OUT + '/made', 'w').close()",
    "posix.mkdir(OUT + '/made')",
    "posix.unlink(OUT + '/k')",
    "posix.replace(OUT + '/k', OUT + '/made')",
    "posix.chmod(OUT + '/k', 0o600)",
    "posix.truncate(OUT + '/k', 0)",
    "posix.mkfifo(OUT + '/made')",
    "sqlite3.connect(OUT + '/made').close()",
    "sqlite3.connect('file:' + OUT + '/made?mode=rwc', uri=True).close()"])
def test_a_write_that_never_touches_the_os_module_attribute_is_still_caught(pytester, statement):
    outside = pytester.path / "outside"
    outside.mkdir()
    (outside / "k").write_text("kept")
    (outside / "k").chmod(0o644)
    result = _run(pytester, (
        "import _io, io, os, posix, sqlite3\n"
        f"OUT = {str(outside)!r}\n\n"
        "def test_x():\n"
        f"    {statement}\n"))
    _breach(result, "write outside the temp dir", str(outside))
    assert sorted(path.name for path in outside.iterdir()) == ["k"]
    assert (outside / "k").read_text() == "kept"
    assert (outside / "k").stat().st_mode & 0o777 == 0o644


def test_a_relative_open_the_audit_hook_cannot_resolve_fails_even_from_inside_the_temp_dir(pytester):
    outside = pytester.path / "outside"
    outside.mkdir()
    result = _run(pytester, (
        "import os, posix\n\n"
        "def test_x(tmp_path, monkeypatch):\n"
        "    monkeypatch.chdir(tmp_path)\n"
        f"    fd = os.open({str(outside)!r}, os.O_RDONLY)\n"
        "    try:\n"
        "        os.close(posix.open('made', os.O_WRONLY | os.O_CREAT, dir_fd=fd))\n"
        "    finally:\n"
        "        os.close(fd)\n"))
    _breach(result, "write outside the temp dir", "'made'", "dir_fd the boundary cannot see")
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("statement", [
    "os.fchmod(Fd(fd), 0o600)",
    "os.chmod(Fd(fd), 0o600)",
    "os.fchown(Fd(fd), os.getuid(), os.getgid())",
    "os.ftruncate(Fd(fd), 0)",
    "os.utime(Fd(fd), (1, 1))",
    "os.truncate(Fd(fd), 0)"])
def test_a_descriptor_given_as_an_index_object_is_refused_before_the_file_changes(pytester, statement):
    target = pytester.path / "outside.txt"
    target.write_text("kept")
    target.chmod(0o644)
    before = target.stat()
    result = _run(pytester, (
        "import os\n\n"
        "class Fd:\n"
        "    def __init__(self, fd):\n"
        "        self.fd = fd\n"
        "    def __index__(self):\n"
        "        return self.fd\n\n"
        "def test_x():\n"
        f"    fd = os.open({str(target)!r}, os.O_RDONLY)\n"
        "    try:\n"
        f"        {statement}\n"
        "    finally:\n"
        "        os.close(fd)\n"))
    _breach(result, "write outside the temp dir", f"as the path of {statement.split('(')[0]}")
    after = target.stat()
    assert target.read_text() == "kept"
    assert (after.st_mode & 0o777, after.st_mtime_ns) == (0o644, before.st_mtime_ns)


@pytest.mark.parametrize("clock", [
    "time.monotonic() + 1000.0",
    "time.monotonic() * 2.0",
    "time.perf_counter() - 7.0"])
def test_an_async_sleep_on_a_loop_whose_clock_follows_real_time_is_caught(pytester, clock):
    result = _run(pytester, (
        "import asyncio, time\n\n"
        "class OffsetLoop(asyncio.SelectorEventLoop):\n"
        "    def time(self):\n"
        f"        return {clock}\n\n"
        "def test_x():\n"
        "    loop = OffsetLoop()\n"
        "    try:\n"
        "        loop.run_until_complete(asyncio.sleep(0.001))\n"
        "    finally:\n"
        "        loop.close()\n"))
    _breach(result, "sleep", "asyncio.sleep(0.001)")


def test_an_async_sleep_on_a_loop_whose_clock_is_replaced_on_the_instance_is_caught(pytester):
    result = _run(pytester, (
        "import asyncio, time\n\n"
        "def test_x():\n"
        "    loop = asyncio.new_event_loop()\n"
        "    loop.time = lambda: time.monotonic() + 3.0\n"
        "    try:\n"
        "        loop.run_until_complete(asyncio.sleep(0.002))\n"
        "    finally:\n"
        "        loop.close()\n"))
    _breach(result, "sleep", "asyncio.sleep(0.002)")


def test_registered_fake_clocks_that_stand_still_or_step_per_read_stay_legal(pytester):
    result = _run(pytester, (
        "import asyncio\n"
        "from tests.unit_boundary import register_fake_clock_loop\n\n"
        "class SteppingLoop(asyncio.SelectorEventLoop):\n"
        "    def __init__(self):\n"
        "        super().__init__()\n"
        "        self.now = 0.0\n"
        "    def time(self):\n"
        "        self.now += 0.25\n"
        "        return self.now\n"
        "    def _run_once(self):\n"
        "        if not self._ready and self._scheduled:\n"
        "            self.now = max(self.now, self._scheduled[0]._when)\n"
        "        super()._run_once()\n\n"
        "def test_a_clock_that_steps_on_each_read():\n"
        "    loop = register_fake_clock_loop(SteppingLoop())\n"
        "    try:\n"
        "        loop.run_until_complete(asyncio.sleep(30))\n"
        "    finally:\n"
        "        loop.close()\n\n"
        "def test_a_stopped_clock_replaced_on_the_instance():\n"
        "    loop = register_fake_clock_loop(asyncio.new_event_loop())\n"
        "    state = {'now': 0.0}\n"
        "    loop.time = lambda: state['now']\n"
        "    async def go():\n"
        "        task = asyncio.ensure_future(asyncio.sleep(3600))\n"
        "        await asyncio.sleep(0)\n"
        "        state['now'] = 3601.0\n"
        "        await task\n"
        "        return state['now']\n"
        "    try:\n"
        "        assert loop.run_until_complete(go()) == 3601.0\n"
        "    finally:\n"
        "        loop.close()\n"))
    result.assert_outcomes(passed=2)


_DELEGATING_LOOP = (
    "import asyncio, time\n\n"
    "class DelegatingLoop(asyncio.SelectorEventLoop):\n"
    "    def call_later(self, delay, callback, *args, context=None):\n"
    "        return self.call_at(self.time() + delay, callback, *args, context=context)\n\n")


@pytest.mark.parametrize("statement", [
    "await asyncio.sleep(0.002)",
    "await asyncio.gather(asyncio.sleep(0.002), asyncio.sleep(0))",
    "await asyncio.wait_for(asyncio.sleep(0.002), timeout=5)",
    "await asyncio.wait([asyncio.ensure_future(asyncio.sleep(0.002))])"])
def test_an_async_sleep_is_caught_when_the_loop_delegates_its_timer_scheduling(pytester, statement):
    result = _run(pytester, _DELEGATING_LOOP + (
        "async def go():\n"
        f"    {statement}\n\n"
        "def test_x():\n"
        "    loop = DelegatingLoop()\n"
        "    try:\n"
        "        loop.run_until_complete(go())\n"
        "    finally:\n"
        "        loop.close()\n"))
    _breach(result, "sleep", "asyncio.sleep(0.002)")


@pytest.mark.parametrize("setup", [
    "loop.call_later = lambda delay, cb, *a, **k: type(loop).call_later(loop, delay, cb, *a, **k)",
    "loop.call_later = lambda delay, cb, *a, **k: loop.call_at(loop.time() + delay, cb, *a, **k)",
    "monkeypatch.setattr(asyncio.base_events.BaseEventLoop, 'call_later', "
    "lambda self, delay, cb, *a, **k: self.call_at(self.time() + delay, cb, *a, **k))"])
def test_an_async_sleep_is_caught_when_call_later_is_wrapped_or_replaced(pytester, setup):
    result = _run(pytester, (
        "import asyncio\n\n"
        "def test_x(monkeypatch):\n"
        "    loop = asyncio.new_event_loop()\n"
        f"    {setup}\n"
        "    try:\n"
        "        loop.run_until_complete(asyncio.sleep(0.003))\n"
        "    finally:\n"
        "        loop.close()\n"))
    _breach(result, "sleep", "asyncio.sleep(0.003)")


def test_a_delegated_timer_on_a_fake_clock_loop_and_a_zero_delay_stay_legal(pytester):
    result = _run(pytester, (
        "import asyncio\n"
        "from tests.unit_boundary import register_fake_clock_loop\n\n"
        "class FakeDelegating(asyncio.SelectorEventLoop):\n"
        "    def __init__(self):\n"
        "        super().__init__()\n"
        "        self.now = 0.0\n"
        "    def time(self):\n"
        "        return self.now\n"
        "    def call_later(self, delay, callback, *args, context=None):\n"
        "        return self.call_at(self.now + delay, callback, *args, context=context)\n"
        "    def _run_once(self):\n"
        "        if not self._ready and self._scheduled:\n"
        "            self.now = max(self.now, self._scheduled[0]._when)\n"
        "        super()._run_once()\n\n"
        "async def both():\n"
        "    await asyncio.gather(asyncio.sleep(600), asyncio.sleep(0))\n\n"
        "def test_a_fake_clock_with_a_delegating_call_later():\n"
        "    loop = register_fake_clock_loop(FakeDelegating())\n"
        "    try:\n"
        "        loop.run_until_complete(both())\n"
        "        assert loop.now >= 600\n"
        "    finally:\n"
        "        loop.close()\n\n"
        "def test_a_zero_delay_yield_on_a_delegating_real_clock_loop():\n"
        "    loop = asyncio.new_event_loop()\n"
        "    loop.call_later = lambda delay, cb, *a, **k: loop.call_at(loop.time() + delay, cb, *a, **k)\n"
        "    try:\n"
        "        loop.run_until_complete(asyncio.sleep(0))\n"
        "    finally:\n"
        "        loop.close()\n"))
    result.assert_outcomes(passed=2)


_OUTSIDE_FD_MODULE = (
    "import io, os\n\n"
    "OUTSIDE_FD = os.open({path!r}, os.O_WRONLY)\n\n"
    "def teardown_module():\n"
    "    os.close(OUTSIDE_FD)\n\n")


@pytest.mark.parametrize("statement", [
    "open(OUTSIDE_FD, 'w', closefd=False).write('changed')",
    "open(OUTSIDE_FD, 'wb', closefd=False).write(b'changed')",
    "open(OUTSIDE_FD, 'a', closefd=False).write('changed')",
    "open(OUTSIDE_FD, 'r+', closefd=False).write('changed')",
    "io.open(OUTSIDE_FD, 'w', closefd=False).write('changed')",
    "os.fdopen(OUTSIDE_FD, 'w', closefd=False).write('changed')",
    "io.FileIO(OUTSIDE_FD, 'w', closefd=False).write(b'changed')",
    "open(os.dup(OUTSIDE_FD), 'w').write('changed')"])
def test_a_write_mode_open_of_an_existing_descriptor_is_judged_by_the_file_it_names(pytester, statement):
    target = pytester.path / "outside.txt"
    target.write_text("kept")
    before = target.stat()
    result = _run(pytester, _OUTSIDE_FD_MODULE.format(path=str(target)) + (
        "def test_x():\n"
        f"    {statement}\n"))
    _breach(result, "write outside the temp dir", "through descriptor", "with open", str(target))
    assert target.read_text() == "kept"
    assert target.stat().st_mtime_ns == before.st_mtime_ns


_OUTSIDE_RDWR_MODULE = (
    "import io, os\n\n"
    "OUTSIDE_FD = os.open({path!r}, os.O_RDWR)\n\n"
    "class Index:\n"
    "    def __index__(self):\n"
    "        return OUTSIDE_FD\n\n"
    "def unexpected_opener(path, flags):\n"
    "    raise AssertionError('Python never calls an opener given with a descriptor')\n\n"
    "def teardown_module():\n"
    "    os.close(OUTSIDE_FD)\n\n")


@pytest.mark.parametrize("statement", [
    # the review finding's own case
    "open(file=OUTSIDE_FD, mode='wb', closefd=False, opener=unexpected_opener).write(b'changed')",
    # the same rule, spelled in ways the finding did not list
    "open(OUTSIDE_FD, 'w', -1, None, None, None, False, unexpected_opener).write('changed')",
    "io.open(OUTSIDE_FD, 'r+', closefd=False, opener=unexpected_opener).write('changed')",
    "os.fdopen(OUTSIDE_FD, 'a', closefd=False, opener=unexpected_opener).write('changed')",
    "open(Index(), 'wb', closefd=False, opener=unexpected_opener).write(b'changed')",
    "open(os.dup(OUTSIDE_FD), 'w', opener=unexpected_opener).write('changed')"])
def test_a_write_mode_open_given_an_opener_is_refused_even_with_a_descriptor(pytester, statement):
    target = pytester.path / "outside.txt"
    target.write_text("kept")
    before = target.stat()
    result = _run(pytester, _OUTSIDE_RDWR_MODULE.format(path=str(target)) + (
        "def test_x():\n"
        f"    {statement}\n"))
    _breach(result, "write outside the temp dir", "called open with an opener")
    assert target.read_text() == "kept"
    assert target.stat().st_mtime_ns == before.st_mtime_ns


@pytest.mark.parametrize("statement", [
    "open(str(tmp_path / 'f'), 'w', opener=lambda path, flags: OUTSIDE_FD).write('changed')",
    "open(str(tmp_path / 'f'), 'a', opener=lambda path, flags: os.dup(OUTSIDE_FD)).write('changed')",
    ("open(tmp_path / 'f', 'r+b', -1, None, None, None, True, lambda path, flags: os.dup(OUTSIDE_FD))"
     ".write(b'changed')")])
def test_a_write_mode_open_of_a_path_given_an_opener_is_refused_before_it_runs(pytester, statement):
    target = pytester.path / "outside.txt"
    target.write_text("kept")
    result = _run(pytester, _OUTSIDE_RDWR_MODULE.format(path=str(target)) + (
        "def test_x(tmp_path):\n"
        f"    {statement}\n"))
    _breach(result, "write outside the temp dir", "called open with an opener")
    assert target.read_text() == "kept"
    assert not (pytester.path / "f").exists()


@pytest.mark.parametrize("statement", [
    "io.FileIO(str(tmp_path / 'f'), 'w', opener=lambda path, flags: os.dup(OUTSIDE_FD)).write(b'changed')",
    "io.FileIO(str(tmp_path / 'f'), 'w', True, lambda path, flags: os.dup(OUTSIDE_FD)).write(b'changed')"])
def test_an_opener_the_wrapper_never_sees_fails_naming_the_open(pytester, statement):
    target = pytester.path / "outside.txt"
    target.write_text("kept")
    result = _run(pytester, _OUTSIDE_RDWR_MODULE.format(path=str(target)) + (
        "def test_x(tmp_path):\n"
        f"    {statement}\n"))
    _breach(result, "write outside the temp dir", "called open with an opener")
    assert target.read_text() == "kept"


def test_an_opener_stays_legal_for_a_read_and_for_the_temporary_files_of_the_standard_library(pytester):
    outside = pytester.path / "outside.txt"
    outside.write_text("kept")
    result = _run(pytester, _OUTSIDE_RDWR_MODULE.format(path=str(outside)) + (
        "def test_a_read_of_an_outside_descriptor_with_an_opener():\n"
        "    with open(OUTSIDE_FD, 'r', closefd=False, opener=unexpected_opener) as handle:\n"
        "        assert handle.read() == 'kept'\n"
        "    with open(" + repr(str(outside)) + ", 'r', opener=lambda p, f: os.dup(OUTSIDE_FD)) as handle:\n"
        "        handle.seek(0)\n"
        "        assert handle.read() == 'kept'\n\n"
        "def test_a_temporary_file_is_made_with_the_opener_of_tempfile(tmp_path):\n"
        "    import tempfile\n"
        "    with tempfile.TemporaryFile(dir=str(tmp_path)) as handle:\n"
        "        handle.write(b'x')\n"))
    result.assert_outcomes(passed=2)
    assert outside.read_text() == "kept"


_HYBRID_MODULE = (
    "import io, os, posix\n\n"
    "OUTSIDE = {path!r}\n"
    "OUTSIDE_FD = os.open(OUTSIDE, os.O_RDWR)\n\n"
    "class Hybrid:\n"
    "    # both a descriptor and a path: Python takes __index__ first\n"
    "    def __init__(self, path, fd=OUTSIDE_FD):\n"
    "        self.path, self.fd = path, fd\n"
    "    def __index__(self):\n"
    "        if isinstance(self.fd, Exception):\n"
    "            raise self.fd\n"
    "        return self.fd\n"
    "    def __fspath__(self):\n"
    "        return str(self.path)\n\n"
    "def unexpected_opener(path, flags):\n"
    "    raise AssertionError('Python never calls an opener given with a descriptor')\n\n"
    "def teardown_module():\n"
    "    os.close(OUTSIDE_FD)\n\n")


@pytest.mark.parametrize("statement, label", [
    # the review finding's own cases: __index__ names the outside file, __fspath__ an inside one
    ("open(Hybrid(tmp_path / 'in'), 'w', closefd=False).write('changed')", "as the path of open"),
    ("io.FileIO(Hybrid(tmp_path / 'in'), 'w', closefd=False).write(b'changed')", "as the path of open"),
    # the same rule, through calls the finding did not list
    ("io.open(Hybrid(tmp_path / 'in'), 'r+', closefd=False).write('changed')", "as the path of open"),
    ("open(Hybrid(tmp_path / 'in'), 'ab', closefd=False, opener=unexpected_opener).write(b'changed')",
     "called open with an opener"),
    ("os.truncate(Hybrid(tmp_path / 'in'), 0)", "as the path of os.truncate"),
    # reached below the os module, the audit hook sees the descriptor Python resolved it to
    ("posix.truncate(Hybrid(tmp_path / 'in'), 0)", "with os.truncate"),
    ("os.ftruncate(Hybrid(tmp_path / 'in'), 0)", "as the path of os.ftruncate"),
    ("os.fchmod(Hybrid(tmp_path / 'in'), 0o600)", "as the path of os.fchmod")])
def test_an_object_with_index_and_fspath_is_refused_before_the_file_changes(pytester, statement, label):
    target = pytester.path / "outside.txt"
    target.write_text("kept")
    target.chmod(0o644)
    before = target.stat()
    result = _run(pytester, _HYBRID_MODULE.format(path=str(target)) + (
        "def test_x(tmp_path):\n"
        f"    {statement}\n"
        "    assert not (tmp_path / 'in').exists()\n"))
    _breach(result, "write outside the temp dir", label)
    assert target.read_text() == "kept"
    after = target.stat()
    assert (after.st_mtime_ns, after.st_mode) == (before.st_mtime_ns, before.st_mode)


@pytest.mark.parametrize("fd", ["RuntimeError('no descriptor')", "2 ** 40"])
def test_an_object_with_an_unusable_index_and_an_fspath_is_refused_too(pytester, fd):
    target = pytester.path / "outside.txt"
    target.write_text("kept")
    result = _run(pytester, _HYBRID_MODULE.format(path=str(target)) + (
        "def test_x():\n"
        f"    open(Hybrid(OUTSIDE, fd={fd}), 'w').write('changed')\n"))
    _breach(result, "write outside the temp dir", "as the path of open")
    assert target.read_text() == "kept"


def test_an_object_with_index_and_fspath_stays_legal_when_python_only_reads(pytester):
    outside = pytester.path / "outside.txt"
    outside.write_text("kept")
    result = _run(pytester, _HYBRID_MODULE.format(path=str(outside)) + (
        "def test_a_read_of_an_outside_descriptor_with_an_inside_fspath(tmp_path):\n"
        "    with open(Hybrid(tmp_path / 'in'), 'r', closefd=False) as handle:\n"
        "        assert handle.read() == 'kept'\n"))
    result.assert_outcomes(passed=1)
    assert outside.read_text() == "kept"


def test_a_write_mode_open_of_a_descriptor_stays_legal_inside_the_temp_dir_or_without_writing(pytester):
    outside = pytester.path / "outside.txt"
    outside.write_text("kept")
    result = _run(pytester, _OUTSIDE_FD_MODULE.format(path=str(outside)) + (
        "def test_a_descriptor_of_a_file_inside_tmp_path(tmp_path):\n"
        "    fd = os.open(str(tmp_path / 'f'), os.O_WRONLY | os.O_CREAT)\n"
        "    with open(fd, 'w') as handle:\n"
        "        handle.write('inside')\n"
        "    assert (tmp_path / 'f').read_text() == 'inside'\n"
        "    other = os.open(str(tmp_path / 'g'), os.O_RDWR | os.O_CREAT)\n"
        "    with os.fdopen(other, 'r+') as handle:\n"
        "        handle.write('again')\n\n"
        "def test_a_read_only_wrap_of_an_outside_descriptor():\n"
        "    fd = os.open(" + repr(str(outside)) + ", os.O_RDONLY)\n"
        "    with open(fd) as handle:\n"
        "        assert handle.read() == 'kept'\n\n"
        "def test_a_pipe_wrapped_for_writing():\n"
        "    read, write = os.pipe()\n"
        "    with open(write, 'w') as handle:\n"
        "        handle.write('x')\n"
        "    with open(read) as handle:\n"
        "        assert handle.read() == 'x'\n"))
    result.assert_outcomes(passed=3)
    assert outside.read_text() == "kept"


def test_bound_and_low_level_writes_inside_the_temp_dir_and_bytecode_caching_stay_legal(pytester):
    (pytester.path / "tests" / "unit").mkdir(parents=True)
    (pytester.path / "tests" / "unit" / "planted_helper.py").write_text("VALUE = 7\n")
    result = _run(pytester, (
        "import _io, importlib, os, posix, sqlite3, sys\n"
        "from os import open as os_open\n\n"
        "def test_an_alias_with_a_dir_fd_under_tmp_path(tmp_path):\n"
        "    fd = os.open(tmp_path, os.O_RDONLY)\n"
        "    try:\n"
        "        os.close(os_open('made', os.O_WRONLY | os.O_CREAT, dir_fd=fd))\n"
        "    finally:\n"
        "        os.close(fd)\n"
        "    assert (tmp_path / 'made').exists()\n\n"
        "def test_posix_and_fileio_under_tmp_path(tmp_path, monkeypatch):\n"
        "    os.close(posix.open(str(tmp_path / 'a'), os.O_WRONLY | os.O_CREAT))\n"
        "    _io.FileIO(str(tmp_path / 'b'), 'w').close()\n"
        "    monkeypatch.chdir(tmp_path)\n"
        "    os.close(posix.open('c', os.O_WRONLY | os.O_CREAT))\n"
        "    posix.chmod('c', 0o600)\n"
        "    posix.unlink('c')\n"
        "    sqlite3.connect(':memory:').close()\n"
        "    sqlite3.connect(tmp_path / 'db').close()\n"
        "    assert sorted(p.name for p in tmp_path.iterdir()) == ['a', 'b', 'db']\n\n"
        "def test_importing_a_module_caches_its_bytecode(monkeypatch):\n"
        "    monkeypatch.setattr(sys, 'dont_write_bytecode', False)\n"
        "    sys.path.insert(0, os.path.dirname(__file__))\n"
        "    try:\n"
        "        assert importlib.import_module('planted_helper').VALUE == 7\n"
        "    finally:\n"
        "        sys.path.remove(os.path.dirname(__file__))\n"
        "        sys.modules.pop('planted_helper', None)\n"))
    result.assert_outcomes(passed=3)
    assert list((pytester.path / "tests" / "unit" / "__pycache__").glob("planted_helper.*.pyc"))


def test_coverage_pys_own_data_file_is_not_the_tests_write_but_a_sibling_file_still_is(pytester, monkeypatch):
    """A coverage run with per-test contexts connects its data file from inside every test
    (docs/testing.md "Mutation testing"): that file and its per-process siblings pass, and any other
    file in the same directory is still a write outside the temp dir."""
    data = pytester.path / "cov" / "data"
    data.parent.mkdir()
    monkeypatch.setenv("COVERAGE_FILE", str(data))
    result = _run(pytester, (
        "import os, sqlite3\n\n"
        "def test_the_data_file_and_its_process_files():\n"
        "    base = os.environ['COVERAGE_FILE']\n"
        "    sqlite3.connect(base).close()\n"
        "    sqlite3.connect(base + '.host.pid1.abc').close()\n"))
    result.assert_outcomes(passed=1)
    other = _run(pytester, (
        "import os, sqlite3\n\n"
        "def test_a_neighbour():\n"
        "    sqlite3.connect(os.path.dirname(os.environ['COVERAGE_FILE']) + '/neighbour').close()\n"),
        "tests/unit/test_planted_neighbour.py")
    _breach(other, "write outside the temp dir", "neighbour")
    assert not (data.parent / "neighbour").exists()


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
    # The write wrappers and the audit hook stay installed for the session, and act only
    # while a guard is active: none is once the body ends, so a write here is not judged.
    assert unit_boundary._ACTIVE is None
    outside = pytester.path / "after-the-body"
    os.mkdir(outside)
    os.close(os.open(outside / "f", os.O_WRONLY | os.O_CREAT))
    assert (outside / "f").exists()
