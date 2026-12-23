"""Every bound on the extended path honours the agent class's wait scale (`tests/event_wait.py`).

A slow agent does the same work more slowly, so every bound a test sets on it -- a subprocess timeout, a
`deadline = now + N` polling loop, playwright's own action and navigation timeouts, the test's own
pytest-timeout bound -- is that bound times `RALPHD_TEST_WAIT_SCALE`, and unchanged at scale 1. A literal
that bypasses the scale fails on a slow agent for no reason the commit owns. This guard scans the extended
path's sources (tests/e2e, tests/docker_*.py, tests/conftest.py): a leaf call's bound (a `subprocess.*`
call, `.communicate`, `.wait`) and each `deadline = time.X() + E` must be wrapped in `scaled(...)`, and the
helpers that forward a bound pass it on unscaled so it is scaled exactly once, at the leaf. The same holds
below it: a `wait_for(x, <number>)` hang guard in tests/component or tests/unit is `scaled(<number>)`.
"""

from __future__ import annotations

import ast
import contextlib
import os
import re
import signal
import subprocess
import sys
import threading
from pathlib import Path

import pytest

pytest_plugins = ["pytester"]

REPO = Path(__file__).resolve().parent.parent.parent.parent
BOUND_KEYWORDS = {"timeout", "timeout_s"}


def extended_path_sources(repo: Path = REPO) -> list[Path]:
    return sorted(repo.glob("tests/e2e/**/*.py")) + sorted(repo.glob("tests/docker_*.py")) + [repo / "tests/conftest.py"]


def _is_scaled(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and (
        getattr(node.func, "id", None) == "scaled" or getattr(node.func, "attr", None) == "scaled")


def _is_leaf(call: ast.Call) -> bool:
    fn = call.func
    return isinstance(fn, ast.Attribute) and (
        (isinstance(fn.value, ast.Name) and fn.value.id == "subprocess") or fn.attr in ("communicate", "wait"))


def unscaled_bounds(source: str) -> list[tuple[int, str]]:
    """(line, text) of each leaf bound or polling deadline in `source` that bypasses the wait scale."""
    out = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and _is_leaf(node):
            for kw in node.keywords:
                v = kw.value
                if kw.arg in BOUND_KEYWORDS and not _is_scaled(v) and not (isinstance(v, ast.Constant) and v.value is None):
                    out.append((v.lineno, ast.unparse(node)))
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name) \
                and node.targets[0].id == "deadline" and isinstance(node.value, ast.BinOp) \
                and isinstance(node.value.op, ast.Add):
            left = node.value.left
            if isinstance(left, ast.Call) and isinstance(left.func, ast.Attribute) \
                    and left.func.attr in ("time", "monotonic") and not _is_scaled(node.value.right):
                out.append((node.lineno, ast.unparse(node)))
    return out


# --- the hang guards below the extended path: `wait_for(x, <literal>)` in tests/component and tests/unit ---
# An `asyncio.wait_for(x, 30.0)` that only guards against a hang is a wait like any other: on a slow agent the
# subject takes longer, and a literal bound fires on that agent for no reason the commit owns (extended build 7
# of v043-cures-converge-2: a 60 s literal beside a wait scale of 3). Its number is `scaled(N)` from
# tests/event_wait.py, unchanged at scale 1. A literal stays only where the bound is the subject of the test
# (one the test expects to expire) and then it is listed here, naming the module and the call and giving the
# reason; an entry that matches no literal bound fails too, so the list cannot outlive the bound it excuses.
LITERAL_WAIT_FOR_ALLOWLIST: dict[tuple[str, str], str] = {}


def below_e2e_sources(repo: Path = REPO) -> list[Path]:
    return sorted(repo.glob("tests/component/**/*.py")) + sorted(repo.glob("tests/unit/**/*.py"))


