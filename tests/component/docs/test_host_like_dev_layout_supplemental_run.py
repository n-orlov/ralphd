"""Task cure-01-01-2 (Task 018 criterion 3): the `browser`, `docker`,
dev-layout and `nightly`-marked nodes were covered by NOTHING -- neither the
fast/smoke sweep (task 018) nor the Jenkinsfile's `docker`/
`browser` lanes nor its nightly dev-layout cells, since every cell calls
`scripts/host_like_dev_layout.sh` with no override at all, and that script's
own default (`fast`) selection never touched them.

These checks are cheap: a stub interpreter intercepts every subprocess this script would
otherwise spawn, so no real pytest run, pip install or network fetch ever happens here. (The
nightly cells are gone: `tests/component/docs/test_host_like_dev_layout_mechanics.py` holds the
script's other mechanics, and the install variants of the L2 harness check what the layout
guarantees about an installed ralphd.)
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from tests import tier_dump, tier_layers

# This module reads the whole-tree `--collect-only` session (tier_layers.collect_membership): its
# tests carry that session's own bound, not the global 120 s per-test timeout.
pytestmark = pytest.mark.timeout(tier_layers.COLLECT_TEST_TIMEOUT_S)

REPO = Path(__file__).resolve().parent.parent.parent.parent
SCRIPT = REPO / "scripts" / "host_like_dev_layout.sh"
CI_PIPELINE = REPO / "Jenkinsfile"

_PIP_CACHE_ENV = {
    "HOST_LIKE_DEV_LAYOUT_PIP_CACHE_DIR": "/tmp/host-like-dev-layout-pip-cache-supp-test",
}

_SUPPLEMENTAL_MARKER_EXPR = "not fast and not smoke and not docker and not browser"


def _run(args, extra_env=None, timeout=60):
    env = dict(os.environ)
    env.update(_PIP_CACHE_ENV)
    # Regression fix: this test process runs *inside*
    # `scripts/host_like_dev_layout.sh` itself when the nightly cell's own
    # "unset"-mode dev-layout matrix cells set
    # HOST_LIKE_DEV_LAYOUT_PYTHONUSERBASE_MODE=unset for the WHOLE
    # container before invoking that script's `-m fast` primary pass --
    # this module is part of that same `-m fast` selection, so `os.environ`
    # above already carries that ambient value. Every nested invocation of
    # the script THIS module tests must default to a clean slate on that
    # var regardless of what the OUTER, already-running invocation was
    # started with -- a caller that wants a specific mode says so
    # explicitly via `extra_env`, which re-applies below and always wins.
    env.pop("HOST_LIKE_DEV_LAYOUT_PYTHONUSERBASE_MODE", None)
    # Likewise the results directory: the nightly cell sets it for the whole cell,
    # so this process inherits it, and the nested script runs under test must
    # start from a clean slate unless a case names it in `extra_env`.
    env.pop("HOST_LIKE_DEV_LAYOUT_ALLURE_DIR", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
    )


# --- stub interpreter: intercepts every subprocess this script spawns ------
# Every real pytest run, `pip install` and interpreter probe this script
# makes goes through "$PY" -- pointing PYTHON at this stub means NONE of them
# ever really execute, so a whole invocation of this script costs
# milliseconds, not the minutes a real fast-tier (let alone a real
# supplemental) pass would cost.
_STUB_INTERPRETER = r"""#!/usr/bin/env bash
printf 'HOME=%s\tPYTHONUSERBASE=%s\tPATH=%s\tARGS=%s\n' \
  "${HOME:-}" "${PYTHONUSERBASE:-<unset>}" "${PATH:-}" "$*" >> '__LOG__'
case "$*" in
  *ENABLE_USER_SITE*)   exit 0 ;;
  *EXTERNALLY-MANAGED*) printf '%s\n' '__MARKER__'; exit 0 ;;
  *getuserbase*)        printf '%s\n' "${HOME:-}/.local"; exit 0 ;;
  *"import ralphd"*)    printf '%s\n' '__REPO__/src/ralphd/__init__.py'; exit 0 ;;
  *"-m pytest"*"__FAIL_ON__"*) exit 1 ;;
  *) exit 0 ;;
