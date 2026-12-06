"""Shared pytest fixtures for black-box CLI tests that need a real,
directly-launched `ralphd-engine` (no Docker) behind `ralphctl` — the
"live test engine" pattern.
"""

from __future__ import annotations

import _signal
import asyncio
import contextlib
import functools
import json
import os
import re
import shutil
import signal
import site
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests import event_wait as _event_wait  # (reads RALPHD_TEST_WAIT_SCALE at import, before the hermetic fixture drops it)
from tests import mockmodel_clients as _mockmodel_clients  # noqa: F401  (reads RALPHD_REQUIRE_CODEX at import, before the hermetic fixture drops it)
from tests import tier_layers as _tier_layers

# The unit boundary (PRD A.3): the plugin's `pytest_runtest_call` wrapper, registered by being a hook
# of this conftest. It guards only the bodies of tests under tests/unit/.
from tests.unit_boundary import pytest_runtest_call  # noqa: E402,F401

REPO = Path(__file__).parent.parent
STUB_PI = REPO / "tests" / "stub-pi"

# --- the child's import path under an overridden HOME (#67) ----------------
# 19 modules launch the engine with HOME pointed at a tmp dir, deliberately:
# a virgin $HOME is the whole subject of the creds/skills/prompts/llm tests
# (where ~/.pi/agent/models.json lands, where credentials are placed, that
# nothing pre-existing is read). On a `pip install --user -e .` layout that
# override also un-installs the world for the child, because user
# site-packages is $HOME/.local/lib/pythonX.Y/site-packages and `site`
# derives it from HOME at interpreter start. The child dies with
# ModuleNotFoundError before it binds a port -- and the test never sees the
# traceback, because the engine's stdout is a PIPE nothing reads until the
# test is already failing. The symptom is `TimeoutError: engine API never
# came up`, 15 seconds later, in a fixture, with no mention of imports.
# Measured on tests/test_cli_creds_crud.py before this fix: 1 passed, 7
# errors in 105s, identical under an interpreter with the console scripts
# beside it -- so this is a separate defect from #65's script-location bug
# and no virtualenv hides it.
#
# TWO variables are needed, and the reason is worth stating because setting
# only the obvious one leaves the bug in place:
#
#   PYTHONUSERBASE is the load-bearing half. HOME does not just hide
#   `ralphd`; it hides everything installed with it. `--version` on this box
#   with HOME overridden and PYTHONPATH=<repo>/src set gets exactly as far as
#   `src/ralphd/engine/main.py:13` and dies on `import uvicorn` -- uvicorn,
#   fastapi and pyyaml all live in the same user site-packages. Pinning
#   PYTHONUSERBASE to the value this interpreter resolved *before* the
#   override (site.getuserbase(), which reads the real HOME) restores the
#   whole set at once, and is inert on any layout where user site is not in
#   play (a venv disables it outright).
#
#   PYTHONPATH=<repo>/src is not needed for importability once the above is
#   set, and is added for a different reason: it decides *which* build the
#   child imports. These are black-box tests of this tree, so the child
#   should load this checkout's `ralphd`, not whichever build happens to sit
#   in site-packages -- which under a non-editable install would be a stale
#   wheel, and the tests would silently pass or fail against code that is not
#   the code under review. Prepended, never assigned, because
#   scripts/host_like_pytest.sh runs the suite with a decoy `tests` package
#   on $PYTHONPATH and clobbering it would quietly disarm that scenario.
#
# Applied at every point the suite spawns this repo's code, not only the
# engine: `ralphctl` is the same package behind a second console script, so
# tests/test_cli_docker.py's `Ctl.run` (which lets callers pass a HOME, and
# test_cli_resume_llm_wiring.py does) needs it just as much.
REPO_SRC = REPO / "src"
# Resolved once, at import, from the pytest process's own (real) HOME --
# reading it later would be reading it through whatever override the caller
# just applied.
_USER_BASE = site.getuserbase()


def with_ralphd_importable(env: dict[str, str]) -> dict[str, str]:
    """`env` made safe for an engine child even when it overrides HOME (#67):
    user site-packages pinned by absolute path, and this checkout's `src/`
    ahead of it on $PYTHONPATH.

    The PYTHONPATH half is skipped when there is no `src/ralphd` beside these
    tests (a wheel-only layout), where there is no checkout to prefer and
    naming a non-existent directory would only mislead whoever debugs the next
    import failure. PYTHONUSERBASE is set unconditionally: it costs nothing
    where user site is disabled, and guessing wrong about the layout is the
    whole of this issue.
    """
    out = {**env, "PYTHONUSERBASE": _USER_BASE}
    if (REPO_SRC / "ralphd").is_dir():
        inherited = env.get("PYTHONPATH")
        out["PYTHONPATH"] = os.pathsep.join(
            [str(REPO_SRC), *([inherited] if inherited else [])])
    return out


# --- console-script resolution (#65) --------------------------------------
# Every shell-out in this suite needs the absolute path of a console script
# installed from this repo (`ralphctl`, `ralphd-engine`). What used to stand
# here was the one-liner `Path(sys.executable).parent / "ralphctl"`, which is
# only correct when the interpreter and the script share a `bin/` -- true
# inside a virtualenv, false for `pip install --user -e .` against a system
# interpreter: there the interpreter is /usr/bin/python3 while the script is
# ~/.local/bin/ralphctl, so the guess became /usr/bin/ralphctl and every one
# of the ~45 modules that shells out died on FileNotFoundError.
#
# It died *slowly*, which is the part worth engineering against: the argv
# never reaches an exec, so LiveRun.wait_api()/wait_terminal() below just
# poll a status.json nobody will ever write until their own timeouts expire.
# A wrong layout therefore costs hours of wall clock before it reports
# anything, and reports it as a timeout rather than as "the script is not
# where I looked". Hence _startup_error()/pytest_configure() below: one
# clear failure at session start, naming every location searched.
#
# The order in _script_candidates() is load-bearing:
#   1. $RALPHD_TEST_<SCRIPT> -- an explicit operator override outranks any
#      guess (the same escape hatch PYTHON= gives scripts/host_like_pytest.sh)
#      and, when set, is *authoritative*: a typo must fail loudly naming
#      itself rather than silently fall through to the copy the operator was
#      trying to bypass.
#   2. beside the interpreter -- this must beat $PATH, not the other way
#      round: inside a venv the venv's own script is the build under test,
#      while a stale ~/.local/bin copy can easily sit earlier on $PATH. A
#      bare shutil.which() would quietly test the wrong build, so it is only
#      ever consulted as step 3.
#   3. on $PATH -- the `--user` layout, where the script exists nowhere near
#      the interpreter and $PATH is the only thing that knows about it.
SCRIPTS = ("ralphctl", "ralphd-engine")


def _override_var(name: str) -> str:
    """The override environment variable for a console script, *derived* from
    the script name (ralphctl -> RALPHD_TEST_RALPHCTL) so the two can never
    drift apart as scripts are added."""
    return "RALPHD_TEST_" + name.upper().replace("-", "_")


def _script_candidates(name: str, interpreter_dir: Path,
                       environ) -> list[tuple[str, Path | None]]:
    """Where `name` is looked for, in order, as (description, path) pairs.

    Single source of truth for both the search and the error message, so a
    candidate cannot be searched without also being reported (or reported
    without being searched). `path` is None when that source says nothing --
    e.g. `ralphctl` is not on $PATH at all.
    """
    var = _override_var(name)
    override = environ.get(var)
    if override:
        return [(f"${var}", Path(override))]  # authoritative -- see above
    search_path = environ.get("PATH")
    on_path = shutil.which(name, path=search_path) if search_path else None
    return [
        ("beside the interpreter", interpreter_dir / name),
        ("on $PATH", Path(on_path) if on_path else None),
    ]


def _resolve_script(name: str, interpreter_dir: Path, environ) -> Path | None:
    """First candidate that actually exists, or None if none of them do."""
    for _description, candidate in _script_candidates(name, interpreter_dir, environ):
        if candidate is not None and candidate.exists():
            return candidate
    return None


def _resolve_ralphctl(interpreter_dir: Path, environ) -> Path | None:
    return _resolve_script("ralphctl", interpreter_dir, environ)


def _resolve_engine(interpreter_dir: Path, environ) -> Path | None:
    return _resolve_script("ralphd-engine", interpreter_dir, environ)


def _startup_error(interpreter_dir: Path, environ) -> str | None:
    """None when every script in SCRIPTS resolves; otherwise the whole
    complaint as one string, naming each location searched for each missing
    script plus the override that would fix it."""
    problems = []
    for name in SCRIPTS:
        if _resolve_script(name, interpreter_dir, environ) is not None:
            continue
        var = _override_var(name)
        lines = [f"cannot find the `{name}` console script this suite shells out to."
                 " Searched, in order:"]
        for description, candidate in _script_candidates(name, interpreter_dir, environ):
            lines.append(f"  - {description}: {candidate if candidate else '(nothing)'}")
        lines.append(f"Install this repo (`pip install -e .`) into the interpreter"
                     f" running pytest ({sys.executable}), or set"
                     f" {var}=/abs/path/to/{name} to point the suite at a"
                     f" specific build. See #65.")
        problems.append("\n".join(lines))
    return "\n\n".join(problems) if problems else None


_INTERPRETER_DIR = Path(sys.executable).parent

# Deliberately still a plain `Path`, never None: ~25 modules do
# `from tests.conftest import RALPHCTL` and `str(RALPHCTL)` straight into an
# argv, and tests/test_tests_conftest_resolution.py asserts on its value, so
# the unresolved case must not change this name's type. The fallback below is
# only ever reached when pytest_configure() is about to abort the session
# anyway, where it serves purely as the "beside the interpreter" label.
RALPHCTL = _resolve_ralphctl(_INTERPRETER_DIR, os.environ) or _INTERPRETER_DIR / "ralphctl"


@contextlib.contextmanager
def sigint_default_for_children():
    """Spawn children with SIGINT at SIG_DFL, whatever this process inherited.

    Wrap the `Popen` of any child a test intends to interrupt with SIGINT.

    An **ignored** SIGINT is inherited across `fork`+`exec` -- unlike a caught
    one, which resets to the default -- and `subprocess`'s `restore_signals`
    only restores SIGPIPE/SIGXFZ/SIGXFSZ, never SIGINT. So a `ralphctl` spawned
    from a process whose SIGINT is `SIG_IGN` cannot react to `send_signal` at
    all: the kernel discards the signal, no handler runs, and the CLI sits in
    whatever blocking read it was in until something else kills it.

    That is not hypothetical. Measured on `int21h-ws`, 14 Sep 2026, on every one
    of the six self-hosted runner processes:

        SigIgn=0000000000001007   <- SIGHUP | SIGINT | SIGQUIT | SIGPIPE

    so every job step, and every process below it, inherits an ignored SIGINT.
    Without this guard such a test asserts something about the RUNNER's signal
    disposition rather than about `ralphctl`, and fails with the CLI parked in
    `socket.readinto` under `_stream_logs` -- the exact stack a faulthandler
    dump caught at `f95b31d` on `int21h-ws-5`. Reproduced 100% by running the
    test from a parent with `signal.signal(SIGINT, SIG_IGN)`, and fixed by this.

    Set in this process rather than via `preexec_fn`: the disposition that
    matters is the one held at `fork`, and `preexec_fn` is documented as unsafe
    in a process with threads (pytest-xdist and pytest-timeout's thread method
    both bring them). Restored immediately afterwards.

    Respecting an inherited `SIG_IGN` is correct POSIX behaviour for the CLI and
    is deliberately NOT changed in the product: a user whose shell ignores
    SIGINT should see Ctrl+C do nothing. This only lets a test state the
    precondition it always meant.
    """
    try:
        previous = signal.signal(signal.SIGINT, signal.SIG_DFL)
    except ValueError:  # not the main thread -- nothing to set, nothing to fix
        yield
        return
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)
RALPHD_ENGINE = _resolve_engine(_INTERPRETER_DIR, os.environ) or _INTERPRETER_DIR / "ralphd-engine"


