"""Task 022 (#8): `ralphctl status` on an unreachable run whose recorded state
is non-terminal says the container appears gone, instead of leaving the
operator to join `state: running` with `(live api: False)` -- and stops
printing an ever-growing `elapsed` for a run that stopped elapsing, showing
the staleness (time since the last status.json write) instead.

Two tiers, matching test_cli_status_degraded.py:
- black-box `ralphctl status` over on-disk run-dir fixtures (the CLI's
  status.json fallback path) with the stub-docker `Ctl` harness deciding
  whether the container "exists";
- one real (no-Docker) engine via the `live` fixture, proving a live run's
  output is unchanged.
"""

from __future__ import annotations

import json
import os
import socket
import struct
import threading
import time

import pytest

from tests.component.cli.test_cli_docker import Ctl, ctl, unix_sock
from tests.component.cli.test_cli_resume import _seed_run

from ralphd.cli.main import _format_container_gone_lines
from ralphd.engine.redact import mask_values, mask_values_spans, scrub_text, scrub_text_spans
from ralphd.engine.state import task_counts, utc_from_epoch
from tests.conftest import call_ralphctl_in_process

__all__ = ["ctl", "unix_sock"]


_BASE_STATUS = {
    "state": "running",
    "verdict": None,
    "phase": "worker",
    "approach": 1,
    "iterationsUsed": 7,
    "iterationsBudget": 250,
    "startedAt": "2024-01-01T00:00:00Z",
    "schemaVersion": 1,
    "tasks": {"total": 3, "completed": 1, "pending": 2},
    "usage": {"costUSD": 0.5, "totalTokens": 12000},
}


def _seed_status(ctl: Ctl, run_id: str, *, tasks_json=None, **status_over):
    rdir, _cdir = _seed_run(ctl, run_id)
    doc = {**_BASE_STATUS, "runId": run_id, **status_over}
    # `tasks=None` means "a real status.json, which never carries task counts"
    if doc.get("tasks") is None:
        doc.pop("tasks", None)
    (rdir / "status.json").write_text(json.dumps(doc))
    if tasks_json is not None:
        (rdir / "tasks.json").write_text(json.dumps(tasks_json))
    return rdir


# --------------------------------------------------------------------------
# task 023 (#8): task counts in the on-disk fallback
# --------------------------------------------------------------------------

_MULTI_STATUS_PLAN = {
    "version": 1,
    "tasks": [
        {"id": "001", "title": "a", "status": "completed"},
        {"id": "002", "title": "b", "status": "completed"},
        {"id": "003", "title": "c", "status": "in-progress"},
        {"id": "004", "title": "d", "status": "validation-failed"},
        {"id": "005", "title": "e", "status": "pending"},
        {"id": "006", "title": "f", "status": "pending"},
    ],
}


def test_task_counts_maps_statuses_to_the_status_contract_keys():
    """The single shared mapping the engine's GET /status and the CLI's
    on-disk fallback both use."""
    assert task_counts(_MULTI_STATUS_PLAN["tasks"]) == {
        "total": 6, "completed": 2, "inProgress": 1,
        "validationFailed": 1, "pending": 2,
    }
    assert task_counts([]) == {"total": 0}
    # a task with no status at all is counted, never dropped
    assert task_counts([{"id": "x"}]) == {"total": 1, "unknown": 1}


def test_status_of_a_dead_run_shows_task_counts_from_tasks_json(ctl: Ctl):
    """status.json never carries task counts (the engine synthesises them in
    GET /status), so the unreachable-run fallback used to print
    `tasks: (none)` for a run dir with a perfectly readable plan."""
    _seed_status(ctl, "tst-counts", tasks_json=_MULTI_STATUS_PLAN, tasks=None)
    res = ctl.run("status", "tst-counts")
    assert res.returncode == 0, res.stderr
    line = [ln for ln in res.stdout.splitlines() if ln.startswith("tasks:")]
    assert len(line) == 1, res.stdout
    assert "(none)" not in line[0]
    assert "2/6 completed" in line[0]
    for bit in ("1 in-progress", "1 validation-failed", "2 pending"):
        assert bit in line[0], line[0]


def test_status_json_of_a_dead_run_carries_the_same_task_counts(ctl: Ctl):
    _seed_status(ctl, "tst-counts-json", tasks_json=_MULTI_STATUS_PLAN, tasks=None)
    res = ctl.run("--json", "status", "tst-counts-json")
    assert res.returncode == 0, res.stderr
    doc = json.loads(res.stdout)
    assert doc["live"] is False
    assert doc["tasks"] == task_counts(_MULTI_STATUS_PLAN["tasks"])


def test_status_of_a_dead_run_without_a_plan_still_says_none(ctl: Ctl):
    _seed_status(ctl, "tst-noplan", tasks=None)
    res = ctl.run("status", "tst-noplan")
    assert res.returncode == 0, res.stderr
    assert "tasks:     (none)" in res.stdout
    # an empty plan file is the same "nothing to report" case
    _seed_status(ctl, "tst-emptyplan", tasks_json={"version": 1, "tasks": []},
                 tasks=None)
    res = ctl.run("status", "tst-emptyplan")
    assert "tasks:     (none)" in res.stdout


# --------------------------------------------------------------------------
# formatter unit test
# --------------------------------------------------------------------------

def test_container_gone_lines_name_the_container_state_and_remedy():
    lines = _format_container_gone_lines(
        "tst-zombie", {"state": "running"},
        {"runId": "tst-zombie", "container": "ralphd-tst-zombie"}, False)
    joined = " ".join(lines)
    assert lines[0].startswith("container: ralphd-tst-zombie appears gone")
    assert "'running'" in joined
    # one story with repair/doctor: status points at the diagnosis command
    assert "ralphctl repair tst-zombie" in joined
    for extra in lines[1:]:
        assert extra.startswith("           ")


# --------------------------------------------------------------------------
# black-box `ralphctl status` over run-dir fixtures
# --------------------------------------------------------------------------

def test_status_warns_that_the_container_is_gone(ctl: Ctl):
    # no STUB_DOCKER_CONTAINERS -> `docker inspect ralphd-...` fails, i.e.
    # the container does not exist at all
    _seed_status(ctl, "tst-gone", updatedAt=utc_from_epoch(time.time() - 300))
    res = ctl.run("status", "tst-gone")
    assert res.returncode == 0, res.stderr
    gone = [ln for ln in res.stdout.splitlines() if ln.startswith("container:")]
    assert len(gone) == 1, res.stdout
    assert "ralphd-tst-gone appears gone" in gone[0]
    assert "'running'" in res.stdout
    assert "ralphctl repair tst-gone" in res.stdout


def test_status_relabels_the_duration_as_time_since_last_update(ctl: Ctl):
    _seed_status(ctl, "tst-gone-dur",
                 updatedAt=utc_from_epoch(time.time() - 300))
    res = ctl.run("status", "tst-gone-dur")
    assert res.returncode == 0, res.stderr
    dur = [ln for ln in res.stdout.splitlines() if ln.startswith("duration:")]
    assert len(dur) == 1, res.stdout
    # the growing "elapsed since startedAt" value is gone...
    assert "(elapsed)" not in res.stdout
    # ...replaced by a labelled staleness value (~5m since updatedAt, NOT
    # the years since the 2024 startedAt)
    assert "(since last update)" in dur[0]
    assert "5m" in dur[0], dur[0]


def test_status_json_carries_container_gone_and_staleness(ctl: Ctl):
    _seed_status(ctl, "tst-gone-json",
                 updatedAt=utc_from_epoch(time.time() - 120),
                 currentIteration={"number": 8, "phase": "worker",
                                   "startedAt": utc_from_epoch(time.time() - 180)})
    res = ctl.run("--json", "status", "tst-gone-json")
    assert res.returncode == 0, res.stderr
    doc = json.loads(res.stdout)
    assert doc["live"] is False
    assert doc["containerGone"] is True
    assert 110 <= doc["sinceLastUpdateSeconds"] <= 200
    # durationSeconds stops growing too: bounded by the last write, not now
    assert doc["durationSeconds"] is not None
    # the in-flight iteration's elapsed is frozen at the last write (60s),
    # not still counting from 180s ago
    assert 50 <= doc["currentIteration"]["elapsedSeconds"] <= 70


def test_status_freezes_the_in_flight_iteration_elapsed_line(ctl: Ctl):
    _seed_status(ctl, "tst-gone-iter",
                 updatedAt=utc_from_epoch(time.time() - 120),
                 currentIteration={"number": 8, "phase": "worker",
                                   "startedAt": utc_from_epoch(time.time() - 180)})
    res = ctl.run("status", "tst-gone-iter")
    assert res.returncode == 0, res.stderr
    line = [ln for ln in res.stdout.splitlines()
            if ln.startswith("iteration elapsed:")]
    assert len(line) == 1, res.stdout
    assert "at last update" in line[0]
    assert "1m" in line[0], line[0]


def test_status_of_a_terminal_unreachable_run_is_unchanged(ctl: Ctl):
    """A finished run legitimately has no container -- no warning, and the
    duration keeps saying `total`."""
    _seed_status(ctl, "tst-done", state="succeeded", verdict="verified",
                 endedAt="2024-01-01T01:02:03Z",
                 updatedAt="2024-01-01T01:02:03Z")
    res = ctl.run("status", "tst-done")
    assert res.returncode == 0, res.stderr
    assert "appears gone" not in res.stdout
    assert "(total)" in res.stdout
    assert "since last update" not in res.stdout
    doc = json.loads(ctl.run("--json", "status", "tst-done").stdout)
    assert doc["containerGone"] is False
    assert "sinceLastUpdateSeconds" not in doc


def test_status_of_a_run_whose_container_exists_but_exited_is_dangling(ctl: Ctl):
    """Task 021 (#31) retargeted this test: an exited-but-present container is
    a dangling run too (nothing is running for it), so status warns and stops
    showing a growing `elapsed`. The wording is the exited one -- the
    container is still there for `docker logs` -- and `containerGone` keeps
    its narrower vanished-only meaning. Per-surface coverage lives in
    tests/test_cli_exited_container_dangling.py."""
    _seed_status(ctl, "tst-exited", updatedAt=utc_from_epoch(time.time() - 60))
    res = ctl.run("status", "tst-exited", env={
        "STUB_DOCKER_CONTAINERS": "ralphd-tst-exited",
        "STUB_DOCKER_RUNNING": "",
    })
    assert res.returncode == 0, res.stderr
    assert "appears gone" not in res.stdout
    assert "still exists but has exited" in res.stdout
    assert "(since last update)" in res.stdout
    assert "(elapsed)" not in res.stdout
    doc = json.loads(ctl.run("--json", "status", "tst-exited", env={
        "STUB_DOCKER_CONTAINERS": "ralphd-tst-exited",
        "STUB_DOCKER_RUNNING": "",
    }).stdout)
    assert doc["dangling"] is True
    assert doc["containerGone"] is False
    assert doc["containerLiveness"] == "exited"


# --------------------------------------------------------------------------
# live run: output unchanged
# --------------------------------------------------------------------------

