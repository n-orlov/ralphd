"""PRD v0.44 requirement C: an escalation is an event, with or without a
notifier.

`LoopSupervisor._escalation_message` writes one `notification.escalation` per
escalation message and then sends it if it can. Each row of C's table drives
its real engine site.
"""

from __future__ import annotations

import asyncio
import json
import threading

import pytest

from ralphd.engine import hat_tools, ladder, redact, state
from ralphd.engine.config import MAX_NOTIFY_CHARS
from ralphd.engine.run_record import build_notifications_section
from tests.conftest import ScriptedRunner, attach_runner, make_supervisor
from tests.event_wait import wait_bound

RUN_ID = "escalation-event"
ESCALATION = "notification.escalation"
NOTIFIER_URL = "http://notifier.example.invalid/notify"
HUB = "http://hub.example.invalid"
NOW = 1_800_000_000.0
FIELDS = {"runId", "stage", "reason", "approach", "planPhase", "question",
          "taskIds", "hubPath", "text"}
FINDING = {"severity": "blocking", "curable": True, "clause": "C.1",
           "evidence": "still not fixed", "cured_when": "C.1 is fixed"}
HELD_PLAN = [
    {"id": "001", "title": "held", "status": "petitioned",
     "successCriteria": "c1"},
    {"id": "002", "title": "waits", "status": "pending",
     "dependsOn": ["001"], "successCriteria": "c2"},
]


def _supervisor(tmp_path, **cfg):
    defaults = dict(run_id=RUN_ID, cfg_defaults=False, max_approaches=1,
                    approach=1, prd=True, status={"state": "running"},
                    infra_retry_backoff_s=[0.0], infra_retry_backoff_max_s=0.0,
                    infra_outage_budget_s=0.0)
    sup = make_supervisor(tmp_path / "run", **{**defaults, **cfg})
    sup._now_epoch = lambda: NOW
    return sup


def _events(sup, type_: str | None = None) -> list[dict]:
    return [e for e in state.read_events(sup.run.root)
            if type_ is None or e["type"] == type_]


def _question(sup, kind: str, trigger: str, *, expires: bool) -> dict:
    minutes = state.DEFAULT_INPUT_TIMEOUT_MIN
    return {"kind": kind, "trigger": trigger,
            "expiresAt": (state.utc_from_epoch(NOW + minutes * 60)
                          if expires else None)}


class _AtThePark(Exception):
    pass


# -- one driver per row of C's table: (supervisor, expected fields) ----------

def _commit_secret(tmp_path, **cfg):
    sup = _supervisor(tmp_path, **cfg)

    def drive():
        sup.run.emit(sup.COMMIT_SECRET_SCAN_EVENT, sha="a" * 40, part="diff",
                     variable="EXAMPLE_TOKEN")
        sup._park_for_commit_secret("b" * 40, "a" * 40)

    return sup, drive, dict(
        reason="commit_secret",
        question=_question(sup, "secret", "commit_secret", expires=False))


def _operator_input_needed(tmp_path, **cfg):
    sup = _supervisor(tmp_path, **cfg)

    def drive():
        sup._pause_and_escalate_operator_input_needed(
            1, [dict(FINDING)], False, trigger="cure_rounds_spent")

    return sup, drive, dict(
        reason="operator_input_needed",
        question=_question(sup, "findings", "cure_rounds_spent",
                           expires=True))


def _gate_operator_input_needed(tmp_path, **cfg):
    sup = _supervisor(tmp_path, **cfg)

    def drive():
        sup._pause_and_escalate_gate_operator_input_needed(
            1, [dict(FINDING)], False, trigger="cure_rounds_spent")

    return sup, drive, dict(
        reason="verdict_gate_operator_input_needed",
        question=_question(sup, "findings", "cure_rounds_spent",
                           expires=True))


def _phase_gate(tmp_path, **cfg):
    sup = _supervisor(tmp_path, operator_input_needed_pause=True, **cfg)

    def drive():
        asyncio.run(sup._park_phase_gate(
            "build", "review", 1,
            ladder.Decision("park", "cure_rounds_spent"), [dict(FINDING)]))

    return sup, drive, dict(
        reason="phase_gate_operator_input_needed", planPhase="build",
        question=_question(sup, "findings", "cure_rounds_spent",
                           expires=True))


def _last_cure_pass(tmp_path, **cfg):
    sup = _supervisor(tmp_path, **cfg)

    def drive():
        sup._pause_and_escalate_last_cure_pass("review", 1, [dict(FINDING)])

    return sup, drive, dict(
        reason="operator_input_needed",
        question=_question(sup, "findings", ladder.TRIGGER_LAST_CURE_PASS,
                           expires=True))