def _is_number_literal(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return isinstance(node.value, (int, float)) and not isinstance(node.value, bool)
    if isinstance(node, ast.UnaryOp):
        return _is_number_literal(node.operand)
    if isinstance(node, ast.BinOp):
        return _is_number_literal(node.left) and _is_number_literal(node.right)
    return False


def literal_wait_for_bounds(source: str) -> list[tuple[int, str]]:
    """(line, call text) of each `wait_for(x, <number>)` / `wait_for(x, timeout=<number>)` in `source`:
    asyncio's and `Condition.wait_for`, a bound that is a bare number rather than `scaled(...)`."""
    out = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if not ((isinstance(fn, ast.Attribute) and fn.attr == "wait_for")
                or (isinstance(fn, ast.Name) and fn.id == "wait_for")):
            continue
        bound = node.args[1] if len(node.args) >= 2 else next(
            (kw.value for kw in node.keywords if kw.arg == "timeout"), None)
        if bound is not None and _is_number_literal(bound):
            out.append((node.lineno, ast.unparse(node)))
    return out


def literal_wait_for_problems(sources: dict[str, str],
                              allowlist: dict[tuple[str, str], str]) -> list[str]:
    """The literal bounds in `sources` (module path -> text) that the allowlist does not excuse, then the
    allowlist entries that excuse nothing or give no reason."""
    problems, used = [], set()
    for rel, text in sources.items():
        for line, call in literal_wait_for_bounds(text):
            if (rel, call) in allowlist:
                used.add((rel, call))
            else:
                problems.append(f"{rel}:{line}: {call}")
    for key, reason in allowlist.items():
        if key not in used:
            problems.append(f"allowlist entry {key[0]}: {key[1]} matches no literal wait_for bound")
        elif not str(reason).strip():
            problems.append(f"allowlist entry {key[0]}: {key[1]} gives no reason")
    return problems


def test_no_hang_guard_wait_for_bound_below_e2e_is_a_bare_literal():
    sources = {str(p.relative_to(REPO)): p.read_text() for p in below_e2e_sources()}
    problems = literal_wait_for_problems(sources, LITERAL_WAIT_FOR_ALLOWLIST)
    assert not problems, ("wait_for bounds that bypass the wait scale (wrap the number in scaled() from "
                          "tests/event_wait.py, or allowlist a bound that is the subject of the test, with "
                          "a reason):\n" + "\n".join(problems))


@pytest.mark.parametrize("source", [
    "asyncio.wait_for(x, 30.0)",
    "asyncio.wait_for(sup._run_job_core(), 60)",
    "asyncio.wait_for(task, timeout=5)",
    "await asyncio.wait_for(x, 2 * 30)",
    "cond.wait_for(lambda: ready, timeout=30)",
    "wait_for(x, 10)",
])
def test_the_wait_for_guard_goes_red_on_a_planted_literal_bound(source):
    planted = {"tests/component/engine/test_planted.py": source}
    assert literal_wait_for_problems(planted, {}) == [
        f"tests/component/engine/test_planted.py:1: {ast.unparse(ast.parse(source.removeprefix('await ')))}"]


@pytest.mark.parametrize("source", [
    "asyncio.wait_for(x, scaled(30.0))",
    "asyncio.wait_for(task, timeout=scaled(5))",
    "asyncio.wait_for(x, event_wait.scaled(60))",
    "asyncio.wait_for(coro, timeout)",  # a forwarding helper: scaled once, where it is called
    "asyncio.wait_for(x, None)",
    "asyncio.wait_for(x)",
    "asyncio.wait_for(x, scaled(30) * 2)",
])
def test_the_wait_for_guard_stays_green_on_a_scaled_or_forwarded_bound(source):
    assert literal_wait_for_problems({"tests/component/engine/test_planted.py": source}, {}) == []


def test_the_wait_for_allowlist_excuses_only_a_named_call_with_a_reason_and_goes_stale_with_it():
    rel, call = "tests/component/engine/test_planted.py", "asyncio.wait_for(x, 0.01)"
    sources = {rel: "async def f():\n    with pytest.raises(TimeoutError):\n        await asyncio.wait_for(x, 0.01)\n"}
    assert literal_wait_for_problems(sources, {(rel, call): "the bound is the subject: the test expects it to expire"}) == []
    assert literal_wait_for_problems(sources, {(rel, call): "  "}) == [f"allowlist entry {rel}: {call} gives no reason"]
    # another call in the same module is not excused by it
    other = {rel: "async def f():\n    await asyncio.wait_for(y, 0.01)\n"}
    problems = literal_wait_for_problems(other, {(rel, call): "reason"})
    assert problems == [f"{rel}:2: asyncio.wait_for(y, 0.01)", f"allowlist entry {rel}: {call} matches no literal wait_for bound"]
    # the bound was scaled later: the entry excuses nothing any more and fails
    fixed = {rel: "async def f():\n    await asyncio.wait_for(x, scaled(0.01))\n"}
    assert literal_wait_for_problems(fixed, {(rel, call): "reason"}) == [
        f"allowlist entry {rel}: {call} matches no literal wait_for bound"]


# The modules whose fixed waits stopped build 30's hub mutation shards at their clean pass, on a node under one
# shard's load (`ralphctl ui never printed its port`, a `ralphctl` subprocess timed out after 60 seconds). A
# mutation shard runs its tests at the shard wait scale (ci/mutation.Jenkinsfile SHARD_WAIT_SCALE), so each of
# their bounds is scaled like the extended path's (tests/conftest.py's `wait_state` already is). The real
# `ralphctl ui` process those modules start, `UiServer`, lives in tests/hub_process.py.
MUTATION_SHARD_WAIT_SOURCES = (
    "tests/hub_process.py",
    "tests/component/hub/test_cli_ui.py",
    "tests/component/hub/test_hub_artifacts.py",
    "tests/component/hub/test_artifact_browser_js.py",
    "tests/component/hub/test_hub_approaches.py",
    "tests/component/hub/test_hub_cost_dialog.py",
    "tests/component/hub/test_hub_fault_dialog.py",
    "tests/component/hub/test_hub_iteration_dialog.py",
    "tests/component/hub/test_hub_run_documents.py",
    "tests/component/engine/test_steering_consumed_on_success.py",
    "tests/component/spend/test_tier_cost_breakdown.py",
)


def test_no_extended_path_bound_bypasses_the_wait_scale():
    problems = [f"{p.relative_to(REPO)}:{line}: {text}"
                for p in extended_path_sources() for line, text in unscaled_bounds(p.read_text())]
    assert not problems, "bounds that bypass the wait scale (wrap them in scaled()):\n" + "\n".join(problems)
    shard = [f"{rel}:{line}: {text}" for rel in MUTATION_SHARD_WAIT_SOURCES
             for line, text in unscaled_bounds((REPO / rel).read_text())]
    assert not shard, "hub waits that ignore RALPHD_TEST_WAIT_SCALE (wrap them in scaled()):\n" + "\n".join(shard)
    # What the waits come to: the bound the hub's wait for `ralphctl ui` to print its port hands the event
    # wait, and a `ralphctl` subprocess's bound, are 60 s at scale 1 (the gate is unchanged) and 60 s times the
    # scale above.
    code = ("import types\n"
            "from tests import hub_process as ui\nfrom tests.component.hub import test_hub_artifacts as arts\n"
            "waited = {}\n"
            "ui.wait_for_event = lambda check, **kw: waited.update(kw)\n"
            "server = object.__new__(ui.UiServer)\n"
            "server.proc = types.SimpleNamespace(stdout=None)\n"
            "server._read_startup_line()\n"
            "seen = {}\n"
            "arts.subprocess = types.SimpleNamespace(run=lambda argv, **kw: seen.update(kw))\n"
            "arts._ctl(arts.Path('reg'), 'artifacts', 'ls')\n"
            "print(waited['bound'], seen['timeout'])")
    assert _in_child(code, "1") == "60.0 60.0"
    assert _in_child(code, "3") == "180.0 180.0"


@pytest.mark.parametrize("source", [
    "subprocess.run(['x'], timeout=30)",
    "proc.communicate(timeout=t)",
    "child.wait(timeout_s=5)",
    "deadline = time.monotonic() + 60",
    "deadline = time.time() + timeout",
])
def test_the_guard_catches_an_unscaled_bound(source):
    assert unscaled_bounds(source)


@pytest.mark.parametrize("source", [
    "subprocess.run(['x'], timeout=scaled(30))",
    "proc.communicate(timeout=_event_wait.scaled(t))",
    "child.wait(timeout=None)",
    "deadline = time.monotonic() + scaled(60)",
    "self.run(timeout=timeout)",  # a forwarding helper: scaled once, at its leaf
    "resets_at = time.time() + 1800",  # not a polling deadline
])
def test_the_guard_passes_a_scaled_or_forwarded_bound(source):
    assert not unscaled_bounds(source)


def _in_child(code: str, scale: str) -> str:
    env = {k: v for k, v in os.environ.items() if k != "RALPHD_TEST_WAIT_SCALE"}
    env["RALPHD_TEST_WAIT_SCALE"] = scale
    return subprocess.run([sys.executable, "-c", code], cwd=REPO, env=env, capture_output=True, text=True,
                          timeout=60, check=True).stdout.strip()


def test_playwright_timeouts_follow_the_scale_and_keep_their_defaults_at_one():
    code = ("from tests.e2e.test_browser_hub import playwright_env as p; e = p({}); "
            "print(e['PLAYWRIGHT_MCP_TIMEOUT_ACTION'], e['PLAYWRIGHT_MCP_TIMEOUT_NAVIGATION'], "
            "p({'PLAYWRIGHT_MCP_TIMEOUT_ACTION': '9'})['PLAYWRIGHT_MCP_TIMEOUT_ACTION'])")
    assert _in_child(code, "1") == "5000 60000 9"
    assert _in_child(code, "3") == "15000 180000 9"


def test_the_browser_driver_runs_playwright_under_the_scaled_environment():
    source = (REPO / "tests/e2e/test_browser_hub.py").read_text()
    assert "env=playwright_env()" in source, "Pw.run must hand playwright-cli playwright_env()"


def test_the_effective_pytest_timeout_is_the_global_bound_at_one_and_that_bound_times_the_scale_above():
    """The only way a test's deadline grows is the agent class's scale: at scale 1 a node with no mark of
    its own keeps the global bound unchanged (no marker is added) and a node with its own mark keeps that
    mark, and at a scale above 1 each is that bound times the scale."""
    code = (
        "import types\n"
        "from tests.conftest import _scale_test_timeout\n"
        "import pytest\n"
        "class Item:\n"
        "    def __init__(self, own): self.own, self.added = own, []\n"
        "    def get_closest_marker(self, name):\n"
        "        return None if self.own is None else pytest.mark.timeout(self.own).mark\n"
        "    def add_marker(self, m, append=True): self.added.append(m.args[0])\n"
        "cfg = types.SimpleNamespace(getoption=lambda name, default=None: 120)\n"
        "out = []\n"
        "for own in (None, 30):\n"
        "    item = Item(own); _scale_test_timeout(cfg, item); out.append(item.added)\n"
        "print(out)")
    assert _in_child(code, "1") == "[[], []]"
    assert _in_child(code, "2.5") == "[[300.0], [75.0]]"


def test_the_pytest_timeout_bound_follows_the_scale():
    hook = (REPO / "tests/conftest.py").read_text()
    assert "_scale_test_timeout(config, item)" in hook and \
        "pytest.mark.timeout(_event_wait.scaled(float(bound))" in hook, \
        "each test's pytest-timeout bound must be scaled in the collection hook"


# --- the runtime backstop: the deadline pytest-timeout resolves, however the mark was spelt ---------
# The source guard in test_collection_timeout_guard.py reads `pytest.mark.timeout(...)` spellings; an alias
# (`from pytest import mark as m`), a computed attribute or a `pytest.param(marks=...)` reaches the
# same marker without that spelling. tests/conftest.py's setup report hook asks pytest-timeout itself
# for the item's settings, so below e2e a node whose effective bound exceeds its lane's (pyproject's
# global `timeout`, times the wait scale) fails before its body runs, naming its module.

_PLANTED_CONFTEST = (
    "import sys\n"
    f"sys.path.insert(0, {str(REPO)!r})\n"
    "from tests.conftest import hermetic_environment, pytest_runtest_makereport, _scale_test_timeout  # noqa: F401\n"
    "from tests.conftest import register_timer_guard\n"
    "\n\ndef pytest_configure(config):\n    register_timer_guard(config)\n"
    "\n\ndef pytest_collection_modifyitems(config, items):\n"
    "    for item in items:\n"
    "        _scale_test_timeout(config, item)\n")
_PLANTED_ARGS = ["-p", "no:cacheprovider", "-p", "no:xdist", "-p", "no:rerunfailures"]

WIDENING_SPELLINGS = {
    # the review finding's own probe
    "aliased-mark-import": "from pytest import mark as test_mark\n\npytestmark = test_mark.timeout(360)\n\n"
                           "def test_x():\n    pass\n",
    # not in the finding: the attribute name is computed
    "computed-attribute": "import pytest\n\n@getattr(pytest.mark, 'time' + 'out')(360)\n"
                          "def test_x():\n    pass\n",
    # not in the finding: an aliased MarkDecorator handed to pytest.param
    "param-marks-alias": "import pytest\n\nM = pytest.mark\n\n"
                         "@pytest.mark.parametrize('n', [pytest.param(1, marks=M.timeout(timeout=900))])\n"
                         "def test_x(n):\n    pass\n",
    # not in the finding: no bound at all is the widest deadline there is
    "unbounded-zero": "from pytest import mark as m\n\npytestmark = m.timeout(0)\n\ndef test_x():\n    pass\n",
    # not in the finding: the global number, but fixture time no longer counts against it
    "func-only": "import pytest\n\n@pytest.mark.timeout(120, func_only=True)\ndef test_x():\n    pass\n",
}


def _plant(pytester, where: str, body: str, ini: str = "") -> None:
    pytester.makeconftest(_PLANTED_CONFTEST)
    pytester.makeini("[pytest]\ntimeout = 120\n" + ini)
    target = pytester.path / where
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")


def _at_scale_one(monkeypatch) -> None:
    """The nested run judges bounds against the scale CI started this pytest with (a slow lane runs at 3,
    so its lane bound is 360 s): pin it to 1 so these cases mean the same on every agent."""
    from tests import event_wait
    monkeypatch.delenv("RALPHD_TEST_WAIT_SCALE", raising=False)
    monkeypatch.setattr(event_wait, "_PROCESS_SCALE", "1")


# The marker a fixture rewrites after pytest-timeout armed its timer: what is enforced is what was armed.
_REWRITE_FIXTURE = (
    "\n@pytest.fixture(autouse=True)\n"
    "def marker_for_body(request):\n"
    "    request.node.add_marker(pytest.mark.timeout({late}), append=False)\n")


def _marked(initial, late, extra=""):
    return (f"import pytest\n\npytestmark = pytest.mark.timeout({initial})\n"
            + (_REWRITE_FIXTURE.format(late=late) if late is not None else "") + extra
            + "\n\ndef test_x():\n    print('BODY EXECUTED')\n")


@pytest.mark.parametrize("name, initial, late, passed, errors", [
    # the review finding's own probes: the real plugin's armed timer, then a rewritten marker
    ("widened-then-hidden", 300, 120, 0, 1),
    ("legal-then-widened", 120, 300, 1, 0),
    # not in the finding: a bound within the limit stays within it when the marker is later removed
    # (0 = no bound) or lowered, and a missing bound is not rescued by a later in-limit marker
    ("legal-then-unbounded", 120, 0, 1, 0),
    ("legal-then-lowered", 120, 30, 1, 0),
    ("unbounded-then-legal", 0, 120, 0, 1),
])
def test_the_runtime_backstop_judges_the_timer_that_was_armed_not_the_marker_a_fixture_leaves(
        pytester, monkeypatch, name, initial, late, passed, errors):
    _at_scale_one(monkeypatch)
    where = "tests/component/engine/test_planted_armed.py"
    _plant(pytester, where, _marked(initial, late))
    result = pytester.runpytest_inprocess(*_PLANTED_ARGS, "--timeout=120", "-s", where)
    result.assert_outcomes(passed=passed, errors=errors)
    assert ("BODY EXECUTED" in result.stdout.str()) is bool(passed), name
    if errors:
        result.stdout.fnmatch_lines([f"*{where}: test_x runs with *above the 120 s its lane allows*"])


def test_the_armed_timer_is_the_one_the_plugin_reports_to_its_own_hook(pytester, monkeypatch):
    """The guard reads what `pytest_timeout_set_timer` was called with: observed here by an independent
    wrapper on the same hook, so the planted cases above are about the real plugin's arming."""
    _at_scale_one(monkeypatch)
    where = "tests/component/engine/test_planted_probe.py"
    _plant(pytester, where, _marked(120, 300))
    seen = []

    class Observe:
        @pytest.hookimpl(wrapper=True)
        def pytest_timeout_set_timer(self, item, settings):
            seen.append(settings.timeout)
            return (yield)

    result = pytester.runpytest_inprocess(*_PLANTED_ARGS, "--timeout=120", where, plugins=[Observe()])
    result.assert_outcomes(passed=1)
    assert seen == [120]


def test_the_runtime_backstop_fails_an_unbounded_teardown(pytester, monkeypatch):
    """Not in the finding: a fixture that cancels the armed timer before the rest of the item's teardown
    leaves it with nothing enforcing a deadline, which the teardown report names."""
    _at_scale_one(monkeypatch)
    where = "tests/component/engine/test_planted_cancelled.py"
    _plant(pytester, where, (
        "import pytest\n\n@pytest.fixture(autouse=True)\ndef cancel(request):\n"
        "    yield\n"
        "    request.config.pluginmanager.hook.pytest_timeout_cancel_timer(item=request.node)\n\ndef test_x():\n    pass\n"))
    result = pytester.runpytest_inprocess(*_PLANTED_ARGS, "--timeout=120", where)
    result.assert_outcomes(passed=1, errors=1)
    result.stdout.fnmatch_lines([f"*{where}: test_x runs with no pytest-timeout bound, above the 120 s*"])


def test_the_runtime_backstop_fails_func_only_set_by_configuration_not_only_by_marker(pytester, monkeypatch):
    """Not in the finding: `timeout_func_only = true` in the ini leaves setup and teardown unbounded just
    as the marker does."""
    _at_scale_one(monkeypatch)
    where = "tests/component/engine/test_planted_ini_func_only.py"
    _plant(pytester, where, "def test_x():\n    pass\n", ini="timeout_func_only = true\n")
    result = pytester.runpytest_inprocess(*_PLANTED_ARGS, "--timeout=120", where)
    result.assert_outcomes(errors=1)
    result.stdout.fnmatch_lines([f"*{where}: test_x* above the 120 s its lane allows*"])


def test_a_failing_body_is_not_reported_again_for_the_timer_the_plugin_cancels(pytester, monkeypatch):
    _at_scale_one(monkeypatch)
    where = "tests/component/engine/test_planted_failing.py"
    _plant(pytester, where, "def test_x():\n    assert False\n")
    result = pytester.runpytest_inprocess(*_PLANTED_ARGS, "--timeout=120", where)
    result.assert_outcomes(failed=1)


# A second timer armed for the body (a `func_only` marker a fixture adds after the item's timer is armed):
# the plugin cancels only the timer it armed last, a second signal timer replaces the first (one SIGALRM
# slot per process), and a thread timer runs beside it. What is judged is the shortest deadline that still
# runs in each phase, read from the timers themselves.
_BODY_TIMER_FIXTURE = (
    "import signal\nimport pytest\n\n"
    "@pytest.fixture(autouse=True)\n"
    "def body_timer(request):\n"
    "    request.node.add_marker(pytest.mark.timeout({marker}), append=False)\n"
    "    yield\n"
    "    print('TEARDOWN ITIMER %.3f' % signal.getitimer(signal.ITIMER_REAL)[0])\n"
    "\n\ndef test_x():\n    print('BODY EXECUTED')\n")


@contextlib.contextmanager
def _contained_timers():
    """The planted session runs in this process, and the plugin leaves an item timer running when a later
    timer replaced its `cancel_timeout`: stop what the planted items left so nothing fires into this test
    (its own timer is a thread, pyproject's `timeout_method`, which the planted signal timers never touch)."""
    handler = signal.getsignal(signal.SIGALRM)
    try:
        yield
    finally:
        for timer in threading.enumerate():
            if isinstance(timer, threading.Timer) and timer.name.startswith("pytest_timeout tests/component/engine/"):
                timer.cancel()
        if signal.getsignal(signal.SIGALRM) is not handler:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, handler)
        signal.pthread_sigmask(signal.SIG_UNBLOCK, [signal.SIGALRM])  # a planted mask a failure left behind