def call_ralphctl_in_process(argv: list[str], *, env: dict | None,
                              capsys, cwd: Path | None = None,
                              ) -> subprocess.CompletedProcess:
    """Drive `ralphctl` through `cli.main.main()` in this same process (task
    036/037, requirement F.1/F.2) instead of spawning the real console
    script -- for every black-box CLI test whose subject is the CLI's own
    argument parsing / rendering, never the process boundary itself.

    Swaps `sys.argv` and the *whole* of `os.environ` for the one call (most
    callers built `env` as a full replacement dict the way `subprocess.run`
    wanted it, never a delta), restores both in a `finally`, and returns a
    real `subprocess.CompletedProcess` so every existing
    `res.returncode`/`res.stdout`/`res.stderr` assertion keeps reading it
    exactly as it read the spawned process's. `main()` never returns a code
    on success (`sys.exit` is only called for a nonzero/explicit exit); a
    bare return -- or any exception other than `SystemExit` -- is exit 0/an
    uncaught error respectively, matched to the same shape a real process
    exit would have taken.
    """
    from ralphd.cli import main as cli_main

    # `DOCKER`/`IMAGE_ENV` are read from `os.environ` ONCE, at module import
    # time (main.py's two module-level `RALPHD_DOCKER`/`RALPHD_IMAGE` reads) --
    # never per-call. A real subprocess re-imports the module fresh every
    # time, so this never mattered there; in-process it means an `env=`
    # override is silently ignored and the REAL `docker` binary runs instead
    # of a test's recording stub (caught the hard way: task 036 first spawned
    # five real sibling containers on the host daemon before this patch was
    # added -- cleaned up by exact container id, never by label/pattern).
    # Patched here, not just `os.environ`, and restored in the same `finally`.
    old_argv = sys.argv
    old_environ = dict(os.environ)
    old_docker = cli_main.DOCKER
    old_image_env = cli_main.IMAGE_ENV
    old_cwd = Path.cwd() if cwd is not None else None
    try:
        if env is not None:
            os.environ.clear()
            os.environ.update(env)
        cli_main.DOCKER = os.environ.get("RALPHD_DOCKER", "docker")
        cli_main.IMAGE_ENV = os.environ.get("RALPHD_IMAGE") or None
        sys.argv = ["ralphctl", *argv]
        if cwd is not None:
            os.chdir(cwd)
        code = 0
        try:
            cli_main.main()
        except SystemExit as exc:
            if exc.code is None:
                code = 0
            elif isinstance(exc.code, int):
                code = exc.code
            else:
                code = 1
        out = capsys.readouterr()
        return subprocess.CompletedProcess(list(sys.argv), code, out.out, out.err)
    finally:
        sys.argv = old_argv
        os.environ.clear()
        os.environ.update(old_environ)
        cli_main.DOCKER = old_docker
        cli_main.IMAGE_ENV = old_image_env
        if old_cwd is not None:
            os.chdir(old_cwd)


def pytest_configure(config):
    """Turn a missing console script into one immediate, self-explaining
    session error (#65) instead of ~45 modules' worth of subprocess
    FileNotFoundErrors that only surface hours later as fixture timeouts.

    Deliberately NOT accompanied by a warning about the interpreter-adjacent
    guess being wrong. An earlier revision emitted a PytestConfigWarning
    whenever `ralphctl` resolved away from the interpreter's own bin/, because
    ~19 modules still computed `Path(sys.executable).parent / "ralphctl"` for
    themselves and no conftest can reach a constant another module evaluates
    at its own import time. Those modules now all import RALPHCTL from here,
    so the condition it fired on -- a `pip install --user -e .` layout -- is
    simply a supported layout, and a warning on every session of a supported
    layout is noise that trains operators to ignore warnings."""
    problem = _startup_error(_INTERPRETER_DIR, os.environ)
    if problem:
        raise pytest.UsageError(problem)
    # Task 048 (B.5 follow-on): moves an individual node (never a whole
    # module -- `real_backoff` already marks those three modules, and this
    # is deliberately narrower) out of `fast`/`smoke` into the nightly lane,
    # for a node that is inherently slow rather than merely unoptimised.
    # `pytest_collection_modifyitems` below honours it exactly like
    # `docker`/`browser`.
    config.addinivalue_line(
        "markers",
        "nightly: this individual node belongs in the nightly lane, not "
        "fast/smoke -- applied directly to a node (task 048), never "
        "derived, unlike docker/browser/dev-layout",
    )
    register_timer_guard(config)


# --- the smoke and fast tiers (task 004, requirement G.8) ------------------
# docs/test-suite-audit.md § 5(d) "Tiers" names three lanes by CONTENTS, not
# by module list:
#
#   smoke   in-process engine flows (LoopSupervisor + scripted attempts,
#           backoffs stubbed), CLI in-process, hub in-process, docs checks
#   fast    smoke + the stub-pi flows + process-boundary CLI tests
#   nightly the docker tier, the browser tier, the two dev-layout modes
#
# So membership is DERIVED here, exactly as `scripts/final_sha_guards.sh`
# derives its guard subset -- never enumerated. A hand-typed module list is
# the v0.13 failure mode this repo already paid for once (see that script's
# header): the list omits a module, the omission is invisible, and a new
# module added tomorrow silently belongs to no tier. With a derivation, a
# module written after this comment lands in the right tier the first time
# it is collected.
#
# The rules, in order:
#   - an item carrying `docker` or `browser` is nightly: neither `smoke` nor
#     `fast` (the two markers this suite already had, unchanged);
#   - everything else is `fast`;
#   - a `fast` item is ALSO `smoke` unless its module spawns a real engine
#     or a real `ralphctl`/console-script process, i.e. unless its own
#     source names one of the process-boundary helpers below (the `live`
#     fixture is named by its CALL, `live(`, because a fixture arrives as a
#     bare parameter name that a docstring could also mention). Those spawns
#     are the whole difference between the two tiers in the audit's table
#     ("smoke + the stub-pi flows + process-boundary CLI tests"), and they
#     are what the 981 s serial fast tier spends ~75 % of its wall clock on
#     (audit § 2). A nested `pytest --collect-only` is deliberately NOT in
#     this list: it spawns no engine, so it stays in `smoke`.
_PROCESS_BOUNDARY_RE = re.compile(
    r"""
      \bLiveRun\b          # the shared real-engine harness (task 021 folded EngineProc in)
    | \bEngineProc\b       # its pre-task-021 spelling, so an old module still sorts right
    | \bengine_factory\b   # the registry-less LiveRun factory fixture
    | \blive\(            # the registry LiveRun factory fixture, called
    | \bRALPHCTL\b         # a real `ralphctl` subprocess
    | \bRALPHD_ENGINE\b    # a real `ralphd-engine` subprocess
    | host_like_           # the bash `scripts/host_like_*.sh` runs
    """,
    re.VERBOSE,
)

# The nightly-lane per-node bound, in seconds (#203 follow-up).
#
# `pyproject.toml` sets a GLOBAL `timeout = 120`, sized for the fast tier whose
# slowest real node measured 11.19 s. That bound is wrong for this lane by an
# order of magnitude and it broke it: `heavy`'s docker tier builds real images
# and its browser tier drives a real Chrome, so a 120 s node bound fired inside
# `_build_image`'s `for raw in proc.stdout` and failed every `heavy` run from
# operator commit `e3e5723` (18:59) onward -- the lane's last green was
# `828c8d5`, immediately before it.
#
# 20 minutes (the operator's number) is deliberately still a BOUND rather than
# no bound: #203 exists because a parked test used to eat a whole iteration, and
# that must stay impossible in every lane. The lane's own `timeout-minutes`
# (120 docker / 60 browser) remains the outer limit.
_NIGHTLY_LANE_TIMEOUT_S = 1200


def _apply_nightly_lane_timeout(item) -> None:
    """Give a nightly-lane node the lane's bound instead of the fast tier's.

    An explicit `@pytest.mark.timeout(N)` on the node or its module always
    wins: a test that has already stated its own bound has said something more
    specific than this default, in either direction.
    """
    item.stash[_LANE_BOUND_KEY] = _NIGHTLY_LANE_TIMEOUT_S
    if item.get_closest_marker("timeout") is None:
        item.add_marker(pytest.mark.timeout(_NIGHTLY_LANE_TIMEOUT_S))


# The unscaled per-test bound of the lane a node is in, for `_timeout_widening_problem`: set only
# for a node `_apply_nightly_lane_timeout` puts in the nightly lane (its bound predates the layer
# move); every other node's lane bound is pyproject's global `timeout`.
_LANE_BOUND_KEY = pytest.StashKey[float]()


@functools.lru_cache(maxsize=None)
def _module_is_in_process(path: str) -> bool:
    """True when this test module never spawns a real engine/CLI process, so
    its tests belong to the `smoke` tier as well as to `fast`."""
    try:
        source = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return _PROCESS_BOUNDARY_RE.search(source) is None


def _tier_of(item) -> str:
    """The tier a collected item reports under: `smoke`, `fast`, `docker` or
    `browser` (the CI jobs' own names). A node in the nightly lane that is
    neither docker nor browser (a `nightly` marker, a nightly module) reports
    as `nightly`."""
    keywords = item.keywords
    if "docker" in keywords:
        return "docker"
    if "browser" in keywords:
        return "browser"
    if item.get_closest_marker("smoke") is not None:
        return "smoke"
    if item.get_closest_marker("fast") is not None:
        return "fast"
    return "nightly"


def _label_for_allure(item) -> None:
    """Label the item's Allure result: its tier is the parent suite and its
    test module is the suite (docs/testing.md, "Allure results").

    allure-pytest reads `allure_label` markers into the result's labels and
    only fills the default suites in for a label that is not already present,
    so these two win. The markers are added only while the plugin is loaded,
    which keeps a run without `allure-pytest` free of unknown-marker noise.
    """
    if not item.config.pluginmanager.hasplugin("allure_pytest"):
        return
    module = os.path.splitext(os.path.basename(str(getattr(item, "fspath", "") or "")))[0]
    item.add_marker(pytest.mark.allure_label(_tier_of(item), label_type="parentSuite"))
    if module:
        item.add_marker(pytest.mark.allure_label(module, label_type="suite"))


_TIER_MARKS = ("smoke", "fast")