def _replaced_last_cure_pass(tmp_path, **cfg):
    sup = _supervisor(tmp_path, cure_pass_ceiling=0, **cfg)
    parked = state.build_input_question(
        judge="review", trigger=ladder.TRIGGER_LAST_CURE_PASS,
        blocking=[dict(FINDING)], cure_rounds_used=0, cure_rounds_allowed=1,
        approach=1, max_approaches=1, parked_at_epoch=NOW - 60)
    sup.run.update_status(state="awaiting_input", inputQuestion=parked,
                          pauseReason="operator_input_needed")

    def drive():
        assert sup._replace_cut_last_cure_pass_question(parked)

    return sup, drive, dict(
        reason="operator_input_needed",
        question=_question(sup, "findings", "cure_rounds_spent",
                           expires=True))


def _verified_unchanged(tmp_path, **cfg):
    sup = _supervisor(tmp_path, tasks=[dict(t) for t in HELD_PLAN], **cfg)
    head = "c" * 40
    sup._workspace_head_sha = lambda: head

    def drive():
        sup._park_for_verified_unchanged(
            1, {"head": head, "tasks": [["001", "petitioned", False]]})

    return sup, drive, dict(
        reason="verified_unchanged",
        question=_question(sup, "verified_unchanged", "verified_unchanged",
                           expires=False))


def _petition_held(tmp_path, **cfg):
    """`_step_worker`'s own message. The park that follows it in the same
    pass is another message (`petition_hold`, its own row): the stub ends the
    pass there."""
    sup = _supervisor(tmp_path, tasks=[dict(t) for t in HELD_PLAN],
                      vigilant=False, iterations=5, **cfg)
    attach_runner(sup, ScriptedRunner({}))

    def park(*args):
        raise _AtThePark()

    sup._park_for_petition_hold = park

    def drive():
        with pytest.raises(_AtThePark):
            asyncio.run(sup._step_worker())

    return sup, drive, dict(
        reason="petition_held", taskIds=["001"], question=None)


def _petition_hold(tmp_path, **cfg):
    sup = _supervisor(tmp_path, tasks=[dict(t) for t in HELD_PLAN], **cfg)

    def drive():
        sup._park_for_petition_hold(
            sup.run.read_tasks(), {"002": ["001"]}, ["001"])

    return sup, drive, dict(
        reason="petition_hold", taskIds=["001"],
        question=_question(sup, "petition_hold", "petition_hold",
                           expires=False))


def _dead_end_park(tmp_path, **cfg):
    sup = _supervisor(tmp_path, **cfg)

    def drive():
        sup._park_for_dead_end("unreachable", ["001", "002"])

    return sup, drive, dict(
        reason="dead_end", taskIds=["001", "002"],
        question=_question(sup, "dead_end", "dead_end", expires=False))


def _dead_end_escalation(reason: str):
    def row(tmp_path, **cfg):
        sup = _supervisor(tmp_path, **cfg)

        def drive():
            asyncio.run(sup._escalate_dead_end(
                "stagnation", ["001"], reason))

        return sup, drive, dict(
            reason=f"dead_end_{reason}", taskIds=["001"], question=None)

    return row


def _park_on_findings(sup, plan_phase: str | None = None) -> dict:
    """A real findings park with the default input timeout, and nothing sent
    for it: the message under test is a later one."""
    sup._park_for_input(
        reason=(sup.PHASE_GATE_PARK_REASON if plan_phase
                else "operator_input_needed"),
        judge="review", trigger="cure_rounds_spent",
        blocking=[dict(FINDING)], approach=1, plan_phase=plan_phase)
    return sup.run.read_status()["inputQuestion"]


def _reminder(tmp_path, **cfg):
    sup = _supervisor(tmp_path, **cfg)
    parked = _park_on_findings(sup)

    def drive():
        sup._send_input_reminder(parked)

    return sup, drive, dict(
        stage="reminder", reason="cure_rounds_spent",
        question=_question(sup, "findings", "cure_rounds_spent",
                           expires=True))


def _input_timeout(tmp_path, **cfg):
    sup = _supervisor(tmp_path, **cfg)
    _park_on_findings(sup)

    def drive():
        sup._carry_out_input_timeout()

    return sup, drive, dict(
        stage="timed_out", reason="cure_rounds_spent",
        question=_question(sup, "findings", "cure_rounds_spent",
                           expires=True))