@pytest.mark.parametrize("name, ini, marker, outcomes, executed, message", [
    # the validation finding's own probe: a thread body timer armed and cancelled over the item's signal
    # timer, which still runs through teardown
    ("thread-body-timer-over-signal-item-timer", "", "10, method='thread', func_only=True",
     {"passed": 1}, True, None),
    # not in the finding: the same over a thread item timer, and a wider signal body timer beside it, which
    # never fires first
    ("signal-body-timer-beside-thread-item-timer", "timeout_method = thread\n",
     "300, method='signal', func_only=True", {"passed": 1}, True, None),
    # not in the finding: a signal body timer REPLACES the item's signal timer, so after the body nothing
    # bounds the teardown
    ("signal-body-timer-replaces-item-timer", "", "10, func_only=True", {"passed": 1, "errors": 1}, True,
     "no pytest-timeout bound"),
    # not in the finding: a wider signal body timer replaces the item's, so the body would run under 300 s
    ("wider-signal-body-timer", "", "300, func_only=True", {"failed": 1}, False, "a 300 s pytest-timeout bound"),
])
def test_the_runtime_backstop_judges_the_deadline_that_still_runs_when_a_body_timer_is_added(
        pytester, monkeypatch, name, ini, marker, outcomes, executed, message):
    _at_scale_one(monkeypatch)
    where = "tests/component/engine/test_planted_body_timer.py"
    _plant(pytester, where, _BODY_TIMER_FIXTURE.format(marker=marker), ini=ini)
    with _contained_timers():
        result = pytester.runpytest_inprocess(*_PLANTED_ARGS, "--timeout=120", "-s", where)
    result.assert_outcomes(**outcomes)
    out = result.stdout.str()
    assert ("BODY EXECUTED" in out) is executed, name
    if message:
        result.stdout.fnmatch_lines([f"*{where}: test_x runs with {message}, above the 120 s*"])
    if name == "thread-body-timer-over-signal-item-timer":  # independent of the guard: the item's timer runs
        teardown = [float(m) for m in re.findall(r"TEARDOWN ITIMER ([0-9.]+)", out)]
        assert teardown and 0 < teardown[0] <= 120, out