def _push_tier_marks_down_to_items(items) -> None:
    """Move every `smoke`/`fast` marker a module, class or package carries
    onto the items under it, so the shim can drop one item's source tier
    marker without touching its siblings (a parent node's markers are shared
    by every item below it, and `-m` reads them through `iter_markers`)."""
    parents = {}
    inherited = []
    for item in items:
        marks = []
        for node in item.listchain()[:-1]:
            if any(m.name in _TIER_MARKS for m in node.own_markers):
                parents[id(node)] = node
                marks.extend(m for m in node.own_markers if m.name in _TIER_MARKS)
        inherited.append(marks)
    for node in parents.values():
        node.own_markers[:] = [m for m in node.own_markers if m.name not in _TIER_MARKS]
    for item, marks in zip(items, inherited, strict=True):
        item.own_markers.extend(marks)


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config, items):
    """Stamp every collected item with its tier (`smoke`/`fast`), before the
    mark plugin's own `-m` deselection runs (hence `tryfirst`).

    An item carrying `nightly` directly (task 048, B.5 follow-on) opts out
    of `fast`/`smoke` the same way `docker`/`browser` do -- for a handful
    of individual nodes, not a whole module, that are inherently slow (a
    real backoff/outage schedule under test, or a real nested-pytest-
    subset black-box run) rather than merely unoptimised: moving just the
    node, not its whole module, keeps every genuinely fast sibling test in
    the same file inside the fast tier.

    A node the pre-move reference lists name is the exception to both: its
    `smoke`/`fast` membership is read from the lists (through the rename map)
    before any lane marker is looked at, so for it a `nightly`, `docker` or
    `browser` marker added later changes nothing about its tier, and a
    `smoke`/`fast` marker its source sets is dropped (only the lists grant
    one). The shim guard names a reference node that gains a
    `docker`/`browser` marker. A pre-move node in none of the four lists (the
    nightly-only list, `reference-nightly.txt`) is known to the shim too: it gets
    no tier, whatever its module became.
    """
    membership = _tier_layers.tier_membership(str(config.rootpath))
    _push_tier_marks_down_to_items(items)
    for item in items:
        layer = _tier_layers.layer_of(item.nodeid)
        if layer is not None:
            item.add_marker(getattr(pytest.mark, layer))
        keywords = item.keywords
        path = str(getattr(item, "fspath", "") or "")
        in_nightly_lane = (
            "docker" in keywords or "browser" in keywords or "nightly" in keywords
        )
        if membership.knows(item.nodeid):
            # The shim: a node that existed before the move keeps the tier the
            # checked-in reference lists gave it, whatever its module became and
            # whatever lane marker (`nightly`, `docker`, `browser`) its source
            # carries now. The lists are consulted before the lane exclusion, so
            # a source edit cannot move a reference node out of `smoke`/`fast`.
            # A `smoke`/`fast` marker its source sets (decorator, `pytestmark`,
            # parametrize `marks=`) is dropped first, so a source edit cannot
            # move it into a tier either: the lists are the only source.
            item.own_markers[:] = [m for m in item.own_markers if m.name not in _TIER_MARKS]
            tiered = False
            for tier in ("fast", "smoke"):
                if membership.has(tier, item.nodeid):
                    item.add_marker(getattr(pytest.mark, tier))
                    tiered = True
            if in_nightly_lane and not tiered:
                _apply_nightly_lane_timeout(item)
            continue
        if in_nightly_lane:
            _apply_nightly_lane_timeout(item)
            continue
        item.add_marker(pytest.mark.fast)
        if _module_is_in_process(path):
            item.add_marker(pytest.mark.smoke)
    for item in items:
        _label_for_allure(item)
        _scale_test_timeout(config, item)


def _scale_test_timeout(config, item) -> None:
    """Every test's pytest-timeout bound (its own marker, the nightly lane's, else `--timeout`) at the
    agent class's wait scale: on a slow agent a test takes longer for the same work, as every wait in it
    does. Nothing changes at scale 1; a bound of 0 (none) stays none."""
    if _event_wait.wait_scale() == 1.0:
        return
    marker = item.get_closest_marker("timeout")
    if marker is not None:
        bound = marker.args[0] if marker.args else marker.kwargs.get("timeout")
        kwargs = {k: v for k, v in marker.kwargs.items() if k != "timeout"}
        args = marker.args[1:]
    else:
        bound, args, kwargs = config.getoption("timeout", None), (), {}
    if bound:
        item.add_marker(pytest.mark.timeout(_event_wait.scaled(float(bound)), *args, **kwargs), append=False)


class InProcessHub:
    """The hub's own HTTP server, served on a daemon thread in THIS process
    (task 003, requirement F) instead of a spawned `ralphctl ui` subprocess.

    `ralphd.cli.ui_server.make_server` is the exact object `ralphctl ui`
    builds and serves, so every request still travels over real HTTP to the
    real handler over a real registry directory -- what disappears is only
    the process boundary, which for a test whose subject is a payload the
    hub renders (`approachDisplay`, a 404 for a route that must not exist)
    is not part of the subject at all. A test whose subject IS the boundary
    (the CLI's own startup, a signal, a pty) keeps `test_cli_ui.UiServer`.

    The API is `UiServer`'s -- `base`, `port`, `get`, `post`, `delete`,
    `wait_ready`, `stop` -- so a converted call site reads unchanged.
    """

    def __init__(self, registry: Path):
        from ralphd.cli import ui_server

        self.registry = Path(registry)
        self.registry.mkdir(parents=True, exist_ok=True)
        # Port 0: the kernel assigns the port at bind, and the bound port is
        # read back from the server's own socket -- nothing is probed for.
        self._server = ui_server.make_server(self.registry, "127.0.0.1", 0)
        self.port = self._server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        name="in-process-hub", daemon=True)
        self._thread.start()

    def wait_ready(self, timeout=15):
        """Already listening: the socket is bound before `serve_forever`
        starts, so a connection made now queues rather than being refused.
        Kept for API parity with `UiServer.wait_ready`."""
        return None

    def get(self, path: str) -> tuple[int, dict]:
        try:
            with urllib.request.urlopen(f"{self.base}{path}", timeout=_event_wait.scaled(5)) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def post(self, path: str, body: dict) -> tuple[int, dict]:
        data = json.dumps(body).encode()
        req = urllib.request.Request(f"{self.base}{path}", method="POST",
                                     data=data)
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=_event_wait.scaled(5)) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def delete(self, path: str) -> tuple[int, dict]:
        req = urllib.request.Request(f"{self.base}{path}", method="DELETE")
        try:
            with urllib.request.urlopen(req, timeout=_event_wait.scaled(30)) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def stop(self):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=10)


STUB_PI_MISSING = "stub pi entrypoint (tests/stub-pi/pi) is absent or not executable"


@pytest.fixture
def require_stub_pi():
    """The precondition the stub-`pi` flow modules carry: the stub `pi`
    entrypoint is a plain repo file, not a resolved console script, so a tree
    where it is missing or not executable SKIPS the module's tests rather than
    erroring out of a fixture 15 s later. `tests/flows/conftest.py` applied it
    by directory while the flows lived there; a flow module that moved into a
    layer directory asks for it with `pytestmark`."""
    entry = STUB_PI / "pi"
    if not entry.exists() or not os.access(entry, os.X_OK):
        pytest.skip(STUB_PI_MISSING)


@pytest.fixture
def hub_in_process():
    """Factory fixture: `hub_in_process(registry)` -> a live `InProcessHub`,
    shut down at teardown. Drop-in for `tests/test_cli_ui.py`'s `ui` fixture
    for the hub tests whose subject is a payload, not the process boundary.

    `env=` overrides are applied to this process's own `os.environ` for the
    server's lifetime and restored at teardown (a subprocess got them in its
    child env; in-process there is only one environment).
    """
    servers: list[InProcessHub] = []
    saved: dict | None = None

    def make(registry, env: dict | None = None) -> InProcessHub:
        nonlocal saved
        if env:
            if saved is None:
                saved = dict(os.environ)
            os.environ.update(env)
        server = InProcessHub(registry)
        servers.append(server)
        return server

    yield make
    for server in servers:
        server.stop()
    if saved is not None:
        os.environ.clear()
        os.environ.update(saved)


# --- default HOME isolation for spawned engines (#83) ---------------------
# `place_skills()` (engine/skills.py) and `check_hat_routes()` (llm.py) both
# read/rebuild state under `$HOME` unconditionally when no `home=` override
# reaches them, and a child engine's env used to default to the ambient
# `$HOME` of whatever process is running pytest -- so a test that forgot to
# pass a HOME override in `stub_env` could clobber a human's real
# `~/.pi/agent/skills/` (tests/test_skills_placement_ambient_home_loss.py).
#
# The fix is symmetric with the run/config/workspace dirs already built here:
# a per-instance directory inside the test's own tmp tree, used unless the
# caller opts in to the real ambient HOME. There is exactly ONE opt-in
# spelling, `AMBIENT_HOME`, passed as `stub_env={"HOME": AMBIENT_HOME}` --
# never a second one (e.g. copying `os.environ["HOME"]` by hand), so every
# call site that genuinely needs the operator's own HOME is greppable by
# that one name and nothing else silently reproduces the old default.
AMBIENT_HOME = "<<ralphd-tests: inherit the real ambient $HOME (opt-in)>>"


def _resolved_home_env(default_home: Path, stub_env: dict | None) -> dict:
    """`stub_env` with `HOME` resolved for a spawned engine/ralphctl child.

    - `stub_env["HOME"] == AMBIENT_HOME` (the one opt-in): swapped for the
      real, ambient `$HOME` of the process running pytest.
    - `stub_env` already names an explicit `HOME` (any other value, e.g. the
      ~19 modules that isolate their own fixture home for creds/skills/
      prompts/llm coverage): left exactly as given.
    - neither: `default_home` is created (parents ok, idempotent) and used --
      the new default, isolating this instance from the ambient `$HOME`
      without the caller having to ask.
    """
    stub_env = dict(stub_env or {})
    if stub_env.get("HOME") == AMBIENT_HOME:
        stub_env["HOME"] = os.environ["HOME"]
    elif "HOME" not in stub_env:
        default_home.mkdir(parents=True, exist_ok=True)
        stub_env["HOME"] = str(default_home)
    return stub_env


# --- keep the operator's real notifier URL out of the suite (steer 002, ---
# --- task 040) ---------------------------------------------------------
# This container exports `RALPHD_NOTIFIER_URL` (the operator's own
# notifier endpoint) into every process it starts, including whatever
# spawns pytest. `LiveRun`/`ralphctl` below (and `EngineProc` in
# tests/test_e2e.py, which mirrored the same construction until task 021
# folded it into `LiveRun`) used to build a
# spawned child's env as `{**os.environ, ...}`, so the ambient notifier URL
# rode along into every test engine/ralphctl child unless a test happened
# to override it. `JobConfig.load()` reads the same variable straight out
# of `os.environ` (config.py), so any IN-PROCESS call (no subprocess at
# all) saw it too. Task 012's last-approach stagnation pause escalates
# through `self.notifier` whenever `cfg.notifier_url` is set -- so a test
# engine that reached that pause POSTed the escalation text to the
# operator's real Telegram.
#
# `NOTIFIER_ENV_VAR` is the one name both halves of the fix key off of:
# `_without_notifier_env()` drops it from a spawned child's env dict
# unless the caller's own `stub_env` names it explicitly (stub_env is
# always merged in AFTER this, so an explicit stub_env entry still wins);
# the hermetic fixture below drops it, with every other `RALPHD_*` name,
# from the pytest PROCESS's own `os.environ`.
NOTIFIER_ENV_VAR = "RALPHD_NOTIFIER_URL"


def _without_notifier_env(env: dict) -> dict:
    """`env` (typically `os.environ`) with `RALPHD_NOTIFIER_URL` dropped.

    Callers merge a `stub_env` dict AFTER this, last, in every call site
    that has one -- so a test that deliberately wants a spawned child to
    see the notifier URL still gets it, by naming
    `RALPHD_NOTIFIER_URL` in its own `stub_env` explicitly; this function
    never has to know about that case itself.
    """
    return {k: v for k, v in env.items() if k != NOTIFIER_ENV_VAR}


