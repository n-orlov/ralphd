"""mockagent answers every hat natively on each of its three front-ends, and the engine takes
that hat's next transition.

One node per (front-end, hat): a real engine runs with the hat under test on the front-end
(pi, Claude Code driven through the real claude_agent_sdk, or `codex exec --json`), every
other hat on mockagent's pi front-end, and the scenario file of the same name from the shared
scenario directory. Each node asserts the transition from the run's own record
(events.jsonl, tasks.json, status.json), and from mockagent's observation log that mockagent
itself answered the hat: every reply came from the mockagent process the log names, and no
program measured starting below any invocation (the log's `exec` lines) is a stub program.
A last node proves that measurement: a scenario that runs a stub program below mockagent is
caught by the same check.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import ralphd.testing.mockagent as mockagent_pkg
from ralphd.testing.mockagent import dsl, observe
from ralphd.testing.mockagent.__main__ import write_launchers
from tests.event_wait import wait_for_event
from tests.flowlib import events, flow_steps, status, tasks, wait_engine_exit

REPO = Path(__file__).resolve().parents[3]
FRONTENDS = ("pi", "claude", "codex")
HATS = ("planning", "worker", "verify", "review", "plan_review", "verdict_gate", "steer",
        "reflect", "router", "brief")
HARNESS = {"pi": "pi", "claude": "claude-code", "codex": "codex"}
MODEL = {"pi": None, "claude": "anthropic/claude-sonnet-5-5", "codex": "aigw-openai/gpt-5"}
STUB_DIRS = ("stub-pi", "stub-claude", "stub-codex")
STUB_ROOTS = tuple(str((REPO / "tests" / d).resolve()) for d in STUB_DIRS)
MOCKAGENT = str(Path(mockagent_pkg.__file__).resolve().parent)

# Job settings that make a hat reachable on the default path.
HAT_JOB = {
    "plan_review": {"peer_plan_review": True},
    "verify": {"vigilant": True},
    "verdict_gate": {"peer_verdict_gate": True},
    "reflect": {"reflect": True},
    "router": {"route_task_selection": True},
    "brief": {"prd_brief": True, "vigilant": True},
}


def _engine(engine_factory, tmp_path, frontend: str, hat: str):
    bindir = tmp_path / "mockagent-bin"
    write_launchers(str(bindir))
    path = os.pathsep.join([str(bindir), str(Path(sys.executable).parent),
                            *os.environ["PATH"].split(os.pathsep)])
    job = {"run_id": f"ma-{frontend}-{hat}", "on_complete": "exit", "max_approaches": 1,
           "iterations": 30, **HAT_JOB.get(hat, {})}
    if frontend != "pi":
        job["harnesses"] = {hat: HARNESS[frontend]}
        job["models"] = {hat: MODEL[frontend]}
    env = {"PATH": path, "MOCKAGENT_SCENARIO": f"hat-{hat}",
           "RALPHD_CLAUDE_CLI_PATH": str(bindir / "claude"),
           "RALPHD_CODEX_CLI_PATH": str(bindir / "codex"),
           # the codex wrapper refuses to start without a gateway profile; these are
           # placeholders that name nothing (mockagent never opens a connection)
           "AWS_BEARER_TOKEN_BEDROCK": "mockagent-placeholder",
           "AIGW_OPENAI_BASE_URL": "http://127.0.0.1:9"}
    return engine_factory(job=job, stub_env=env), path


def _observed(run) -> list[dict]:
    return observe.read(str(run.run_dir / ".mockagent-observed.jsonl"))


def _hat_calls(run, hat: str) -> list[dict]:
    return [r for r in _observed(run) if r["hat"] == hat]


def stub_execs(invocations: list[dict]) -> list[dict]:
    """The measured `exec` lines whose program, or a file in whose argv, is a stub program."""
    def is_stub(path: str) -> bool:
        return any(path == root or path.startswith(root + os.sep) for root in STUB_ROOTS)
    return [e for inv in invocations for e in inv["execs"]
            if is_stub(e["program"]) or any(is_stub(f) for f in e["files"])]


def _assert_mockagent_answered(run, frontend: str, hat: str, env_path: str) -> None:
    calls = _hat_calls(run, hat)
    assert calls, f"mockagent never saw a {hat} prompt: {_observed(run)}"
    assert {c["frontend"] for c in calls} == {frontend}, calls
    everything = _observed(run)
    log = str(run.run_dir / ".mockagent-observed.jsonl")
    assert observe.orphans(log) == []
    # mockagent answered: each invocation's reply was written by mockagent's own emitter, in
    # the very process the invocation line names, from the installed mockagent package.
    for inv in everything:
        assert inv["program"] == MOCKAGENT, inv
        assert inv["answers"], f"no reply recorded for {inv['hat']}: {inv}"
        assert all(a["pid"] == inv["pid"] and a["program"] == MOCKAGENT
                   and a["answered_by"] == "mockagent" for a in inv["answers"]), inv
    # and no stub program ran below it, as measured by the exec lines
    assert stub_execs(everything) == []
    if hat in ("worker", "steer"):  # these scenarios' worker runs a shell: the measurement is live
        workers = _hat_calls(run, "worker")
        assert any(e["via"] == "spawn" and e["program"].endswith("sh")
                   for c in workers for e in c["execs"]), workers
    # nor could one: none is on the PATH the engine gave its hats, and no argv names one
    for d in STUB_DIRS:
        assert d not in env_path
        assert all(d not in " ".join(r["argv"]) for r in everything)
    assert all(r["env"].get("MOCKAGENT_SCENARIO") == f"hat-{hat}" for r in everything)


def _steps(run):
    return flow_steps(run)


def _first(steps, prefix, start=0):
    for i in range(start, len(steps)):
        if steps[i].startswith(prefix):
            return i
    raise AssertionError(f"no step starting {prefix!r} after {start}: {steps}")


def _check_planning(run):
    steps = _steps(run)
    i = _first(steps, "iteration:planning")
    _first(steps, "iteration:worker", i)
    titles = sorted(t["title"] for t in tasks(run))
    assert titles == ["mockagent planned one", "mockagent planned three",
                      "mockagent planned two"], titles


def _check_plan_review(run):
    steps = _steps(run)
    i = _first(steps, "iteration:plan_review")
    j = _first(steps, "iteration:planning", i)          # the revision the objection asked for
    k = _first(steps, "iteration:plan_review", j)       # the second review ...
    _first(steps, "iteration:worker", k)                # ... approves, so work begins
    assert len(_hat_calls(run, "planning")) == 2


def _check_worker(run):
    done = [t for t in tasks(run)]
    assert done and all(t["status"] in ("completed", "validated") for t in done), done
    for t in done:
        out = run.workspace / "out" / f"task-{t['id']}.txt"
        assert out.read_text().startswith("ma-"), out
    _first(_steps(run), "iteration:review")                # the worker's next transition


def _check_verify(run):
    ts = tasks(run)
    assert all(t["status"] == "validated" for t in ts), ts
    assert any(t.get("validationAttempts", 0) >= 1 for t in ts), ts
    assert len(_hat_calls(run, "verify")) >= len(ts) + 1   # one rejection, then every task


def _check_review(run):
    steps = _steps(run)
    i = _first(steps, "iteration:review")
    _first(steps, "verdict:review:verified@1", i)
    assert status(run)["state"] == "succeeded"


def _check_verdict_gate(run):
    steps = _steps(run)
    i = _first(steps, "iteration:review")
    j = _first(steps, "iteration:verdict_gate", i)
    _first(steps, "state:succeeded", j)


def _check_steer(run):
    steps = _steps(run)
    i = _first(steps, "steering:received")
    j = _first(steps, "iteration:steer", i)
    _first(steps, "steer:settled:True", j)
    _first(steps, "steering:consumed", j)


def _check_reflect(run):
    steps = _steps(run)
    i = _first(steps, "state:finishing")
    j = _first(steps, "iteration:reflect", i)
    _first(steps, "state:succeeded", j)
    base = run.run_dir / "artifacts" / "reflection"
    assert (base / "report.md").read_text().startswith("# Reflection report")
    assert (base / "suggestions.diff").exists()


def _check_router(run):
    decisions = [e for e in events(run) if e.get("type") == "router.decision"]
    assert decisions, "the engine never asked the router"
    first = decisions[0]
    assert first.get("fallback") is False, first
    assert "002" in json.dumps(first), first
    worker_ids = [r["task_id"] for r in _hat_calls(run, "worker")]
    assert worker_ids[0] == "002", worker_ids          # the router's pick, not plan order


def _check_brief(run):
    generated = [e for e in events(run) if e.get("type") == "prd_brief.generated"]
    assert len(generated) == 1, generated         # one PRD content, one summary
    assert generated[0]["words"] >= 100, generated
    assert (run.run_dir / "prd-brief.md").read_text().startswith("### Goal")
    meta = json.loads((run.run_dir / "prd-brief.json").read_text())
    assert meta["status"] == "ok" and meta["sha256"] == generated[0]["sha256"], meta
    assert len(_hat_calls(run, "brief")) == 1
    prompts = {p.parent.name: p.read_text()
               for p in (run.run_dir / "iterations").glob("*/prompt.md")}
    carrying = [n for n, text in prompts.items() if "## The big picture: PRD brief" in text]
    for text in prompts.values():
        has = "## The big picture: PRD brief" in text
        is_worker_or_verify = "Role: Worker" in text or "Role: Verifier" in text
        assert has == is_worker_or_verify, text[:400]
        if has:
            assert "#### Requirement map" in text
            assert text.index("## The big picture") < text.index("## Job context")
    assert carrying, sorted(prompts)


CHECKS = {"planning": _check_planning, "worker": _check_worker, "verify": _check_verify,
          "review": _check_review, "plan_review": _check_plan_review,
          "verdict_gate": _check_verdict_gate, "steer": _check_steer,
          "reflect": _check_reflect, "router": _check_router, "brief": _check_brief}


@pytest.mark.parametrize("hat", HATS)
@pytest.mark.parametrize("frontend", FRONTENDS)
def test_mockagent_answers_the_hat_and_the_engine_takes_its_next_transition(
        engine_factory, tmp_path, frontend, hat):
    run, env_path = _engine(engine_factory, tmp_path, frontend, hat)
    if hat == "steer":
        run.wait_api()
        wait_for_event(lambda: any(e.get("type") == "iteration.start" and
                                   e.get("phase") == "worker" for e in events(run)) or None,
                       what="the held worker iteration to start")
        code, res = run.api("POST", "/steering", {"message": "settle me", "name": "ma"})
        assert code == 202, res
        (run.run_dir / "release").write_text("")
    assert wait_engine_exit(run, timeout=90) == 0
    assert status(run)["state"] == "succeeded", status(run)
    CHECKS[hat](run)
    _assert_mockagent_answered(run, frontend, hat, env_path)
    assert dsl.load(f"hat-{hat}").expect["state"] == "succeeded"


def test_the_no_stub_check_catches_a_stub_program_run_below_mockagent(tmp_path):
    """The check the 27 nodes use is a measurement: a worker scenario that runs the codex stub
    (by absolute path, through nested shells, through `env`, and by relative path from the repo)
    is caught by it, and one that runs no stub is not."""
    stub = REPO / "tests" / "stub-codex" / "codex"
    runs = [f"{stub} --version", f"sh -c 'bash -c \"{stub} --version\"'",
            f"env {stub} --version", f"cd {REPO} && tests/stub-codex/codex --version"]
    run_dir, ws = tmp_path / "run", tmp_path / "ws"
    run_dir.mkdir()
    ws.mkdir()
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("RALPHD_", "MOCKAGENT_", "STUB_"))}
    env.update(RALPHD_RUN_DIR=str(run_dir), RALPHD_WORKSPACE_DIR=str(ws),
               MOCKAGENT_FRONTEND="pi", PYTHONPATH=str(REPO / "src"))
    prompt = "Role: Worker\n\n## Task assigned this iteration\n\n- **id**: 001\n"
    for i, command in enumerate([*runs, "echo no stub here"]):
        scenario = tmp_path / f"s{i}.yaml"
        scenario.write_text(json.dumps({"name": f"s{i}", "phases": {"worker": [
            {"tool_call": {"name": "bash", "args": {"command": command}, "run": True}},
            {"claim": "complete"}]}}))
        log = tmp_path / f"observed-{i}.jsonl"
        out = subprocess.run([sys.executable, "-m", "ralphd.testing.mockagent"], input=prompt,
                             capture_output=True, text=True, timeout=60, cwd=ws,
                             env={**env, "MOCKAGENT_SCENARIO": str(scenario),
                                  "MOCKAGENT_OBSERVE": str(log)})
        assert out.returncode == 0, out.stderr
        invocations = observe.read(str(log))
        inv = invocations[0]        # the worker scenario's own invocation
        assert inv["answers"] and inv["execs"], inv
        caught = stub_execs([inv])
        if command.startswith("echo"):
            assert caught == [], caught
            assert len(invocations) == 1, invocations
        else:
            assert caught, (command, inv["execs"])
            # the stub is a shim over mockagent: it hands its invocation to a second mockagent
            assert len(invocations) == 2 and invocations[1]["program"] == inv["program"]
            assert "codex-cli" in out.stdout          # the stub really ran and answered