def _phase_input_timeout(tmp_path, **cfg):
    sup = _supervisor(tmp_path, **cfg)
    _park_on_findings(sup, plan_phase="build")

    def drive():
        asyncio.run(sup._carry_out_phase_input_timeout())

    return sup, drive, dict(
        stage="timed_out", reason="cure_rounds_spent", planPhase="build",
        question=_question(sup, "findings", "cure_rounds_spent",
                           expires=True))


DEFERRED_PLAN = [{"id": "001", "title": "waits", "status": "pending",
                  "successCriteria": "c1", "deferredNeedsOperator": True,
                  "deferredUntil": state.utc_from_epoch(NOW + 3600)}]


def _operator_wait(tmp_path, **cfg):
    sup = _supervisor(tmp_path, **cfg)

    def drive():
        sup._note_operator_needed({"tasks": [dict(DEFERRED_PLAN[0])]})

    return sup, drive, dict(reason="declared", taskIds=["001"], question=None)


ROWS = {
    "_say_operator_needed": _operator_wait,
    "_park_for_commit_secret": _commit_secret,
    "_pause_and_escalate_operator_input_needed": _operator_input_needed,
    "_pause_and_escalate_gate_operator_input_needed":
        _gate_operator_input_needed,
    "_park_phase_gate": _phase_gate,
    "_pause_and_escalate_last_cure_pass": _last_cure_pass,
    "_replace_cut_last_cure_pass_question": _replaced_last_cure_pass,
    "_park_for_verified_unchanged": _verified_unchanged,
    "_step_worker-petition_held": _petition_held,
    "_park_for_petition_hold": _petition_hold,
    "_park_for_dead_end": _dead_end_park,
    "_escalate_dead_end-budget": _dead_end_escalation("budget"),
    "_escalate_dead_end-contract": _dead_end_escalation("contract"),
    "_send_input_reminder": _reminder,
    "_take_input_timeout_outcome": _input_timeout,
    "_carry_out_phase_input_timeout": _phase_input_timeout,
}


# what a row's message reports, where that is not a park
REPORTS = {
    "_say_operator_needed": ("deferred_wait.operator_needed",),
    "_escalate_dead_end-budget": ("dead_end.escalated",),
    "_escalate_dead_end-contract": ("dead_end.escalated",),
    "_take_input_timeout_outcome": ("input.timed_out",),
    "_carry_out_phase_input_timeout": ("input.timed_out",),
}


def _assert_follows_what_it_reports(sup, row) -> None:
    """The event comes after the park or `operator_escalation` it reports, or
    after the escalated dead end or the timeout."""
    types = [e["type"] for e in _events(sup)]
    at = types.index(ESCALATION)
    wanted = REPORTS.get(row, ("input.parked", "operator_escalation"))
    reports = [i for i, t in enumerate(types) if t in wanted]
    assert reports and max(reports) < at, types


@pytest.mark.parametrize("row", ROWS)
def test_each_message_writes_one_event_without_a_notifier(tmp_path, row):
    sup, drive, expected = ROWS[row](tmp_path)
    assert sup.notifier is None

    drive()

    [event] = _events(sup, ESCALATION)
    assert set(event) - {"id", "ts", "type"} == FIELDS
    text = event.pop("text")
    assert {k: event[k] for k in FIELDS - {"text"}} == {
        "runId": RUN_ID, "stage": "raised", "approach": 1, "planPhase": None,
        "taskIds": [], "hubPath": f"/#/run/{RUN_ID}", **expected}
    assert text and len(text) <= MAX_NOTIFY_CHARS
    assert "hub:" not in text
    _assert_follows_what_it_reports(sup, row)
    assert _events(sup, "notification.failed") == []


def test_a_resolver_escalation_gives_only_the_parks_event(tmp_path):
    sup = _supervisor(tmp_path)

    asyncio.run(sup._escalate_dead_end(
        "stagnation", ["001"], "resolver", question="which way?"))

    [event] = _events(sup, ESCALATION)
    assert (event["reason"], event["stage"]) == ("dead_end", "raised")
    assert "which way?" in event["text"]
    _assert_follows_what_it_reports(sup, "_park_for_dead_end")


@pytest.mark.parametrize("row", ["_take_input_timeout_outcome",
                                 "_carry_out_phase_input_timeout"])
def test_a_timeouts_event_holds_the_question_the_engine_has_cleared(
        tmp_path, row):
    sup, drive, _ = ROWS[row](tmp_path)
    parked = sup.run.read_status()["inputQuestion"]

    drive()

    assert not sup.run.read_status().get("inputQuestion")
    [event] = _events(sup, ESCALATION)
    assert event["question"] == {
        key: parked[key] for key in ("kind", "trigger", "expiresAt")}


