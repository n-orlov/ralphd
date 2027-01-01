"""SPEC §4.6, v0.43 A.4 and A.6: what a steer `task-insert` that supersedes a
task takes over from it.

An insert that supersedes exactly one `failed` or `petitioned` task takes over
its dependents; a refusal (a claimed dependent, a cycle, a later-phase edge)
inserts nothing. An insert that supersedes a review cure carries the cure's
`cured_when`, or the operator's ruling on it, in its own criteria.

Every node drives the steer hat's tool broker or the live steer iteration with
fake hats: nothing sleeps.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ralphd.engine import hat_tools, scheduler, state
from ralphd.engine import loop as loop_mod
from ralphd.engine.state import atomic_write_json
from tests.conftest import make_supervisor
from tests.covers import covers

pytestmark = covers("SPEC §4.6", reference=True)

FAKE_NOW = 1_800_000_000.0
REPOINTED = "task.dependents_repointed"
CARRIED = "cure.criteria_carried"
AMENDED = "numeric literals reject a leading zero in decimal and hex only"


def _task(tid: str, status: str = "pending", **over) -> dict:
    task = {"id": tid, "title": f"task {tid}", "status": status,
            "successCriteria": f"task {tid} works"}
    task.update(over)
    return task


def _supervisor(tmp_path: Path, tasks: list[dict]):
    sup = make_supervisor(
        tmp_path / "run", run_id="steer-replacements", cfg_defaults=False,
        max_approaches=2, vigilant=False, on_complete="exit", iterations=40,
        route_task_selection=False, infra_retry_backoff_s=[0.0],
        infra_retry_backoff_max_s=0.0, infra_outage_budget_s=0.0,
        approach=1, tasks=tasks)
    sup._now_epoch = lambda: FAKE_NOW
    return sup


def _events(sup, kind: str) -> list[dict]:
    return state.read_events(sup.run.root, types=(kind,))


def _tasks(sup) -> dict[str, dict]:
    return {t["id"]: t for t in sup.run.read_tasks()["tasks"]}


@pytest.fixture
def config_dir(tmp_path, monkeypatch):
    cfg = tmp_path / "config"
    cfg.mkdir()
    monkeypatch.setattr(loop_mod, "CONFIG_DIR", cfg)
    return cfg


# -- the dependents of the superseded task -----------------------------------

def _plan(donor_status: str, dependent_status: str = "pending",
          extra: list[dict] | None = None) -> list[dict]:
    """A dead donor 001, a dependent 002 that waits on it, a bystander 000."""
    donor = _task("001", donor_status)
    if donor_status == "failed":
        donor.update(failureKind="validation_exhausted", validationAttempts=3)
    return [_task("000", "validated"), donor,
            _task("002", dependent_status, title="dependent",
                  dependsOn=["001", "000"]), *(extra or [])]


def _broker(sup) -> hat_tools.SteerToolBroker:
    return hat_tools.SteerToolBroker(
        sup.run, carry_cure_criteria=sup._carry_cure_criteria,
        repoint_replacement=True)


def _steer_task(tid="003", **over) -> dict:
    task = {"id": tid, "title": f"replacement {tid}",
            "successCriteria": f"task {tid} delivers what 001 owed",
            "supersedes": ["001"]}
    task.update(over)
    return task


@pytest.mark.parametrize("status", ["failed", "petitioned"])
def test_a_steer_task_insert_takes_over_the_dependents(tmp_path, status):
    sup = _supervisor(tmp_path, tasks=_plan(status))

    record = _broker(sup).execute("task-insert", {"task": _steer_task()})

    assert record["ok"] is True, record
    assert _tasks(sup)["002"]["dependsOn"] == ["000", "003"]
    [event] = _events(sup, REPOINTED)
    assert (event["successor"], event["superseded"], event["taskIds"],
            event["source"]) == ("003", "001", ["002"], "steer-replacement")


STEER_REFUSED = {
    "claimed": (lambda: _plan("failed", "in-progress"), {},
                "dependsOn refused: task '002' is 'in-progress'"),
    "claimed_validation_failed": (
        lambda: _plan("failed", "validation-failed"), {},
        "dependsOn refused: task '002' is 'validation-failed'"),
    "cycle": (lambda: _plan("failed"), {"dependsOn": ["002"]},
              "(a dependsOn cycle)"),
    "self_cycle": (lambda: _plan("failed"), {"dependsOn": ["001"]},
                   "make task 003 depend on itself (a dependsOn cycle)"),
    "self_cycle_petitioned": (
        lambda: _plan("petitioned"), {"dependsOn": ["001"]},
        "make task 003 depend on itself (a dependsOn cycle)"),
}


@pytest.mark.parametrize("name", sorted(STEER_REFUSED))
def test_a_refused_steer_repoint_inserts_nothing(tmp_path, name):
    make, over, needle = STEER_REFUSED[name]
    sup = _supervisor(tmp_path, tasks=make())
    before = sup.run.tasks_file.read_bytes()

    record = _broker(sup).execute("task-insert", {"task": _steer_task(**over)})

    assert record["ok"] is False and needle in record["error"], record
    assert sup.run.tasks_file.read_bytes() == before
    assert _events(sup, REPOINTED) == []


def test_a_steer_repoint_onto_a_later_phase_inserts_nothing(tmp_path):
    sup = _supervisor(tmp_path, tasks=_plan("failed"))
    doc = sup.run.read_tasks()
    for task in doc["tasks"]:
        task["phase"] = "one"
    doc["phases"] = [
        {"id": p, "title": p, "reviewFocus": "", "gate": "closed",
         "rounds": 0, "startHead": None, "records": []} for p in ("one", "two")]
    atomic_write_json(sup.run.tasks_file, doc)
    before = sup.run.tasks_file.read_bytes()

    record = _broker(sup).execute(
        "task-insert", {"task": _steer_task(phase="two")})

    assert record["ok"] is False and "later phase 'two'" in record["error"]
    assert sup.run.tasks_file.read_bytes() == before


def test_a_steer_insert_superseding_two_tasks_repoints_nothing(tmp_path):
    sup = _supervisor(tmp_path, tasks=_plan("failed", extra=[
        _task("003", "failed")]))

    record = _broker(sup).execute(
        "task-insert", {"task": _steer_task("004", supersedes=["001", "003"])})

    assert record["ok"] is True
    assert _tasks(sup)["002"]["dependsOn"] == ["001", "000"]
    assert _events(sup, REPOINTED) == []


@pytest.mark.asyncio
async def test_a_real_steer_iteration_repoints_the_dependents(tmp_path):
    """Through the live path: `_step_generic_hat("steer", ...)` builds the
    broker the hat's spooled calls are served from."""
    from ralphd.engine import transitions
    from tests.component.engine.test_steer_hat_tools_live import (
        _ThreadedAgent, _hat_that_calls_tools)
    sup = _supervisor(tmp_path, tasks=_plan("failed"))
    sup.run.update_status(state="starting")
    answers: list[dict] = []
    agent = _ThreadedAgent(_hat_that_calls_tools(
        [("task-insert", {"task": _steer_task()})], answers))
    agent.sup = sup                            # type: ignore[attr-defined]
    sup.runner = agent                         # type: ignore[assignment]
    sup.run.add_steering("replace the failed task", "opReplace")
    sup.iterations_used = 1

    await sup._step_generic_hat(
        "steer", transitions.successors("steer", vigilant=False))

    assert [a["ok"] for a in answers] == [True], answers
    assert _tasks(sup)["002"]["dependsOn"] == ["000", "003"]
    assert [e["taskIds"] for e in _events(sup, REPOINTED)] == [["002"]]