def _in_process_ralphctl(run, capsys):
    """Task 004 (requirement F): swap `LiveRun`'s default (real-subprocess)
    `.ralphctl()` for the in-process helper -- this test only compares
    rendered text/JSON to the run dir's own state, never the process
    boundary itself."""
    def ralphctl(*argv: str):
        env = {**os.environ, "RALPHD_REGISTRY": str(run.registry)}
        return call_ralphctl_in_process(list(argv), env=env, capsys=capsys)
    run.ralphctl = ralphctl
    return run


def test_live_run_output_is_unchanged(live, capsys):
    """A reachable engine is never diagnosed as a zombie: no warning line,
    the duration keeps its `elapsed`/`total` label, and --json says so."""
    run = _in_process_ralphctl(
        live(run_id="dead-live", job={"iterations": 6},
             stub_env={"STUB_TASKS": "1", "STUB_SLEEP": "0"}),
        capsys)
    run.wait_api()
    res = run.ralphctl("status", run.run_id)
    assert res.returncode == 0, (res.stdout, res.stderr)
    assert "(live api: True)" in res.stdout
    assert "appears gone" not in res.stdout
    assert "since last update" not in res.stdout
    assert "(elapsed)" in res.stdout or "(total)" in res.stdout
    doc = json.loads(run.ralphctl("--json", "status", run.run_id).stdout)
    assert doc["containerGone"] is False
    assert "sinceLastUpdateSeconds" not in doc
    run.wait_terminal(timeout=90)


# --------------------------------------------------------------------------
# v0.43 E.2: a run dir whose engine never wrote a status.json
# --------------------------------------------------------------------------
import pytest  # noqa: E402

from tests.component.cli.test_cli_rm_force import FakeCtl  # noqa: E402
from tests.component.cli.test_cli_rm_force import ctl as fake_ctl  # noqa: E402,F401
from tests.endpoint_seed import seed_endpoint  # noqa: E402

SECRET = "sk-startup-secret-0123456789"


def _seed_no_status(fctl: FakeCtl, run_id: str, *, with_secret=False) -> None:
    fctl.seed(run_id, state=None)
    if with_secret:
        creds = fctl.config_dir(run_id) / "creds"
        creds.mkdir()
        (creds / "gateway.env").write_text(f"GATEWAY_TOKEN={SECRET}\n")


def _status_json(fctl: FakeCtl, run_id: str):
    res = fctl.run("--json", "status", run_id)
    return res, (json.loads(res.stdout) if res.stdout.strip() else None)


def _log_calls(fctl: FakeCtl, run_id: str | None = None) -> list[list[str]]:
    return [a for a in fctl.recorded() if a[:1] == ["logs"]
            and (run_id is None or a[-1] == f"ralphd-{run_id}")]


def test_status_of_an_exited_container_without_status_json_is_startup_failed(fake_ctl):
    _seed_no_status(fake_ctl, "tst-sf")
    fake_ctl.container("tst-sf", "exited")
    fake_ctl.fake.exit_code = "17"
    fake_ctl.fake.logs_out = "".join(f"line {i}\n" for i in range(80))
    fake_ctl.fake.logs_err = "engine: fatal: could not load job.yaml\n"

    res, doc = _status_json(fake_ctl, "tst-sf")

    assert res.returncode == 0, res.stderr
    assert doc["state"] == "startup_failed"
    assert doc["startupContainer"] == "exited"
    failure = doc["startupFailure"]
    assert failure["exitCode"] == "17"
    assert len(failure["logTail"]) == 50
    assert failure["logTail"][-1] == "engine: fatal: could not load job.yaml"
    assert failure["logTail"][0] == "line 31"       # the last 50 of 81 lines
    # The whole log, never docker's own `--tail` selection: the last 50 lines
    # are chosen only after the log is redacted as a whole.
    assert _log_calls(fake_ctl) == [["logs", "ralphd-tst-sf"]]
    recorded = json.loads((fake_ctl.run_dir("tst-sf") / "startup-failure.json").read_text())
    assert recorded["exitCode"] == "17" and recorded["logTail"] == failure["logTail"]

    human = fake_ctl.run("status", "tst-sf")
    assert "startup_failed" in human.stdout
    assert "exited with code 17" in human.stdout
    assert "engine: fatal: could not load job.yaml" in human.stdout


def test_status_records_the_scrubbed_log_tail_once_and_reuses_it(fake_ctl):
    """The first status call asks docker for the log, scrubs it with the run's
    own secret map (here a token from the run's creds, under a name no name
    pattern would catch in the log text) and records it in the run dir; the
    next call, even after the container is gone, serves the record and does
    not ask docker for the log again."""
    _seed_no_status(fake_ctl, "tst-reuse", with_secret=True)
    fake_ctl.container("tst-reuse", "exited")
    fake_ctl.fake.logs_out = f"calling gateway with {SECRET}\nboom\n"

    _, first = _status_json(fake_ctl, "tst-reuse")
    on_disk = (fake_ctl.run_dir("tst-reuse") / "startup-failure.json").read_text()
    assert SECRET not in on_disk
    assert SECRET not in json.dumps(first)
    assert first["startupFailure"]["logTail"][1] == "boom"
    assert "[REDACTED" in first["startupFailure"]["logTail"][0]
    assert len(_log_calls(fake_ctl)) == 1

    fake_ctl.fake.exited.clear()            # the container is removed meanwhile
    _, second = _status_json(fake_ctl, "tst-reuse")
    assert second["state"] == "startup_failed"
    assert second["startupFailure"] == first["startupFailure"]
    assert len(_log_calls(fake_ctl)) == 1   # reused, not re-read


# A synthetic multiline credential (a PEM-shaped value) registered in the run's
# secret map through its llm-wiring env: each line on its own is a long,
# distinctive string, so any one of them in an output is a leak.
_PEM_LINES = ("-----BEGIN SYNTHETIC TEST KEY-----",
              "c3ludGhldGljLWtleS1saW5lLW9uZS1BQUFBQUFBQUFB",
              "c3ludGhldGljLWtleS1saW5lLXR3by1CQkJCQkJCQkJC",
              "-----END SYNTHETIC TEST KEY-----")
MULTILINE_SECRET = "\n".join(_PEM_LINES)


def _seed_multiline_secret(fctl: FakeCtl, run_id: str) -> None:
    fctl.seed(run_id, state=None)
    (fctl.config_dir(run_id) / "llm-wiring.json").write_text(
        json.dumps({"env": {"EXAMPLE_PROVIDER_KEY": MULTILINE_SECRET}}))


def _assert_no_secret_line(text: str) -> None:
    for line in _PEM_LINES:
        assert line not in text, f"secret line leaked: {line!r}"


def test_status_redacts_a_multiline_secret_in_the_log_tail_as_a_whole(fake_ctl):
    """The log tail is scrubbed as one text before it is split, selected or
    persisted: a registered credential that spans line breaks is masked across
    them, in the first and the cached `status` (text and JSON) and in
    startup-failure.json, while the neighbouring lines and the exit code stay
    and the cached call asks docker for no second log."""
    _seed_multiline_secret(fake_ctl, "tst-pem")
    fake_ctl.container("tst-pem", "exited")
    fake_ctl.fake.exit_code = "23"
    fake_ctl.fake.logs_out = ("engine: loading provider key\n"
                              f"{MULTILINE_SECRET}\n"
                              "engine: fatal: key rejected\n")

    _, first = _status_json(fake_ctl, "tst-pem")
    first_text = fake_ctl.run("status", "tst-pem").stdout
    on_disk = (fake_ctl.run_dir("tst-pem") / "startup-failure.json").read_text()
    assert len(_log_calls(fake_ctl)) == 1

    fake_ctl.fake.exited.clear()            # the container is removed meanwhile
    _, cached = _status_json(fake_ctl, "tst-pem")
    cached_text = fake_ctl.run("status", "tst-pem").stdout
    assert len(_log_calls(fake_ctl)) == 1   # the saved tail, not a second docker logs

    for out in (json.dumps(first), first_text, on_disk, json.dumps(cached), cached_text):
        _assert_no_secret_line(out)
    for doc in (first, cached):
        tail = doc["startupFailure"]["logTail"]
        assert doc["state"] == "startup_failed"
        assert doc["startupFailure"]["exitCode"] == "23"
        assert tail[0] == "engine: loading provider key"
        assert tail[-1] == "engine: fatal: key rejected"
        assert any("[REDACTED" in line for line in tail)
    assert cached["startupFailure"] == first["startupFailure"]
    assert json.loads(on_disk)["logTail"] == first["startupFailure"]["logTail"]
    for text in (first_text, cached_text):
        assert "exited with code 23" in text
        assert "engine: loading provider key" in text
        assert "engine: fatal: key rejected" in text


def test_status_masks_the_lines_of_a_multiline_secret_the_log_tail_cut(fake_ctl):
    """The log docker kept can start inside a multiline value (its log
    rotation drops the oldest part), and a container can write it with CRLF
    line ends; neither leaves the whole value to match, so each of its lines is
    still masked on its own."""
    _seed_multiline_secret(fake_ctl, "tst-cut")
    fake_ctl.container("tst-cut", "exited")
    fake_ctl.fake.logs_out = ("\r\n".join(_PEM_LINES[1:]) + "\r\n"
                              "engine: fatal: key rejected\n")

    _, doc = _status_json(fake_ctl, "tst-cut")
    on_disk = (fake_ctl.run_dir("tst-cut") / "startup-failure.json").read_text()
    for out in (json.dumps(doc), on_disk, fake_ctl.run("status", "tst-cut").stdout):
        _assert_no_secret_line(out)
    assert doc["startupFailure"]["logTail"][-1] == "engine: fatal: key rejected"


# A multiline credential whose own first line is indented and whose lines are
# each shorter than the per-line fallback's minimum: only the whole value,
# leading whitespace included, identifies it.
_SHORT_INDENTED_LINES = ("  q7Zt4", "  W9xk2", "  m3Rv8")
SHORT_INDENTED_SECRET = "\n".join(_SHORT_INDENTED_LINES)


def test_status_redacts_a_multiline_secret_at_the_start_of_the_stderr_stream(fake_ctl):
    """A die-before-bind writes its fatal output to stderr, so a credential it
    echoes can open that stream, after stdout's own lines. Each stream is
    scrubbed whole before anything trims its edges: a value whose leading
    whitespace is part of it is masked in the first and the cached `status`
    (text and JSON) and in startup-failure.json, the neighbouring lines and the
    exit code stay, and the cached call asks docker for no second log."""
    fake_ctl.seed("tst-err", state=None)
    (fake_ctl.config_dir("tst-err") / "llm-wiring.json").write_text(
        json.dumps({"env": {"EXAMPLE_PROVIDER_KEY": SHORT_INDENTED_SECRET}}))
    fake_ctl.container("tst-err", "exited")
    fake_ctl.fake.exit_code = "43"
    fake_ctl.fake.logs_out = "engine: reading provider settings\n"
    fake_ctl.fake.logs_err = (f"{SHORT_INDENTED_SECRET}\n"
                              "engine: fatal: provider key rejected\n")

    _, first = _status_json(fake_ctl, "tst-err")
    first_text = fake_ctl.run("status", "tst-err").stdout
    on_disk = (fake_ctl.run_dir("tst-err") / "startup-failure.json").read_text()
    assert len(_log_calls(fake_ctl)) == 1

    fake_ctl.fake.exited.clear()            # the container is removed meanwhile
    _, cached = _status_json(fake_ctl, "tst-err")
    cached_text = fake_ctl.run("status", "tst-err").stdout
    assert len(_log_calls(fake_ctl)) == 1   # the saved tail, not a second docker logs

    for out in (json.dumps(first), first_text, on_disk, json.dumps(cached), cached_text):
        for line in _SHORT_INDENTED_LINES:
            assert line.strip() not in out, f"secret line leaked: {line!r}"
    for doc in (first, cached):
        tail = doc["startupFailure"]["logTail"]
        assert doc["state"] == "startup_failed"
        assert doc["startupFailure"]["exitCode"] == "43"
        assert tail[0] == "engine: reading provider settings"
        assert tail[-1] == "engine: fatal: provider key rejected"
        assert any("[REDACTED" in line for line in tail)
    assert cached["startupFailure"] == first["startupFailure"]
    assert json.loads(on_disk)["logTail"] == first["startupFailure"]["logTail"]
    for text in (first_text, cached_text):
        assert "exited with code 43" in text
        assert "engine: reading provider settings" in text
        assert "engine: fatal: provider key rejected" in text


