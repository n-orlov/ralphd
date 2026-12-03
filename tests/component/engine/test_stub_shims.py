"""tests/stub-pi, tests/stub-claude and tests/stub-codex are shims over mockagent (PRD B.4).

Each shim turns the `STUB_*` variables of its environment into a mockagent scenario (a JSON
file whose `legacy.env` mapping carries them) and replaces itself with mockagent, which
serves the invocation. One delegation node per shim runs it with a `STUB_*` setting and reads
the proof from mockagent's observation log: the invocation line names the mockagent package
and the translated scenario file, whose `legacy.env` is exactly the `STUB_*` environment given,
the process that started is the one that answered, and the answer is mockagent's own. The same
check fails on a program that answers without mockagent, and on a shim that hands mockagent a
scenario that does not carry the setting. This module sets `STUB_*` by definition: it is the
one module the ratchet (tests/component/docs/test_stub_env_ratchet.py) exempts besides its
allowlist. tests/stub-docker is not a shim and is pinned to its launch-sha bytes.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import ralphd.testing.mockagent as mockagent_pkg
from ralphd.testing.mockagent import observe

REPO = Path(__file__).resolve().parents[3]
STUBS = REPO / "tests"
SHIMS = {"pi": STUBS / "stub-pi" / "pi", "claude": STUBS / "stub-claude" / "claude",
         "codex": STUBS / "stub-codex" / "codex"}
MOCKAGENT = str(Path(mockagent_pkg.__file__).resolve().parent)

# tests/stub-docker at the launch sha (SHA-256 of each file's bytes).
STUB_DOCKER_LAUNCH = {
    "docker": "cbcf318505f62519ceb4db11fc4f1bde21d95c6171dd65e01b6407a1008fa7e1",
    "live_engine_supervisor.py": "c4385a37ce5181a9495449b6c313376c76d29c0f995a11f5e30f3dc027f27f14",
}


def _env(tmp_path: Path, stub: dict[str, str]) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("STUB_", "MOCKAGENT_", "RALPHD_"))}
    env["MOCKAGENT_OBSERVE"] = str(tmp_path / "observed.jsonl")
    env["TMPDIR"] = str(tmp_path)
    env.update(stub)
    return env


def _run(program: list[str], tmp_path: Path, stub: dict[str, str], stdin: str = "",
         cwd: Path | None = None) -> tuple[subprocess.CompletedProcess, int]:
    """Run `program` to completion; return the result and the pid it ran as."""
    proc = subprocess.Popen(program, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, cwd=cwd or tmp_path,
                            env=_env(tmp_path, stub))
    out, err = proc.communicate(stdin, timeout=60)
    return subprocess.CompletedProcess(program, proc.returncode, out, err), proc.pid


def assert_served_by_mockagent(tmp_path: Path, frontend: str, pid: int,
                               stub: dict[str, str]) -> dict:
    """Mockagent's observation log shows one invocation of `frontend` that mockagent served
    with a scenario carrying exactly `stub`: the process that started is the one that
    answered, from the mockagent package, and the answer is mockagent's own."""
    log = str(tmp_path / "observed.jsonl")
    invocations = observe.read(log)
    assert len(invocations) == 1, f"expected one mockagent invocation, log: {invocations}"
    (inv,) = invocations
    assert inv["program"] == MOCKAGENT
    assert inv["frontend"] == frontend
    assert inv["pid"] == pid, "the shim must hand over its own process, not start another"
    assert inv["scenario"], "mockagent served the invocation with no scenario"
    doc = json.loads(Path(inv["scenario"]).read_text())
    assert doc["legacy"] == {"frontend": frontend, "env": stub}, doc
    assert inv["answers"], f"mockagent recorded no answer: {inv}"
    assert all(a["answered_by"] == "mockagent" and a["pid"] == pid and a["program"] == MOCKAGENT
               for a in inv["answers"]), inv["answers"]
    assert observe.orphans(log) == []
    return doc


# --- one delegation node per shim --------------------------------------------

