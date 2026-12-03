"""mockagent's scenario DSL, observation log and command line.

One test per DSL step (each asserts the step's own effect, so it fails when the step is absent
from the parser or from the executor), then the observation log's five fields, the shared
scenario directory, and docs/testing.md against the parser. Every agent is a real
`python -m ralphd.testing.mockagent` process driven over stdin and stdout.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from ralphd.testing.mockagent import dsl, observe
from ralphd.testing.mockagent.frontends import FRONTENDS, detect
from tests.event_wait import wait_for_event

REPO = Path(__file__).resolve().parents[3]
WORKER_PROMPT = ("Role: Worker\n\n## Task assigned this iteration\n\n- **id**: 007\n"
                 "- **title**: t\n")
STEP_EFFECTS = ("think", "tool_call", "file_edit", "claim", "fail", "hang", "ignore_signal",
                "emit_usage")


def _env(tmp_path: Path, scenario: dict | None, **extra) -> dict:
    run, ws, cfg = tmp_path / "run", tmp_path / "ws", tmp_path / "cfg"
    for d in (run, ws, cfg):
        d.mkdir(exist_ok=True)
    (cfg / "job.yaml").write_text('run_id: "r-1"\n')
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("RALPHD_", "MOCKAGENT_", "STUB_"))}
    env.update(RALPHD_RUN_DIR=str(run), RALPHD_CONFIG_DIR=str(cfg),
               RALPHD_WORKSPACE_DIR=str(ws), MOCKAGENT_FRONTEND="pi",
               PYTHONPATH=str(REPO / "src"), **extra)
    if scenario is not None:
        path = tmp_path / "scenario.yaml"
        path.write_text(yaml.safe_dump(scenario))
        env["MOCKAGENT_SCENARIO"] = str(path)
    return env


def _spawn(tmp_path: Path, steps: list, *, hat: str = "worker", prompt: str = WORKER_PROMPT,
           frontend: str = "pi", argv: tuple = ("-p", "--mode", "json"), cwd=None, **extra):
    env = _env(tmp_path, {"name": "t", "phases": {hat: steps}}, **extra)
    env["MOCKAGENT_FRONTEND"] = frontend
    proc = subprocess.Popen([sys.executable, "-m", "ralphd.testing.mockagent", *argv],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, env=env,
                            cwd=cwd or tmp_path / "ws")
    proc.stdin.write(prompt)
    proc.stdin.close()
    proc.stdin = None          # already closed: `communicate` must not flush it
    return proc


def _run(tmp_path: Path, steps: list, **kw) -> tuple[int, list[dict], str]:
    proc = _spawn(tmp_path, steps, **kw)
    out, err = proc.communicate(timeout=60)
    return proc.returncode, [json.loads(line) for line in out.splitlines()], err


def _final_text(events: list[dict]) -> str:
    msg = [e for e in events if e["type"] == "message_end"][-1]["message"]
    return [c for c in msg["content"] if c["type"] == "text"][-1]["text"]


def _first_message_end(proc) -> dict:
    for line in proc.stdout:
        ev = json.loads(line)
        if ev["type"] == "message_end":
            return ev
    raise AssertionError("the agent ended without a message_end")


# -- one test per DSL step -----------------------------------------------------------------

def test_the_dsl_has_exactly_the_eight_steps():
    assert dsl.STEP_KINDS == STEP_EFFECTS


def test_think_step_emits_a_thinking_block(tmp_path):
    rc, events, _ = _run(tmp_path, [{"think": "pondering task {task_id}"}])
    assert rc == 0
    deltas = [e["assistantMessageEvent"]["delta"] for e in events
              if e["type"] == "message_update"
              and e["assistantMessageEvent"]["type"] == "thinking_delta"]
    assert deltas == ["pondering task 007"]
    content = [e for e in events if e["type"] == "message_end"][-1]["message"]["content"]
    assert {"type": "thinking", "thinking": "pondering task 007"} in content


def test_tool_call_step_reports_a_call_and_its_result_and_can_really_run(tmp_path):
    rc, events, _ = _run(tmp_path, [
        {"tool_call": {"name": "bash", "args": {"command": "echo real-{task_id}"},
                       "run": True}},
        {"tool_call": {"name": "bash", "args": {"command": "exit 3"}, "run": "exit 3"}},
        {"tool_call": {"name": "lookup", "args": {"q": "x"}, "result": "canned answer"}}])
    assert rc == 0
    ends = [e for e in events if e["type"] == "tool_execution_end"]
    assert [(e["toolName"], e["isError"]) for e in ends] == [
        ("bash", False), ("bash", True), ("lookup", False)]
    assert ends[0]["result"].strip() == "real-007"
    assert ends[2]["result"] == "canned answer"
    starts = [e for e in events if e["type"] == "tool_execution_start"]
    assert starts[0]["args"] == {"command": "echo real-007"}


def test_file_edit_step_writes_the_workspace_file_and_commits_it(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    ident = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
             "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    subprocess.run(["git", "init", "-q", str(ws)], check=True)
    rc, events, _ = _run(tmp_path, [
        {"file_edit": {"path": "out/part-{task_id}.txt", "content": "run {run_id} v{visit}\n",
                       "commit": "{run_id}: task {task_id}"}}], **ident)
    assert rc == 0
    assert (ws / "out" / "part-007.txt").read_text() == "run r-1 v1\n"
    subject = subprocess.run(["git", "-C", str(ws), "log", "-1", "--format=%s"],
                             capture_output=True, text=True, check=True).stdout.strip()
    assert subject == "r-1: task 007"
    write = next(e for e in events if e["type"] == "tool_execution_end")
    assert write["toolName"] == "write" and "commit ok" in write["result"]


def test_claim_step_writes_the_hats_contract_payload(tmp_path):
    rc, events, _ = _run(tmp_path, [{"claim": "complete"}])
    assert rc == 0
    assert json.loads(_final_text(events).splitlines()[-1]) == {
        "verdict": "complete", "task_id": "007"}
    rc, events, _ = _run(tmp_path, [{"claim": {"verdict": "unsatisfiable", "reason": "no"}}])
    assert json.loads(_final_text(events).splitlines()[-1]) == {
        "verdict": "unsatisfiable", "reason": "no", "task_id": "007"}
    # a hat with no claim step still ends its turn, with no payload
    rc, events, _ = _run(tmp_path, [{"think": "x"}])
    assert "verdict" not in _final_text(events)


def test_fail_step_exits_non_zero_after_its_text(tmp_path):
    rc, events, _ = _run(tmp_path, [{"fail": {"exit": 7, "text": "the work failed"}}])
    assert rc == 7
    assert _final_text(events) == "the work failed"
    rc, _, _ = _run(tmp_path, [{"fail": None}])
    assert rc == 1


def _status_masks(pid: int) -> dict:
    out = {}
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        if line.startswith(("SigIgn", "SigCgt")):
            key, val = line.split(":")
            out[key] = int(val.strip(), 16)
    return out


def _bit(sig: int) -> int:
    return 1 << (sig - 1)


def test_hang_step_sends_traffic_then_never_ends_until_signalled(tmp_path):
    proc = _spawn(tmp_path, [{"hang": None}])
    try:
        assert _first_message_end(proc)["message"]["content"][-1]["text"] == "working on it"
        # past its traffic it is parked: alive, and with no way out but a signal
        wait_for_event(lambda: _status_masks(proc.pid)["SigCgt"] & _bit(signal.SIGTERM) or None,
                       what="the hang to install its signal handlers")
        assert proc.poll() is None
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=30) == 130
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    # the same steps without the hang end on their own
    rc, _, _ = _run(tmp_path, [{"think": "x"}])
    assert rc == 0


def test_hang_with_after_text_false_sends_nothing_first(tmp_path):
    proc = _spawn(tmp_path, [{"hang": {"after_text": False}}])
    try:
        wait_for_event(lambda: _status_masks(proc.pid)["SigCgt"] & _bit(signal.SIGTERM) or None,
                       what="the hang to install its signal handlers")
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=30)
        assert out == ""
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_ignore_signal_step_makes_a_later_hang_ignore_sigint_sigterm_and_sighup(tmp_path):
    ignoring = _spawn(tmp_path, [{"ignore_signal": True}, {"hang": None}])
    try:
        _first_message_end(ignoring)
        sigs = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
        mask = sum(_bit(s) for s in sigs)
        masks = wait_for_event(
            lambda: (m if (m := _status_masks(ignoring.pid))["SigIgn"] & mask == mask else None),
            what="the hang to ignore its signals")
        assert masks["SigCgt"] & _bit(signal.SIGTERM) == 0
        ignoring.send_signal(signal.SIGTERM)
        # delivered and ignored: it is still the same live process
        assert _status_masks(ignoring.pid)["SigIgn"] & mask == mask
        assert ignoring.poll() is None
    finally:
        ignoring.kill()
        ignoring.wait()
    # without the step the same hang catches SIGTERM instead of ignoring it
    plain = _spawn(tmp_path, [{"hang": None}])
    try:
        _first_message_end(plain)
        masks = wait_for_event(
            lambda: (m if (m := _status_masks(plain.pid))["SigCgt"] & _bit(signal.SIGTERM)
                     else None), what="the hang to install its handlers")
        assert masks["SigIgn"] & _bit(signal.SIGTERM) == 0
    finally:
        plain.kill()
        plain.wait()


def test_emit_usage_step_sets_the_usage_each_front_end_reports(tmp_path):
    steps = [{"emit_usage": {"input_tokens": 1234, "output_tokens": 56, "cost_usd": 0.5}},
             {"claim": "complete"}]
    _, events, _ = _run(tmp_path, steps)
    usage = [e for e in events if e["type"] == "message_end"][-1]["message"]["usage"]
    assert (usage["input"], usage["output"], usage["totalTokens"]) == (1234, 56, 1290)
    assert usage["cost"]["total"] == 0.5
    _, events, _ = _run(tmp_path, steps, frontend="codex", argv=("exec", "--json"))
    done = [e for e in events if e["type"] == "turn.completed"][-1]
    assert (done["usage"]["input_tokens"], done["usage"]["output_tokens"]) == (1234, 56)
    # the default is not the scripted value
    _, events, _ = _run(tmp_path, [{"claim": "complete"}])
    assert [e for e in events if e["type"] == "message_end"][-1]["message"]["usage"][
        "input"] != 1234


# -- the observation log -------------------------------------------------------------------

@pytest.mark.parametrize("frontend,argv", [("pi", ("-p", "--mode", "json", "--no-session")),
                                           ("codex", ("exec", "--json", "-m", "x"))])
def test_the_observation_log_records_argv_env_names_cwd_uid_and_stdin_digest(
        tmp_path, frontend, argv):
    cwd = tmp_path / "elsewhere"
    cwd.mkdir()
    rc, _, _ = _run(tmp_path, [{"claim": "complete"}], frontend=frontend, argv=argv, cwd=cwd,
                    PLANTED_NAME_FOR_THE_LOG="value-that-must-not-be-logged")
    assert rc == 0
    path = tmp_path / "run" / ".mockagent-observed.jsonl"
    (rec,) = observe.read(str(path))
    assert rec["argv"] == list(argv)
    assert "PLANTED_NAME_FOR_THE_LOG" in rec["env_names"]
    assert rec["env_names"] == sorted(rec["env_names"])
    assert rec["cwd"] == str(cwd.resolve())
    assert rec["uid"] == os.getuid()
    assert rec["stdin_sha256"] == hashlib.sha256(WORKER_PROMPT.encode()).hexdigest()
    assert rec["frontend"] == frontend and rec["hat"] == "worker" and rec["task_id"] == "007"
    # names only: no value is written, except the MOCKAGENT_* settings themselves
    assert "value-that-must-not-be-logged" not in path.read_text()
    assert rec["env"]["MOCKAGENT_FRONTEND"] == frontend


def test_each_invocation_appends_one_record_and_visits_count_per_hat(tmp_path):
    env = _env(tmp_path, {"phases": {"review": {"visits": [[{"claim": {"verdict": "rejected"}}],
                                                           [{"claim": "verified"}]]}}})
    verdicts = []
    for _ in range(3):
        out = subprocess.run([sys.executable, "-m", "ralphd.testing.mockagent"],
                             input="Role: Reviewer\n", capture_output=True, text=True,
                             env=env, cwd=tmp_path / "ws", timeout=60).stdout
        verdicts.append(json.loads(json.loads(out)["message"]["content"][-1]["text"]
                                   .splitlines()[-1])["verdict"])
    assert verdicts == ["rejected", "verified", "verified"]    # the last visit repeats
    recs = observe.read(str(tmp_path / "run" / ".mockagent-observed.jsonl"))
    assert [r["visit"] for r in recs] == [1, 2, 3]


# -- the shared scenario directory and the command line -------------------------------------

def test_the_shared_directory_holds_a_scenario_per_hat_and_each_parses():
    names = dsl.list_scenarios()
    for hat in dsl.HATS:
        assert f"hat-{hat}" in names
    for name in names:
        sc = dsl.load(name)
        assert sc.name == name
        assert sc.expect.get("state") in ("succeeded", "failed", "timeout")
    assert dsl.SCENARIO_DIR == REPO / "src" / "ralphd" / "testing" / "scenarios"


@pytest.mark.parametrize("doc,msg", [
    ({"phases": {"nope": []}}, "unknown phase"),
    ({"phases": {"worker": [{"explode": 1}]}}, "unknown step kind"),
    ({"phases": {"worker": [{"think": "a", "claim": 1}]}}, "one-key mapping"),
    ({"bogus": 1}, "unknown top-level keys"),
    ({"phases": {"review": {"visit": []}}}, "exactly {visits"),
    ({"phases": {"worker": [{"sleep": 1}]}}, "unknown step kind"),
])
def test_the_parser_refuses_what_the_dsl_does_not_have(doc, msg):
    with pytest.raises(dsl.ScenarioError, match=re.escape(msg)):
        dsl.parse(doc)


def test_the_command_line_lists_the_shared_scenarios_and_writes_launchers(tmp_path):
    env = {**os.environ, "PYTHONPATH": str(REPO / "src")}
    base = [sys.executable, "-m", "ralphd.testing.mockagent"]
    listed = subprocess.run([*base, "list"], capture_output=True, text=True, env=env,
                            check=True).stdout.split()
    assert listed == dsl.list_scenarios()
    shown = subprocess.run([*base, "path"], capture_output=True, text=True, env=env,
                           check=True).stdout.strip()
    assert Path(shown) == dsl.SCENARIO_DIR
    out = subprocess.run([*base, "launchers", str(tmp_path / "bin")], capture_output=True,
                         text=True, env=env, check=True).stdout.split()
    assert sorted(Path(p).name for p in out) == sorted(FRONTENDS)
    assert all(os.access(p, os.X_OK) for p in out)
    version = subprocess.run([str(tmp_path / "bin" / "claude"), "-v"], capture_output=True,
                             text=True, env=env, check=True).stdout
    assert version.endswith("(Claude Code)\n")
    version = subprocess.run([str(tmp_path / "bin" / "codex"), "--version"],
                             capture_output=True, text=True, env=env, check=True).stdout
    assert version.startswith("codex-cli ")


def test_the_front_end_is_read_off_the_agent_argv():
    assert detect(["-p", "--mode", "json"]) == "pi"
    assert detect(["exec", "--json"]) == "codex"
    assert detect(["--output-format", "stream-json", "--verbose"]) == "claude"


def test_a_named_scenario_resolves_from_the_shared_directory(tmp_path):
    env = _env(tmp_path, None, MOCKAGENT_SCENARIO="hat-review")
    out = subprocess.run([sys.executable, "-m", "ralphd.testing.mockagent"],
                         input="Role: Reviewer\n", capture_output=True, text=True, env=env,
                         cwd=tmp_path / "ws", timeout=60).stdout
    assert "Checking the requirements" in out      # the scenario's think step
    (rec,) = observe.read(str(tmp_path / "run" / ".mockagent-observed.jsonl"))
    assert rec["scenario"] == str(dsl.SCENARIO_DIR / "hat-review.yaml")


def test_mockagent_names_no_stub_program():
    # The moved stub bodies (mockagent/legacy/) are the stub behaviours themselves and print
    # their own names (`written by stub-codex`, `.stub-claude-observed.json`); the native
    # hats, front-ends and every other file are checked as before.
    legacy = REPO / "src" / "ralphd" / "testing" / "mockagent" / "legacy"
    for path in (REPO / "src" / "ralphd" / "testing").rglob("*.py"):
        if legacy in path.parents:
            continue
        text = path.read_text()
        assert not re.search(r"stub-(pi|claude|codex)|tests/stub", text), path


# -- docs/testing.md against the parser ------------------------------------------------------

def _docs_section() -> str:
    text = (REPO / "docs" / "testing.md").read_text()
    assert "## mockagent" in text
    return text.split("## mockagent", 1)[1].split("\n## ", 1)[0]


def test_docs_name_the_dsl_steps_hats_front_ends_and_scenario_directory():
    section = _docs_section()
    for step in dsl.STEP_KINDS:
        assert f"`{step}`" in section, step
    for hat in dsl.HATS:
        assert f"`{hat}`" in section, hat
    for key in dsl.TOP_KEYS:
        assert f"`{key}`" in section, key
    for frontend in FRONTENDS:
        assert f"`{frontend}`" in section, frontend
    assert "python -m ralphd.testing.mockagent" in section
    assert "src/ralphd/testing/scenarios" in section
    for field in ("argv", "env_names", "cwd", "uid", "stdin_sha256"):
        assert f"`{field}`" in section, field