def test_status_redacts_a_multiline_secret_the_last_50_lines_would_cut(fake_ctl):
    """A 51-line stderr log that opens with a registered multiline credential
    whose lines are each too short for the per-line fallback: selecting the
    last 50 lines first (as `docker logs --tail 50` would) cuts through the
    value and leaves its later lines unmatchable. The whole log is redacted
    before any line is selected, so the first and the cached `status` (text
    and JSON) and startup-failure.json expose none of its lines, keep the
    neighbouring lines and the exit code, and reuse the saved tail without a
    second docker logs call."""
    fake_ctl.seed("tst-51", state=None)
    (fake_ctl.config_dir("tst-51") / "llm-wiring.json").write_text(
        json.dumps({"env": {"EXAMPLE_PROVIDER_KEY": SHORT_INDENTED_SECRET}}))
    fake_ctl.container("tst-51", "exited")
    fake_ctl.fake.exit_code = "43"
    filler = [f"engine: retry {i}" for i in range(46)]
    stderr_lines = [*_SHORT_INDENTED_LINES, "engine: provider key echoed above",
                    *filler, "engine: fatal: provider key rejected"]
    assert len(stderr_lines) == 51
    fake_ctl.fake.logs_err = "\n".join(stderr_lines) + "\n"

    _, first = _status_json(fake_ctl, "tst-51")
    first_text = fake_ctl.run("status", "tst-51").stdout
    on_disk = (fake_ctl.run_dir("tst-51") / "startup-failure.json").read_text()
    assert len(_log_calls(fake_ctl)) == 1

    fake_ctl.fake.exited.clear()            # the container is removed meanwhile
    _, cached = _status_json(fake_ctl, "tst-51")
    cached_text = fake_ctl.run("status", "tst-51").stdout
    assert len(_log_calls(fake_ctl)) == 1   # the saved tail, not a second docker logs

    for out in (json.dumps(first), first_text, on_disk, json.dumps(cached), cached_text):
        for line in _SHORT_INDENTED_LINES:
            assert line.strip() not in out, f"secret line leaked: {line!r}"
    for doc in (first, cached):
        tail = doc["startupFailure"]["logTail"]
        assert doc["state"] == "startup_failed"
        assert doc["startupFailure"]["exitCode"] == "43"
        assert "[REDACTED" in tail[0]
        assert tail[1:] == stderr_lines[3:]
    assert cached["startupFailure"] == first["startupFailure"]
    assert json.loads(on_disk)["logTail"] == first["startupFailure"]["logTail"]
    for text in (first_text, cached_text):
        assert "exited with code 43" in text
        assert "engine: provider key echoed above" in text
        assert "engine: fatal: provider key rejected" in text


@pytest.mark.parametrize("answer", [{"running_reply": b"\xff\xfefalse\n"},
                                    {"inspect_error": b"Error: No such object: ralphd-tst-b8\xff"}])
def test_status_with_an_inspect_answer_that_is_not_utf8_is_unknown(fake_ctl, answer):
    """Non-UTF-8 bytes from `docker inspect` are a malformed answer: `status`
    reports the container unknown (exit 0, no traceback), claims no startup
    failure and asks docker for no log."""
    _seed_no_status(fake_ctl, "tst-b8")
    fake_ctl.container("tst-b8", "exited")
    for key, value in answer.items():
        setattr(fake_ctl.fake, key, value)
    res, doc = _status_json(fake_ctl, "tst-b8")
    assert res.returncode == 0, res.stderr
    assert "Traceback" not in res.stderr
    assert doc["state"] == "unknown" and doc["startupContainer"] == "unknown"
    assert "startupFailure" not in doc
    assert _log_calls(fake_ctl) == []
    human = fake_ctl.run("status", "tst-b8")
    assert human.returncode == 0 and "Traceback" not in human.stderr


def test_status_redacts_a_short_lined_multiline_secret_written_with_crlf(fake_ctl):
    """A container may write a registered LF value with CRLF line ends. Line
    ends are normalised before the whole-text scrub, so a value whose lines are
    too short for the per-line fallback is still masked whole."""
    fake_ctl.seed("tst-crlf", state=None)
    (fake_ctl.config_dir("tst-crlf") / "llm-wiring.json").write_text(
        json.dumps({"env": {"EXAMPLE_PROVIDER_KEY": SHORT_INDENTED_SECRET}}))
    fake_ctl.container("tst-crlf", "exited")
    fake_ctl.fake.logs_err = ("engine: starting\r\n"
                              + "\r\n".join(_SHORT_INDENTED_LINES) + "\r\n"
                              "engine: fatal: provider key rejected\r\n")

    _, doc = _status_json(fake_ctl, "tst-crlf")
    on_disk = (fake_ctl.run_dir("tst-crlf") / "startup-failure.json").read_text()
    for out in (json.dumps(doc), on_disk, fake_ctl.run("status", "tst-crlf").stdout):
        for line in _SHORT_INDENTED_LINES:
            assert line.strip() not in out, f"secret line leaked: {line!r}"
    tail = doc["startupFailure"]["logTail"]
    assert tail[0] == "engine: starting"
    assert tail[-1] == "engine: fatal: provider key rejected"


def test_status_of_an_absent_container_without_status_json_is_startup_failed_with_no_log(fake_ctl):
    _seed_no_status(fake_ctl, "tst-absent")
    res, doc = _status_json(fake_ctl, "tst-absent")
    assert res.returncode == 0, res.stderr
    assert doc["state"] == "startup_failed"
    assert doc["startupContainer"] == "absent"
    assert doc["startupFailure"] == {"exitCode": None, "logTail": []}
    assert _log_calls(fake_ctl) == []
    assert not (fake_ctl.run_dir("tst-absent") / "startup-failure.json").exists()
    assert "no log" in fake_ctl.run("status", "tst-absent").stdout


def test_status_of_a_running_container_without_status_json_is_not_a_failure(fake_ctl):
    _seed_no_status(fake_ctl, "tst-up")
    fake_ctl.container("tst-up", "running")
    _, doc = _status_json(fake_ctl, "tst-up")
    assert doc["state"] == "starting"
    assert "startupFailure" not in doc
    assert _log_calls(fake_ctl) == []
    assert not (fake_ctl.run_dir("tst-up") / "startup-failure.json").exists()


def test_status_with_a_daemon_that_refuses_claims_nothing_about_the_run(fake_ctl):
    _seed_no_status(fake_ctl, "tst-unk")
    fake_ctl.container("tst-unk", "unknown")
    _, doc = _status_json(fake_ctl, "tst-unk")
    assert doc["state"] == "unknown"
    assert doc["startupContainer"] == "unknown"
    assert "startupFailure" not in doc
    assert _log_calls(fake_ctl) == []


def test_status_tells_a_corrupt_status_json_from_a_missing_one_and_from_no_run(fake_ctl):
    fake_ctl.seed("tst-corrupt", status="{ not json")
    res = fake_ctl.run("status", "tst-corrupt")
    assert res.returncode == 3
    assert "unreadable or malformed" in res.stderr
    assert "not found" not in res.stderr

    res = fake_ctl.run("status", "tst-no-such-run")
    assert res.returncode == 3
    assert "not found" in res.stderr


def test_status_with_a_refusal_quoting_the_missing_phrase_is_unknown_not_startup_failed(fake_ctl):
    """A daemon refusal that quotes "No such object: <name>" inside its own
    message is not Docker's missing-container answer: nothing is declared."""
    _seed_no_status(fake_ctl, "tst-quote")
    fake_ctl.fake.inspect_error = (
        "Error response from daemon: authorization denied by plugin authz-example: "
        "request quoted 'No such object: ralphd-tst-quote'")
    _, doc = _status_json(fake_ctl, "tst-quote")
    assert doc["state"] == "unknown"
    assert doc["startupContainer"] == "unknown"
    assert "startupFailure" not in doc
    assert not (fake_ctl.run_dir("tst-quote") / "startup-failure.json").exists()


def test_status_of_a_status_json_that_is_not_utf8_is_corrupt(fake_ctl):
    fake_ctl.seed("tst-bytes", state=None)
    (fake_ctl.run_dir("tst-bytes") / "status.json").write_bytes(b'\xff\xfe{"state": "running"}')
    for argv in (("status", "tst-bytes"), ("--json", "status", "tst-bytes")):
        res = fake_ctl.run(*argv)
        assert res.returncode == 3, res.stderr
        assert "unreadable or malformed" in res.stderr
        assert "Traceback" not in res.stderr


# E.2: the status.json-backed fallback reads the container through the same
# strict inspect, so a refusal is not a vanished container.
@pytest.mark.parametrize("refusal", [
    "permission denied while trying to connect to the Docker daemon socket at "
    "unix:///var/run/docker.sock: Get \"http://%2Fvar%2Frun%2Fdocker.sock/v1.47/"
    "containers/ralphd-tst-refused/json\": dial unix /var/run/docker.sock: "
    "connect: permission denied",
    "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
    "Is the docker daemon running?",
])
def test_status_of_a_recorded_running_run_with_a_refusing_daemon_is_unknown_not_gone(
        fake_ctl, refusal):
    fake_ctl.seed("tst-refused", state="running")
    fake_ctl.fake.inspect_error = refusal
    res, doc = _status_json(fake_ctl, "tst-refused")
    assert res.returncode == 0, res.stderr
    assert doc["state"] == "running"
    assert doc["dangling"] is True
    assert doc["containerLiveness"] == "unknown"
    assert doc["containerGone"] is False
    human = fake_ctl.run("status", "tst-refused").stdout
    assert "appears gone" not in human
    assert "may still be going" in human
    assert "docker did not answer the inspect" in human
    assert "fix docker access" in human
    assert "no docker client" not in human


@pytest.mark.parametrize("container,liveness,gone", [
    ("absent", "absent", True),
    ("exited", "exited", False),
])
def test_status_of_a_recorded_running_run_reads_docker_s_own_answer(
        fake_ctl, container, liveness, gone):
    """The control for the refusal above: Docker's missing-container answer is
    still a vanished container, and an exited one is still exited."""
    fake_ctl.seed("tst-answered", state="running")
    fake_ctl.container("tst-answered", container)
    _, doc = _status_json(fake_ctl, "tst-answered")
    assert doc["containerLiveness"] == liveness
    assert doc["containerGone"] is gone