# --- the container's own root-owned task record (task 013) --------------
# A ralphd JOB container -- which is what this suite runs inside whenever it
# is exercised by a ralphd run of its own -- has
# `privsep.DEFAULT_TASK_RECORD_DIR` (`/var/lib/ralphd/record`) already
# materialised as a root-owned 0700 bind mount, because the engine running
# that job put it there for its OWN authoritative task record
# (`privsep.protect_run_secrets_dir`'s sibling, see that module's header).
# `privsep.task_record_dir()` answers "is it a directory?" -- which is true
# through the root-owned 0755 parent -- so every in-process
# `RunDir.write_tasks()`/`read_tasks()` in this suite resolves the record to
# THAT directory and dies on it at the agent uid:
#
#   PermissionError: [Errno 13] Permission denied:
#   '/var/lib/ralphd/record/.tasks-last-good.json'
#
# Measured inside such a container before the redirect existed: 13 of 22
# nodes in tests/test_verify.py, 3 of 15 in
# tests/test_operator_rule_channel.py, and (through a spawned engine that
# dies the same way before it binds a port, reported as the usual
# `TimeoutError: engine API never came up`) most live-engine modules. None of
# that is a defect in the code under test: it is the ambient container's
# directory leaking into the suite, the same class of leak as the ambient
# `$HOME` and the ambient `RALPHD_NOTIFIER_URL` above, and it was previously
# papered over by asking every invocation to export
# `RALPHD_TASK_RECORD_DIR=/tmp/no-such-dir` by hand -- which
# `scripts/host_like_pytest.sh` deliberately cannot do, since it scrubs every
# ambient `RALPHD_*` name to reproduce a developer host.
#
# The hermetic fixture below points the override at a path that does NOT
# exist, which is exactly what a developer host has: `task_record_dir()`
# returns None there and the record falls back to `legacy_protected_tasks_dir()`
# inside the run dir -- privsep.py's own documented degrade ("the test suite's
# own unprivileged engine"). `monkeypatch.setenv` reaches spawned children too
# -- `_child_base_env()` below copies `os.environ` -- so the live-engine harness
# inherits it without a second mechanism. `ambient_task_record_dir_unusable`
# stays as the pure predicate for the leaking-container shape, pinned by
# tests/unit/test_ambient_task_record_dir.py.
#
# The key store (`petitions.key_store_dir()`, `/var/lib/ralphd/run-secrets`,
# root-owned 0700 in the same container) needs no counterpart: it resolves
# to the default ONLY under `privsep.separated()`, i.e. a real uid boundary,
# and this suite's processes run at the agent uid with no boundary at all,
# so an unreadable ambient store is never consulted. Forcing an override
# there would instead CREATE a store where a developer host has none,
# changing the documented memory-only-key degrade.
def ambient_task_record_dir_unusable(default: Path) -> bool:
    """True when `default` is the leaking-container shape described above:
    an existing directory this process cannot actually read, write or
    traverse. False when it does not exist (a developer host / CI runner --
    nothing to isolate) and false when it is usable (a legitimately mounted,
    agent-usable record dir).

    Pure over its argument so it can be pinned by a test without a
    root-owned directory to hand (tests/test_ambient_task_record_dir.py).
    """
    try:
        if not Path(default).is_dir():
            return False
    except OSError:  # pragma: no cover - unreadable ancestor
        return True
    return not os.access(default, os.R_OK | os.W_OK | os.X_OK)


# --- the hermetic environment (PRD C): ONE autouse fixture owns it ---------
# Every test gets its own `$HOME`, no `RALPHD_*` variable (the notifier URL
# included) and no registry, config or task-record directory but its own, all
# under one per-test directory below pytest's base temp. It replaces three
# fixtures that each did a part of this and are gone: the in-process HOME
# isolation (#83 and #67), the notifier scrub (steer 002, with its
# `config.CONFIG_DIR` and `loop.CONFIG_DIR` redirects) and the root-owned
# task-record redirect (task 013). Why each part is needed:
#
# * `$HOME`: `engine/main.py`'s `amain()` calls `place_skills(..., home=ambient_home())`
#   and its clear-then-fill wiped a human's real `~/.pi/agent/skills/` when a
#   test ran it with no HOME override (#83). `PYTHONUSERBASE` is pinned to the
#   value derived from the real HOME at import (`_USER_BASE`), so a
#   `pip install --user -e .` layout keeps importing ralphd (#67).
# * `RALPHD_*`: the container the suite runs in exports its own run, config and
#   workspace directories and the operator's notifier URL. `JobConfig.load()`
#   reads that URL out of `os.environ`, and the last-approach stagnation pause
#   escalates through it, so a test engine used to POST to the operator's real
#   endpoint. `CONFIG_DIR` (engine config and loop) is also redirected, because
#   a no-argument `JobConfig.load()` read the container's own `/config/job.yaml`
#   and the worker-step amendment applier read its `:ro` `/config/amendments`.
# * the record directory: a job container has `/var/lib/ralphd/record` mounted
#   root-owned 0700, which `privsep.task_record_dir()` finds through a 0755
#   parent and then dies on at the agent uid. The override names a path that
#   does not exist, which is what a developer host has, so the record falls
#   back to `legacy_protected_tasks_dir()` inside the run dir.
#
# The registry is `~/.ralphd` (`cli.main.registry()`), so it lands in the temp
# home with no variable of its own: a test that names a different HOME for a
# spawned child gets that child's own registry, as it always did.
#
# The one opt-out is the `ambient` marker, and only an e2e test may carry it:
# below tests/e2e/ the marker is ignored here and the guard in
# tests/component/docs/test_hermetic_environment.py fails the module naming it.
# The guard also asks a real collection which items carry the marker, and as a
# backstop for a marker applied only at run time, a test below e2e that carries the
# marker when its run ends fails in its teardown report (`pytest_runtest_makereport`
# below), skipped or not.
# An e2e test that reads the lane's own variables (`RALPHD_RUN_ID`,
# `RALPHD_HOST_WORKSPACE`, the L2 placement) or the real HOME says so with it.
#
# The fixture holds its own `MonkeyPatch` instance, not the shared `monkeypatch`
# fixture: a test body that calls `monkeypatch.undo()` mid-test
# (tests/component/judges/test_confirmed_petition_survives_archive_and_episode.py
# does) would otherwise hand the ambient values back in the middle of the test.
# A test that sets one of these names itself afterwards still wins, because the
# fixture only ever runs before the body does.
# What the process had before any fixture touched it, for the nodes that prove
# the fixture hides it. Taken at import, so it is the environment pytest started with.
AMBIENT_ENVIRON = dict(os.environ)


@dataclass(frozen=True)
class HermeticEnv:
    """The per-test locations the hermetic fixture points the suite at."""
    root: Path
    home: Path
    registry: Path
    config: Path
    record: Path


@pytest.fixture(autouse=True)
def hermetic_environment(request, tmp_path_factory):
    if (request.node.get_closest_marker("ambient") is not None
            and _tier_layers.layer_of(request.node.nodeid) == "e2e"):
        yield None
        return
    from ralphd.engine import config as config_mod
    from ralphd.engine import loop as loop_mod
    from ralphd.engine import privsep

    root = tmp_path_factory.mktemp("hermetic")
    env = HermeticEnv(root=root, home=root / "home", registry=root / "home" / ".ralphd",
                      config=root / "config", record=root / "record-not-mounted")
    env.home.mkdir()
    env.config.mkdir()
    # Deliberately NOT created: "there is no mount" is the state being reproduced.
    mp = pytest.MonkeyPatch()
    try:
        for name in [n for n in os.environ if n.startswith("RALPHD_")]:
            mp.delenv(name)
        mp.setenv("HOME", str(env.home))
        mp.setenv("PYTHONUSERBASE", _USER_BASE)
        mp.setenv("RALPHD_CONFIG_DIR", str(env.config))
        mp.setenv(privsep.TASK_RECORD_DIR_ENV, str(env.record))
        mp.setattr(config_mod, "CONFIG_DIR", env.config)
        mp.setattr(loop_mod, "CONFIG_DIR", env.config)
        yield env
    finally:
        mp.undo()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    """The backstop to the ambient marker guard: whatever spelling applied the marker (at
    collection, from a fixture or from the body), pytest reports it on the item, and below e2e
    the teardown report fails, naming the module. A report hook rather than the fixture's own
    teardown, because a test skipped before its fixtures run (`skipif`, a platform skip) never
    reaches that teardown, but its teardown report is always made."""
    report = yield
    if report.failed:
        item.stash[_REPORT_FAILED_KEY] = True
    elif call.when in ("setup", "call", "teardown"):
        problem = (item.stash.get(_CALL_PROBLEM_KEY, None) if call.when == "call"
                   else _timeout_widening_problem(item, call.when))
        if problem:
            report.outcome = "failed"
            report.longrepr = problem
            item.stash[_REPORT_FAILED_KEY] = True  # one report per item: teardown does not repeat it
    if call.when == "teardown" and not report.failed:
        problem = _tier_layers.ambient_marker_runtime_problem(
            item.nodeid, item.get_closest_marker("ambient") is not None)
        if problem:
            report.outcome = "failed"
            report.longrepr = problem
    return report


# The timers pytest-timeout ACTUALLY armed for an item, as `_TimerGuard` sees them: one `_ArmedTimer` per
# arming, in order. The plugin resolves the item's settings when it arms (at the start of the protocol,
# covering setup, body and teardown; or, with `func_only`, only around the body), so a marker a fixture
# or the body changes afterwards neither widens nor narrows what is enforced. Whether a timer still runs
# is read from the timer itself, never from bookkeeping: the plugin's `cancel_timeout` cancels only the
# timer it armed last, a second signal timer replaces the first (one SIGALRM slot per process), and a
# thread timer is its own `threading.Timer`. A phase is bounded only by a timer that already ran when
# the phase began and still runs at its end (`_PHASE_START_KEY`), so a timer cancelled or displaced
# before the phase and re-armed inside it bounds nothing of the stretch in between.
_ARMED_KEY = pytest.StashKey[list]()
_PHASE_START_KEY = pytest.StashKey[dict]()
_REPORT_FAILED_KEY = pytest.StashKey[bool]()
_CALL_PROBLEM_KEY = pytest.StashKey[str]()  # the body's judgment, made at its end and reported on its report
# The wait scale CI started this session with, read once at configure (`register_timer_guard`): what a
# test or fixture later puts in its environment (or in `event_wait`) is not an authorization.
_AUTHORIZED_SCALE_KEY = pytest.StashKey[float]()
# Bound at import, so a test that monkeypatches one of them cannot blind the probe.
_TIMER_CLASS, _ENUMERATE_THREADS = threading.Timer, threading.enumerate
_GETSIGNAL, _GETITIMER, _MONOTONIC = signal.getsignal, signal.getitimer, time.monotonic
# Clock rounding between the arming and the guard's own reading of it; a re-arm wider than this is judged.
_DEADLINE_SLACK_S = 0.01

# What happens to the process interval timer AS IT HAPPENS, not only at a phase's ends. Reading the timers at
# the phase boundaries misses a timer that was cancelled or pushed out inside the phase and put back before it
# ended, so the entry points that can change the one SIGALRM slot (`setitimer`, `alarm`, `signal`, both as
# `signal.<name>` and as the `_signal.<name>` they wrap) are observed: a call that does not come from
# pytest-timeout's own hooks is recorded on the phase it happens in (`_EVENTS_KEY`, per phase), and the phase is
# judged on that record as well as on the timers that run at its ends. What is recorded is what the kernel
# enforces right after the call -- the interval timer's remaining time, read back with `getitimer`, and the
# SIGALRM handler then installed -- never the argument the call passed: `signal.alarm(-1)` asks for -1 and arms
# 4294967295 s, and a value too small to count still fires. A module that imported one of these names before
# this conftest configured keeps the plain function, as does a ctypes call: those are not seen.
_EVENTS_KEY = pytest.StashKey[dict]()
_FRAMES: list = []          # the (item, phase) frames in flight, innermost last (a nested session pushes its own)
_PLUGIN_CALLS = [0]         # >0 while pytest-timeout's own set_timer / cancel_timer hooks run: not interference
_REAL_SETITIMER, _REAL_ALARM, _REAL_SIGNAL = _signal.setitimer, _signal.alarm, _signal.signal
_RAW_GETSIGNAL, _RAW_GETITIMER = _signal.getsignal, _signal.getitimer


def _reference_start(item) -> float | None:
    """When the earliest timer that ran as the current phase began was armed: a deadline re-armed later is
    counted from there, so pushing it out a little at a time still widens it."""
    began = item.stash.get(_PHASE_START_KEY, {})
    armed = item.stash.get(_ARMED_KEY, [])
    starts = [armed[i].armed_at for i in began if i < len(armed)]
    return min(starts) if starts else None


def _record_interference(kind: str, remaining: float | None = None) -> None:
    """Record one call's effect on the current phase: `remaining` is what the interval timer has left right
    after an `arm`, as the kernel reports it, and the deadline recorded counts it from the phase's bound."""
    if not _FRAMES or _PLUGIN_CALLS[0]:
        return
    item, when = _FRAMES[-1]
    armed = item.stash.get(_ARMED_KEY, [])
    if not any(armed[i].method == "signal" for i in item.stash.get(_PHASE_START_KEY, {}) if i < len(armed)):
        return  # no signal timer of the item's ran as the phase began: the interval timer is not its bound
    events = item.stash.setdefault(_EVENTS_KEY, {}).setdefault(when, [])
    if kind == "arm":
        began = _reference_start(item)
        events.append(("arm", float(remaining) + (_MONOTONIC() - began if began is not None else 0.0)))
    else:
        events.append((kind, None))