def test_the_runtime_backstop_judges_an_interval_timer_re_armed_wider_after_the_plugin_armed_it(
        pytester, monkeypatch):
    """Not in the finding: the marker is untouched, but a fixture re-arms the process interval timer the
    plugin's handler waits on, so the deadline enforced is 1000 s, not the 120 s that was armed."""
    _at_scale_one(monkeypatch)
    where = "tests/component/engine/test_planted_rearmed.py"
    _plant(pytester, where, (
        "import signal\nimport pytest\n\n@pytest.fixture(autouse=True)\ndef rearm():\n"
        "    signal.setitimer(signal.ITIMER_REAL, 1000)\n\ndef test_x():\n    print('BODY EXECUTED')\n"))
    with _contained_timers():
        result = pytester.runpytest_inprocess(*_PLANTED_ARGS, "--timeout=120", "-s", where)
    result.assert_outcomes(errors=1)
    assert "BODY EXECUTED" not in result.stdout.str()
    result.stdout.fnmatch_lines([f"*{where}: test_x runs with a * s pytest-timeout bound, above the 120 s*"])
    enforced = re.search(r"runs with a ([0-9.]+) s pytest-timeout bound", result.stdout.str())
    assert enforced and float(enforced.group(1)) > 990, result.stdout.str()