def test_the_scheduler_selects_the_dependent_only_after_the_replacement_validates(
        tmp_path):
    sup = _supervisor(tmp_path, tasks=_plan("failed"))
    assert _broker(sup).execute(
        "task-insert", {"task": _steer_task()})["ok"] is True

    def pick() -> str | None:
        chosen = scheduler.select_next_task(sup.run.read_tasks()["tasks"])
        return chosen["id"] if chosen else None

    assert pick() == "003"                      # the replacement first
    for stage in ("in-progress", "awaiting-validation", "validation-failed"):
        doc = sup.run.read_tasks()
        next(t for t in doc["tasks"] if t["id"] == "003")["status"] = stage
        sup.run.write_tasks(doc)
        assert pick() != "002", stage
    doc = sup.run.read_tasks()
    next(t for t in doc["tasks"] if t["id"] == "003")["status"] = "validated"
    sup.run.write_tasks(doc)
    assert pick() == "002"


def test_the_helper_names_only_failed_or_petitioned_donors():
    data = {"tasks": [_task("001", "pending"), _task("002", "failed"),
                      _task("003", "petitioned"), _task("004", "skipped")]}

    def donor(*ids):
        return state.replacement_donor_id(data, {"supersedes": list(ids)})

    assert [donor("001"), donor("002"), donor("003"), donor("004"),
            donor("002", "003"), donor()] == [
        None, "002", "003", None, None, None]


