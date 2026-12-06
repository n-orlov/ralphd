"""Every bound on the extended path honours the agent class's wait scale (`tests/event_wait.py`).

A slow agent does the same work more slowly, so every bound a test sets on it -- a subprocess timeout, a
`deadline = now + N` polling loop, playwright's own action and navigation timeouts, the test's own
pytest-timeout bound -- is that bound times `RALPHD_TEST_WAIT_SCALE`, and unchanged at scale 1. A literal
that bypasses the scale fails on a slow agent for no reason the commit owns. This guard scans the extended
path's sources (tests/e2e, tests/docker_*.py, tests/conftest.py): a leaf call's bound (a `subprocess.*`
call, `.communicate`, `.wait`) and each `deadline = time.X() + E` must be wrapped in `scaled(...)`, and the
helpers that forward a bound pass it on unscaled so it is scaled exactly once, at the leaf.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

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


def test_no_extended_path_bound_bypasses_the_wait_scale():
    problems = [f"{p.relative_to(REPO)}:{line}: {text}"
                for p in extended_path_sources() for line, text in unscaled_bounds(p.read_text())]
    assert not problems, "bounds that bypass the wait scale (wrap them in scaled()):\n" + "\n".join(problems)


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