@pytest.mark.parametrize("name", sorted(WIDENING_SPELLINGS))
def test_the_runtime_backstop_fails_a_widened_deadline_below_e2e_however_it_is_spelt(pytester, monkeypatch, name):
    from tests.component.docs.test_collection_timeout_guard import collection_timeout_problems
    _at_scale_one(monkeypatch)
    where = "tests/component/engine/test_planted_widening.py"
    _plant(pytester, where, WIDENING_SPELLINGS[name])
    result = pytester.runpytest_inprocess(*_PLANTED_ARGS, "--timeout=120", where)
    result.assert_outcomes(errors=1)
    result.stdout.fnmatch_lines([f"*{where}: test_x* runs with *above the 120 s its lane allows*"])
    if name != "func-only":  # the others are invisible to the source guard: the backstop is what catches them
        assert collection_timeout_problems({where: WIDENING_SPELLINGS[name]}, 120) == [], name


@pytest.mark.parametrize("where, body", [pytest.param(*case, id=case[0].split("/")[1]) for case in [
    ("tests/component/engine/test_planted_lower.py",
     "from pytest import mark as m\n\npytestmark = m.timeout(30)\n\ndef test_x():\n    pass\n"),
    ("tests/unit/test_planted_global.py",
     "import pytest\n\n@getattr(pytest.mark, 'timeout')(120)\ndef test_x():\n    pass\n"),
    ("tests/e2e/test_planted_e2e.py", WIDENING_SPELLINGS["aliased-mark-import"]),
]])
def test_the_runtime_backstop_passes_a_bound_within_the_global_and_any_bound_in_e2e(pytester, monkeypatch, where, body):
    _at_scale_one(monkeypatch)
    _plant(pytester, where, body)
    pytester.runpytest_inprocess(*_PLANTED_ARGS, "--timeout=120", where).assert_outcomes(passed=1)


def test_the_runtime_backstop_allows_the_scaled_bound_on_a_slow_agent_and_no_more(pytester, monkeypatch):
    """At wait scale 2.5 the lane's bound is 300 s: a node with no mark (120 x 2.5) or the global mark
    passes, one whose own mark scales past 300 s (130 x 2.5) fails -- authorized per-agent scaling is the
    only extra time, and it is the same factor for every node."""
    where = "tests/component/engine/test_planted_scaled.py"
    _plant(pytester, where, "import pytest\n\ndef test_plain():\n    pass\n\n"
                            "@pytest.mark.timeout(120)\ndef test_global():\n    pass\n\n"
                            "@pytest.mark.timeout(130)\ndef test_over():\n    pass\n")
    from tests import event_wait
    # The scale CI started pytest with (the hermetic fixture hides the variable from the test itself).
    monkeypatch.delenv("RALPHD_TEST_WAIT_SCALE", raising=False)
    monkeypatch.setattr(event_wait, "_PROCESS_SCALE", "2.5")
    result = pytester.runpytest_inprocess(*_PLANTED_ARGS, "--timeout=120", where)
    result.assert_outcomes(passed=2, errors=1)
    result.stdout.fnmatch_lines([f"*{where}: test_over runs with a 325 s pytest-timeout bound, above the 300 s*"])


