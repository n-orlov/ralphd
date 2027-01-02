"""v0.38 A.5, B.2/B.3: the answer, event and notification contracts of the two
parks that carry no findings (`petition_hold` and `verified_unchanged`).

In-process probes -- the real `LoopSupervisor` park writers, the real
`POST /answer` route over `fastapi.testclient.TestClient`, a recording notifier
that always fails -- confirm what SPEC.md, docs/api.md and docs/cli.md say:

* values that refuse the release (`409`, nothing written, still parked) versus
  fields the park ignores (`200`), and the exact successful response;
* the `input.parked` / `input.answered` payloads and their order, with none of
  the findings-only side effects (`operator_escalation`, waivers, rulings,
  `inputAnswer`);
* ONE best-effort notification attempt (`max_attempts=1`), never the retried
  operator-escalation path.

Nothing sleeps: the park writers are called directly and the notifier is a
local recorder.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ralphd.engine.api import create_app
from ralphd.engine.state import read_events
from tests.conftest import make_supervisor

ROOT = Path(__file__).resolve().parents[3]
HEAD = "a" * 40
KINDS = ("petition_hold", "verified_unchanged", "verified_unchanged_gate")

PARKED_COMMON = {
    "questionId", "kind", "trigger", "judge", "findings", "cureRoundsUsed",
    "cureRoundsAllowed", "approach", "maxApproaches", "expiresAt",
    "heldTasks", "text"}
SAYS_COMMANDS = {"saw", "commands"}     # of a question with its answers
FINDINGS_ONLY_EVENTS = {"operator_escalation",
                        "notification.escalation_undelivered"}


def _park(tmp_path, which):
    """Park a run on `which` with a notifier that always fails; returns the
    supervisor and the recorded notifier calls."""
    sup = make_supervisor(
        tmp_path / "run", run_id="park-contracts", cfg_defaults=False,
        max_approaches=1, vigilant=False, on_complete="exit", iterations=30,
        approach=1, peer_verdict_gate=which.endswith("_gate"), tasks=[
            {"id": "001", "title": "held", "status": "petitioned",
             "successCriteria": "c1"},
            {"id": "002", "title": "waits", "status": "pending",
             "dependsOn": ["001"], "successCriteria": "c2"}])
    calls: list[tuple] = []

    def failing(text, **kw):
        calls.append((text, kw))
        raise RuntimeError("the notifier is down")

    sup.notifier = failing
    sup._now_epoch = lambda: 1_800_000_000.0
    if which == "petition_hold":
        sup._park_for_petition_hold(
            sup.run.read_tasks(), {"002": ["001"]}, ["001"])
    else:
        sup._workspace_head_sha = lambda: HEAD
        key = {"head": HEAD, "tasks": [["001", "petitioned", False]]}
        judge = "verdict_gate" if which.endswith("_gate") else "review"
        sup._park_for_verified_unchanged(1, key, judge)
    assert sup.run.read_status()["state"] == "awaiting_input"
    return sup, calls


def _types(sup):
    return [e["type"] for e in read_events(sup.run.root)]


def _answered(sup):
    return [e for e in read_events(sup.run.root)
            if e["type"] == "input.answered"]


def _rulings(sup):
    rdir = sup.run.root / "rulings"
    return sorted(rdir.glob("*")) if rdir.is_dir() else []


# -- POST /answer: the values that refuse the release ------------------------

REFUSING = [
    {"waive": ["F1"]}, {"accept": ["F1"]}, {"waive": "F1"},
    {"cureRounds": 0}, {"cureRounds": 2},
    {"approaches": 0}, {"approaches": 1},
    {"secretHandled": True},
    {"waive": ["F1"], "note": "with a note"},
]


@pytest.mark.parametrize("which", KINDS)
@pytest.mark.parametrize("body", REFUSING, ids=lambda b: ",".join(sorted(b)) + repr(list(b.values())))
def test_values_that_refuse_the_release_leave_the_park_untouched(
        tmp_path, which, body):
    sup, _ = _park(tmp_path, which)
    before = _types(sup)
    with TestClient(create_app(sup.cfg, sup.run, sup)) as client:
        response = client.post("/answer", json=body)

    assert response.status_code == 409, response.text
    status = sup.run.read_status()
    assert status["state"] == "awaiting_input"
    assert status["inputQuestion"]["kind"] == which.replace("_gate", "")
    assert _types(sup) == before, "a refused answer emits nothing"
    assert not _answered(sup) and not _rulings(sup)
    assert not (sup.run.root / "waivers").exists() or not list(
        (sup.run.root / "waivers").glob("*"))


# -- POST /answer: the fields the park ignores, and the response -------------

IGNORED = [
    {}, {"name": "slug"}, {"unknown": 1},
    {"secretHandled": False}, {"waive": [], "accept": []},
    {"waive": None, "cureRounds": None, "approaches": None},
]


@pytest.mark.parametrize("which", KINDS)
@pytest.mark.parametrize("body", IGNORED, ids=lambda b: ",".join(sorted(b)) or "empty")
def test_ignored_fields_still_release_with_exactly_the_answered_payload(
        tmp_path, which, body):
    sup, _ = _park(tmp_path, which)
    asked = sup.run.read_status()["inputQuestion"]
    with TestClient(create_app(sup.cfg, sup.run, sup)) as client:
        response = client.post("/answer", json=body)

    assert response.status_code == 200, response.text
    expected = {
        "questionId": asked["questionId"],
        "outcome": ("petition_hold_released" if which == "petition_hold"
                    else "verified_unchanged_released"),
        "kind": which.replace("_gate", ""), "approach": 1}
    if which == "petition_hold":
        expected["heldTaskIds"] = ["001"]
    assert response.json() == expected
    answered = _answered(sup)
    assert len(answered) == 1
    assert {k: v for k, v in answered[0].items()
            if k not in ("id", "ts", "type")} == expected
    # none of the findings-only side effects, whatever the body carried
    assert not _rulings(sup), "no note was sent, so no ruling is written"
    assert "rulingFile" not in response.json()
    status = sup.run.read_status()
    assert status.get("inputAnswer") is None
    assert status["state"] == "running" and status.get("inputQuestion") is None
    assert not FINDINGS_ONLY_EVENTS & set(_types(sup))
    # released: input.answered, then the park is cleared
    types = _types(sup)
    assert types.index("input.answered") < types.index("run.unpaused")


# -- POST /answer: a note is recorded as a ruling, or refused (v0.42 B.5) ----

def _park_dead_end(tmp_path):
    sup, _ = _park(tmp_path, "petition_hold")
    sup.run.update_status(state="running", inputQuestion=None)
    sup._park_for_dead_end("unreachable", ["001", "002"])
    assert sup.run.read_status()["inputQuestion"]["kind"] == "dead_end"
    return sup


def _park_secret(tmp_path, hit=None):
    sup, _ = _park(tmp_path, "petition_hold")
    sup.run.update_status(state="running", inputQuestion=None)
    sup._commit_range_scan_hit = lambda question: hit
    sup._park_for_commit_secret(None, None)
    assert sup.run.read_status()["inputQuestion"]["kind"] == "secret"
    return sup


def _park_any(tmp_path, which):
    if which == "dead_end":
        return _park_dead_end(tmp_path)
    if which == "secret":
        return _park_secret(tmp_path)
    return _park(tmp_path, which)[0]


def _valid_answer(which):
    """The otherwise valid answer of each park (the `secret` one is
    `secretHandled`, the others are bare)."""
    return {"secretHandled": True} if which == "secret" else {}


NOTE_KINDS = KINDS + ("dead_end", "secret")


@pytest.mark.parametrize("which", NOTE_KINDS)
def test_a_note_with_the_answer_is_recorded_as_a_ruling(tmp_path, which):
    sup = _park_any(tmp_path, which)
    body = {**_valid_answer(which), "note": "  the operator's ruling \n",
            "name": "park-ruling"}
    with TestClient(create_app(sup.cfg, sup.run, sup)) as client:
        response = client.post("/answer", json=body)

    assert response.status_code == 200, response.text
    [ruled] = _rulings(sup)
    assert ruled.parent.name == "rulings" and "park-ruling" in ruled.name
    assert "the operator's ruling" in ruled.read_text()
    assert response.json()["rulingFile"] == ruled.name
    [answered] = _answered(sup)
    assert answered["rulingFile"] == ruled.name
    assert [e["text"] for e in sup.run.ruling_entries()] == [
        "the operator's ruling"]
    assert sup.run.read_status()["state"] == "running"


@pytest.mark.parametrize("which", NOTE_KINDS)
@pytest.mark.parametrize("note", ["", "   \n", 7])
def test_a_note_that_is_no_ruling_is_refused_and_the_park_is_held(
        tmp_path, which, note):
    sup = _park_any(tmp_path, which)
    before = _types(sup)
    with TestClient(create_app(sup.cfg, sup.run, sup)) as client:
        response = client.post(
            "/answer", json={**_valid_answer(which), "note": note})

    assert response.status_code == 409, response.text
    assert "note" in response.text
    assert sup.run.read_status()["state"] == "awaiting_input"
    assert _types(sup) == before and not _answered(sup) and not _rulings(sup)


@pytest.mark.parametrize("which", NOTE_KINDS)
def test_a_note_never_rescues_an_answer_the_park_refuses(tmp_path, which):
    sup = _park_any(tmp_path, which)
    body = {"waive": ["F1"], "note": "recorded only on a valid answer"}
    if which == "secret":
        body = {"note": "no --secret-handled, so no release"}
    with TestClient(create_app(sup.cfg, sup.run, sup)) as client:
        response = client.post("/answer", json=body)

    assert response.status_code == 409, response.text
    assert sup.run.read_status()["state"] == "awaiting_input"
    assert not _answered(sup) and not _rulings(sup)


def test_a_secret_answer_while_the_scan_still_hits_records_no_ruling(tmp_path):
    sup = _park_secret(tmp_path, hit={"sha": "b" * 40, "part": "blob",
                                      "variable": "SOME_VARIABLE"})
    with TestClient(create_app(sup.cfg, sup.run, sup)) as client:
        response = client.post("/answer", json={
            "secretHandled": True, "note": "I removed it"})

    assert response.status_code == 409, response.text
    assert "still hits" in response.text
    assert sup.run.read_status()["state"] == "awaiting_input"
    assert not _answered(sup) and not _rulings(sup)


# -- the events and their order ----------------------------------------------

@pytest.mark.parametrize("which", KINDS)
def test_input_parked_payload_and_order(tmp_path, which):
    sup, _ = _park(tmp_path, which)
    events = read_events(sup.run.root)
    types = [e["type"] for e in events]

    assert not FINDINGS_ONLY_EVENTS & set(types)
    assert types.count("input.parked") == 1
    assert types.index("run.paused") < types.index("input.parked")
    paused = next(e for e in events if e["type"] == "run.paused")
    assert paused["reason"] == which.replace("_gate", "")
    parked = next(e for e in events if e["type"] == "input.parked")
    question = sup.run.read_status()["inputQuestion"]
    # the payload is the whole question except `parkedAt`
    assert {k: v for k, v in parked.items()
            if k not in ("id", "ts", "type")} == {
        k: v for k, v in question.items() if k != "parkedAt"}
    expected_keys = set(PARKED_COMMON)
    if which != "petition_hold":
        expected_keys.add("reviewStateKey")
    else:
        expected_keys |= SAYS_COMMANDS
    assert set(question) - {"parkedAt"} == expected_keys
    assert parked["findings"] == [] and parked["expiresAt"] is None
    assert "onTimeout" not in parked
    assert "planPhase" not in parked and "timeoutAtPark" not in parked
    assert parked["judge"] == {"petition_hold": None,
                               "verified_unchanged": "review",
                               "verified_unchanged_gate": "verdict_gate"
                               }[which]


# -- notifications -----------------------------------------------------------

@pytest.mark.parametrize("which", KINDS)
def test_one_best_effort_notification_and_no_escalation_retry(tmp_path, which):
    sup, calls = _park(tmp_path, which)

    # the failing notifier was called once, with a single attempt, and the
    # failure left the park in place
    assert len(calls) == 1
    text, kwargs = calls[0]
    assert kwargs == {"max_attempts": 1}
    question = sup.run.read_status()["inputQuestion"]
    assert text.startswith("run park-contracts is parked in awaiting_input\n")
    assert question["text"][:200] in text
    assert sup.run.read_status()["state"] == "awaiting_input"
    types = _types(sup)
    assert "notification.escalation_undelivered" not in types
    assert "operator_escalation" not in types


# -- the documentation says the same -----------------------------------------

def _section(text: str, start: str, end: str) -> str:
    a = text.index(start)
    return text[a:text.index(end, a)]


def test_api_reference_names_refusing_and_ignored_values_and_responses():
    section = _section((ROOT / "docs/api.md").read_text(),
                       "### `POST /answer`", "### `POST /retry`")
    for needle in (
            "Values that refuse the release", "Fields ignored on these parks",
            '{"cureRounds": 0}', '{"approaches": 0}', "`secretHandled: true`",
            "`note` and `name`", "`rulingFile`", "the park stays held",
            '"outcome": "petition_hold_released"', "`heldTaskIds`",
            '"outcome": "verified_unchanged_released"',
            "`inputAnswer`", "ONE best-effort notification",
            "`max_attempts=1`", "`notification.escalation_undelivered` is never"):
        assert needle in section, needle


@pytest.mark.parametrize("doc", ["SPEC.md", "docs/api.md"])
def test_event_tables_describe_both_parks_payloads_and_order(doc):
    text = (ROOT / doc).read_text()
    parked = next(line for line in text.splitlines()
                  if line.startswith("| `input.parked` |"))
    answered = next(line for line in text.splitlines()
                    if line.startswith("| `input.answered` |"))
    for needle in ("`petition_hold`", "`verified_unchanged`",
                   "NO `operator_escalation` event", "`run.paused`",
                   "`heldTasks`", "`reviewStateKey`", "`findings: []`"):
        assert needle in parked, (doc, needle)
    for needle in ("petition_hold_released", "verified_unchanged_released",
                   "`heldTaskIds`", "no `inputAnswer`", "`run.unpaused`"):
        assert needle in answered, (doc, needle)


@pytest.mark.parametrize("doc", ["SPEC.md", "docs/api.md"])
def test_notification_docs_separate_best_effort_from_the_retried_path(doc):
    text = (ROOT / doc).read_text()
    for needle in ("`max_attempts=1`", "best-effort",
                   "notification.escalation_undelivered"):
        assert needle in text, (doc, needle)
    assert "never `notification.escalation_undelivered`" in text or (
        "`notification.escalation_undelivered` is never" in text)


# -- the configured notifier, counted at the HTTP seam -----------------------
#
# The recorder above proves the call shape; these count real POSTs through
# `_notify_via_configured_notifier` -> `hat_tools.send_notification` with a
# poster that fails ONCE (503) and would succeed (200) on any second POST, so
# any retry -- the per-call retry-once or the escalation's outer retry -- is
# visible as a second POST.

NOTIFIER_URL = "http://notifier.invalid/notify"


def _flaky_poster(monkeypatch):
    from ralphd.engine import hat_tools
    posts: list[str] = []

    def poster(url, text, timeout_s):
        posts.append(text)
        return (503 if len(posts) == 1 else 200), None

    monkeypatch.setattr(hat_tools, "_http_post_text", poster)
    return posts


def _real_notifier_park(tmp_path, monkeypatch, which):
    posts = _flaky_poster(monkeypatch)
    sup = make_supervisor(
        tmp_path / "run", run_id="park-contracts", cfg_defaults=False,
        max_approaches=1, vigilant=False, on_complete="exit", iterations=30,
        approach=1, peer_verdict_gate=which.endswith("_gate"),
        notifier_url=NOTIFIER_URL, tasks=[
            {"id": "001", "title": "held", "status": "petitioned",
             "successCriteria": "c1"},
            {"id": "002", "title": "waits", "status": "pending",
             "dependsOn": ["001"], "successCriteria": "c2"}])
    assert sup.notifier == sup._notify_via_configured_notifier
    sup._now_epoch = lambda: 1_800_000_000.0
    sup._sleep_before_escalation_retry = lambda seconds: None
    return sup, posts


def _notification_events(sup):
    return [e["type"] for e in read_events(sup.run.root)
            if e["type"].startswith("notification.")]


@pytest.mark.parametrize("which", KINDS)
def test_configured_notifier_makes_one_post_of_the_question_text(
        tmp_path, monkeypatch, which):
    sup, posts = _real_notifier_park(tmp_path, monkeypatch, which)
    if which == "petition_hold":
        sup._park_for_petition_hold(
            sup.run.read_tasks(), {"002": ["001"]}, ["001"])
    else:
        sup._workspace_head_sha = lambda: HEAD
        key = {"head": HEAD, "tasks": [["001", "petitioned", False]]}
        judge = "verdict_gate" if which.endswith("_gate") else "review"
        sup._park_for_verified_unchanged(1, key, judge)

    question = sup.run.read_status()["inputQuestion"]
    # one POST, despite a notifier that would have accepted a second
    assert len(posts) == 1
    # the park's own question text, never the escalation digest
    assert posts[0].startswith("run park-contracts is parked in awaiting_input\n")
    assert question["text"][:200] in posts[0]
    assert "pauseReason:" not in posts[0]
    assert "spent this approach:" not in posts[0]
    # the message's own event (v0.44 C), then exactly one failed event, and
    # nothing from the escalation path
    assert _notification_events(sup) == ["notification.escalation",
                                         "notification.failed"]
    assert "operator_escalation" not in _types(sup)
    assert sup.run.read_status()["state"] == "awaiting_input"


# Two cases of the same rule the review finding did not name: the paths the
# documentation contrasts these parks with really do retry.

def test_contrast_escalation_park_retries_with_a_digest(tmp_path, monkeypatch):
    sup, posts = _real_notifier_park(tmp_path, monkeypatch, "commit_secret")
    sup.run.update_status(state="running", phase="worker", approach=1,
                          maxApproaches=1)
    sup.run.emit(sup.COMMIT_SECRET_SCAN_EVENT, sha="0" * 40, part="blob",
                 variable="REVIEW_TEST_VARIABLE", pushed=False)
    sup._park_for_commit_secret(None, None)

    # the escalation's outer retry: the failed first attempt is retried and
    # the second succeeds, each attempt one POST and one event
    assert len(posts) == 2
    assert "pauseReason: commit_secret" in posts[0]
    assert posts[0] == posts[1]
    assert _notification_events(sup) == ["notification.escalation",
                                         "notification.failed",
                                         "notification.sent"]
    assert "notification.escalation_undelivered" not in _types(sup)


def test_contrast_a_notice_naming_no_attempt_count_keeps_retry_once(
        tmp_path, monkeypatch):
    # the petition-held notice's own call shape: `self._notify(text)`
    sup, posts = _real_notifier_park(tmp_path, monkeypatch, "notice")
    sup._notify("run park-contracts: a petition holds 001")
    assert len(posts) == 2
    assert _notification_events(sup) == ["notification.sent"]


def test_contrast_park_reminder_is_also_single_best_effort(
        tmp_path, monkeypatch):
    # the shared `_notify_input_event` seam the docs name for the reminder
    sup, posts = _real_notifier_park(tmp_path, monkeypatch, "reminder")
    sup._send_input_reminder({"expiresAt": "2027-01-15T08:00:00Z",
                              "judge": "review", "trigger": "incurable"})
    assert len(posts) == 1
    assert _notification_events(sup) == ["notification.escalation",
                                         "notification.failed"]


RETIRED_OVERCLAIMS = {
    "docs/api.md": "**Every engine-initiated pause notifies the operator",
    "SPEC.md": "non-escalation `self._notify(...)` call site keeps that retry unchanged",
    "docs/cli.md": "every engine-recorded pause\nalso POSTs the operator a bounded digest",
    "docs/architecture.md": "Every engine-initiated pause holds the loop first",
}


@pytest.mark.parametrize("doc", sorted(RETIRED_OVERCLAIMS))
def test_no_doc_claims_every_pause_posts_a_retried_digest(doc):
    text = (ROOT / doc).read_text()
    assert RETIRED_OVERCLAIMS[doc] not in text
    # and each names the exception in its own words
    assert "`petition_hold`" in text and "`verified_unchanged`" in text
    assert "best-effort" in text