# -- a substitute for a review cure carries its `cured_when` ------------------

def _replace_cure(sup, superseded: str, tid: str, criteria: str) -> dict:
    return _broker(sup).execute("task-insert", {"task": {
        "id": tid, "title": f"replacement {tid}", "supersedes": [superseded],
        "successCriteria": criteria}})


CURED = "every numeric literal token rejects a leading zero, in any base"


def _cure_plan(*, two_hops: bool = False) -> list[dict]:
    """The review cure `cure-01-01` (failed) and the sweep waiting on it; with
    `two_hops`, a replacement `003` of the cure that failed in turn,
    and the sweep `004` waiting on that."""
    root = _task("cure-01-01", "failed", origin="review-cure",
                 successCriteria=CURED, failureKind="validation_exhausted")
    if not two_hops:
        return [root, _task("002", title="sweep", dependsOn=["cure-01-01"])]
    return [dict(root, status="skipped"),
            _task("003", "failed", origin="steer",
                  supersedes=["cure-01-01"], successCriteria="lex it",
                  failureKind="validation_exhausted"),
            _task("004", title="sweep", dependsOn=["003"])]


def _cure_supervisor(tmp_path: Path, *, two_hops: bool = False,
                     ruling: str | None = None, waive: bool = False,
                     ruling_on: str = "cure-01-01", cured: str = CURED):
    """A run whose approach 1 granted the cure pass for `cure-01-01`, with
    `ruling` (or a waiver) the operator recorded on `ruling_on`."""
    sup = _supervisor(tmp_path, tasks=_cure_plan(two_hops=two_hops))
    state.record_cure_pass_lineage(
        sup.run.root, approach=1, pre_cure_head="abc",
        findings_by_cure_task_id={"cure-01-01": {
            "clause": "leading zero", "curedWhen": cured}})
    if ruling is not None or waive:
        state.write_amendment(
            loop_mod.CONFIG_DIR, ruling_on, ruling or "waived by the operator",
            waive=waive, approach=1)
    return sup


def test_an_insert_over_an_amend_replaced_cure_carries_the_replacement(
        tmp_path, config_dir):
    sup = _cure_supervisor(tmp_path, ruling=AMENDED)

    assert _replace_cure(sup, "cure-01-01", "003",
                         "the lexer rejects 0o17")["ok"] is True

    carried = _tasks(sup)["003"]["successCriteria"]
    assert carried == f"the lexer rejects 0o17; {AMENDED}"
    assert CURED not in carried
    [ev] = _events(sup, CARRIED)
    assert ev["clause"] == AMENDED and ev["ruling"].endswith("-cure-01-01.md")