def _timeout_at_park(sup):
    sup._input_timeout_at_park(
        "review", 1, "cure_rounds_spent", blocking=[dict(FINDING)],
        signature=None)


def _phase_timeout_at_park(sup):
    asyncio.run(sup._park_phase_gate(
        "build", "review", 1, ladder.Decision("park", "cure_rounds_spent"),
        [dict(FINDING)]))


@pytest.mark.parametrize("drive", [_timeout_at_park, _phase_timeout_at_park])
def test_without_the_operator_pause_a_timeout_writes_no_event(
        tmp_path, monkeypatch, drive):
    posted: list[str] = []
    monkeypatch.setattr(hat_tools, "_http_post_text",
                        lambda url, text, timeout_s: (
                            posted.append(text) or (200, None)))
    sup = _supervisor(tmp_path, operator_input_needed_pause=False,
                      notifier_url=NOTIFIER_URL)

    drive(sup)

    assert len(_events(sup, "input.timed_out")) == 1
    assert _events(sup, ESCALATION) == []
    assert posted == []


def test_a_version_drift_message_writes_no_event(tmp_path, monkeypatch):
    posted: list[str] = []
    monkeypatch.setattr(hat_tools, "_http_post_text",
                        lambda url, text, timeout_s: (
                            posted.append(text) or (200, None)))
    package = tmp_path / "ws" / "src" / "ralphd"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text('__version__ = "0.0.1-drifted"\n')

    sup = _supervisor(tmp_path, workspace=tmp_path / "ws",
                      notifier_url=NOTIFIER_URL)

    assert len(_events(sup, "workspace_version_mismatch")) == 1
    assert len(posted) == 1 and "0.0.1-drifted" in posted[0]
    assert _events(sup, ESCALATION) == []


# -- the two fake notifiers ---------------------------------------------------

def _with_notifier(tmp_path, monkeypatch, row, status, **cfg):
    """`row` under a configured notifier whose POST answers `status`; None is
    a refused connection. Returns the supervisor and the POSTed texts."""
    posted: list[str] = []

    def poster(url, text, timeout_s):
        # the event is on disk before the first attempt to send
        assert len(_events(sup, ESCALATION)) == 1
        posted.append(text)
        return status, None if status else "connection refused"

    monkeypatch.setattr(hat_tools, "_http_post_text", poster)
    sup, drive, _ = ROWS[row](tmp_path, notifier_url=NOTIFIER_URL,
                              hub_base_url=HUB, **cfg)
    sup._sleep_before_escalation_retry = lambda seconds: None
    drive()
    return sup, posted


@pytest.mark.parametrize("row, failures, undelivered", [
    ("_pause_and_escalate_operator_input_needed", 3, 1),
    ("_park_phase_gate", 1, 0),
    ("_send_input_reminder", 1, 0),
])
def test_a_refusing_notifier_leaves_one_event_and_todays_failures(
        tmp_path, monkeypatch, row, failures, undelivered):
    sup, posted = _with_notifier(tmp_path, monkeypatch, row, None)

    assert len(_events(sup, ESCALATION)) == 1
    assert len(posted) == failures
    assert len(_events(sup, "notification.failed")) == failures
    assert len(_events(sup, "notification.escalation_undelivered")) == (
        undelivered)
    assert _events(sup, "notification.sent") == []


def test_a_working_notifier_is_sent_todays_digest(tmp_path, monkeypatch):
    from ralphd.engine.loop import LoopSupervisor

    built: list[str] = []
    build = LoopSupervisor._operator_escalation_digest_text

    def spy(self, *args, **kwargs):
        built.append(build(self, *args, **kwargs))
        return built[-1]

    monkeypatch.setattr(LoopSupervisor, "_operator_escalation_digest_text",
                        spy)

    sup, posted = _with_notifier(
        tmp_path, monkeypatch, "_pause_and_escalate_operator_input_needed",
        200)

    [event] = _events(sup, ESCALATION)
    assert posted == built
    hub_line = f"hub: {HUB}/#/run/{RUN_ID}\n"
    assert hub_line in posted[0]
    assert event["text"] == posted[0].replace(hub_line, "")
    assert len(_events(sup, "notification.sent")) == 1
    assert len(build_notifications_section(sup.run)) == 1


def test_a_working_notifier_is_sent_todays_phase_gate_text(
        tmp_path, monkeypatch):
    sup, posted = _with_notifier(tmp_path, monkeypatch, "_park_phase_gate",
                                 200)

    [event] = _events(sup, ESCALATION)
    [escalation] = _events(sup, "operator_escalation")
    assert posted == [escalation["escalation"]]
    assert event["text"] == posted[0]
    assert len(_events(sup, "notification.sent")) == 1