@pytest.mark.parametrize("nodeid, timeout, func_only, allowed, flagged", [
    ("tests/component/cli/test_a.py::test_x", 120, False, 120, False),
    ("tests/component/cli/test_a.py::test_x", 360, False, 120, True),
    ("tests/unit/test_b.py::C::test_y", 0, False, 120, True),
    ("tests/unit/test_b.py::C::test_y", None, False, 120, True),
    ("tests/unit/test_b.py::C::test_y", 60, True, 120, True),
    ("tests/component/engine/test_n.py::test_nightly", 1200, False, 1200, False),
    ("tests/component/engine/test_n.py::test_nightly", 3000, False, 3000.0, False),
    ("tests/e2e/test_c.py::test_x", 0, True, 120, False),
])
def test_the_runtime_backstop_judges_the_resolved_settings(nodeid, timeout, func_only, allowed, flagged):
    from tests import tier_layers
    problem = tier_layers.timeout_widening_runtime_problem(nodeid, timeout, func_only, allowed)
    assert bool(problem) is flagged, (nodeid, timeout, problem)
    if flagged:
        assert problem.startswith(nodeid.split("::")[0] + ": "), problem


# The wait scale the guard multiplies in is the one CI started the session with, pinned at configure: a
# test or fixture that changes `RALPHD_TEST_WAIT_SCALE` (or `event_wait`'s own copy) after the plugin armed
# its timer neither authorizes a wider bound nor condemns one within the authorized limit.
_SCALE_FIXTURE = (
    "import pytest\nfrom tests import event_wait\n\n{marker}"
    "@pytest.fixture(autouse=True)\n"
    "def local_scale(monkeypatch):\n"
    "    {change}\n"
    "\n\ndef test_x():\n    print('BODY EXECUTED')\n")


@pytest.mark.parametrize("name, authorized, marker, change, outcomes, message", [pytest.param(*case, id=case[0]) for case in [
    # the validation finding's own probes: a fixture-local scale raised after arming must not let a 240 s
    # timer through a 120 s lane, and one lowered must not reject the legal 120 s timer
    ("env-raised-after-arming", "1", "pytestmark = pytest.mark.timeout(240)\n\n",
     "monkeypatch.setenv('RALPHD_TEST_WAIT_SCALE', '2')", {"errors": 1}, "a 240 s pytest-timeout bound, above the 120 s"),
    ("env-lowered-after-arming", "1", "", "monkeypatch.setenv('RALPHD_TEST_WAIT_SCALE', '0.5')", {"passed": 1}, None),
    # not in the finding: the same through event_wait's process-wide copy rather than the environment
    ("process-copy-raised-after-arming", "1", "pytestmark = pytest.mark.timeout(300)\n\n",
     "monkeypatch.setattr(event_wait, '_PROCESS_SCALE', '3')", {"errors": 1}, "a 300 s pytest-timeout bound, above the 120 s"),
    # not in the finding: on a slow agent (authorized 2.5) the 300 s timer stays legal when a fixture
    # resets its own environment to scale 1
    ("slow-agent-reset-to-one", "2.5", "", "monkeypatch.setenv('RALPHD_TEST_WAIT_SCALE', '1')", {"passed": 1}, None),
]])
def test_the_runtime_backstop_judges_against_the_scale_the_session_was_started_with(
        pytester, monkeypatch, name, authorized, marker, change, outcomes, message):
    from tests import event_wait
    monkeypatch.delenv("RALPHD_TEST_WAIT_SCALE", raising=False)
    monkeypatch.setattr(event_wait, "_PROCESS_SCALE", authorized)
    where = "tests/component/engine/test_planted_local_scale.py"
    _plant(pytester, where, _SCALE_FIXTURE.format(marker=marker, change=change))
    result = pytester.runpytest_inprocess(*_PLANTED_ARGS, "--timeout=120", "-s", where)
    result.assert_outcomes(**outcomes)
    assert ("BODY EXECUTED" in result.stdout.str()) is ("passed" in outcomes), name
    if message:
        result.stdout.fnmatch_lines([f"*{where}: test_x runs with {message}*"])


# A phase is bounded only by a timer that ran from the start of the phase to its end: a timer re-armed
# inside the phase (by hand or through the plugin's own hook) after the one that bounded the item was
# displaced or cancelled leaves the stretch before it unbounded, however short the new deadline is.
_REARM_THROUGH_HOOK = (
    "    request.config.hook.pytest_timeout_set_timer(item=request.node, settings=pytest_timeout.Settings(\n"
    "        90, {method!r}, False, False))\n")
_GAP_CASES = {
    # the validation finding's own probe: a late func_only signal marker displaces the item's signal timer,
    # so teardown begins with nothing armed, and the fixture re-installs the item's handler at 90 s
    "signal-body-timer-then-item-handler-rearmed": (
        "", ("@pytest.fixture(autouse=True)\ndef late(request):\n"
             "    item_handler = signal.getsignal(signal.SIGALRM)\n"
             "    request.node.add_marker(pytest.mark.timeout(10, func_only=True), append=False)\n"
             "    yield\n"
             "    signal.signal(signal.SIGALRM, item_handler)\n"
             "    signal.setitimer(signal.ITIMER_REAL, 90)\n"), "",
        {"passed": 1, "errors": 1}, "no pytest-timeout bound"),
    # not in the finding: teardown begins bounded, a fixture cancels the item's timer and re-arms 90 s
    # through the plugin's own hook
    "teardown-cancelled-then-rearmed-through-hook": (
        "", "@pytest.fixture(autouse=True)\ndef rearm(request):\n    yield\n"
        "    request.config.hook.pytest_timeout_cancel_timer(item=request.node)\n"
        + _REARM_THROUGH_HOOK.format(method="signal"), "",
        {"passed": 1, "errors": 1}, "no pytest-timeout bound"),
    # not in the finding: the same with thread timers
    "thread-teardown-cancelled-then-rearmed-through-hook": (
        "timeout_method = thread\n", "@pytest.fixture(autouse=True)\ndef rearm(request):\n    yield\n"
        "    request.config.hook.pytest_timeout_cancel_timer(item=request.node)\n"
        + _REARM_THROUGH_HOOK.format(method="thread"), "",
        {"passed": 1, "errors": 1}, "no pytest-timeout bound"),
    # not in the finding: the body cancels and re-arms, so the body is not bounded throughout
    "body-cancelled-then-rearmed-through-hook": (
        "", "", "    request.config.hook.pytest_timeout_cancel_timer(item=request.node)\n"
        + _REARM_THROUGH_HOOK.format(method="signal"), {"failed": 1}, "no pytest-timeout bound"),
    # not in the finding: the body re-arms the interval timer the plugin's handler waits on to 1000 s
    "body-rearms-interval-wider": (
        "", "", "    signal.setitimer(signal.ITIMER_REAL, 1000)\n", {"failed": 1}, "a 1* s pytest-timeout bound"),
    # control, not in the finding: a shorter extra timer armed in teardown beside the item's running one
    "teardown-adds-shorter-timer-beside-item-timer": (
        "timeout_method = thread\n", "@pytest.fixture(autouse=True)\ndef extra(request):\n    yield\n"
        + _REARM_THROUGH_HOOK.format(method="thread"), "", {"passed": 1}, None),
}