_OTHER_SHORT_LINES = ("  h4Pn6", "  Z2cd9", "  t8Ly1")
OTHER_SHORT_SECRET = "\n".join(_OTHER_SHORT_LINES)


def _assert_lines_absent(out: str, lines: tuple[str, ...]) -> None:
    for line in lines:
        assert line.strip() not in out, f"secret line leaked: {line!r}"


def test_status_redacts_two_multiline_secrets_split_across_stdout_and_stderr(fake_ctl):
    """Two registered multiline credentials, one opening a stdout that runs past
    50 lines and one in stderr: both are masked whole before the last 50 lines
    are chosen, so neither leaks a line in the first or the cached `status` or
    in startup-failure.json, and the neighbouring lines and exit code stay."""
    fake_ctl.seed("tst-two", state=None)
    (fake_ctl.config_dir("tst-two") / "llm-wiring.json").write_text(json.dumps({"env": {
        "EXAMPLE_PROVIDER_KEY": SHORT_INDENTED_SECRET,
        "EXAMPLE_OTHER_KEY": OTHER_SHORT_SECRET}}))
    fake_ctl.container("tst-two", "exited")
    fake_ctl.fake.exit_code = "31"
    stdout_lines = [*_SHORT_INDENTED_LINES, "engine: first key echoed",
                    *[f"engine: step {i}" for i in range(55)]]
    fake_ctl.fake.logs_out = "\n".join(stdout_lines) + "\n"
    fake_ctl.fake.logs_err = ("engine: second key follows\n"
                              + "\n".join(_OTHER_SHORT_LINES) + "\n"
                              "engine: fatal: both keys rejected\n")

    _, first = _status_json(fake_ctl, "tst-two")
    first_text = fake_ctl.run("status", "tst-two").stdout
    on_disk = (fake_ctl.run_dir("tst-two") / "startup-failure.json").read_text()
    fake_ctl.fake.exited.clear()
    _, cached = _status_json(fake_ctl, "tst-two")
    cached_text = fake_ctl.run("status", "tst-two").stdout
    assert len(_log_calls(fake_ctl)) == 1

    for out in (json.dumps(first), first_text, on_disk, json.dumps(cached), cached_text):
        _assert_lines_absent(out, _SHORT_INDENTED_LINES + _OTHER_SHORT_LINES)
    for doc in (first, cached):
        tail = doc["startupFailure"]["logTail"]
        assert len(tail) == 50
        assert doc["startupFailure"]["exitCode"] == "31"
        assert tail[-1] == "engine: fatal: both keys rejected"
        assert tail[-3] == "engine: second key follows"
        assert "[REDACTED" in tail[-2]
    assert cached["startupFailure"] == first["startupFailure"]
    assert json.loads(on_disk)["logTail"] == first["startupFailure"]["logTail"]


def test_status_redacts_a_short_lined_multiline_secret_written_with_bare_cr(fake_ctl):
    """A value written with bare carriage-return line ends is normalised like a
    CRLF one before the whole-text scrub, so it is masked whole in `status`
    and startup-failure.json and its neighbours survive."""
    fake_ctl.seed("tst-cr", state=None)
    (fake_ctl.config_dir("tst-cr") / "llm-wiring.json").write_text(
        json.dumps({"env": {"EXAMPLE_PROVIDER_KEY": SHORT_INDENTED_SECRET}}))
    fake_ctl.container("tst-cr", "exited")
    fake_ctl.fake.exit_code = "9"
    fake_ctl.fake.logs_out = ("engine: starting\r"
                              + "\r".join(_SHORT_INDENTED_LINES) + "\r"
                              "engine: fatal: provider key rejected\r")

    _, doc = _status_json(fake_ctl, "tst-cr")
    on_disk = (fake_ctl.run_dir("tst-cr") / "startup-failure.json").read_text()
    for out in (json.dumps(doc), on_disk, fake_ctl.run("status", "tst-cr").stdout):
        _assert_lines_absent(out, _SHORT_INDENTED_LINES)
    tail = doc["startupFailure"]["logTail"]
    assert doc["startupFailure"]["exitCode"] == "9"
    assert tail[0] == "engine: starting"
    assert tail[-1] == "engine: fatal: provider key rejected"


def _status_everywhere(fctl: FakeCtl, run_id: str, fresh: str = "json"):
    """The first and the cached `status` (JSON and text) and the record on
    disk, with the container removed between the two calls. `fresh` is the
    format of the one call that reads the container's log (the other format is
    then served from the record it wrote); the outputs come back in the same
    order either way: JSON, text, the record, cached JSON, cached text."""
    assert fresh in ("json", "text")
    if fresh == "json":
        _, first = _status_json(fctl, run_id)
        first_text = fctl.run("status", run_id).stdout
    else:
        first_text = fctl.run("status", run_id).stdout
        _, first = _status_json(fctl, run_id)
    on_disk = (fctl.run_dir(run_id) / "startup-failure.json").read_text()
    fctl.fake.exited.clear()                # the container is removed meanwhile
    _, cached = _status_json(fctl, run_id)
    cached_text = fctl.run("status", run_id).stdout
    # the saved tail, not a second docker logs
    assert len(_log_calls(fctl, run_id)) == 1
    assert cached["startupFailure"] == first["startupFailure"]
    assert json.loads(on_disk)["logTail"] == first["startupFailure"]["logTail"]
    return first, cached, (json.dumps(first), first_text, on_disk,
                           json.dumps(cached), cached_text)


def test_status_redacts_a_staged_pi_secret_split_across_stdout_and_stderr(fake_ctl):
    """One registered multiline credential (an `apiKey` in the staged pi
    models.json) whose first line ends stdout and whose indented later lines
    open stderr: neither stream holds the whole value, and trimming either
    stream's edge before the scrub drops whitespace that is part of it. The
    streams are scrubbed joined, so no fragment survives in the first or the
    cached `status` or in startup-failure.json, and the neighbours and exit
    code stay."""
    fake_ctl.seed("tst-pisplit", state=None)
    pi = fake_ctl.config_dir("tst-pisplit") / "pi"
    pi.mkdir()
    (pi / "models.json").write_text(json.dumps({"providers": {"example-provider": {
        "baseUrl": "https://llm.example.invalid/v1", "apiKey": SHORT_INDENTED_SECRET}}}))
    fake_ctl.container("tst-pisplit", "exited")
    fake_ctl.fake.exit_code = "29"
    fake_ctl.fake.logs_out = ("engine: provider key follows\n"
                              f"{_SHORT_INDENTED_LINES[0]}\n")
    fake_ctl.fake.logs_err = ("\n".join(_SHORT_INDENTED_LINES[1:]) + "\n"
                              "engine: fatal: provider key rejected\n")

    first, cached, outputs = _status_everywhere(fake_ctl, "tst-pisplit")

    for out in outputs:
        _assert_lines_absent(out, _SHORT_INDENTED_LINES)
    for doc in (first, cached):
        tail = doc["startupFailure"]["logTail"]
        assert doc["state"] == "startup_failed"
        assert doc["startupFailure"]["exitCode"] == "29"
        assert tail[0] == "engine: provider key follows"
        assert tail[-1] == "engine: fatal: provider key rejected"
        assert any("[REDACTED" in line for line in tail)
    for text in outputs[1::3]:
        assert "exited with code 29" in text


def test_status_redacts_a_secret_split_mid_line_across_stdout_and_stderr(fake_ctl):
    """The stream boundary falls inside a line of the value -- stdout does not
    end on a line break -- so only the plain concatenation of the two streams
    holds it. It is masked there; the lines around it and the exit code stay."""
    fake_ctl.seed("tst-midline", state=None)
    (fake_ctl.config_dir("tst-midline") / "llm-wiring.json").write_text(
        json.dumps({"env": {"EXAMPLE_PROVIDER_KEY": SHORT_INDENTED_SECRET}}))
    fake_ctl.container("tst-midline", "exited")
    fake_ctl.fake.exit_code = "12"
    fake_ctl.fake.logs_out = ("engine: provider key follows\n"
                              + SHORT_INDENTED_SECRET[:11])
    fake_ctl.fake.logs_err = (SHORT_INDENTED_SECRET[11:] + "\n"
                              "engine: fatal: provider key rejected\n")
    assert "\n" in SHORT_INDENTED_SECRET[:11] and SHORT_INDENTED_SECRET[11] != "\n"

    first, cached, outputs = _status_everywhere(fake_ctl, "tst-midline")

    for out in outputs:
        _assert_lines_absent(out, _SHORT_INDENTED_LINES)
        for fragment in ("9xk2", "m3Rv8"):
            assert fragment not in out, f"secret fragment leaked: {fragment!r}"
    for doc in (first, cached):
        tail = doc["startupFailure"]["logTail"]
        assert doc["startupFailure"]["exitCode"] == "12"
        assert tail[0] == "engine: provider key follows"
        assert tail[-1] == "engine: fatal: provider key rejected"
        assert any("[REDACTED" in line for line in tail)


def test_status_redacts_a_crlf_secret_whose_line_break_is_the_stream_boundary(fake_ctl):
    """A value written with CRLF whose line break falls exactly where stdout
    stops (stdout carries no line end of its own) and whose indented rest opens
    stderr, past a stdout longer than 50 lines: it is masked before the last
    50 lines are chosen, and the neighbouring lines stay."""
    fake_ctl.seed("tst-crlfsplit", state=None)
    (fake_ctl.config_dir("tst-crlfsplit") / "llm-wiring.json").write_text(
        json.dumps({"env": {"EXAMPLE_PROVIDER_KEY": OTHER_SHORT_SECRET}}))
    fake_ctl.container("tst-crlfsplit", "exited")
    fake_ctl.fake.exit_code = "7"
    fake_ctl.fake.logs_out = ("".join(f"engine: step {i}\r\n" for i in range(60))
                              + _OTHER_SHORT_LINES[0])
    fake_ctl.fake.logs_err = ("\r\n".join(_OTHER_SHORT_LINES[1:]) + "\r\n"
                              "engine: fatal: provider key rejected\r\n")

    first, cached, outputs = _status_everywhere(fake_ctl, "tst-crlfsplit")

    for out in outputs:
        _assert_lines_absent(out, _OTHER_SHORT_LINES)
    for doc in (first, cached):
        tail = doc["startupFailure"]["logTail"]
        assert len(tail) == 50
        assert doc["startupFailure"]["exitCode"] == "7"
        assert tail[-1] == "engine: fatal: provider key rejected"
        assert tail[-3] == "engine: step 59"
        assert "[REDACTED" in tail[-2]


def _assert_split_crlf_secret_masked(fctl: FakeCtl, run_id: str, lines: tuple[str, ...],
                                     exit_code: str, first_line: str, last_line: str):
    first, cached, outputs = _status_everywhere(fctl, run_id)
    for out in outputs:
        _assert_lines_absent(out, lines)
    for doc in (first, cached):
        tail = doc["startupFailure"]["logTail"]
        assert doc["state"] == "startup_failed"
        assert doc["startupFailure"]["exitCode"] == exit_code
        assert tail[0] == first_line
        assert tail[-1] == last_line
        assert any("[REDACTED" in line for line in tail)
    return first