esac
"""


def _stub_interpreter(tmp_path, fail_on="NEVER_MATCHES_ANYTHING_XYZ"):
    """Write the stub interpreter; return (its path, its log path)."""
    log = tmp_path / "stub-interpreter.log"
    marker = tmp_path / "no-such-marker"
    stub = tmp_path / "stub-python3"
    stub.write_text(
        _STUB_INTERPRETER.replace("__LOG__", str(log))
        .replace("__MARKER__", str(marker))
        .replace("__REPO__", str(REPO))
        .replace("__FAIL_ON__", fail_on)
    )
    stub.chmod(0o755)
    return stub, log


def _pytest_invocations(log):
    """Every logged call whose ARGS actually invoked `-m pytest`, as a list
    of field dicts, in call order."""
    out = []
    for line in log.read_text().splitlines():
        fields = dict(field.split("=", 1) for field in line.split("\t"))
        if "-m pytest" in fields.get("ARGS", ""):
            out.append(fields)
    return out


@pytest.mark.parametrize(
    "mode_env",
    [
        pytest.param(None, id="exported-default-mode"),
        pytest.param(
            {"HOST_LIKE_DEV_LAYOUT_PYTHONUSERBASE_MODE": "unset"}, id="unset-mode"
        ),
    ],
)
def test_the_true_default_invocation_runs_a_primary_and_a_supplemental_pass(
    tmp_path, mode_env
):
    """The exact shape the nightly dev-layout cell calls this script
    with: no HOST_LIKE_DEV_LAYOUT_TIER override, no pytest args of its own.
    Both PYTHONUSERBASE_MODE branches must add the second pass, and both
    pytest invocations must share the same $HOME, PYTHONUSERBASE handling
    and console-script PATH -- the supplemental pass reuses the primary's
    already-built environment rather than deriving its own."""
    stub, log = _stub_interpreter(tmp_path)
    extra_env = {"PYTHON": str(stub)}
    if mode_env:
        extra_env.update(mode_env)

    result = _run([], extra_env=extra_env, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "host_like_dev_layout.sh: pytest tier selection: -m fast" in result.stdout
    assert (
        "host_like_dev_layout.sh: default invocation -- also running every"
        in result.stdout
    ), result.stdout
    assert f"-m {_SUPPLEMENTAL_MARKER_EXPR}" in " ".join(result.stdout.split())

    calls = _pytest_invocations(log)
    assert len(calls) == 2, calls
    primary = [c for c in calls if "-q -m fast" in c["ARGS"]]
    supplemental = [c for c in calls if _SUPPLEMENTAL_MARKER_EXPR in c["ARGS"]]
    assert len(primary) == 1, calls
    assert len(supplemental) == 1, calls
    primary, supplemental = primary[0], supplemental[0]

    assert primary["HOME"] == supplemental["HOME"] != ""
    assert primary["PATH"] == supplemental["PATH"] != ""
    assert primary["PATH"].split(os.pathsep)[0] == supplemental["PATH"].split(
        os.pathsep
    )[0]
    if mode_env:
        assert primary["PYTHONUSERBASE"] == "<unset>", primary
        assert supplemental["PYTHONUSERBASE"] == "<unset>", supplemental
    else:
        assert primary["PYTHONUSERBASE"] == supplemental["PYTHONUSERBASE"], (
            primary,
            supplemental,
        )
        assert primary["PYTHONUSERBASE"] not in ("", "<unset>"), primary


def test_the_default_mode_case_ignores_an_ambient_pythonuserbase_mode_override(
    tmp_path, monkeypatch
):
    """Regression pin for the nightly `unset`-mode dev-layout matrix cells
    (`docker run -e HOST_LIKE_DEV_LAYOUT_PYTHONUSERBASE_MODE=unset`): that
    env var is set for the WHOLE container, so it is already present in
    `os.environ` when this module's own `-m fast` run executes inside it --
    including for this exact test process. Before `_run`'s fix (popping
    that var before applying any caller-supplied `extra_env`), a caller
    that supplied no override of its own (like the sibling parametrized
    test's "exported-default-mode" case) silently inherited that ambient
    value instead of exercising the script's own true default, because
    `_run` built the child's environment from `dict(os.environ)` with
    nothing stripped. This test reproduces exactly that ambient condition
    (`monkeypatch.setenv`, no override supplied) and asserts the nested
    script invocation still resolves to "exported" mode regardless -- it
    fails at 9b72b700 (where `_run` copied `os.environ` unstripped) and
    passes once `_run` pops the var first."""
    monkeypatch.setenv("HOST_LIKE_DEV_LAYOUT_PYTHONUSERBASE_MODE", "unset")
    stub, log = _stub_interpreter(tmp_path)
    extra_env = {"PYTHON": str(stub)}

    result = _run([], extra_env=extra_env, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr

    calls = _pytest_invocations(log)
    primary = [c for c in calls if "-q -m fast" in c["ARGS"]]
    assert len(primary) == 1, calls
    assert primary[0]["PYTHONUSERBASE"] not in ("", "<unset>"), primary[0]


@pytest.mark.parametrize(
    "extra_args, extra_env",
    [
        ([], {"HOST_LIKE_DEV_LAYOUT_TIER": "fast"}),
        (["some/targeted/probe.py"], {}),
        (["--collect-only"], {}),
    ],
    ids=["explicit-tier-even-if-fast", "targeted-node", "collect-only-flag"],
)
def test_explicit_tier_targeted_or_collect_only_invocations_skip_the_supplemental_pass(
    tmp_path, extra_args, extra_env
):
    """Criterion (2): naming an explicit tier, or passing any pytest argument
    of the caller's own, retains exactly the requested selection -- one
    pytest invocation, never a second whole-suite-outside-fast pass bolted
    on behind the caller's back."""
    stub, log = _stub_interpreter(tmp_path)
    env = {"PYTHON": str(stub)}
    env.update(extra_env)

    result = _run(extra_args, extra_env=env, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "default invocation -- also running every" not in result.stdout

    calls = _pytest_invocations(log)
    assert len(calls) == 1, calls


def test_a_failing_supplemental_pass_makes_the_script_exit_nonzero(tmp_path):
    """Criterion (1): "returning nonzero if either run fails" -- here the
    primary (`-q -m fast`, no extra args) trivially succeeds under the stub,
    and only the supplemental pass is made to fail."""
    stub, log = _stub_interpreter(tmp_path, fail_on="not fast and not smoke")

    result = _run([], extra_env={"PYTHON": str(stub)}, timeout=60)
    assert result.returncode != 0, result.stdout + result.stderr

    calls = _pytest_invocations(log)
    assert len(calls) == 2, calls
    # The post-run skill-survival report still runs -- STATUS is not
    # swallowed, but it also does not short-circuit the rest of the script.
    assert "SURVIVED the run" in result.stdout, result.stdout


def test_a_failing_primary_pass_still_runs_the_supplemental_pass_and_stays_nonzero(
    tmp_path,
):
    """The other direction: the primary `-m fast` run fails; the
    supplemental pass still runs (both are always attempted), and the
    overall exit stays nonzero even though the supplemental pass itself
    "succeeds" under the stub."""
    stub, log = _stub_interpreter(tmp_path, fail_on="-q -m fast")

    result = _run([], extra_env={"PYTHON": str(stub)}, timeout=60)
    assert result.returncode != 0, result.stdout + result.stderr

    calls = _pytest_invocations(log)
    assert len(calls) == 2, calls


def test_the_supplemental_marker_expression_is_the_scripts_own_constant():
    """Pin the exact string used by both the script's echoed report and its
    actual `-m` invocation to one source: `SUPPLEMENTAL_TIER_MARKER` in the
    script body, matching this module's own copy above."""
    text = SCRIPT.read_text()
    assert (
        f'SUPPLEMENTAL_TIER_MARKER="{_SUPPLEMENTAL_MARKER_EXPR}"' in text
    ), text[: text.index("set -euo pipefail")]
    assert text.count("$SUPPLEMENTAL_TIER_MARKER") >= 2, (
        "the constant must be used by both the echoed report and the actual"
        " -m invocation, not hand-copied twice"
    )
    assert '[ "$RUN_SUPPLEMENTAL_TIER" -eq 1 ]' in text
    assert 'DEV_LAYOUT_TIER_WAS_UNSET' in text


def test_the_header_documents_the_supplemental_default_run():
    """Criterion (3): the script's own documentation must accurately
    describe the supplemental run -- what triggers it, what it selects, and
    what disables it."""
    text = SCRIPT.read_text()
    header = text[: text.index("set -euo pipefail")]
    prose = " ".join(
        line.lstrip().lstrip("#").strip() for line in header.splitlines()
    )
    prose = " ".join(prose.split())
    assert "SECOND pytest" in prose, prose[-3000:]
    assert _SUPPLEMENTAL_MARKER_EXPR in prose, prose[-3000:]
    assert "nightly" in prose
    assert "Jenkinsfile" in prose
    assert "disables the" in prose and "supplemental pass" in prose, prose[-3000:]


def test_the_supplemental_expression_selects_exactly_what_fast_docker_and_browser_leave_out(tmp_path):
    """Criterion (2)'s collection proof: every collected node belongs to
    exactly one of fast/docker/browser/"the supplemental leftover" (`smoke`
    is a subset of `fast`, so it adds nothing to the partition) -- so the
    Jenkinsfile (`-m docker`, `-m browser`) plus this script's own
    `-m fast` plus its new supplemental pass leaves nothing uncovered, with
    no double-count either."""

    # Task 019's CI sweep (nightly.yml run 36217143565, dev-layout cells,
    # sha 90925bcb): this module carries no docker/browser/nightly marker,
    # so it runs for real inside every dev-layout container too -- and those
    # containers deliberately have NO `.venv` (that absence is the whole
    # point of the PYTHONUSERBASE-mode axis; see this repo's own dev-layout
    # docs). A hardcoded `.venv/bin/python` therefore does not exist there
    # (`bash: line 1: .venv/bin/python: No such file or directory`, exit
    # 127) even though it happens to exist in a normal developer checkout.
    # Use `sys.executable` instead, exactly like `test_tier_budgets.py`'s
    # own recursive `--collect-only` child does -- the interpreter already
    # running this test process is always the right one to recurse with.
    #
    # One collection, not five: five serial full-tree `--collect-only`
    # children (total, fast, docker, browser, leftover) sat close to the
    # global per-test timeout on a loaded CI agent and crossed it there,
    # killing an xdist worker mid-test (the Fast lane then ran into its own
    # internal kill) and a whole dev-layout cell. The child now collects
    # once and reports each node's marker names (`item.iter_markers()`,
    # exactly what pytest's own `-m` deselection matches against, read
    # after every `pytest_collection_modifyitems` -- conftest's tier
    # stamping included -- has run), and pytest's own expression evaluator
    # applies each `-m` expression to those names here.
    #
    # The suite's one shared collection now: tests/tier_layers.collect_membership is the cached
    # `--collect-only` session (tests/tier_dump.py) the shim guard, the tier budgets, the shard
    # plan and the gate guard already read. This node used to start a second whole-tree
    # collection of its own under a private 60 s cap, which a loaded single-agent default build
    # crossed (branch build 19, component-05). The markers it reports are the tier and layer
    # names, a superset of every name `_SUPPLEMENTAL_MARKER_EXPR`, `fast`, `docker` and
    # `browser` mention, read after every collection hook, as before.
    from _pytest.mark.expression import Expression

    referenced = {"fast", "smoke", "docker", "browser"}
    assert referenced <= tier_dump._NAMES
    rows = [set(names) for names in tier_layers.collect_membership(REPO).values()]

    def _collected_count(marker_expr):
        expr = Expression.compile(marker_expr)
        return sum(1 for names in rows if expr.evaluate(lambda name, _n=names, **kw: name in _n))

    total = len(rows)
    fast = _collected_count("fast")
    docker = _collected_count("docker")
    browser = _collected_count("browser")
    leftover = _collected_count(_SUPPLEMENTAL_MARKER_EXPR)

    assert leftover > 0, "nothing left for the supplemental pass to cover"
    assert fast + docker + browser + leftover == total, (
        fast,
        docker,
        browser,
        leftover,
        total,
    )

    # The docker and browser nodes live in tests/e2e/ and run as the full matrix's shards: the gate
    # takes the `gate` ones, the extended plan (ci/extended-plan.json, run by ci/jenkins-tier.sh's
    # extended arm) the rest: `e2e and not gate and not browser` the docker nodes, `browser and not
    # gate` the browser ones.
    ci_text = (REPO / "ci" / "extended-plan.json").read_text() + (REPO / "ci" / "jenkins-tier.sh").read_text()
    assert '"marker": "e2e and not gate and not browser"' in ci_text
    assert '"marker": "browser and not gate"' in ci_text
    assert "\n  extended)\n" in ci_text


@pytest.mark.parametrize(
    "mode_env",
    [
        pytest.param(None, id="exported-default-mode"),
        pytest.param(
            {"HOST_LIKE_DEV_LAYOUT_PYTHONUSERBASE_MODE": "unset"}, id="unset-mode"
        ),
    ],
)
def test_the_results_directory_is_given_to_both_pytest_invocations(tmp_path, mode_env):
    """The nightly cells set HOST_LIKE_DEV_LAYOUT_ALLURE_DIR to the directory their
    cell containers mount from the workspace: the primary pass and the supplemental
    pass must each be handed it, as the single token `--alluredir=<dir>`."""
    stub, log = _stub_interpreter(tmp_path)
    results = "/allure-results-probe"
    extra_env = {"PYTHON": str(stub), "HOST_LIKE_DEV_LAYOUT_ALLURE_DIR": results}
    if mode_env:
        extra_env.update(mode_env)

    result = _run([], extra_env=extra_env, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr

    calls = _pytest_invocations(log)
    assert len(calls) == 2, calls
    for call in calls:
        assert f"--alluredir={results}" in call["ARGS"].split(), call


def test_no_results_directory_means_no_alluredir_argument(tmp_path):
    stub, log = _stub_interpreter(tmp_path)

    result = _run([], extra_env={"PYTHON": str(stub)}, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr

    calls = _pytest_invocations(log)
    assert len(calls) == 2, calls
    assert all("--alluredir" not in call["ARGS"] for call in calls), calls