def test_a_working_notifier_is_sent_todays_reminder(tmp_path, monkeypatch):
    sup, posted = _with_notifier(
        tmp_path, monkeypatch, "_send_input_reminder", 200)

    [event] = _events(sup, ESCALATION)
    question = event["question"]
    outcome = sup._timeout_outcome_sentence(
        sup.run.read_status()["inputQuestion"])
    parked = sup.run.read_status()["inputQuestion"]
    assert posted == ["\n".join([
        f"run {RUN_ID} is still parked in awaiting_input since "
        f"{parked['parkedAt']}",
        f"waiting: {parked['questionId']}",
        "judge: review",
        "trigger: cure_rounds_spent",
        f"expiresAt: {question['expiresAt']}",
        f"if unanswered: {outcome}",
        f"answer: ralphctl answer {RUN_ID}",
    ])]
    assert event["text"] == posted[0]
    assert len(_events(sup, "notification.sent")) == 1


def test_the_notifications_section_does_not_count_the_event(tmp_path):
    sup, drive, _ = _operator_input_needed(tmp_path)

    drive()

    assert _events(sup, ESCALATION)
    assert build_notifications_section(sup.run) == []


# -- no secrets ---------------------------------------------------------------

SECRET = "planted-secret-value-0123456789"


def _escalation_lines(sup) -> list[str]:
    log = (sup.run.root / "events.jsonl").read_text().splitlines()
    return [line for line in log if json.loads(line)["type"] == ESCALATION]


@pytest.mark.parametrize("row", ["_park_for_commit_secret",
                                 "_pause_and_escalate_operator_input_needed"])
def test_the_line_carries_no_secret_notifier_address_or_hub_origin(
        tmp_path, monkeypatch, row):
    monkeypatch.setitem(redact._map, SECRET, "env:PLANTED")
    monkeypatch.setitem(FINDING, "clause", f"C.1 leaks {SECRET}")

    sup, posted = _with_notifier(tmp_path, monkeypatch, row, 200)

    [line] = _escalation_lines(sup)
    assert SECRET not in line
    assert "notifier.example.invalid" not in line
    assert "hub.example.invalid" not in line
    assert f"hub: {HUB}" in posted[0]
    if row == "_pause_and_escalate_operator_input_needed":
        assert "[REDACTED:env:PLANTED]" in line


def test_a_secret_across_the_cut_leaves_no_part_behind(tmp_path, monkeypatch):
    monkeypatch.setitem(redact._map, SECRET, "env:PLANTED")
    sup = _supervisor(tmp_path)

    sup._escalation_message(
        "x" * (MAX_NOTIFY_CHARS - 10) + SECRET, stage="raised",
        reason="operator_input_needed", send=lambda text: None)

    [event] = _events(sup, ESCALATION)
    assert len(event["text"]) == MAX_NOTIFY_CHARS
    assert SECRET[:10] not in _escalation_lines(sup)[0]


def test_an_operator_wait_sends_one_message_that_says_how_to_move_the_run(
        tmp_path):
    sup, drive, _ = _operator_wait(tmp_path)
    sent: list[str] = []
    sup.notifier = sent.append

    drive()
    drive()  # the same wait again: no second event, no second message

    [waited] = _events(sup, "deferred_wait.operator_needed")
    [event] = _events(sup, ESCALATION)
    assert (event["stage"], event["reason"], event["taskIds"]) == (
        "raised", "declared", ["001"])
    assert sent == [event["text"]]
    text = event["text"]
    for wanted in (
            f"task 001 waits since {waited['since']} (declared)",
            "not a parked run", "`ralphctl answer` has nothing to answer",
            f"a steer: ralphctl steer {RUN_ID}",
            f"a ruling: ralphctl rule {RUN_ID}",
            f"an amendment: ralphctl amend {RUN_ID} 001",
            f"taking the deferral back: ralphctl undefer {RUN_ID} 001"):
        assert wanted in text, wanted


def test_a_slow_notifier_does_not_hold_the_wait(tmp_path):
    sup, drive, _ = _operator_wait(tmp_path)
    release, sent = threading.Event(), []

    def notifier(text):
        assert release.wait(wait_bound())
        sent.append(text)

    sup.notifier = notifier

    async def wait_begins():
        drive()
        assert sent == []  # the loop goes on while the send still runs
        release.set()

    asyncio.run(wait_begins())  # returns once the send has ended

    assert len(sent) == 1