def _record_interval_timer(requested) -> None:
    """Judge the interval timer as it stands after a call that set it: running is an `arm` at the time the
    kernel says is left; stopped is a cancellation when the call asked for none, and a timer that already
    fired when it asked for some (ceil rounding: a value too small to count still arms, and fires at once,
    which the SIGALRM handler then answers)."""
    remaining = _RAW_GETITIMER(signal.ITIMER_REAL)[0]
    if remaining > 0:
        _record_interference("arm", remaining)
    elif not requested:
        _record_interference("cancelled")


def _observed_setitimer(which, seconds, interval=0.0, /):
    previous = _REAL_SETITIMER(which, seconds, interval)
    if which == signal.ITIMER_REAL:
        _record_interval_timer(seconds)
    return previous


def _observed_alarm(seconds, /):
    previous = _REAL_ALARM(seconds)
    _record_interval_timer(seconds)
    return previous


def _same_handler(a, b) -> bool:
    return a is b or (isinstance(a, int) and isinstance(b, int) and a == b)


def _observed_signal(signalnum, handler, /):
    previous = _REAL_SIGNAL(signalnum, handler)
    if signalnum == signal.SIGALRM and not _same_handler(_RAW_GETSIGNAL(signal.SIGALRM), previous):
        _record_interference("displaced")
    return previous


def _observe_signal_calls() -> None:
    """Install the observers once per process (a nested session and the one that runs it share them). The
    `signal.signal` wrapper calls `_signal.signal` by name, so it reaches the observer without being
    replaced; `setitimer` and `alarm` are the same C functions in both modules, so both names are replaced."""
    if _signal.setitimer is not _observed_setitimer:
        _signal.setitimer = signal.setitimer = _observed_setitimer
        _signal.alarm = signal.alarm = _observed_alarm
        _signal.signal = _observed_signal


@contextlib.contextmanager
def _phase_frame(item, when: str):
    _FRAMES.append((item, when))
    try:
        yield
    finally:
        _FRAMES.remove((item, when))


@dataclass
class _ArmedTimer:
    timeout: float
    func_only: bool
    method: str            # "signal", "thread", or "unknown" (an arming the guard cannot inspect)
    handle: object = None  # the SIGALRM handler the plugin installed, or its threading.Timer
    armed_at: float = 0.0  # monotonic time read just after the plugin armed it
    widest: float = 0.0    # the longest deadline, in seconds from `armed_at`, it was ever seen to enforce

    def enforced(self) -> float | None:
        """The deadline this timer enforces, in seconds from its arming, or None once it no longer runs.
        A signal timer runs while its own handler is installed and the process interval timer is
        counting; when the interval timer fires later than the armed bound allows, something re-armed
        the slot, and that later deadline is what is enforced (and stays the bound judged: the guard
        keeps the widest it has seen). A thread timer runs while its thread waits, at its armed bound or
        its `interval`, whichever is longer."""
        if self.method == "signal":
            if _GETSIGNAL(signal.SIGALRM) is not self.handle:
                return None
            remaining = _GETITIMER(signal.ITIMER_REAL)[0]
            if remaining <= 0:
                return None
            seen = _MONOTONIC() + remaining - self.armed_at
            if seen > float(self.timeout) + _DEADLINE_SLACK_S:
                self.widest = max(self.widest, seen)
            return max(float(self.timeout), self.widest)
        if self.method == "thread":
            timer = self.handle
            if timer.is_alive() and not timer.finished.is_set():
                return max(float(self.timeout), float(timer.interval))
        return None


def _timeout_timers(item) -> list:
    """The plugin's thread timers for this item (it names each `pytest_timeout <nodeid>`)."""
    name = f"pytest_timeout {item.nodeid}"
    return [t for t in _ENUMERATE_THREADS() if isinstance(t, _TIMER_CLASS) and t.name == name]


def _running(item) -> dict:
    """{arming index: enforced deadline} for the timers armed for this item that still run now."""
    timers = item.stash.get(_ARMED_KEY, [])
    out = {}
    for index, timer in enumerate(timers):
        bound = timer.enforced()
        if bound is not None:
            out[index] = bound
    return out


def _mark_phase_start(item) -> None:
    item.stash[_PHASE_START_KEY] = _running(item)


def _live_bound(item) -> float | None:
    """The shortest deadline that has run through the whole current phase: among the timers that already
    ran when the phase began and still run now, the one that fires first is the one enforced (each at the
    widest deadline it was seen to enforce at either end). None when no such timer runs."""
    began = item.stash.get(_PHASE_START_KEY, {})
    now = _running(item)
    bounds = [max(began[i], now[i]) for i in now if i in began]
    return min(bounds) if bounds else None


class _TimerGuard:
    """Observes `pytest_timeout_set_timer`, the plugin's own hook: it records each timer the plugin's
    implementation arms (the SIGALRM handler or the `threading.Timer` it leaves behind), so the guard
    judges the deadlines that run rather than the item's mutable marker metadata. It also snapshots, as
    each phase (setup, body, teardown) begins, which of those timers run, so a phase is judged only on a
    timer that ran through all of it. A `func_only` arming happens as the body starts, so the body's
    deadline is judged there."""

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_timeout_cancel_timer(self, item):
        _PLUGIN_CALLS[0] += 1  # the plugin's own cancellation is not interference
        try:
            return (yield)
        finally:
            _PLUGIN_CALLS[0] -= 1

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_timeout_set_timer(self, item, settings):
        handler_before = _GETSIGNAL(signal.SIGALRM)
        threads_before = set(_timeout_timers(item))
        _PLUGIN_CALLS[0] += 1  # the plugin's own arming is not interference
        try:
            result = yield
        finally:
            _PLUGIN_CALLS[0] -= 1
        armed_at = _MONOTONIC()
        handler = _GETSIGNAL(signal.SIGALRM)
        started = [t for t in _timeout_timers(item) if t not in threads_before]
        timeout, func_only = float(settings.timeout), bool(settings.func_only)
        if handler is not handler_before and callable(handler):
            timer = _ArmedTimer(timeout, func_only, "signal", handler, armed_at)
        elif started:
            timer = _ArmedTimer(timeout, func_only, "thread", started[-1], armed_at)
        else:
            timer = _ArmedTimer(timeout, func_only, "unknown", None, armed_at)
        item.stash.setdefault(_ARMED_KEY, []).append(timer)
        if settings.func_only:  # the plugin arms func_only timers only as the body is about to run
            _mark_phase_start(item)
            problem = _timeout_widening_problem(item, "body")
            if problem:
                pytest.fail(problem, pytrace=False)  # before the body: the plugin's wrapper never yields to it
        return result

    # Outermost for setup and teardown (before any fixture runs or is finalized); innermost for the body
    # (after the plugin armed a `func_only` timer, and before it cancels it).
    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_setup(self, item):
        _mark_phase_start(item)
        with _phase_frame(item, "setup"):
            return (yield)

    @pytest.hookimpl(wrapper=True, trylast=True)
    def pytest_runtest_call(self, item):
        _mark_phase_start(item)
        with _phase_frame(item, "call"):
            result = yield  # a body that raised is reported as failed, and is not judged again
            problem = _timeout_widening_problem(item, "call")  # before the plugin cancels a func_only timer
            if problem:
                item.stash[_CALL_PROBLEM_KEY] = problem
        return result

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_teardown(self, item, nextitem):
        _mark_phase_start(item)
        with _phase_frame(item, "teardown"):
            return (yield)


def register_timer_guard(config) -> None:
    """Register the observer when pytest-timeout is loaded (its hook specs exist only then, and a
    conftest-level implementation would fail validation under `-p no:timeout`), and pin the wait scale
    the session was started with."""
    if _AUTHORIZED_SCALE_KEY not in config.stash:
        config.stash[_AUTHORIZED_SCALE_KEY] = _event_wait.wait_scale()
    _observe_signal_calls()
    if config.pluginmanager.get_plugin("timeout") is not None \
            and config.pluginmanager.get_plugin("ralphd-timer-guard") is None:
        config.pluginmanager.register(_TimerGuard(), "ralphd-timer-guard")


def _authorized_scale(config) -> float:
    """The wait scale pinned at configure; a session that never registered the guard reads the scale the
    process was started with (`event_wait`'s import-time value), never the test's environment."""
    if _AUTHORIZED_SCALE_KEY in config.stash:
        return config.stash[_AUTHORIZED_SCALE_KEY]
    return _event_wait.wait_scale({_event_wait.SCALE_ENV: _event_wait._PROCESS_SCALE})


def _timeout_widening_problem(item, when: str = "setup") -> str | None:
    """The backstop to the collection timeout guard (F.3): below e2e, the deadline pytest-timeout
    enforces for this item in each phase -- the shortest of the timers it armed that ran from the start
    of the phase to its end, read from the timers themselves, not the item's marker as it reads now,
    which a fixture may have rewritten -- must exist and not exceed its lane's bound times the wait
    scale CI authorized for the session (pinned at configure, so a test cannot raise or lower it):
    pyproject's global `timeout`, or for a node in the nightly lane (`_apply_nightly_lane_timeout`) that
    lane's bound, as before the layer move. Judged on the setup report (a widened or unbounded node fails
    before its body runs, and a node skipped at setup fails too: the mark is still in its source), as
    the body starts when the plugin arms a `func_only` timer there (failing the body before it runs), as
    a body that passed ends (before the plugin cancels a `func_only` timer, reported on its call report), and on the teardown report (the plugin cancels its timer when
    the body failed, so a node that already failed is not judged again). A session that runs without a
    per-test bound (`--timeout=0`, `-p no:timeout`, no ini `timeout`) has nothing to widen."""
    config = item.config
    plugin = config.pluginmanager.get_plugin("timeout")
    ini = config.getini("timeout") if plugin is not None else None
    if not ini or not getattr(config, "_env_timeout", None):
        return None
    if when in ("call", "teardown") and item.stash.get(_REPORT_FAILED_KEY, False):
        return None  # already reported, or the body failed and the plugin cancelled its timer
    lane_bound = item.stash.get(_LANE_BOUND_KEY, float(ini))
    allowed = float(lane_bound) * _authorized_scale(config)
    timeout, func_only = _live_bound(item), None
    if timeout is None and when == "setup":
        with contextlib.suppress(Exception):  # only to name the reason: func_only arms later, around the body
            settings = plugin._get_item_settings(item)
            if settings.func_only and settings.timeout:
                timeout, func_only = settings.timeout, True
    problem = _tier_layers.timeout_widening_runtime_problem(item.nodeid, timeout, func_only, allowed)
    if problem is None:  # the timers that run at the phase's ends are fine: what happened to them in between?
        problem = _tier_layers.timeout_interference_runtime_problem(
            item.nodeid, when, item.stash.get(_EVENTS_KEY, {}).get(when, []), allowed, _DEADLINE_SLACK_S)
    return problem


# `_STRIPPED_CHILD_ENV_VARS`: variables a spawned engine must never inherit
# from whatever process is running pytest. The three docker-siblings ones may
# be set in the ambient environment (e.g. this very suite running inside a
# docker-enabled ralphd job), so a test that never asked for them would
# otherwise see the host's values; `NOTIFIER_ENV_VAR` (steer 002, task 040) is
# stripped so a child that reaches a notifier escalation cannot POST to the
# operator's real endpoint. `stub_env` (merged in last, through
# `_resolved_home_env`) stays the one way to opt a specific test back in.
_STRIPPED_CHILD_ENV_VARS = (
    "RALPHD_HOST_WORKSPACE", "RALPHD_HOST_RUN_DIR", "RALPHD_RUN_ID",
    NOTIFIER_ENV_VAR,
)


def _child_base_env() -> dict:
    return {k: v for k, v in os.environ.items()
            if k not in _STRIPPED_CHILD_ENV_VARS}