def test_an_insert_two_hops_from_an_amend_replaced_cure_carries_the_replacement(
        tmp_path, config_dir):
    sup = _cure_supervisor(tmp_path, two_hops=True, ruling=AMENDED)

    assert _replace_cure(sup, "003", "005",
                         "the lexer rejects 0o17")["ok"] is True

    assert _tasks(sup)["005"]["successCriteria"] == (
        f"the lexer rejects 0o17; {AMENDED}")
    [ev] = _events(sup, CARRIED)
    assert (ev["taskId"], ev["supersedes"], ev["rootId"]) == (
        "005", "003", "cure-01-01")


def test_the_nearest_ruling_on_the_chain_wins_over_the_roots(
        tmp_path, config_dir):
    sup = _cure_supervisor(tmp_path, two_hops=True, ruling=AMENDED)
    state.write_amendment(loop_mod.CONFIG_DIR, "003", "the hop's own ruling",
                          approach=1)

    _replace_cure(sup, "003", "005", "the lexer rejects 0o17")

    assert _tasks(sup)["005"]["successCriteria"].endswith(
        "; the hop's own ruling")


def test_an_insert_over_an_amend_waived_cure_carries_nothing(
        tmp_path, config_dir):
    sup = _cure_supervisor(tmp_path, waive=True)

    assert _replace_cure(sup, "cure-01-01", "003",
                         "the lexer rejects 0o17")["ok"] is True

    assert _tasks(sup)["003"]["successCriteria"] == "the lexer rejects 0o17"
    assert _events(sup, CARRIED) == []


def test_a_steer_task_insert_over_a_review_cure_carries_its_cured_when(
        tmp_path, config_dir):
    sup = _cure_supervisor(tmp_path)
    broker = _broker(sup)

    record = broker.execute("task-insert", {"task": {
        "id": "003", "title": "lex per base", "supersedes": ["cure-01-01"],
        "successCriteria": "the lexer rejects 0o17"}})

    assert record["ok"] is True
    assert _tasks(sup)["003"]["successCriteria"] == (
        f"the lexer rejects 0o17; {CURED}")
    assert _tasks(sup)["003"]["origin"] == "steer"
    [ev] = _events(sup, CARRIED)
    assert (ev["taskId"], ev["supersedes"]) == ("003", "cure-01-01")
    assert ev["source"] == "steer"


def test_a_steer_insert_that_has_the_clause_is_unchanged_and_a_refused_one_is_silent(
        tmp_path, config_dir):
    sup = _cure_supervisor(tmp_path)
    broker = _broker(sup)
    has = f"the lexer rejects 0o17; {CURED}"

    assert broker.execute("task-insert", {"task": {
        "id": "003", "title": "t", "supersedes": ["cure-01-01"],
        "successCriteria": has}})["ok"] is True
    assert _tasks(sup)["003"]["successCriteria"] == has
    assert _events(sup, CARRIED) == []

    # an insert the steer tool refuses (the id is taken) changes nothing and
    # emits nothing, though its criteria were normalised for it
    before = sup.run.tasks_file.read_bytes()
    refused = broker.execute("task-insert", {"task": {
        "id": "003", "title": "again", "supersedes": ["cure-01-01"],
        "successCriteria": "different"}})
    assert refused["ok"] is False
    assert sup.run.tasks_file.read_bytes() == before
    assert _events(sup, CARRIED) == []