def test_status_redacts_a_secret_whose_crlf_is_split_cr_on_stdout_lf_on_stderr(fake_ctl):
    """The value's CRLF line break is itself split by the stream boundary: stdout
    ends on its CR, stderr opens with its LF. That pair is ONE line break of the
    joined log, so it is normalised after the join, never per stream (which would
    read two line breaks and leave no whole value to match)."""
    fake_ctl.seed("tst-crlf-cut", state=None)
    (fake_ctl.config_dir("tst-crlf-cut") / "llm-wiring.json").write_text(
        json.dumps({"env": {"EXAMPLE_PROVIDER_KEY": SHORT_INDENTED_SECRET}}))
    fake_ctl.container("tst-crlf-cut", "exited")
    fake_ctl.fake.exit_code = "37"
    fake_ctl.fake.logs_out = ("engine: provider key follows\r\n"
                              f"{_SHORT_INDENTED_LINES[0]}\r")
    fake_ctl.fake.logs_err = ("\n" + "\r\n".join(_SHORT_INDENTED_LINES[1:]) + "\r\n"
                              "engine: fatal: provider key rejected\r\n")

    _assert_split_crlf_secret_masked(fake_ctl, "tst-crlf-cut", _SHORT_INDENTED_LINES, "37",
                                     "engine: provider key follows",
                                     "engine: fatal: provider key rejected")


def test_status_redacts_a_split_crlf_secret_docker_answers_with_as_bytes(fake_ctl):
    """The same CR-on-stdout, LF-on-stderr split, answered as BYTES the way a real
    docker client's output is captured, past a stdout longer than 50 lines: the
    logs are read with their line ends untouched (decoding must not translate
    each stream's line ends on its own), so the value is masked whole before the
    last 50 lines are chosen."""
    fake_ctl.seed("tst-crlf-bytes", state=None)
    (fake_ctl.config_dir("tst-crlf-bytes") / "llm-wiring.json").write_text(
        json.dumps({"env": {"EXAMPLE_OTHER_KEY": OTHER_SHORT_SECRET}}))
    fake_ctl.container("tst-crlf-bytes", "exited")
    fake_ctl.fake.exit_code = "41"
    fake_ctl.fake.logs_out = ("".join(f"engine: step {i}\r\n" for i in range(60))
                              + "\r\n".join(_OTHER_SHORT_LINES[:2]) + "\r").encode()
    fake_ctl.fake.logs_err = (f"\n{_OTHER_SHORT_LINES[2]}\r\n"
                              "engine: fatal: other key rejected\r\n").encode()

    first = _assert_split_crlf_secret_masked(fake_ctl, "tst-crlf-bytes", _OTHER_SHORT_LINES,
                                             "41", "engine: step 12",
                                             "engine: fatal: other key rejected")
    tail = first["startupFailure"]["logTail"]
    assert len(tail) == 50
    assert tail[-3] == "engine: step 59"


def test_status_redacts_a_crlf_registered_secret_split_cr_lf_across_the_streams(fake_ctl):
    """A value REGISTERED with CRLF line breaks (as a credential file written on
    another platform keeps it), whose first break is split CR-on-stdout and
    LF-on-stderr: matched by its LF spelling in the joined, normalised log."""
    fake_ctl.seed("tst-crlf-reg", state=None)
    (fake_ctl.config_dir("tst-crlf-reg") / "llm-wiring.json").write_text(
        json.dumps({"env": {"EXAMPLE_PROVIDER_KEY": "\r\n".join(_OTHER_SHORT_LINES)}}))
    fake_ctl.container("tst-crlf-reg", "exited")
    fake_ctl.fake.exit_code = "5"
    fake_ctl.fake.logs_out = f"engine: key follows\n{_OTHER_SHORT_LINES[0]}\r".encode()
    fake_ctl.fake.logs_err = ("\n" + "\r\n".join(_OTHER_SHORT_LINES[1:]) + "\n"
                              "engine: fatal: key rejected\n").encode()

    _assert_split_crlf_secret_masked(fake_ctl, "tst-crlf-reg", _OTHER_SHORT_LINES, "5",
                                     "engine: key follows", "engine: fatal: key rejected")