# Task 010 (B.4): the all-zero infra-retry backoff schedule every stub-`pi`
# launch gets by default. `JobConfig`'s shipped default is
# [2, 5, 15, 30, 60, 120, 300] with a 300 s per-wait cap, so a live run that
# hits ONE infra fault (a killed startup watchdog, a refused connection while
# a port comes up) used to pay a real two-second sleep at best and a real
# five-minute one at worst -- inside a test whose subject is never the retry
# schedule. A test that IS about the schedule keeps its own values: naming
# either knob in the `job` dict, or either `RALPHD_INFRA_RETRY_BACKOFF_S`/
# `RALPHD_INFRA_RETRY_BACKOFF_MAX_S` in `stub_env` (env wins over job.yaml in
# `JobConfig.load`, so an env-named schedule would win regardless) suppresses
# the default for BOTH knobs -- they are one setting, and filling in only the
# unnamed half of it would silently rewrite the other (a `max_s` of 0.0 caps
# any schedule to zero: `backoff = min(backoff, infra_retry_backoff_max_s,
# ...)` in `LoopSupervisor._run_iteration_with_infra_retry`).
_ZERO_BACKOFF_JOB_KEYS = {
    "infra_retry_backoff_s": [0.0],
    "infra_retry_backoff_max_s": 0.0,
}
_ZERO_BACKOFF_ENV_KEYS = {
    "infra_retry_backoff_s": "RALPHD_INFRA_RETRY_BACKOFF_S",
    "infra_retry_backoff_max_s": "RALPHD_INFRA_RETRY_BACKOFF_MAX_S",
}


def _with_zero_backoff(job: dict, stub_env: dict | None) -> dict:
    """`job` with the zero backoff schedule filled in, unless this call named
    either half of it itself (see `_ZERO_BACKOFF_JOB_KEYS`).

    Task 003 (#278 B.5): also defaults `route_task_selection` to `False`
    here, unless `job` already names it -- `JobConfig`'s own production
    default flipped to `True` this task, but the entire pre-existing real-
    engine e2e suite (every `LiveRun`/`engine_factory` fixture across ~50
    modules) was written against the OLD default and scripts its stub `pi`
    agent's replies with no router answer anywhere in them; a plan with 2+
    pending tasks would otherwise now spend one of those scripted replies
    on an unscripted router call. False here keeps every one of those
    fixtures running exactly as before; a module whose SUBJECT is routing
    (`tests/test_cli_route_task_selection.py`, which drives `ralphctl`
    rather than a bare `LiveRun`) is unaffected, and any real-engine test
    that DOES want routing on simply names `route_task_selection: True` in
    its own `job` dict.
    """
    out = dict(job)
    if "route_task_selection" not in out:
        out["route_task_selection"] = False
    # v0.40.2: the PRD brief is on by default in production; off here for
    # the same reason as routing just above (no scripted fake agent answers
    # a brief side call). A module whose subject is the brief names
    # `prd_brief: True` itself.
    if "prd_brief" not in out:
        out["prd_brief"] = False
    env = stub_env or {}
    named = any(key in out or _ZERO_BACKOFF_ENV_KEYS[key] in env
                for key in _ZERO_BACKOFF_JOB_KEYS)
    if named:
        return out
    for key, value in _ZERO_BACKOFF_JOB_KEYS.items():
        out[key] = value
    return out


def wait_hold_entered(hold_file, timeout: float = 30.0) -> str:
    """Block until the stub `pi` invocation held by `hold_file` has ENTERED
    its hold, and return the phase name it recorded.

    Task 019 follow-on (the hosted gate's own two flakes at `7e685e2` and
    `e7115f2`). A test that needs the run to be *provably inside* a held
    child iteration -- to abort it, or to measure real elapsed time from a
    point the run has already reached -- cannot get that from
    `wait_state(("running",))`: `running` is true from the first iteration
    onward, and status.json's `currentIteration` is written by the ENGINE
    around the spawn rather than by the child. Both gate failures were that
    inference losing the race on a 2-core hosted runner: `test_abort_via_api`
    posted /abort while the worker child did not exist yet (so the abort's
    child-killer had nothing to interrupt and the run stayed `running` past
    the test's own deadline), and `test_durations`' 3.5s sleep began before
    the run's own `startedAt`, yielding `durationSeconds == 2` against an
    `>= 3` assertion.

    The stub writes `<hold_file>.stub-hold-entered` as its first act inside
    `_apply_hold`, so this marker's existence means the child process is
    running and parked. This is the CAUSE-and-OBSERVE fix the standing rules
    require -- never a longer sleep, a bigger timeout or a retry around the
    assertion.
    """
    marker = Path(f"{hold_file}.stub-hold-entered")
    deadline = time.time() + _event_wait.scaled(timeout)
    while time.time() < deadline:
        if marker.exists():
            return marker.read_text()
        time.sleep(0.02)
    raise TimeoutError(
        f"stub hold {hold_file} was never entered within {timeout}s "
        f"(marker {marker} absent) -- the held phase never ran")


class LiveRun:
    """A real ralphd-engine with its run/config dirs and API helpers.

    The one shared launcher for a real child engine (task 021, G.1): before
    this wave `tests/test_e2e.py` carried a second, near-identical `EngineProc`
    that ~47 modules imported, so every change to the spawn contract (task
    001's HOME isolation, task 040's notifier scrub) had to be made twice or
    be silently missing from half the suite. Both layouts live here now,
    chosen by `registry=`:

      * `registry=False` (the default, and the old `EngineProc` shape):
        `tmp/run`, `tmp/config`, `tmp/ws`, `tmp/home`, no registry and no
        `host.json` -- for black-box tests that observe the engine strictly
        through its own HTTP API and run-dir files.
      * `registry=True`: `tmp/registry/runs/<run_id>` and
        `tmp/registry/configs/<run_id>` plus a `host.json`, so `ralphctl`
        pointed at `registry` can talk to the run as if a container had been
        started normally (the `live` fixture's shape).
    """

    def __init__(self, tmp: Path, job: dict, stub_env: dict | None = None,
                 *, run_id: str | None = None, registry: bool = False,
                 port: int = 0):
        self.run_id = run_id or job.get("run_id")
        self.registry = tmp / "registry"
        if registry:
            self.run_dir = self.registry / "runs" / self.run_id
            self.config_dir = self.registry / "configs" / self.run_id
            self.workspace = tmp / "ws" / self.run_id
            self.home = tmp / "home" / self.run_id
        else:
            self.run_dir = tmp / "run"
            self.config_dir = tmp / "config"
            self.workspace = tmp / "ws"
            self.home = tmp / "home"
        for d in (self.run_dir, self.config_dir, self.workspace):
            d.mkdir(parents=True, exist_ok=True)
        (self.config_dir / "prd.md").write_text("# E2E test PRD\n\nDo the thing.\n")
        (self.config_dir / "job.yaml").write_text(
            "".join(f"{k}: {json.dumps(v)}\n"
                    for k, v in _with_zero_backoff(job, stub_env).items()))
        # `RALPHD_PORT=0` (the default `port`): the engine binds an ephemeral
        # port itself and reports it in `<run dir>/api.port`; `port` below
        # reads it back. A fixed `port` is for tests of the fixed-port path.
        self._port: int | None = None
        (self.run_dir / "api.port").unlink(missing_ok=True)
        # The engine's PATH: STUB_PI stays *first*, because tests depend on the
        # stub `pi` shadowing any real one the operator has installed. After it
        # come the two directories that can hold this repo's own scripts -- the
        # resolved engine's (#65: on a `--user` layout that is ~/.local/bin,
        # not the interpreter's bin) and the interpreter's, which is needed on
        # its own account because tests/stub-pi/pi is `#!/usr/bin/env python3`
        # and must run under the interpreter running pytest -- and only then
        # the ambient PATH. Before #65 the engine's own directory was absent here
        # and `ralphd-engine` was spawned by bare name, so the spawn worked
        # only when the ambient PATH happened to carry ~/.local/bin.
        # with_ralphd_importable() wraps the *merged* dict, after stub_env:
        # stub_env is where the HOME override arrives (#67), so the two
        # variables that have to survive it are applied last rather than
        # buried in the defaults where a caller could shadow them by accident.
        env = with_ralphd_importable({
            **_child_base_env(),
            "PATH": ":".join([str(STUB_PI), str(RALPHD_ENGINE.parent),
                              str(_INTERPRETER_DIR), os.environ["PATH"]]),
            "STUB_RUN_DIR": str(self.run_dir),
            "RALPHD_RUN_DIR": str(self.run_dir),
            "RALPHD_CONFIG_DIR": str(self.config_dir),
            "RALPHD_WORKSPACE_DIR": str(self.workspace),
            "RALPHD_PORT": str(port),
            **_resolved_home_env(self.home, stub_env),
        })
        # The startup watchdog a test shortens to provoke an infra hang is a
        # deadline the engine's own first LLM call must also beat: on a slow
        # agent a healthy attempt missed a literal 1 s and was retried as a
        # third hang. It scales with the agent class (1 on a fast agent:
        # unchanged there).
        if v := env.get("RALPHD_INFRA_STARTUP_TIMEOUT"):
            env["RALPHD_INFRA_STARTUP_TIMEOUT"] = repr(_event_wait.scaled(float(v)))
        self.proc = subprocess.Popen([str(RALPHD_ENGINE)], env=env,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     text=True)
        if registry:
            # A fixed port is the one the caller asked for, bound or not.
            if not port:
                try:
                    port = self.port
                except RuntimeError:  # the engine died before binding
                    port = 0
            (self.run_dir / "host.json").write_text(json.dumps({
                "runId": self.run_id, "container": "f" * 12, "port": port,
                "apiUrl": f"http://127.0.0.1:{port}", "image": "n/a",
            }))

    @property
    def port(self) -> int:
        """The API port the engine bound, read from its `api.port` file."""
        if self._port is None:
            self._port = self._read_bound_port()
        return self._port

    @port.setter
    def port(self, value: int) -> None:
        self._port = value

    def _read_bound_port(self, timeout: float = 30) -> int:
        deadline = time.time() + _event_wait.scaled(timeout)
        f = self.run_dir / "api.port"
        while time.time() < deadline:
            try:
                return int(f.read_text())
            except (FileNotFoundError, ValueError):
                pass
            if self.proc.poll() is not None:
                raise RuntimeError(
                    f"engine exited ({self.proc.returncode}) before it "
                    f"reported a bound port")
            time.sleep(0.02)
        raise TimeoutError(f"engine never reported a bound port in {f}")

    # -- black-box surface -------------------------------------------------
    def api(self, method: str, path: str, body: dict | None = None,
            expect_error: bool = False):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", method=method)
        if body is not None:
            req.add_header("Content-Type", "application/json")
            req.data = json.dumps(body).encode()
        try:
            with urllib.request.urlopen(req, timeout=_event_wait.scaled(10)) as resp:
                data = resp.read()
                return resp.status, (json.loads(data) if data else None)
        except urllib.error.HTTPError as e:
            if not expect_error:
                raise
            return e.code, json.loads(e.read() or b"{}")

    def api_raw(self, path: str) -> str:
        """GET a non-JSON (e.g. NDJSON) route and return the decoded body."""
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}")
        with urllib.request.urlopen(req, timeout=_event_wait.scaled(10)) as resp:
            return resp.read().decode()

    def wait_state(self, states: tuple[str, ...], timeout=60) -> dict:
        deadline = time.time() + _event_wait.scaled(timeout)
        status: dict = {}
        while time.time() < deadline:
            status = json.loads((self.run_dir / "status.json").read_text()) \
                if (self.run_dir / "status.json").exists() else {}
            if status.get("state") in states:
                return status
            time.sleep(0.2)
        raise TimeoutError(f"never reached {states}; last: {status}")

    def wait_terminal(self, timeout=60) -> dict:
        deadline = time.time() + _event_wait.scaled(timeout)
        status = {}
        while time.time() < deadline:
            sf = self.run_dir / "status.json"
            if sf.exists():
                try:
                    status = json.loads(sf.read_text())
                except json.JSONDecodeError:
                    status = {}
            if status.get("state") in ("succeeded", "failed", "aborted"):
                return status
            time.sleep(0.2)
        raise TimeoutError(f"job never finished; last status: {status}")

    def ralphctl(self, *argv: str) -> subprocess.CompletedProcess:
        # Wrapped too, not only the engine: `ralphctl` is the same package
        # behind a different console script, so any test that hands it a
        # different HOME hides `ralphd` from it in exactly the same way (#67).
        env = with_ralphd_importable(
            {**_without_notifier_env(os.environ), "RALPHD_REGISTRY": str(self.registry)})
        return subprocess.run([str(RALPHCTL), *argv], env=env,
                              capture_output=True, text=True, timeout=_event_wait.scaled(60))

    def wait_api(self, timeout=15):
        deadline = time.time() + _event_wait.scaled(timeout)
        while time.time() < deadline:
            try:
                self.api("GET", "/healthz")
                return
            except (urllib.error.URLError, ConnectionError, TimeoutError):
                time.sleep(0.2)
        raise TimeoutError("engine API never came up")

    def stop(self):
        if self.proc.poll() is None:
            # Task 048 (B.5 follow-on): a run parked in `state: "paused"`
            # sits forever in `await self._pause.wait()`
            # (loop.py's `_park_until_resumed`) -- an `asyncio.Event`
            # nothing wires a signal handler to. `abort_on_signal` records
            # the abort and interrupts the CHILD process if one happens to
            # be running, but it never sets that Event, so main.py's own
            # `await job_task` never returns and the process does not react
            # to SIGTERM at all while paused. `terminate()` + a 10s wait
            # therefore always times out and falls through to `kill()`
            # anyway -- four suite-budget nodes were each paying that full
            # 10.00s teardown for a grace the engine cannot honour. Detect
            # the state up front and go straight to a bounded kill instead.
            try:
                paused = json.loads(
                    (self.run_dir / "status.json").read_text()
                ).get("state") == "paused"
            except (OSError, json.JSONDecodeError):
                paused = False
            if paused:
                self.proc.kill()
                try:
                    self.proc.wait(timeout=_event_wait.scaled(2))
                except subprocess.TimeoutExpired:
                    pass
                return
            self.proc.terminate()
            try:
                self.proc.wait(timeout=_event_wait.scaled(10))
            except subprocess.TimeoutExpired:
                self.proc.kill()