@pytest.mark.parametrize("name", sorted(_GAP_CASES))
def test_the_runtime_backstop_requires_one_timer_to_run_through_the_whole_phase(pytester, monkeypatch, name):
    ini, fixtures, body, outcomes, message = _GAP_CASES[name]
    _at_scale_one(monkeypatch)
    where = "tests/component/engine/test_planted_gap.py"
    _plant(pytester, where, ("import signal\nimport pytest\nimport pytest_timeout\n\n" + fixtures
                             + "\n\ndef test_x(request):\n" + body + "    print('BODY EXECUTED')\n"), ini=ini)
    with _contained_timers():
        result = pytester.runpytest_inprocess(*_PLANTED_ARGS, "--timeout=120", "-s", where)
    result.assert_outcomes(**outcomes)
    if message:
        result.stdout.fnmatch_lines([f"*{where}: test_x runs with {message}, above the 120 s*"])


# What happens to the timer INSIDE a phase counts even when it is put back before the phase ends: the guard
# observes each call that stops, replaces or re-arms the process interval timer as it happens (calls through
# the `signal` module), so a cancellation or a widening a fixture or the body restores before the phase's
# end is still an interruption of the bound, and a timer left exactly as armed, or narrowed, is not.
_LEFT = "left = signal.getitimer(signal.ITIMER_REAL)[0]\n"
_INDEX_OF = "class {name}:\n    def __index__(self):\n        return {value}\n"
_INTERFERENCE_CASES = {
    # the validation finding's own probes: the original handler and a legal deadline are restored
    "cancelled-and-restored-in-setup": (
        "", _LEFT + "signal.setitimer(signal.ITIMER_REAL, 0)\nsignal.setitimer(signal.ITIMER_REAL, left)\n", "", "",
        {"errors": 1}, False, "cancelled the pytest-timeout interval timer during setup"),
    "widened-and-restored-in-body": (
        "", "", _LEFT + "signal.setitimer(signal.ITIMER_REAL, 1000)\nsignal.setitimer(signal.ITIMER_REAL, left)\n", "",
        {"failed": 1}, True, "re-armed the interval timer to a 1* s deadline during call"),
    "cancelled-with-handler-restored-in-teardown": (
        "", "", "", "h = signal.getsignal(signal.SIGALRM)\n" + _LEFT
        + "signal.setitimer(signal.ITIMER_REAL, 0)\nsignal.signal(signal.SIGALRM, signal.SIG_DFL)\n"
        "signal.signal(signal.SIGALRM, h)\nsignal.setitimer(signal.ITIMER_REAL, left)\n",
        {"passed": 1, "errors": 1}, True, "cancelled the pytest-timeout interval timer during teardown"),
    # not in the finding: the handler alone is swapped and put back
    "handler-displaced-and-restored-in-body": (
        "", "", "h = signal.getsignal(signal.SIGALRM)\nsignal.signal(signal.SIGALRM, lambda *a: None)\n"
        "signal.signal(signal.SIGALRM, h)\n", "", {"failed": 1}, True,
        "replaced the SIGALRM handler pytest-timeout installed during call"),
    # not in the finding: the same through signal.alarm, which shares the one interval timer
    "alarm-cancelled-and-restored-in-setup": (
        "", "signal.alarm(0)\nsignal.alarm(100)\n", "", "", {"errors": 1}, False,
        "cancelled the pytest-timeout interval timer during setup"),
    "alarm-widened-and-restored-in-teardown": (
        "", "", "", "signal.alarm(1000)\nsignal.alarm(100)\n", {"passed": 1, "errors": 1}, True,
        "re-armed the interval timer to a 1* s deadline during teardown"),
    # not in the finding: pushed out by a little, still within what the plugin armed plus a few seconds
    "pushed-out-slightly-and-restored-in-body": (
        "", "", _LEFT + "signal.setitimer(signal.ITIMER_REAL, left + 30)\nsignal.setitimer(signal.ITIMER_REAL, left)\n",
        "", {"failed": 1}, True, "re-armed the interval timer to a 15* s deadline during call"),
    # the second validation finding's own probe: what is judged is what the kernel enforces after the call, not
    # the argument passed (`alarm(-1)` arms 4294967295 s), with the handler unchanged and the deadline restored
    "negative-alarm-widened-and-restored-in-body": (
        "", "", _LEFT + "signal.alarm(-1)\nsignal.setitimer(signal.ITIMER_REAL, left)\n", "",
        {"failed": 1}, True, "re-armed the interval timer to a 4.29* s deadline during call"),
    # not in the finding: another negative request, in setup, arms 2147483648 s
    "most-negative-alarm-widened-and-restored-in-setup": (
        "", "signal.alarm(-2**31)\nsignal.alarm(100)\n", "", "", {"errors": 1}, False,
        "re-armed the interval timer to a 2.14* s deadline during setup"),
    # not in the finding: the same through `_signal`, the C module `signal` wraps, in teardown
    "underscore-signal-alarm-widened-and-restored-in-teardown": (
        "", "", "", "import _signal\n" + _LEFT + "_signal.alarm(-1)\n_signal.setitimer(_signal.ITIMER_REAL, left)\n",
        {"passed": 1, "errors": 1}, True, "re-armed the interval timer to a 4.29* s deadline during teardown"),
    "underscore-signal-handler-displaced-and-restored-in-body": (
        "", "", "import _signal\nh = _signal.getsignal(_signal.SIGALRM)\n_signal.signal(_signal.SIGALRM, lambda *a: None)\n"
        "_signal.signal(_signal.SIGALRM, h)\n", "", {"failed": 1}, True,
        "replaced the SIGALRM handler pytest-timeout installed during call"),
    # the third validation finding's own probes: the observers read the kernel after the call, never its
    # arguments -- a negative fraction rounds to zero and stops the timer, and an `__index__` selector that
    # resolves to ITIMER_REAL re-arms it -- with the handler unchanged and the deadline restored
    "negative-fraction-cancelled-and-restored-in-body": (
        "", "", _LEFT + "signal.setitimer(signal.ITIMER_REAL, -0.0000005)\nsignal.setitimer(signal.ITIMER_REAL, left)\n",
        "", {"failed": 1}, True, "cancelled the pytest-timeout interval timer during call"),
    "index-selector-widened-and-restored-in-teardown": (
        "", "", "", _INDEX_OF.format(name="Sel", value="signal.ITIMER_REAL") + _LEFT
        + "signal.setitimer(Sel(), 1000)\nsignal.setitimer(signal.ITIMER_REAL, left)\n",
        {"passed": 1, "errors": 1}, True, "re-armed the interval timer to a 1* s deadline during teardown"),
    # not in the finding: an int-subclass selector whose `__eq__` denies ITIMER_REAL, cancelling in setup
    "lying-int-selector-cancelled-and-restored-in-setup": (
        "", "class Lying(int):\n    def __eq__(self, other):\n        return False\n    __hash__ = int.__hash__\n"
        + _LEFT + "signal.setitimer(Lying(signal.ITIMER_REAL), 0)\nsignal.setitimer(signal.ITIMER_REAL, left)\n",
        "", "", {"errors": 1}, False, "cancelled the pytest-timeout interval timer during setup"),
    # not in the finding: an `__index__` signal number swaps the SIGALRM handler and puts it back
    "index-signalnum-handler-displaced-and-restored-in-body": (
        "", "", "import _signal\n" + _INDEX_OF.format(name="Num", value="signal.SIGALRM")
        + "h = _signal.getsignal(signal.SIGALRM)\n_signal.signal(Num(), lambda *a: None)\n_signal.signal(Num(), h)\n",
        "", {"failed": 1}, True, "replaced the SIGALRM handler pytest-timeout installed during call"),
    # not in the finding: SIGALRM blocked on the main thread holds the timer's expiry back, then unblocked
    "sigalrm-blocked-and-unblocked-in-body": (
        "", "", "signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGALRM])\n"
        "signal.pthread_sigmask(signal.SIG_UNBLOCK, [signal.SIGALRM])\n", "", {"failed": 1}, True,
        "blocked SIGALRM, the signal pytest-timeout's interval timer delivers, during call"),
    # controls, not in the finding: another timer, or another signal's mask, is not the item's bound
    "virtual-timer-in-body": (
        "", "", "signal.setitimer(signal.ITIMER_VIRTUAL, 0)\n", "", {"passed": 1}, True, None),
    "other-signal-blocked-and-unblocked-in-teardown": (
        "", "", "", "signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGUSR1])\n"
        "signal.pthread_sigmask(signal.SIG_UNBLOCK, [signal.SIGUSR1])\n", {"passed": 1}, True, None),
    # control, not in the finding: a narrower alarm the kernel reads back within the limit, then restored
    "alarm-narrowed-and-restored-in-body": (
        "", "", _LEFT + "signal.alarm(5)\nsignal.setitimer(signal.ITIMER_REAL, left)\n", "", {"passed": 1}, True, None),
    # controls, not in the finding: a timer re-armed with what it had left, or narrowed, is still within the limit
    "re-armed-with-what-was-left-in-body": (
        "", "", _LEFT + "signal.setitimer(signal.ITIMER_REAL, left)\n", "", {"passed": 1}, True, None),
    "narrowed-in-teardown": (
        "", "", "", "signal.setitimer(signal.ITIMER_REAL, 50)\n", {"passed": 1}, True, None),
    # control: with the thread method the interval timer is not the item's bound
    "thread-method-interval-timer-is-not-the-bound": (
        "timeout_method = thread\n", "signal.setitimer(signal.ITIMER_REAL, 0)\n", "", "", {"passed": 1}, True, None),
    # control: a later, wider marker alone changes nothing that is enforced
    "wider-marker-alone-in-teardown": (
        "", "", "", "request.node.add_marker(pytest.mark.timeout(300), append=False)\n", {"passed": 1}, True, None),
}