# E.2: one table for the union rule of the startup-log scrub. A dead container's
# two streams can hold a credential in any join -- wholly in one stream, across
# the stdout/stderr boundary with or without a line break between, begun on
# stderr and finished on stdout -- and the scrub must hide a line whenever ANY
# reading of the two streams masks something on it. Each row: the registered
# credentials, what docker returned on each stream, and every fragment of those
# credentials (a line of a multiline value, or a half of one that crossed the
# boundary) that must appear in none of the five outputs.
_KEY3 = "\n".join(_SHORT_INDENTED_LINES)
_PLAIN_ONLY = "Prefix-A1  q7Zt4  W9xk2-Tail9"        # matches the plain join alone
_LF_ONLY = "  q7Zt4\n  W9xk2"                        # matches stdout+LF+stderr alone
_HEAD = "engine: loading provider keys\n"
_TAIL = "engine: fatal: provider keys rejected\n"
_TWIN = "B7v2x\nengine: boot checkpoint\nA4m9q"     # both streams, no final LF
_JOIN_ROWS = {
    "wholly-in-stdout": dict(
        secrets=[_KEY3], out=_HEAD + _KEY3 + "\n", err=_TAIL,
        leaks=_SHORT_INDENTED_LINES),
    "wholly-in-stderr": dict(
        secrets=[_KEY3], out=_HEAD, err=_KEY3 + "\n" + _TAIL,
        leaks=_SHORT_INDENTED_LINES),
    "across-boundary-no-separator": dict(
        secrets=["Kd83-Qm27-Zp51-Xw64"], out=_HEAD + "call with Kd83-Qm27-",
        err="Zp51-Xw64 failed\n" + _TAIL,
        leaks=("Kd83-Qm27-Zp51-Xw64", "Kd83-Qm27", "Zp51-Xw64")),
    "across-boundary-inserted-lf": dict(
        secrets=[_KEY3], out=_HEAD + _SHORT_INDENTED_LINES[0],
        err="\n".join(_SHORT_INDENTED_LINES[1:]) + "\n" + _TAIL,
        leaks=_SHORT_INDENTED_LINES),
    "split-crlf": dict(
        secrets=[_KEY3], out=_HEAD.replace("\n", "\r\n") + _SHORT_INDENTED_LINES[0] + "\r",
        err="\n" + "\r\n".join(_SHORT_INDENTED_LINES[1:]) + "\r\n" + _TAIL,
        leaks=_SHORT_INDENTED_LINES),
    "plain-only-and-lf-only-credentials": dict(
        secrets=[_PLAIN_ONLY, _LF_ONLY],
        out=_HEAD + "Prefix-A1  q7Zt4", err="  W9xk2-Tail9\n" + _TAIL,
        leaks=(_PLAIN_ONLY, "Prefix-A1", "Tail9", "q7Zt4", "W9xk2")),
    # Cases of the same rule the review did not list: a credential begun on
    # stderr and finished on stdout, a bare-CR line break at the boundary, and a
    # credential that is a longer value overlapping a shorter one.
    "begun-on-stderr-finished-on-stdout": dict(
        secrets=[_KEY3], out="\n".join(_SHORT_INDENTED_LINES[1:]) + "\n" + _TAIL,
        err=_HEAD + _SHORT_INDENTED_LINES[0],
        leaks=_SHORT_INDENTED_LINES),
    "bare-cr-at-the-boundary": dict(
        secrets=[_KEY3], out=_HEAD + _SHORT_INDENTED_LINES[0] + "\r",
        err="\r".join(_SHORT_INDENTED_LINES[1:]) + "\r" + _TAIL,
        leaks=_SHORT_INDENTED_LINES),
    "long-value-over-a-short-one-at-the-boundary": dict(
        secrets=["W9xk2-Zt8Vq", "q7Zt4  W9xk2-Zt8Vq-Mn40"],
        out=_HEAD + "echo q7Zt4", err="  W9xk2-Zt8Vq-Mn40 end\n" + _TAIL,
        leaks=("W9xk2-Zt8Vq", "Mn40", "q7Zt4")),
    # A CRLF the stream boundary cut in the OTHER order: a CR ending stderr and
    # an LF opening stdout are one line break of the stderr-then-stdout join
    # (the verify probe of db82aa3e0, an LF-registered value), and the same
    # rule's cases it did not list: a CRLF-registered value cut that way, and
    # both boundaries cut at once (one value each way round).
    "split-crlf-stderr-then-stdout": dict(
        secrets=["Px3\nRy4\nTz5"], out="\nRy4\nTz5\n" + _TAIL, err=_HEAD + "Px3\r",
        leaks=("Px3", "Ry4", "Tz5")),
    "split-crlf-stderr-then-stdout-crlf-registered": dict(
        secrets=["Hb61-wq\r\nJc72-er\r\nLd83-ty"],
        out="\nJc72-er\r\nLd83-ty\r\n" + _TAIL, err=_HEAD.replace("\n", "\r\n") + "Hb61-wq\r",
        leaks=("Hb61-wq", "Jc72-er", "Ld83-ty")),
    "split-crlf-at-both-boundaries": dict(
        secrets=["Px3\nRy4\nTz5", "Kd83-Qm27\nZp51-Xw64"],
        out="\nRy4\nTz5\n" + _TAIL + "engine: dumping Kd83-Qm27\r",
        err="\nZp51-Xw64\n" + _HEAD + "Px3\r",
        leaks=("Px3", "Ry4", "Tz5", "Kd83-Qm27", "Zp51-Xw64")),
    # Only the masked SOURCE SPANS are carried to the displayed text, never the
    # whole line of the reading that held them. A stdout that ends with no final
    # line break runs on, in the plain join, into the credential that opens
    # stderr (and the other way round): the line beside the credential is not
    # part of it, and is shown.
    "no-final-lf-neighbour-before-the-credential": dict(
        secrets=[_KEY3], out=_HEAD + "engine: local configuration loaded",
        err=_KEY3 + "\n" + _TAIL, leaks=_SHORT_INDENTED_LINES,
        kept=("engine: loading provider keys", "engine: local configuration loaded",
              "engine: fatal: provider keys rejected")),
    "no-final-lf-credential-before-a-neighbour": dict(
        secrets=[_KEY3], out=_HEAD + _KEY3, err=_TAIL, leaks=_SHORT_INDENTED_LINES),
    "neighbours-on-both-sides-of-a-split-credential": dict(
        secrets=[_KEY3], out=_HEAD + "engine: before it " + _SHORT_INDENTED_LINES[0],
        err="\n".join(_SHORT_INDENTED_LINES[1:]) + "\nengine: after it\n" + _TAIL,
        leaks=_SHORT_INDENTED_LINES[1:],
        kept=("engine: loading provider keys", "engine: after it",
              "engine: fatal: provider keys rejected")),
    # Two registered MULTILINE credentials crossing one boundary, one matched
    # only by the plain join of the streams and one only by the join with a
    # line break inserted between them, the second overlapping the first (the
    # review's dual-join probe). Every line of both is hidden, the lines
    # around them stay.
    "dual-join-multiline-credentials": dict(
        secrets=["Pa1x7\nQb2y8\nRc3z9", "Qb2y\n8\nRc3z"],
        out=_HEAD + "engine: local configuration loaded\nPa1x7\nQb2y",
        err="8\nRc3z9\n" + _TAIL, leaks=("Pa1x7", "Qb2y", "Rc3z9", "Rc3z"),
        kept=("engine: loading provider keys", "engine: local configuration loaded",
              "engine: fatal: provider keys rejected")),
    "dual-join-credentials-neighbours-in-the-shared-line": dict(
        secrets=["Pa1x7\nQb2y8\nRc3z9", "Qb2y\n8\nRc3z"],
        out=_HEAD + "engine: local configuration loaded",
        err="Pa1x7\nQb2y8\nRc3z9\n" + _TAIL, leaks=("Pa1x7", "Qb2y", "Rc3z9"),
        kept=("engine: loading provider keys", "engine: local configuration loaded",
              "engine: fatal: provider keys rejected")),
    # Two readings with the SAME text at different source locations: stdout
    # and stderr identical, so both join orders read alike, yet each matches
    # the credential at its own boundary (stdout's end into stderr's start,
    # and stderr's end into stdout's start). Every reading is projected, not
    # one per text (verify's probe of bbf3e879a: the inserted-LF joins), and
    # the same rule's cases it did not list: the plain joins, and the joins
    # of a CRLF the boundary cut in both orders.
    "identical-streams-inserted-lf-joins": dict(
        secrets=["A4m9q\nB7v2x"], out=_TWIN, err=_TWIN,
        leaks=("A4m9q", "B7v2x"), kept=("engine: boot checkpoint",)),
    "identical-streams-plain-joins": dict(
        secrets=["A4m9qB7v2x"], out=_TWIN, err=_TWIN,
        leaks=("A4m9q", "B7v2x"), kept=("engine: boot checkpoint",)),
    "identical-streams-split-crlf-joins": dict(
        secrets=["A4m9q\nB7v2x"], out="\n" + _TWIN + "\r", err="\n" + _TWIN + "\r",
        leaks=("A4m9q", "B7v2x"), kept=("engine: boot checkpoint",)),
    # Each stream opens on its OWN registered multiline credential and ends on
    # its own checkpoint line with no final LF: in each plain join the
    # checkpoint runs on into the other stream's credential, so one hunk holds
    # both masks with the checkpoint, unchanged, between them -- the scrub kept
    # it, so it is shown (verify's probe of d2c0a853d). The same rule's cases
    # it did not list: single-line credentials, and CRLF line ends throughout.
    "checkpoint-between-each-streams-own-credential": dict(
        secrets=["Ga5k1\nHb6m2", "Jc7n3\nKd8p4"],
        out="Ga5k1\nHb6m2\nengine: stdout checkpoint",
        err="Jc7n3\nKd8p4\nengine: stderr checkpoint",
        leaks=("Ga5k1", "Hb6m2", "Jc7n3", "Kd8p4"),
        kept=("engine: stdout checkpoint", "engine: stderr checkpoint")),
    "checkpoint-between-each-streams-own-single-line-credential": dict(
        secrets=["Mx4Lq-Vt83-Rn27", "Wz6Pk-Hs51-Cd09"],
        out="Mx4Lq-Vt83-Rn27\nengine: stdout checkpoint",
        err="Wz6Pk-Hs51-Cd09\nengine: stderr checkpoint",
        leaks=("Mx4Lq-Vt83-Rn27", "Wz6Pk-Hs51-Cd09"),
        kept=("engine: stdout checkpoint", "engine: stderr checkpoint")),
    "crlf-checkpoint-between-each-streams-own-credential": dict(
        secrets=["Ga5k1\r\nHb6m2", "Jc7n3\r\nKd8p4"],
        out="Ga5k1\r\nHb6m2\r\nengine: stdout checkpoint",
        err="Jc7n3\r\nKd8p4\r\nengine: stderr checkpoint",
        leaks=("Ga5k1", "Hb6m2", "Jc7n3", "Kd8p4"),
        kept=("engine: stdout checkpoint", "engine: stderr checkpoint")),
    # A credential that shares its first and last character with the marker
    # that replaces it ([ ... ]) is hidden to its last line.
    "bracketed-multiline-credential": dict(
        secrets=['[\n"Tk41x",\n"Vq52y"\n]'], out=_HEAD + '[\n"Tk41x",\n"Vq52y"\n]\n',
        err=_TAIL, leaks=("Tk41x", "Vq52y"), lines_absent=("[", "]")),
    # A checkpoint line whose text REPEATS inside a credential: stdout ends on
    # the checkpoint with no final line break, so the plain join runs it on into
    # the credential that opens stderr, and the second credential holds the same
    # checkpoint text again -- working a mask's place out from the text the scrub
    # kept cannot tell which of the two repeats the value stood beside (verify's
    # probe of f4e676cc9). The same rule's cases it did not list: the repeat as
    # the neighbour of a credential's last line, the checkpoint between two
    # streams' credentials with the repeat in both, and a JSON-escaped credential.
    "repeated-prefix-checkpoint-before-the-credential": dict(
        secrets=["Hb6m2yzHb6m2yz", "Kd83-Qm27Kd83-Qm27\nengine: checkpoint Ga5k1x"],
        out=_HEAD + "Hb6m2yzHb6m2yz\nengine: checkpoint",
        err="Kd83-Qm27Kd83-Qm27\nengine: checkpoint Ga5k1x\n" + _TAIL,
        leaks=("Hb6m2yzHb6m2yz", "Kd83-Qm27Kd83-Qm27", "Ga5k1x"),
        kept=("engine: loading provider keys", "engine: checkpoint",
              "engine: fatal: provider keys rejected")),
    "repeated-prefix-checkpoint-after-a-credential-ending-in-it": dict(
        secrets=["Ga5k1x\nZp51-Xw64 engine: checkpoint\nGa5k1x", "Ga5k1xZp51-Xw64"],
        out=_HEAD + "engine: checkpoint\nGa5k1xZp51-Xw64",
        err="Ga5k1x\nZp51-Xw64 engine: checkpoint\nGa5k1x\n" + _TAIL,
        leaks=("Ga5k1x", "Zp51-Xw64"),
        kept=("engine: loading provider keys", "engine: checkpoint",
              "engine: fatal: provider keys rejected")),
    "repeated-prefix-checkpoint-in-both-streams": dict(
        secrets=["Zp51-Xw64\nengine: checkpoint Hb6m2yz", "Ga5k1xGa5k1x"],
        out=_HEAD + "Zp51-Xw64\nengine: checkpoint Hb6m2yz\nengine: checkpoint",
        err="Ga5k1xGa5k1x\nengine: checkpoint\n" + _TAIL,
        leaks=("Zp51-Xw64", "Hb6m2yz", "Ga5k1xGa5k1x"),
        kept=("engine: loading provider keys", "engine: checkpoint",
              "engine: fatal: provider keys rejected")),
    "repeated-prefix-checkpoint-and-an-escaped-credential": dict(
        secrets=['Kd83"Qm27-Zp51'],
        out=_HEAD + 'engine: checkpoint',
        err='{"key": "Kd83\\"Qm27-Zp51"}\nengine: checkpoint\n' + _TAIL,
        leaks=("Kd83", "Qm27-Zp51"),
        kept=("engine: loading provider keys", "engine: checkpoint",
              "engine: fatal: provider keys rejected")),
    # Two registered credentials that OVERLAP in the log: the last line of one
    # is the first line of the other, so the scrub's own string replaces the
    # first and leaves the rest of the second readable (verify's note on
    # db1664c00). The spans cover every occurrence of every value, so no line of
    # either is shown. The same rule's cases it did not list: a credential that
    # overlaps ITSELF (it repeats, sharing its last line with its next copy),
    # an overlapping pair inside one JSON-escaped line, and the pair cut by the
    # stream boundary inside the line they share.
    "overlapping-multiline-credentials": dict(
        secrets=["Pa1x7\nQb2y8", "Qb2y8\nRc3z9"],
        out=_HEAD + "Pa1x7\nQb2y8\nRc3z9\n", err=_TAIL,
        leaks=("Pa1x7", "Qb2y8", "Rc3z9")),
    "credential-overlapping-itself": dict(
        secrets=["Xy4m1\nZw5n2\nXy4m1"],
        out=_HEAD + "Xy4m1\nZw5n2\nXy4m1\nZw5n2\nXy4m1\n", err=_TAIL,
        leaks=("Xy4m1", "Zw5n2")),
    "overlapping-credentials-in-one-json-line": dict(
        secrets=["Pa1x7\nQb2y8", "Qb2y8\nRc3z9"],
        out=_HEAD + json.dumps({"key": "Pa1x7\nQb2y8\nRc3z9"}) + "\n", err=_TAIL,
        leaks=("Pa1x7", "Qb2y8", "Rc3z9")),
    "overlapping-credentials-cut-in-their-shared-line": dict(
        secrets=["Pa1x7\nQb2y8", "Qb2y8\nRc3z9"],
        out=_HEAD + "Pa1x7\nQb2", err="y8\nRc3z9\n" + _TAIL,
        leaks=("Pa1x7", "Qb2y8", "Rc3z9")),
    # A match the masking itself completes: stdout ends on a credential, stderr
    # opens on `boot checkpoint`, and a line of another multiline credential is
    # `]boot checkpoint` -- which neither stream nor any join holds until the
    # first replacement's closing `]` stands before the checkpoint (verify's
    # probe of cdfb0a658). That match stands for the marker it took in, never
    # for the checkpoint. The same rule's cases it did not list: the marker's
    # OPENING `[` completing a fragment with the line before it, a registered
    # value (not a backstop fragment) completed by a longer one's marker, and a
    # completion seen only in a JSON-escaped body once it is decoded.
    "checkpoint-after-a-marker-completing-a-backstop-fragment": dict(
        secrets=["Kd83-Qm27-Zp51-Xw64", "Zz9q-Ww8r-Tt7u\n]boot checkpoint"],
        out=_HEAD + "token Kd83-Qm27-Zp51-Xw64", err="boot checkpoint\n" + _TAIL,
        leaks=("Kd83-Qm27", "Zp51-Xw64"),
        kept=("engine: loading provider keys", "boot checkpoint",
              "engine: fatal: provider keys rejected")),
    "checkpoint-before-a-marker-completing-a-backstop-fragment": dict(
        secrets=["Kd83-Qm27-Zp51-Xw64", "Zz9q-Ww8r-Tt7u\nboot ok["],
        out=_HEAD + "engine: boot ok", err="Kd83-Qm27-Zp51-Xw64 rejected\n" + _TAIL,
        leaks=("Kd83-Qm27", "Zp51-Xw64"),
        kept=("engine: loading provider keys", "engine: boot ok",
              "engine: fatal: provider keys rejected")),
    "checkpoint-after-a-marker-completing-a-registered-value": dict(
        secrets=["Kd83-Qm27-Zp51-Xw64", "]boot checkpoint"],
        out=_HEAD + "token Kd83-Qm27-Zp51-Xw64", err="boot checkpoint\n" + _TAIL,
        leaks=("Kd83-Qm27", "Zp51-Xw64"),
        kept=("engine: loading provider keys", "boot checkpoint",
              "engine: fatal: provider keys rejected")),
    "escaped-checkpoint-after-a-marker-completing-a-backstop-fragment": dict(
        secrets=["Kd83-Qm27-Zp51-Xw64", "Zz9q-Ww8r-Tt7u\n]\tboot checkpoint"],
        out=_HEAD + '{"key": "Kd83-Qm27-Zp51-Xw64',
        err='\\u0009boot checkpoint"}\n' + _TAIL,
        leaks=("Kd83-Qm27", "Zp51-Xw64"),
        kept=("engine: loading provider keys", '\\u0009boot checkpoint"}',
              "engine: fatal: provider keys rejected")),
    # Two masked stretches thousands of lines apart (a credential near the top
    # of stdout, another near the end of stderr): every nonsecret line between
    # them is still shown, whether the lines between are all different or all
    # the same line repeated; only the credentials' own lines are hidden.
    "masks-thousands-of-lines-apart": dict(
        secrets=[_KEY3, "Kd83-Qm27-Zp51-Xw64"],
        out=_HEAD + _KEY3 + "\n" + "".join(f"engine: step {i}\n" for i in range(3000)),
        err="engine: retry with Kd83-Qm27-Zp51-Xw64\n" + "engine: backoff\n" + _TAIL,
        leaks=(*_SHORT_INDENTED_LINES, "Kd83-Qm27-Zp51-Xw64"),
        shown=[*(f"engine: step {i}" for i in range(2953, 3000)), None, "engine: backoff",
               "engine: fatal: provider keys rejected"]),
    "masks-apart-across-thousands-of-repeated-lines": dict(
        secrets=[_KEY3, "Kd83-Qm27-Zp51-Xw64"],
        out=_HEAD + _KEY3 + "\n" + "engine: waiting\n" * 3000,
        err="engine: retry with Kd83-Qm27-Zp51-Xw64\n" + "engine: waiting\n" * 20 + _TAIL,
        leaks=(*_SHORT_INDENTED_LINES, "Kd83-Qm27-Zp51-Xw64"),
        shown=[*["engine: waiting"] * 27, None,
               *["engine: waiting"] * 20, "engine: fatal: provider keys rejected"]),
}