# --- the shared in-process supervisor harness (G.1, task 021) -------------
# 87 modules at this wave's launch sha each defined their own module-local
# `_supervisor(...)` helper: build a `RunDir` under a tmp dir, build a
# `JobConfig` with the same handful of "don't wait for anything" knobs,
# construct a `LoopSupervisor`, hang a scripted stand-in off `sup.runner`,
# and stub `_wait_out_backoff` so a retry does not really sleep. They
# differed only in a run id, a couple of cfg values, and where the run root
# and workspace sat under `tmp_path` -- so a change to the harness contract
# (task 040's notifier scrub, task 042's bounded pause wait) had to be made
# 87 times or be silently missing from most of the suite.
#
# `make_supervisor()` below is that harness, once. The two names the tests
# use are `supervisor(tmp_path, **cfg)` (the fixture, a factory) and
# `scripted_attempts(sup, [...])` (attach a scripted runner), both with
# backoff AND sleep stubbed by default:
#
#   - backoff: `sup._wait_out_backoff` is replaced by an instant one that
#     reports the delay it was asked for and "not woken", the exact shape
#     every module's local `no_backoff` had.
#   - sleep: `asyncio.sleep` is patched to yield instead of waiting, for as
#     long as the test runs (undone by `_undo_instant_sleep_patches` below,
#     autouse, so a module-level `make_supervisor()` call inside a test body
#     cannot leak the patch into the next test). Ask for the real thing with
#     `real_sleep=True` when the test is about elapsed time itself.
#
#     The restore is an UNCONDITIONAL `asyncio.sleep = _real_asyncio_sleep`,
#     not a `unittest.mock.patch` stack popped by whoever pushed it (task
#     003, G.3): `tests/conftest.py` is loaded TWICE under two distinct
#     module identities in every ordinary invocation -- once as the bare
#     top-level `conftest` plugin pytest's own conftest-discovery imports
#     (no `tests/__init__.py`, so pytest's prepend import mode roots there),
#     and again as `tests.conftest` the first time any test module does
#     `from tests.conftest import ...` (resolved through the namespace
#     package `tests_package_pin.py` pins). Both copies define their own
#     `_patch_sleep_for_this_test`/`_undo_instant_sleep_patches` with their
#     own separate module-global state, but pytest only ever registers the
#     bare-`conftest` copy's fixtures as autouse -- so a `unittest.mock.patch`
#     stack, tracked in a list private to whichever copy's function actually
#     ran, is popped by a teardown that is watching the OTHER copy's
#     (always-empty) list and therefore never restores anything: the first
#     `make_supervisor(real_sleep=False)` call in an entire pytest session
#     patches the one real, process-global `asyncio.sleep` and it stays
#     patched for every later test, forever (caught by
#     `tests/test_router.py`'s and `tests/test_router_engine.py`'s
#     millisecond-timeout hanging-call tests, which fail because a
#     3600-second `asyncio.sleep` returns instantly). Setting `asyncio.sleep`
#     straight back to the module-level `_real_asyncio_sleep` captured at
#     import time sidesteps the whole double-module problem: it does not
#     matter which copy's function object did the patching, because there is
#     only ever one real `asyncio` module and one real `.sleep` attribute on
#     it, and every copy's `_real_asyncio_sleep` was captured, correctly,
#     before any test ever ran.
#
# Deliberately only the two BACKOFF knobs, not a second set of iteration /
# approach / vigilance defaults: a module that migrated its local harness over
# to `make_supervisor` must keep seeing `JobConfig`'s own defaults for
# everything its harness did not name itself, or the migration would quietly
# re-tune every run it drives. `infra_outage_budget_s` is left alone for the
# same reason -- the modules that care about it pass their own.
DEFAULT_SUPERVISOR_CFG = {
    "infra_retry_backoff_s": [0.0],
    "infra_retry_backoff_max_s": 0.0,
    # Task 014 (PRD requirement A.1, #224): `JobConfig.operator_input_
    # needed_pause` now defaults `True` in production, but the entire
    # pre-existing fast suite was written against the OLD behaviour --
    # every ordinary rejection this new edge intercepts used to fall
    # straight through to `_archive_approach`/replan-or-terminate, and
    # hundreds of nodes drive a full `_run_job_core()` through exactly
    # that path with no operator ever wired in to answer a pause (the
    # same generalisation the stagnation pause's own `_drive_until_paused`
    # helper exists for -- see `tests/test_transitions.py`). Off here
    # keeps every node that gets its config through this default dict
    # (`cfg_defaults=True`, the vast majority) running exactly as before;
    # a module whose SUBJECT is this new gate passes `cfg_defaults=False`
    # instead (`tests/test_operator_input_needed_pause.py`, same shape
    # `tests/test_last_approach.py`'s own modules already use to measure
    # `JobConfig`'s own default un-obscured), or sets
    # `operator_input_needed_pause=True` explicitly.
    "operator_input_needed_pause": False,
    # Task 003 (#278 B.5): `JobConfig.route_task_selection` now defaults
    # `True` in production, but the entire pre-existing fast suite was
    # written against the OLD (task 002) default -- a plan with 2+ runnable
    # pending tasks used to never reach the router at all, and hundreds of
    # nodes drive a real `_step_worker`/`_run_job_core()` over such a plan
    # with no router answer ever scripted into their fake agent. Off here
    # keeps every node that gets its config through this default dict
    # (`cfg_defaults=True`, the vast majority) running exactly as before --
    # the same `operator_input_needed_pause` precedent just above; a module
    # whose SUBJECT is this flag passes `cfg_defaults=False`
    # (`tests/test_router_task_selection.py`) or sets
    # `route_task_selection=True` explicitly.
    "route_task_selection": False,
    # v0.40.2: `JobConfig.prd_brief` defaults `True` in production; every
    # worker/verify/steer dispatch would first spend one side call on the
    # brief hat, which no pre-existing scripted runner answers. Off here, the
    # same precedent as `route_task_selection` just above; a module whose
    # subject is the brief passes `cfg_defaults=False` or sets
    # `prd_brief=True` explicitly.
    "prd_brief": False,
}

_real_asyncio_sleep = asyncio.sleep


async def _instant_sleep(delay, result=None):
    """`asyncio.sleep` with the waiting taken out: still a real await point
    (so a task that is meant to yield still yields, and cancellation still
    lands), just never a real delay."""
    return await _real_asyncio_sleep(0, result)


def _patch_sleep_for_this_test() -> None:
    asyncio.sleep = _instant_sleep    # type: ignore[assignment]


@pytest.fixture(autouse=True)
def _undo_instant_sleep_patches():
    yield
    asyncio.sleep = _real_asyncio_sleep    # type: ignore[assignment]



# --- B.4 cure (task 047, operator steer 004): a class-level backoff stub
# for every collected test -------------------------------------------------
# Task 010 zeroed the backoff SCHEDULE across the suite, and its own grep
# guard accepted that all-zero schedule as equivalent to a stub -- but a
# zero schedule makes the REAL `_wait_out_backoff` return instantly, which
# is not the same thing as the PRD's B.4 "unstubbed" clause, and it does
# nothing for the ~43 modules that construct a bare `LoopSupervisor(...)`
# without going through `make_supervisor()` or assigning their own instance
# stub. Patching the CLASS attribute here, once, autouse, for every test
# collected in the whole session, closes that gap structurally instead of
# hunting down every construction site: an instance that never assigns its
# own `_wait_out_backoff` now resolves this class-level stub through
# ordinary attribute lookup, and one that DOES assign its own
# (`make_supervisor()`'s `_no_backoff`, or a test's own `fake_backoff`/
# `wrapped`) shadows it exactly as before -- nothing already stubbed changes
# behaviour.
#
# Opt-out: `@pytest.mark.real_backoff` (module-level `pytestmark =
# pytest.mark.real_backoff` works too), registered in pyproject.toml and
# applied ONLY by the three modules the PRD names as testing the
# backoff/retry schedule itself -- `test_infra_retry_schedule.py`,
# `test_retry_now.py`, `test_reflect_infra_retry.py`.
# `tests/test_stub_pi_harness.py` pins both this fixture's
# presence and that no other module carries the marker.
REAL_BACKOFF_MARKER = "real_backoff"


async def _class_level_no_backoff(self, seconds):
    return seconds, False


@pytest.fixture(autouse=True)
def _stub_wait_out_backoff_at_class_level(request):
    from ralphd.engine.loop import LoopSupervisor
    if request.node.get_closest_marker(REAL_BACKOFF_MARKER) is not None:
        yield
        return
    original = LoopSupervisor._wait_out_backoff
    LoopSupervisor._wait_out_backoff = _class_level_no_backoff   # type: ignore[assignment]
    try:
        yield
    finally:
        LoopSupervisor._wait_out_backoff = original             # type: ignore[assignment]


# --- task 004 (PRD requirement A.4, #269): a class-level stub for the
# escalation-delivery backoff wait, same shape as the `_wait_out_backoff`
# stub just above -- every test in the whole session gets a `LoopSupervisor.
# _sleep_before_escalation_retry` that returns instantly, so a fixture that
# happens to drive an always-failing configured notifier through a real
# `_pause_and_escalate_*`/`_pause_for_commit_secret_hit` site (e.g.
# `tests/test_last_approach.py`'s failing/raising-poster nodes) never pays
# the real 60s/120s backoff. `tests/test_escalation_delivery.py` -- the
# module whose own SUBJECT is this retry/backoff schedule -- overrides the
# instance attribute directly to observe it, which shadows this class-level
# stub exactly the way an instance override already shadows `_wait_out_
# backoff`'s own class-level stub above.


def _class_level_no_escalation_backoff(self, seconds):
    return None