def test_a_steer_insert_with_no_criteria_carries_the_cured_when_as_its_criteria(
        tmp_path, config_dir):
    """An insert that names no `successCriteria` (the key absent, or null)
    still supersedes the cure: the carried clause becomes its criteria, and
    the carry is recorded."""
    sup = _cure_supervisor(tmp_path)
    broker = _broker(sup)

    assert broker.execute("task-insert", {"task": {
        "id": "003", "title": "lex per base",
        "supersedes": ["cure-01-01"]}})["ok"] is True
    assert broker.execute("task-insert", {"task": {
        "id": "004", "title": "lex per base again", "successCriteria": None,
        "supersedes": ["cure-01-01"]}})["ok"] is True

    assert _tasks(sup)["003"]["successCriteria"] == CURED
    assert _tasks(sup)["004"]["successCriteria"] == CURED
    assert [(e["taskId"], e["clause"]) for e in _events(sup, CARRIED)] == [
        ("003", CURED), ("004", CURED)]

    # PRD v0.46 R8.1: word for word, and white space is part of the text (the
    # first line is a Markdown code block)
    indented = "    lex --all\n\nexits 0 ;  its log is kept.\n"
    sup = _cure_supervisor(tmp_path / "indented", cured=indented)
    assert _replace_cure(sup, "cure-01-01", "003", "")["ok"] is True
    assert _replace_cure(sup, "cure-01-01", "004", "lex 0o17")["ok"] is True
    assert _tasks(sup)["003"]["successCriteria"] == indented
    assert _tasks(sup)["004"]["successCriteria"] == f"lex 0o17\n\n{indented}"
    # a copy without the white space at its ends is not the rule, the whole
    # text is
    trimmed, whole = indented.strip(), f"lex 0o17\n\n{indented}"
    assert _replace_cure(sup, "cure-01-01", "005", trimmed)["ok"] is True
    assert _replace_cure(sup, "cure-01-01", "006", whole)["ok"] is True
    assert _tasks(sup)["005"]["successCriteria"] == f"{trimmed}\n\n{indented}"
    assert _tasks(sup)["006"]["successCriteria"] == whole
    assert [(e["taskId"], e["clause"]) for e in _events(sup, CARRIED)] == [
        (tid, indented) for tid in ("003", "004", "005")]


def test_an_unamended_carry_event_has_no_ruling_field(tmp_path, config_dir):
    """SPEC.md's event table: `ruling` is ABSENT (not null) when the clause
    is the root's own `cured_when`; with a ruling it names the ruling file."""
    sup = _cure_supervisor(tmp_path)
    assert _replace_cure(sup, "cure-01-01", "003",
                         "the lexer rejects 0o17")["ok"] is True

    [ev] = _events(sup, CARRIED)
    assert ev["source"] == "steer" and "ruling" not in ev, ev


@pytest.mark.asyncio
async def test_a_real_steer_iteration_carries_the_cured_when_onto_its_inserts(
        tmp_path, config_dir):
    """Through the live path -- `_step_generic_hat("steer", ...)` building
    the broker the engine serves the hat's spooled calls from -- an insert
    with no criteria and one with criteria both get the cure's clause, and
    each carry is recorded once."""
    from ralphd.engine import transitions
    from tests.component.engine.test_steer_hat_tools_live import (
        _ThreadedAgent, _hat_that_calls_tools)
    sup = _cure_supervisor(tmp_path)
    sup.run.update_status(state="starting")
    answers: list[dict] = []
    handler = _hat_that_calls_tools([
        ("task-insert", {"task": {"id": "003", "title": "lex it",
                                  "supersedes": ["cure-01-01"]}}),
        ("task-insert", {"task": {"id": "004", "title": "lex it per base",
                                  "supersedes": ["cure-01-01"],
                                  "successCriteria": "the lexer rejects 0o17"}}),
    ], answers)
    agent = _ThreadedAgent(handler)
    agent.sup = sup                            # type: ignore[attr-defined]
    sup.runner = agent                         # type: ignore[assignment]
    sup.run.add_steering("replace the failed cure", "opCure")
    sup.iterations_used = 1

    await sup._step_generic_hat(
        "steer", transitions.successors("steer", vigilant=False))

    assert [a["ok"] for a in answers] == [True, True], answers
    assert _tasks(sup)["003"]["successCriteria"] == CURED
    assert _tasks(sup)["004"]["successCriteria"] == (
        f"the lexer rejects 0o17; {CURED}")
    events = _events(sup, CARRIED)
    assert [(e["taskId"], e["source"]) for e in events] == [
        ("003", "steer"), ("004", "steer")]
    assert all("ruling" not in e for e in events)
    assert sup._steer_tool_broker is None