@pytest.mark.parametrize("row", _JOIN_ROWS.values(), ids=_JOIN_ROWS.keys())
def test_startup_tail_hides_every_line_any_reading_of_the_streams_masks(fake_ctl, row):
    """Each row is driven twice, on two separate unrecorded runs: once with the
    first `status` asked for JSON (the text is then the record's) and once with
    it asked for text. Each run reads the container's log exactly once."""
    for fresh in ("json", "text"):
        run_id = f"tst-union-{fresh}"
        fake_ctl.seed(run_id, state=None)
        (fake_ctl.config_dir(run_id) / "llm-wiring.json").write_text(json.dumps({"env": {
            f"EXAMPLE_PROVIDER_KEY_{n}": value for n, value in enumerate(row["secrets"])}}))
        fake_ctl.container(run_id, "exited")
        fake_ctl.fake.exit_code = "29"
        fake_ctl.fake.logs_out = row["out"]
        fake_ctl.fake.logs_err = row["err"]

        first, cached, outputs = _status_everywhere(fake_ctl, run_id, fresh)

        for out in outputs:
            for fragment in row["leaks"]:
                assert fragment.strip() not in out, f"credential fragment leaked: {fragment!r}"
        kept = row.get("kept", () if "shown" in row else (
            "engine: loading provider keys", "engine: fatal: provider keys rejected"))
        for doc in (first, cached):
            failure = doc["startupFailure"]
            assert doc["state"] == "startup_failed"
            assert failure["exitCode"] == "29"
            # the 50-line cap: a log thousands of lines long gives exactly 50
            if "shown" in row:
                assert len(failure["logTail"]) == 50
            else:
                assert len(failure["logTail"]) <= 50
            shown = row.get("shown")
            for line in kept:
                assert line in failure["logTail"], f"neighbour line hidden: {line!r}"
            for line in row.get("lines_absent", ()):
                assert line not in failure["logTail"], f"credential line shown: {line!r}"
            if shown is not None:
                # The last lines are exactly these (None: the masked line, which
                # carries a marker): no nonsecret line between two distant masked
                # stretches is hidden.
                last = failure["logTail"][-len(shown):]
                assert [None if "[REDACTED" in line else line for line in last] == shown
            assert any("[REDACTED" in line for line in failure["logTail"])
        for text in outputs[1::3]:
            assert "exited with code 29" in text


def _spans_of(text: str, *values: str, then: dict[str, str] | None = None) -> list[str]:
    """The stretches of `text` the redactor reports it masked, for `values`
    registered under one label."""
    _, spans = scrub_text_spans(text, extra={v: "EXAMPLE" for v in values}, then=then)
    return [text[a:b] for a, b, _ in spans]


def test_redactor_reports_the_exact_source_span_of_every_value_it_masks():
    """E.2: `scrub_text_spans` / `mask_values_spans` say WHERE in the original
    text each mask stood -- the stretch of a credential across lines, the one
    that shares its first and last character with the marker (`[` ... `]`),
    two credentials on one line with the text between them kept, a checkpoint
    line run on between two credentials kept -- so a displayed line is hidden
    only when a real mask touches it. (These cases moved here from the
    comparison-based `_masked_spans`, which no longer exists.)"""
    head = "engine: local configuration loaded"
    assert _spans_of(f"{head}  q7Zt4\n  W9xk2\n  m3Rv8\nafter\n",
                     "  q7Zt4\n  W9xk2\n  m3Rv8") == ["  q7Zt4\n  W9xk2\n  m3Rv8"]
    assert _spans_of('a [\n  "Tk41x"\n]\nb\n', '[\n  "Tk41x"\n]') == ['[\n  "Tk41x"\n]']
    assert _spans_of("key Kd83-Qm27 and Zp51-Xw64 end\n", "Kd83-Qm27", "Zp51-Xw64") == [
        "Kd83-Qm27", "Zp51-Xw64"]
    assert _spans_of("Ga5k1\nHb6m2\nengine: stdout checkpointJc7n3\nKd8p4\nend\n",
                     "Ga5k1\nHb6m2", "Jc7n3\nKd8p4") == ["Ga5k1\nHb6m2", "Jc7n3\nKd8p4"]
    assert _spans_of("a\nKd83-Qm27\nb\nc\nZp51-Xw64\nd\n", "Kd83-Qm27", "Zp51-Xw64") == [
        "Kd83-Qm27", "Zp51-Xw64"]
    assert _spans_of("same\n", "Kd83-Qm27") == []
    assert scrub_text_spans("same\n", extra={}) == ("same\n", [])


def test_redactor_span_of_a_value_beside_a_repeat_of_the_text_it_kept_is_where_it_stood():
    """E.2: the text a scrub keeps can occur again beside the value it masks (a
    checkpoint line, a prefix of a credential's own line), and the span is still
    the value's own place -- never stretched to cover the repeat, which is what
    working the place out from the masked text had to guess at. Two
    credentials with a checkpoint line between them, the checkpoint repeated
    inside the second credential, and the same text in a second pass."""
    cp = "engine: checkpoint"
    second = f"Kd83-Qm27\n{cp} Ga5k1x"
    text = f"{cp}Hb6m2yzHb6m2yz\n{cp}\n{second}\n{cp}\n"
    assert _spans_of(text, "Hb6m2yzHb6m2yz", second) == ["Hb6m2yzHb6m2yz", second]
    _, spans = scrub_text_spans(text, extra={"Hb6m2yzHb6m2yz": "ONE", second: "TWO"})
    assert [(text[a:b], mark) for a, b, mark in spans] == [
        ("Hb6m2yzHb6m2yz", "[REDACTED:ONE]"), (second, "[REDACTED:TWO]")]
    assert text.index("Hb6m2yzHb6m2yz") == spans[0][0]
    # the same text masked by the second pass (the per-line backstop), where the
    # first pass has already put its marker in the text
    spans = scrub_text_spans(text, extra={"Hb6m2yzHb6m2yz": "ONE"},
                             then={"Kd83-Qm27": "[REDACTED:TWO]",
                                   f"{cp} Ga5k1x": "[REDACTED:TWO]"})[1]
    assert [text[a:b] for a, b, _ in spans] == ["Hb6m2yzHb6m2yz", "Kd83-Qm27", f"{cp} Ga5k1x"]


def test_redactor_spans_cover_every_occurrence_of_values_that_overlap():
    """E.2: where two registered values overlap in the text (one's last line
    the other's first, a value repeating over itself, either JSON-escaped, the
    second only overlapping a first pass's marker), the string is still
    `mask_values`'s, and the spans also cover each occurrence the string's
    first replacement cut into, so every character of every value is in a span
    while the text beside them is in none."""
    one, two = "Pa1x7\nQb2y8", "Qb2y8\nRc3z9"
    marks = {one: "[REDACTED:ONE]", two: "[REDACTED:TWO]"}

    def covered(text: str, spans) -> set[int]:
        return {i for a, b, _ in spans for i in range(a, b)}

    for text, values in ((f"pre {one}\nRc3z9 post", (one, two)),
                         (f"pre {json.dumps('Pa1x7' + chr(10) + two)} post", (one, two)),
                         ("pre Xy4m1\nZw5n2\nXy4m1\nZw5n2\nXy4m1 post", ("Xy4m1\nZw5n2\nXy4m1",))):
        mapping = {v: marks.get(v, "[REDACTED:SELF]") for v in values}
        masked, spans = mask_values_spans(text, mapping)
        assert masked == mask_values(text, mapping)
        lo, hi = text.index(" ") + 1, text.rindex(" ")
        if text[lo] == '"':     # the JSON literal's quotes are not part of a value
            lo, hi = lo + 1, hi - 1
        assert covered(text, spans) == set(range(lo, hi)), (text, spans)
        assert spans == sorted(spans, key=lambda sp: (sp[0], sp[1]))
    # a second-pass value overlapping the first pass's marker is still covered
    text = f"pre {one}\nRc3z9 post"
    masked, spans = mask_values_spans(text, {one: "[REDACTED:ONE]"},
                                      {"Qb2y8\nRc3z9": "[REDACTED:TWO]"})
    assert masked == mask_values(mask_values(text, {one: "[REDACTED:ONE]"}),
                                 {"Qb2y8\nRc3z9": "[REDACTED:TWO]"})
    assert covered(text, spans) == set(range(4, len(text) - 5))
    assert ("Qb2y8\nRc3z9", "[REDACTED:TWO]") in [(text[a:b], m) for a, b, m in spans]