@pytest.fixture(autouse=True)
def _stub_escalation_backoff_at_class_level():
    from ralphd.engine.loop import LoopSupervisor
    original = LoopSupervisor._sleep_before_escalation_retry
    LoopSupervisor._sleep_before_escalation_retry = _class_level_no_escalation_backoff   # type: ignore[assignment]
    try:
        yield
    finally:
        LoopSupervisor._sleep_before_escalation_retry = original             # type: ignore[assignment]


class ScriptedRunner:
    """The scripted stand-in for `sup.runner`: a script per phase, the last
    step of each repeating forever, dispatched on the phase the engine itself
    recorded in `status.json` (never on a count the test keeps) -- so a
    contract re-ask, which stays on the same phase, keeps hitting the same
    step.

    A step is called `step(sup, prompt)` and returns an `IterationResult`.
    `calls` counts per phase; `phases_seen` and `prompts` record order flatly,
    for tests that pin the order of phases directly rather than depending on
    which internal call site happens to emit a `phase` event.
    """

    def __init__(self, handlers: dict | None = None):
        self.handlers: dict = dict(handlers or {})
        self.calls: dict[str, int] = {}
        self.phases_seen: list[str] = []
        self.prompts: list[str] = []
        self.running = False
        self.sup = None

    def interrupt(self) -> bool:
        return self.running

    async def run(self, prompt, transcript, **kw):
        phase = self.sup.run.read_status().get("phase")
        self.phases_seen.append(phase)
        self.prompts.append(prompt)
        n = self.calls.get(phase, 0)
        self.calls[phase] = n + 1
        steps = self.handlers[phase]
        self.running = True
        try:
            return steps[min(n, len(steps) - 1)](self.sup, prompt)
        finally:
            self.running = False


def _under(root: Path, where) -> Path:
    """`where` resolved against `root`: None -> root itself, a relative
    string/Path -> under it (`"ws"`, `"../ws"`), an absolute Path -> itself."""
    if where is None:
        return root
    p = Path(where)
    return p if p.is_absolute() else (root / p).resolve()


async def _no_backoff(seconds):
    return seconds, False


PRD_TEXT = "# test PRD\n\nDo the thing.\n"


def make_supervisor(root: Path, runner=None, *, run_id: str = "unit",
                    run_root=None, workspace=None, status: dict | None = None,
                    tasks: list[dict] | None = None, prd=None,
                    approach: int | None = None,
                    iterations_used: int | None = None,
                    runner_factory=None, no_backoff: bool = True,
                    cfg_defaults: bool = True,
                    real_sleep: bool = False, **cfg):
    """A `LoopSupervisor` on a real `RunDir` under `root`, wired for an
    in-process test: no real backoff, no real sleeping, and a scripted
    `runner` instead of `PiRunner` whenever one is given.

    `run_root`/`workspace` are resolved by `_under()` against `root` (both
    default to `root`); `status` is written through `RunDir.update_status`
    before the supervisor exists (the resumed-run shape); `tasks` seeds
    `tasks.json` directly (the shape a real plan-proposal contract can never
    produce, because it carries each task's own `status`). Everything else in
    `**cfg` goes to `JobConfig` over `DEFAULT_SUPERVISOR_CFG`.

    The four remaining knobs are the module-local pre/post steps that were
    the only reason a module could not use this harness as-is:

    - `prd=True` (or a string) writes `run.prd_file`, which every path that
      composes a prompt out of the PRD reads unconditionally;
    - `approach=`/`iterations_used=` set `sup._approach` / `sup.iterations_used`
      after construction, the two counters a test that starts mid-run seeds by
      hand;
    - `runner_factory=` is called with the finished supervisor
      (`runner_factory(sup)`) and its result attached, for the scripted
      stand-ins whose constructor takes the supervisor or its `RunDir`.

    `cfg_defaults=False` drops `DEFAULT_SUPERVISOR_CFG` from the `JobConfig`:
    for a module whose local harness never named a backoff knob, the retry
    schedule under test IS `JobConfig`'s own default, and seeding the instant
    one would silently rewrite what the test measures (`_wait_out_backoff` is
    still stubbed, so it reports those delays without waiting them).
    """
    # Imported here, not at module import: this conftest is loaded for every
    # session (including the black-box CLI modules that only shell out), and
    # `ralphd.engine.loop` pulls in the whole engine.
    from ralphd.engine.config import JobConfig
    from ralphd.engine.loop import LoopSupervisor
    from ralphd.engine.state import RunDir, atomic_write_json

    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    run = RunDir(root=_under(root, run_root))
    ws = _under(root, workspace)
    ws.mkdir(parents=True, exist_ok=True)
    if prd is not None and prd is not False:
        run.prd_file.write_text(PRD_TEXT if prd is True else prd)
    if status is not None:
        run.update_status(**status)
    sup = LoopSupervisor(JobConfig(run_id=run_id,
                                   **({**DEFAULT_SUPERVISOR_CFG, **cfg} if cfg_defaults
                                      else cfg)),
                         run, ws)
    if runner is not None:
        attach_runner(sup, runner)
    if runner_factory is not None:
        # A factory may return None, for the modules whose stand-in is optional
        # (`_supervisor(root)` with no handlers keeps the real `PiRunner`).
        built = runner_factory(sup)
        if built is not None:
            attach_runner(sup, built)
    if approach is not None:
        sup._approach = approach
    if iterations_used is not None:
        sup.iterations_used = iterations_used
    if no_backoff:
        sup._wait_out_backoff = _no_backoff    # type: ignore[method-assign]
    if not real_sleep:
        _patch_sleep_for_this_test()
    if tasks is not None:
        atomic_write_json(run.tasks_file,
                          {"version": 1, "tasks": [dict(t) for t in tasks]})
    return sup


def attach_runner(sup, runner):
    """Hang `runner` off `sup.runner`, with the back-reference every scripted
    stand-in needs to read the phase the engine recorded."""
    if getattr(runner, "sup", None) is None:
        runner.sup = sup                       # type: ignore[attr-defined]
    sup.runner = runner                        # type: ignore[assignment]
    return runner


def scripted_attempts(sup, script) -> ScriptedRunner:
    """Attach a `ScriptedRunner` to `sup` and return it.

    `script` is either a `{phase: [step, ...]}` mapping or a plain list of
    steps, which is taken as the script for the phase the run is in when the
    first attempt is made (`"worker"` unless the test says otherwise via a
    mapping). A step is `step(sup, prompt) -> IterationResult`.
    """
    handlers = script if isinstance(script, dict) else {"worker": list(script)}
    return attach_runner(sup, ScriptedRunner(handlers))


def stub_contract_reask(sup, reply: str = "") -> list[list[str]]:
    """Answer the engine's UNCOUNTED contract-repair channel
    (`LoopSupervisor._ask_contract_fix`) in-process, and record the errors it
    was asked about. Returns the list of `errors` lists, one per re-ask.

    Why this exists (task 050, requirement G.2): `_ask_contract_fix` is the
    one hat-facing call in the engine that does NOT go through
    `run_iteration`/`_run_iteration_once`, so a test that stubs *those* (the
    usual `_stub_attempts` technique) still reaches `self.runner.run(...)` --
    and a `make_supervisor` supervisor built with no scripted runner keeps the
    real `PiRunner`, which spawns the real `pi` binary and makes a REAL
    provider call, once per re-ask, bounded only by `router_timeout_s`
    (`JobConfig`'s default 60 s) and repeated `contract_retry_max` (2) times.
    In this container that is exactly 120 s of pure waiting per test whenever
    the ambient `pi` config can reach a provider at all -- two such nodes
    (`tests/test_refunds_survive_resume.py::test_a_grace_review_refund_is_
    recorded_in_status` and `tests/test_worker_hat.py::test_3_mutation_stops_
    discriminating_generic_hat_reads_interrupt_as_contract_violation`) each
    sat at 120.05 s / 114.00 s in the `-m fast -n 8 --dist loadfile` lane.

    `reply=""` is the FAITHFUL default, not a convenience: an empty answer is
    what a failed/timed-out `pi` re-ask actually hands back, so
    `enforce_contract` still runs its whole ladder and still exhausts it, and
    every assertion around the call is judged on the same outcome as before --
    only the real subprocess and its real provider call are gone. Pass a
    payload string when a test wants the repair to SUCCEED.
    """
    asked: list[list[str]] = []

    async def fake_ask_contract_fix(hat, errors, final_text=None):
        asked.append(list(errors))
        return reply, {}

    sup._ask_contract_fix = fake_ask_contract_fix    # type: ignore[method-assign]
    return asked


def supervisor_factory(runner_factory=None, **defaults):
    """A module's own `_supervisor`-shaped callable, built out of the shared
    harness: `(root, *runner_args, **cfg) -> LoopSupervisor`, with this
    module's run id and cfg defaults bound and a call's own `**cfg` winning.

    `runner_factory` (e.g. `ScriptedRunner`) is called with whatever
    positional arguments follow `root`, so a module whose call sites read
    `_supervisor(root, handlers)` keeps reading exactly that.
    """
    def build(root, *runner_args, **cfg):
        runner = runner_factory(*runner_args) if runner_factory is not None else None
        return make_supervisor(root, runner, **{**defaults, **cfg})
    return build


def scripted_supervisor(**defaults):
    """`supervisor_factory(ScriptedRunner, **defaults)`: the shape used by the
    modules that drive the whole loop through a per-phase script."""
    return supervisor_factory(ScriptedRunner, **defaults)


def supervisor_with_runner(build_runner, **defaults):
    """`supervisor_factory` for a module whose scripted stand-in needs the
    supervisor (or its `RunDir`) to exist first: `build_runner(sup,
    *runner_args)` is called with the finished supervisor and whatever
    positional arguments the call site passed after `root`, and its result is
    attached as `sup.runner`.

    A module keeps its own stand-in class and stops rebuilding the harness
    around it:

        _supervisor = supervisor_with_runner(
            lambda sup, handlers: _ScriptedAgent(sup, handlers),
            run_id="...", iterations=15)
    """
    def build(root, *runner_args, **cfg):
        return make_supervisor(
            root, runner_factory=lambda sup: build_runner(sup, *runner_args),
            **{**defaults, **cfg})
    return build


@pytest.fixture
def supervisor():
    """Factory fixture: `supervisor(tmp_path, **cfg)` -> LoopSupervisor, with
    backoff and sleep stubbed by default (see `make_supervisor`)."""
    return make_supervisor


@pytest.fixture
def live(tmp_path):
    """Factory fixture: `live(run_id=..., job=..., stub_env=...)` -> LiveRun.
    All runs created are stopped at teardown."""
    runs = []

    def make(run_id="logtest", job=None, stub_env=None, port=0):
        defaults = {"run_id": run_id, "iterations": 12, "max_approaches": 3,
                    "on_complete": "idle",
                    # Task 014 (#224): see `DEFAULT_SUPERVISOR_CFG` above for
                    # why the fast suite's own fixtures pin this off by
                    # default -- this module's entire pre-existing flow
                    # catalogue was written against ordinary rejections
                    # replanning/archiving/terminating with no operator ever
                    # wired in to answer a pause.
                    "operator_input_needed_pause": False}
        r = LiveRun(tmp_path, {**defaults, **(job or {})}, stub_env,
                    run_id=run_id, registry=True, port=port)
        runs.append(r)
        return r

    yield make
    for r in runs:
        r.stop()


@pytest.fixture
def engine_factory(tmp_path):
    """Factory fixture: `engine_factory(job=..., stub_env=...)` -> `LiveRun`
    on the registry-less layout (what `tests/test_e2e.py` owned before task
    021 folded `EngineProc` into `LiveRun`). All runs are stopped at
    teardown."""
    procs: list[LiveRun] = []

    def make(job: dict | None = None, stub_env: dict | None = None) -> LiveRun:
        defaults = {"run_id": "e2e", "iterations": 12,
                    "max_approaches": 3, "on_complete": "idle",
                    # Task 014 (#224): see `live`'s own fixture above.
                    "operator_input_needed_pause": False}
        e = LiveRun(tmp_path, {**defaults, **(job or {})}, stub_env)
        procs.append(e)
        return e

    yield make
    for e in procs:
        e.stop()