def test_stub_pi_hands_the_invocation_to_mockagent_with_the_translated_scenario(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    stub = {"STUB_RUN_DIR": str(run_dir), "STUB_TASKS": "3"}
    proc, pid = _run([sys.executable, str(SHIMS["pi"])], tmp_path, stub,
                     stdin="# Role: Planner\n\nplan the work\n")
    assert proc.returncode == 0, proc.stderr
    assert_served_by_mockagent(tmp_path, "pi", pid, stub)
    # and what mockagent served is what the setting asked for: three tasks, not the default two
    proposal = json.loads((run_dir / "plan-proposal.json").read_text())
    assert [t["id"] for t in proposal["tasks"]] == ["001", "002", "003"]


def test_stub_claude_hands_the_invocation_to_mockagent_with_the_translated_scenario(tmp_path):
    stub = {"STUB_CLAUDE_VERSION": "9.8.7", "STUB_RUN_DIR": str(tmp_path)}
    proc, pid = _run([sys.executable, str(SHIMS["claude"]), "--version"], tmp_path, stub)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "9.8.7 (Claude Code)"
    assert_served_by_mockagent(tmp_path, "claude", pid, stub)


def test_stub_codex_hands_the_invocation_to_mockagent_with_the_translated_scenario(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    stub = {"STUB_CODEX_TEXT": "translated text", "STUB_RUN_DIR": str(tmp_path)}
    proc, pid = _run([sys.executable, str(SHIMS["codex"]), "exec", "--json", "-C", str(ws), "-"],
                     tmp_path, stub, stdin="hello", cwd=ws)
    assert proc.returncode == 0, proc.stderr
    assert "translated text" in proc.stdout
    assert_served_by_mockagent(tmp_path, "codex", pid, stub)


# --- the checks fail when mockagent did not serve it ---------------------------

ANSWERS_DIRECTLY = "import sys\nsys.stdin.read()\nprint('{}')\n"
UNTRANSLATED = (
    "import json, os, sys, tempfile\n"
    "path = os.path.join(tempfile.gettempdir(), 'untranslated.json')\n"
    "open(path, 'w').write(json.dumps({'name': 'x', 'legacy': {'frontend': 'pi', 'env': {}}}))\n"
    "os.environ['MOCKAGENT_SCENARIO'] = path\n"
    "os.environ['MOCKAGENT_FRONTEND'] = 'pi'\n"
    "os.execv(sys.executable, [sys.executable, '-m', 'ralphd.testing.mockagent'])\n")


def test_the_check_fails_on_a_shim_that_answers_without_mockagent(tmp_path):
    fake = tmp_path / "pi"
    fake.write_text(ANSWERS_DIRECTLY)
    stub = {"STUB_RUN_DIR": str(tmp_path), "STUB_TASKS": "3"}
    proc, pid = _run([sys.executable, str(fake)], tmp_path, stub, stdin="# Role: Planner\n")
    assert proc.returncode == 0
    with pytest.raises(AssertionError, match="expected one mockagent invocation"):
        assert_served_by_mockagent(tmp_path, "pi", pid, stub)


def test_the_check_fails_on_a_shim_whose_scenario_does_not_carry_the_setting(tmp_path):
    fake = tmp_path / "pi"
    fake.write_text(UNTRANSLATED)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    stub = {"STUB_RUN_DIR": str(run_dir), "STUB_TASKS": "3"}
    proc, pid = _run([sys.executable, str(fake)], tmp_path, stub, stdin="# Role: Planner\n")
    assert proc.returncode != 0 or not (run_dir / "plan-proposal.json").exists()
    with pytest.raises(AssertionError):
        assert_served_by_mockagent(tmp_path, "pi", pid, stub)


def test_the_scenario_alone_carries_the_setting_into_mockagent(tmp_path):
    """A STUB_* variable in the environment that the scenario does not carry is not honoured:
    the scenario is the only source of the knobs."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    scenario = tmp_path / "s.json"
    scenario.write_text(json.dumps({"name": "s", "legacy": {
        "frontend": "pi", "env": {"STUB_RUN_DIR": str(run_dir)}}}))
    proc, _ = _run([sys.executable, "-m", "ralphd.testing.mockagent"], tmp_path,
                   {"STUB_RUN_DIR": str(run_dir), "STUB_TASKS": "5",
                    "MOCKAGENT_SCENARIO": str(scenario), "MOCKAGENT_FRONTEND": "pi"},
                   stdin="# Role: Planner\n")
    assert proc.returncode == 0, proc.stderr
    tasks = json.loads((run_dir / "plan-proposal.json").read_text())["tasks"]
    assert len(tasks) == 2


# --- the shims run on a bare interpreter and stub-docker is untouched -----------

@pytest.mark.parametrize("frontend", sorted(SHIMS))
def test_a_shim_is_standard_library_only(frontend):
    source = SHIMS[frontend].read_text()
    imports = {line.split()[1].split(".")[0] for line in source.splitlines()
               if line.startswith(("import ", "from "))}
    assert imports <= set(sys.stdlib_module_names), imports - set(sys.stdlib_module_names)


def test_stub_docker_is_byte_identical_to_the_launch_sha():
    found = {name: hashlib.sha256((STUBS / "stub-docker" / name).read_bytes()).hexdigest()
             for name in STUB_DOCKER_LAUNCH}
    assert found == STUB_DOCKER_LAUNCH