def test_redactor_span_of_a_match_a_marker_completes_is_that_marker_s_alone():
    """E.2: a value or backstop fragment can match only once an earlier
    replacement has written its marker -- `]boot checkpoint` after the `]` of
    `[REDACTED:...]`, `boot ok[` before its `[` -- in the same map or the next,
    in plain text or in a decoded JSON body. No such match occurs in the
    original, so its span is the earlier marker's stretch and never the kept
    text it ran on into; the string returned is still `mask_values`'s."""
    key = "Kd83-Qm27-Zp51-Xw64"
    frag = {"]boot checkpoint": "[REDACTED:EXAMPLE]"}
    text = f"token {key}boot checkpoint\n"
    assert _spans_of(text, key, then=frag) == [key, key]
    assert scrub_text_spans(text, extra={key: "EXAMPLE"}, then=frag)[0] == mask_values(
        scrub_text(text, extra={key: "EXAMPLE"}), frag)
    assert _spans_of(text, key, "]boot checkpoint") == [key, key]
    assert set(_spans_of(f"engine: boot ok{key} rejected\n", key,
                         then={"boot ok[": "[REDACTED:EXAMPLE]"})) == {key}
    escaped = f'{{"key": "{key}\\u0009boot checkpoint"}}\n'
    assert set(_spans_of(escaped, key, then={"]\tboot checkpoint": "[REDACTED:EXAMPLE]"})) == {key}
    # a fragment the original itself holds is still its own span
    assert _spans_of(f"token {key}\n]boot checkpoint\n", key, then=frag) == [
        key, "]boot checkpoint"]


def test_redactor_spans_name_the_whole_escape_a_value_was_spelled_as():
    """E.2: a value the log spells with JSON escapes (a quoted document, one
    nested inside another, a `\\uXXXX` for every character, a surrogate pair)
    is masked by the same routine, and its span is the stretch of the ORIGINAL
    text the escaped spelling filled -- the escape sequences whole, none of the
    text beside them -- on the first pass and on the second."""
    value = 'Kd83"Qm27-\u00e9\U0001f600'
    once = json.dumps(value)[1:-1]
    twice = json.dumps(once)[1:-1]
    every = "".join(f"\\u{ord(c):04x}" if ord(c) < 0x10000 else "\\ud83d\\ude00" for c in value)
    raw = json.dumps(value, ensure_ascii=False)[1:-1]
    mark = "[REDACTED:EXAMPLE]"
    for text, spelling in ((f'pre {{"k": "{once}"}} post', once),
                           (f'pre {{"doc": "{twice}"}} post', twice),
                           (f'pre "{every}" post', every),
                           (f'pre "{raw}" post', raw),
                           (f"pre {value} post", value)):
        masked, spans = mask_values_spans(text, {value: mark})
        assert masked == mask_values(text, {value: mark})
        assert "Qm27" not in masked
        assert [(text[a:b], m) for a, b, m in spans] == [(spelling, mark)]
        # a second pass over the first one's output keeps the first pass's offsets
        both = mask_values_spans(text, {value: mark}, {"post": "[REDACTED:TAIL]"})[1]
        assert both == [*spans, (len(text) - 4, len(text), "[REDACTED:TAIL]")]


def test_redactor_spans_return_the_text_mask_values_returns_whatever_the_input():
    """E.2: `mask_values_spans` changes nothing about what is masked: for a
    seeded mix of plain, escaped (once, twice, `\\uXXXX`) and noise text, two
    maps one after the other, its text is `mask_values`'s string, every span is a
    non-empty stretch inside the original, and putting the markers into the
    original at the spans gives the same string whenever no escape sequence
    beside a mask was re-spelled."""
    import random
    rnd = random.Random(20261221)
    secrets = ["Kd83-Qm27", "Zp51\nXw64", 'q"uo\\te-9', "\u00fcn\u00ef-c\u00f6d\u00e9-1",
               "a\U0001f600bcdefg", "Tk41x[]ab"]

    def esc(v: str) -> str:
        return json.dumps(v, ensure_ascii=rnd.random() < 0.5)[1:-1]

    first = {v: f"[REDACTED:{i}]" for i, v in enumerate(secrets[:4])}
    then = {v: f"[REDACTED:p{i}]" for i, v in enumerate(secrets[2:])}
    for _ in range(3000):
        parts = []
        for _ in range(rnd.randint(1, 6)):
            v, kind = rnd.choice(secrets), rnd.random()
            parts.append(v if kind < 0.3 else esc(v) if kind < 0.6 else esc(esc(v)) if kind < 0.7
                         else "".join(f"\\u{ord(c):04x}" if ord(c) < 0x10000 else "\\ud83d\\ude00"
                                      for c in v) if kind < 0.8
                         else rnd.choice(["noise ", "\\n", 'x\\"y', "\\u00e9 ", "[REDACTED:A]"]))
        text = "".join(parts)
        if rnd.random() < 0.3:
            text = '{"k": "' + text + '"}'
        masked, spans = mask_values_spans(text, first, then)
        assert masked == mask_values(mask_values(text, first), then)
        assert all(0 <= a < b <= len(text) for a, b, _ in spans), (text, spans)
    plain = [rnd.choice(secrets + ["noise ", "\n"]) for _ in range(200)]
    for _ in range(2000):
        text = "".join(rnd.choice(plain) for _ in range(rnd.randint(1, 8)))
        masked, spans = mask_values_spans(text, first)
        pos, rebuilt = 0, []
        for a, b, mark in spans:
            rebuilt += [text[pos:a], mark]
            pos = b
        assert "".join(rebuilt) + text[pos:] == masked


def test_startup_log_scrub_hides_a_short_lined_value_however_the_streams_cut_it():
    """E.2: whatever line ends a short-lined multiline value was written with
    (LF, CRLF, bare CR, each break its own), wherever the two streams cut it --
    mid-token, inside a CRLF, on a line break -- and whichever stream the
    process began it on, no line of it survives `_scrub_merged_streams`.
    Seeded, so a failure is reproducible; each line is shorter than
    `MIN_SECRET_LEN`, so the per-line backstop cannot hide it and only a join
    of the two streams can."""
    import random
    from ralphd.cli.main import MIN_SECRET_LEN, _scrub_merged_streams
    rnd = random.Random(20261221)
    for _ in range(1500):
        toks = [f"{rnd.choice('ABCDEFGH')}{rnd.randint(10, 99)}{rnd.choice('wxyz')}"
                for _ in range(rnd.randint(2, 4))]
        assert all(len(tok) < MIN_SECRET_LEN for tok in toks)
        value = rnd.choice(["\n", "\r\n"]).join(toks)
        eols = [rnd.choice(["\n", "\r\n", "\r"]) for _ in toks]
        body = "".join(tok + eol for tok, eol in zip(toks, eols))
        if rnd.random() < 0.5:
            body = body[:-len(eols[-1])] + rnd.choice(["", " then more\n"])
        text = (rnd.choice(["", "engine: start\n", "engine: key "]) + body
                + rnd.choice(["", "engine: fatal\n"]))
        cut = rnd.randint(0, len(text))
        first, second = text[:cut], text[cut:]
        if rnd.random() < 0.3:      # the other stream says something else too
            if rnd.random() < 0.5:
                first = rnd.choice(["noise line\n", "noise"]) + first
            else:
                second += rnd.choice(["noise line\n", "noise"])
        out, err = (first, second) if rnd.random() < 0.5 else (second, first)
        lf_value = value.replace("\r\n", "\n")

        def scrub(t: str):
            return scrub_text_spans(t, extra={value: "EXAMPLE", lf_value: "EXAMPLE"})[1]
        shown = _scrub_merged_streams(out, err, scrub=scrub)
        assert not [tok for tok in toks if tok in shown], (value, out, err, shown)
    # Identical streams, each ending on a value's head and opening on its rest:
    # every join order reads alike, yet each matches at its own boundary, so
    # every copy of every token is part of a match and none may survive.
    for _ in range(600):
        toks = [f"{rnd.choice('ABCDEFGH')}{rnd.randint(10, 99)}{rnd.choice('wxyz')}"
                for _ in range(rnd.randint(2, 3))]
        sep = rnd.choice(["\n", "\r\n", ""])
        value = sep.join(toks)
        lf_value = value.replace("\r\n", "\n")
        k = rnd.randint(1, len(toks) - 1)
        head = sep.join(toks[:k]) + (sep if rnd.random() < 0.5 else "")
        rest = value[len(head):]
        twin = (rest + ("\n" if rest and rnd.random() < 0.5 else "")
                + rnd.choice(["engine: boot checkpoint\n", "x\n", ""]) + head)

        def scrub(t: str):
            return scrub_text_spans(t, extra={value: "EXAMPLE", lf_value: "EXAMPLE"})[1]
        shown = _scrub_merged_streams(twin, twin, scrub=scrub)
        assert not [tok for tok in toks if tok in shown], (value, twin, shown)
    # Each stream opens on its own value and ends on its own checkpoint line,
    # with or without a final line break, in any line ends: no token survives,
    # and both checkpoint lines are shown whole, however the joins run them on
    # into the other stream's value.
    for _ in range(1500):
        values, streams = [], []
        for name in ("stdout", "stderr"):
            toks = [f"{rnd.choice('ABCDEFGH')}{rnd.randint(10, 99)}{rnd.choice('wxyz')}"
                    for _ in range(rnd.randint(1, 3))]
            eol = rnd.choice(["\n", "\r\n"])
            value = eol.join(toks)
            values.append((toks, value))
            streams.append(rnd.choice(["", "engine: start" + eol]) + value + eol
                           + f"engine: {name} checkpoint" + rnd.choice(["", eol]))
        extra = {}
        for _toks, value in values:
            extra[value] = extra[value.replace("\r\n", "\n")] = "EXAMPLE"

        def scrub(t: str):
            return scrub_text_spans(t, extra=extra)[1]
        shown = _scrub_merged_streams(*streams, scrub=scrub)
        assert not [tok for toks, _v in values for tok in toks if tok in shown], (
            streams, shown)
        lines = shown.splitlines()
        assert "engine: stdout checkpoint" in lines, (streams, shown)
        assert "engine: stderr checkpoint" in lines, (streams, shown)


# --------------------------------------------------------------------------
# another program on a dead run's port: no answer of an engine
# --------------------------------------------------------------------------

@pytest.mark.parametrize("answer", [
    pytest.param(None, id="connection-reset"),
    pytest.param(b"", id="closed-without-an-answer"),
    pytest.param(b"220 not http\r\n", id="not-http"),
    pytest.param(b"HTTP/1.1 200 OK\r\nContent-Length: 99\r\n\r\n{", id="cut-short"),
])
def test_status_falls_back_to_the_run_dir_when_the_port_gives_no_http_answer(
        ctl, answer):
    rdir = _seed_status(ctl, "tst-foreign", state="failed")
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(30)

        def serve_once():
            conn, _ = server.accept()
            with conn:
                conn.settimeout(30)
                conn.recv(65536)
                if answer is None:  # close with a reset
                    conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                    struct.pack("ii", 1, 0))
                else:
                    conn.sendall(answer)

        host = json.loads((rdir / "host.json").read_text())
        host["apiUrl"] = f"http://127.0.0.1:{server.getsockname()[1]}"
        (rdir / "host.json").write_text(json.dumps(host))
        seed_endpoint(ctl.registry, "tst-foreign", server.getsockname()[1])
        thread = threading.Thread(target=serve_once, daemon=True)
        thread.start()
        res = ctl.run("--json", "status", "tst-foreign")
        thread.join(30)

    assert not thread.is_alive()
    assert res.returncode == 0, res.stderr
    assert "API unreachable" in res.stderr
    shown = json.loads(res.stdout)
    assert (shown["state"], shown["live"]) == ("failed", False)