REOPENED = ("every numeric literal token rejects a leading zero, inside a "
            "macro body too")


def _reopened_cure_supervisor(tmp_path: Path, *, hop: bool = False,
                              ruling_on: str | None = None):
    """Pass 1 granted `cure-01-01` (CURED, now skipped); pass 2's
    confirmation review reopened it as `cure-01-02`, with a `cured_when` of
    its own (REOPENED) and `reopensCureTaskId: cure-01-01`. `cure-01-02`
    failed and the sweep `002` waits on it; with `hop`, a
    replacement `003` of `cure-01-02` failed in turn and the sweep `004`
    waits on that. `ruling_on` records an operator amend ruling (AMENDED)
    on that task."""
    root = _task("cure-01-01", "skipped", origin="review-cure",
                 successCriteria=CURED)
    reopened = _task("cure-01-02", "skipped" if hop else "failed",
                     origin="review-cure", successCriteria=REOPENED,
                     reopensCureTaskId="cure-01-01",
                     failureKind="validation_exhausted")
    if hop:
        tasks = [root, reopened,
                 _task("003", "failed", origin="steer",
                       supersedes=["cure-01-02"], successCriteria="lex it",
                       failureKind="validation_exhausted"),
                 _task("004", title="sweep", dependsOn=["003"])]
    else:
        tasks = [root, reopened,
                 _task("002", title="sweep", dependsOn=["cure-01-02"])]
    sup = _supervisor(tmp_path, tasks=tasks)
    for cid, cured in (("cure-01-01", CURED), ("cure-01-02", REOPENED)):
        state.record_cure_pass_lineage(
            sup.run.root, approach=1, pre_cure_head="abc",
            findings_by_cure_task_id={cid: {
                "clause": "leading zero", "curedWhen": cured}})
    if ruling_on is not None:
        state.write_amendment(loop_mod.CONFIG_DIR, ruling_on, AMENDED,
                              approach=1)
    return sup


def test_a_steer_insert_over_a_reopened_cure_carries_that_cures_own_clause(
        tmp_path, config_dir):
    sup = _reopened_cure_supervisor(tmp_path)
    broker = _broker(sup)

    assert broker.execute("task-insert", {"task": {
        "id": "006", "title": "lex macro bodies", "supersedes": ["cure-01-02"],
        "successCriteria": "the lexer rejects 0o17"}})["ok"] is True

    carried = _tasks(sup)["006"]["successCriteria"]
    assert carried == f"the lexer rejects 0o17; {REOPENED}"
    assert CURED not in carried
    [ev] = _events(sup, CARRIED)
    assert (ev["rootId"], ev["clause"], ev["source"]) == (
        "cure-01-02", REOPENED, "steer")


def test_an_insert_two_hops_from_a_reopened_cure_carries_that_cures_clause(
        tmp_path, config_dir):
    sup = _reopened_cure_supervisor(tmp_path, hop=True)

    assert _replace_cure(sup, "003", "005",
                         "the lexer rejects 0o17")["ok"] is True

    assert _tasks(sup)["005"]["successCriteria"] == (
        f"the lexer rejects 0o17; {REOPENED}")
    [ev] = _events(sup, CARRIED)
    assert (ev["supersedes"], ev["rootId"]) == ("003", "cure-01-02")


@pytest.mark.parametrize("ruling_on, expected", [
    ("cure-01-01", REOPENED),   # a ruling on the reopened root is history
    ("cure-01-02", AMENDED),    # a ruling on the superseded cure is the rule
])
def test_a_ruling_counts_only_on_the_replacement_chain_of_the_superseded_cure(
        tmp_path, config_dir, ruling_on, expected):
    sup = _reopened_cure_supervisor(tmp_path, ruling_on=ruling_on)

    assert _replace_cure(sup, "cure-01-02", "003",
                         "the lexer rejects 0o17")["ok"] is True

    assert _tasks(sup)["003"]["successCriteria"] == (
        f"the lexer rejects 0o17; {expected}")
