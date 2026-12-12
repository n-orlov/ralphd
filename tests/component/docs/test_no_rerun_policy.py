"""There is no rerun policy: nothing reruns a failing test, and nothing configures one.

The `flaky_infra` marker and the one-rerun hook that backed it are gone, and so is the
`pytest-rerunfailures` dev dependency. This module reads the sources: the marker is not registered,
the dev extra lists no rerun plugin, no global rerun option is set in pyproject or the CI scripts,
and the pty and signal nodes live in e2e without the marker. The nodes that run a child pytest to
prove that a planted failing node fails once whatever markers it carries are
tests/e2e/test_no_rerun_policy_child_pytest.py.

CI's one retry of a whole node block on another agent (the Jenkinsfile's twoTries) is not a test rerun:
it runs a stage's whole session again on another agent, and a stage that passes only there is reported as
retried in the CI summary and on the build page (tests/component/docs/test_jenkinsfile_gate_guard.py).
"""
from __future__ import annotations

import re
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent.parent


def test_the_marker_is_not_registered_and_the_dev_extra_does_not_list_rerunfailures():
    cfg = tomllib.loads((REPO / "pyproject.toml").read_text())
    markers = cfg["tool"]["pytest"]["ini_options"]["markers"]
    assert not any(m.startswith("flaky_infra") for m in markers)
    dev = cfg["project"]["optional-dependencies"]["dev"]
    assert not any("rerunfailures" in d for d in dev)


def test_no_global_reruns_in_pyproject_or_the_ci_pipeline():
    pattern = re.compile(r"--reruns|reruns\s*=|--only-rerun|rerunfailures", re.I)
    cfg = (REPO / "pyproject.toml").read_text()
    ini = tomllib.loads(cfg)["tool"]["pytest"]["ini_options"]
    assert not pattern.search(str(ini.get("addopts", "")))
    assert "reruns" not in ini
    ci = [REPO / "Jenkinsfile", *sorted((REPO / "ci").glob("jenkins-*.sh"))]
    assert len(ci) > 1
    for path in ci:
        assert not re.search(r"--reruns|--only-rerun", path.read_text()), path.name
    # the shared conftest holds neither a rerun hook nor the Allure stamp that served it
    conftest = (REPO / "tests" / "conftest.py").read_text()
    assert "flaky" not in conftest
    assert "rerun" not in conftest.lower()


def test_the_two_pty_and_signal_nodes_live_in_e2e_without_the_marker():
    for module, name in (
        ("test_cli_logs_pty_termios.py", "test_sigint_restores_termios_mode"),
        ("test_cli_logs_signal.py",
         "test_sigint_during_follow_exits_clean_no_traceback"),
    ):
        assert not (REPO / "tests" / "component" / "cli" / module).exists(), module
        text = (REPO / "tests" / "e2e" / module).read_text()
        m = re.search(r"((?:@[^\n]+\n)*)def " + name + r"\(", text)
        assert m, (module, name)
        assert "flaky" not in m.group(1), (module, name)


# ---------------------------------------------------------------------------
# A node's own `flaky` markers (direct, class, module) reach the plugin exactly as
# written: the hook neither puts a marker in front of them, nor widens, narrows or
# removes them. The child has the rerun plugin off, so each node also fails once.
# ---------------------------------------------------------------------------