def _indented(code: str) -> str:
    return "".join(f"    {line}\n" for line in code.splitlines()) or "    pass\n"


@pytest.mark.parametrize("name", sorted(_INTERFERENCE_CASES))
def test_the_runtime_backstop_requires_the_timer_to_stay_armed_and_within_the_limit_through_each_phase(
        pytester, monkeypatch, name):
    ini, setup, body, teardown, outcomes, executed, message = _INTERFERENCE_CASES[name]
    _at_scale_one(monkeypatch)
    where = "tests/component/engine/test_planted_interference.py"
    _plant(pytester, where, (
        "import signal\nimport pytest\n\n@pytest.fixture(autouse=True)\ndef fx(request):\n"
        + _indented(setup) + "    yield\n" + _indented(teardown)
        + "\n\ndef test_x():\n" + _indented(body) + "    print('BODY EXECUTED')\n"), ini=ini)
    with _contained_timers():
        result = pytester.runpytest_inprocess(*_PLANTED_ARGS, "--timeout=120", "-s", where)
    result.assert_outcomes(**outcomes)
    assert ("BODY EXECUTED" in result.stdout.str()) is executed, name
    if message:
        result.stdout.fnmatch_lines([f"*{where}: test_x {message}, beyond the 120 s its lane allows*"])


def test_the_interference_record_is_per_phase_and_not_judged_below_e2e_only(pytester, monkeypatch):
    """The same cancellation in an e2e module is not judged, and one phase's record does not leak into the
    next: a setup that stops and restores the timer fails setup, not the body that follows."""
    _at_scale_one(monkeypatch)
    where = "tests/e2e/test_planted_interference_e2e.py"
    _plant(pytester, where, (
        "import signal\nimport pytest\n\n@pytest.fixture(autouse=True)\ndef fx():\n"
        "    left = signal.getitimer(signal.ITIMER_REAL)[0]\n"
        "    signal.setitimer(signal.ITIMER_REAL, 0)\n    signal.setitimer(signal.ITIMER_REAL, left)\n\n\n"
        "def test_x():\n    pass\n"))
    with _contained_timers():
        pytester.runpytest_inprocess(*_PLANTED_ARGS, "--timeout=120", where).assert_outcomes(passed=1)
