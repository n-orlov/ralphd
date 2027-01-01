"""v0.41 B.3-B.7: what the engine does with the resolver's one action.

`plan_edit` is linted against Decision 7 and applied in one `tasks.json` write,
logged as a steer with `origin: resolver`; `petition` is filed through the
worker petition's own mechanism and adjudicated the way a worker's is;
`escalate` parks the run with the resolver's question. The budgets are counted
in `status.json`, and `dead_end.resolved` / `dead_end.escalated` carry their
specified shapes.

Every node dispatches the real resolver over a plan with a failed task, and some
then run the real `_step_worker` over what it left, with fake hats, a recording
notifier and a stubbed park wait: nothing sleeps.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from ralphd.engine import resolver as resolver_mod
from ralphd.engine.runner import IterationResult
from tests.conftest import ScriptedRunner, attach_runner, make_supervisor
from tests.covers import covers

pytestmark = covers("SPEC §4.6", reference=True)

FAKE_NOW = 1_800_000_000.0


class _Parked(Exception):
    """Raised by the stubbed park wait: the run reached `awaiting_input`."""


class _Notifier:
    def __init__(self):
        self.texts: list[str] = []

    def __call__(self, text: str, max_attempts: int = 1):
        self.texts.append(text)
        return {"ok": True}


def _ok(payload: dict | str) -> IterationResult:
    r = IterationResult(exit_code=0)
    r.final_text = payload if isinstance(payload, str) else json.dumps(payload)
    r.duration_s = 1.0
    r.usage = {"input": 1, "output": 1, "totalTokens": 2}
    return r


def _task(tid: str, status: str = "pending", **over) -> dict:
    task = {"id": tid, "title": f"task {tid}", "status": status,
            "successCriteria": f"task {tid} works"}
    task.update(over)
    return task


def _plan() -> list[dict]:
    """A dead task (001) and the sweep (002) that waits on it."""
    return [_task("001", "failed", failureKind="validation-exhausted",
                  validationAttempts=3),
            _task("002", "pending", title="sweep", dependsOn=["001"])]


def _supervisor(tmp_path: Path, tasks: list[dict] | None = None, **cfg):
    defaults = dict(
        run_id="resolver-actions", cfg_defaults=False, max_approaches=2,
        vigilant=False, on_complete="exit", iterations=40,
        route_task_selection=False, infra_retry_backoff_s=[0.0],
        infra_retry_backoff_max_s=0.0, infra_outage_budget_s=0.0,
        approach=1, tasks=tasks if tasks is not None else _plan())
    defaults.update(cfg)
    sup = make_supervisor(tmp_path / "run", **defaults)
    sup._now_epoch = lambda: FAKE_NOW
    sup.notifier = _Notifier()
    return sup


def _events(sup, kind: str | None = None) -> list[dict]:
    path = sup.run.root / "events.jsonl"
    evs = [json.loads(x) for x in path.read_text().splitlines() if x.strip()]
    return [e for e in evs if kind is None or e.get("type") == kind]


def _status(sup) -> dict:
    return json.loads((sup.run.root / "status.json").read_text())


def _tasks(sup) -> dict[str, dict]:
    return {t["id"]: t for t in sup.run.read_tasks()["tasks"]}


def _insert(tid="003", supersedes=("001",), deps=(), criteria=None) -> dict:
    return {"op": "task-insert", "task": {
        "id": tid, "title": f"replacement {tid}",
        "successCriteria": criteria or f"task {tid} delivers what 001 owed",
        "dependsOn": list(deps), "supersedes": list(supersedes)}}


def _repoint(tid="002", deps=("003",)) -> dict:
    return {"op": "task-update", "taskId": tid,
            "changes": {"dependsOn": list(deps)}}


def _skip(tid="001") -> dict:
    return {"op": "skip", "taskId": tid,
            "justification": f"replaced by the task that supersedes {tid}"}


def _edit(*ops, reason="gets the sweep moving") -> dict:
    return {"plan_edit": {"operations": list(ops), "reason": reason}}


def _good_edit() -> dict:
    return _edit(_insert(), _repoint(), _skip())


def _reply(payload):
    return lambda sup, prompt: _ok(payload)


def _worker_completing(sup, prompt):
    doc = sup.run.read_tasks()
    claimed = [t["id"] for t in doc["tasks"] if t.get("status") == "in-progress"]
    if not claimed:
        return _ok({"verdict": "no_verdict"})
    for t in doc["tasks"]:
        if t["id"] in claimed:
            t["status"] = "completed"
    sup.run.write_tasks(doc)
    return _ok({"verdict": "complete", "task_id": claimed[0]})


def _park_recorder(sup, resume: float | None = None) -> dict:
    snapshot: dict = {}

    async def parked():
        snapshot.update(sup.run.read_status())
        if resume is None:
            raise _Parked()
        return resume

    sup._park_until_resumed = parked
    return snapshot


def _dispatch(sup, kind="unreachable", ids=("001", "002")):
    return asyncio.run(sup._run_resolver(kind, list(ids)))


def _edit_then_work(sup):
    """The resolver's edit, then the worker loop over the edited plan."""
    assert _dispatch(sup) == "edited"
    return asyncio.run(sup._step_worker())


# -- B.3: a plan_edit is applied in one write, as a resolver steer ----------

def test_a_superseding_edit_unblocks_the_sweep_and_the_run_proceeds_to_it(
        tmp_path):
    sup = _supervisor(tmp_path)
    runner = attach_runner(sup, ScriptedRunner({
        "resolver": [_reply(_good_edit())], "worker": [_worker_completing]}))

    outcome = _edit_then_work(sup)

    assert outcome[1] == "review", "the sweep ran, then the plan is complete"
    assert runner.phases_seen[0] == "resolver"
    assert "review" not in runner.phases_seen
    by_id = _tasks(sup)
    assert by_id["001"]["status"] == "skipped"
    assert by_id["003"]["status"] == "completed"
    assert by_id["002"]["status"] == "completed"
    assert by_id["002"]["dependsOn"] == ["003"]
    # the sweep ran after its replacement, never before it
    done = [e["taskId"] for e in _events(sup, "task")
            if e.get("newStatus") == "completed"]
    assert done.index("003") < done.index("002")
    assert "deadEnd" not in _status(sup)


def test_the_edit_lands_in_one_tasks_json_write_logged_as_a_resolver_steer(
        tmp_path):
    sup = _supervisor(tmp_path)
    attach_runner(sup, ScriptedRunner({"resolver": [_reply(_good_edit())]}))
    writes: list[dict] = []
    real = sup.run.write_tasks
    sup.run.write_tasks = lambda doc: (writes.append(json.loads(json.dumps(doc))),
                                       real(doc))[1]

    assert _dispatch(sup) == "edited"

    assert len(writes) == 1, "a plan_edit is one tasks.json write"
    assert [t["id"] for t in writes[0]["tasks"]] == ["001", "002", "003"]
    inserted = _tasks(sup)["003"]
    assert inserted["status"] == "pending" and inserted["origin"] == "resolver"
    steers = _events(sup, "steer.tool_call")
    # the steer hat's own tools served each operation (a skip is the steer
    # tool `task-update` with `status: skipped`), audited as the resolver's
    assert [(e["tool"], e["op"], e["source"], e["origin"], e["ok"])
            for e in steers] == [
        ("task-insert", "task-insert", "resolver", "resolver", True),
        ("task-update", "task-update", "resolver", "resolver", True),
        ("task-update", "skip", "resolver", "resolver", True)]
    [skip_ev] = _events(sup, "amendment_status_applied")
    assert (skip_ev["taskId"], skip_ev["previous"], skip_ev["status"],
            skip_ev["origin"]) == ("001", "failed", "skipped", "resolver")
    assert "replaced by" in _tasks(sup)["001"]["notes"]
    # no event lands before the write, and none from a refused attempt
    kinds = [e["type"] for e in _events(sup)]
    assert kinds.index("steer.tool_call") < kinds.index(
        resolver_mod.RESOLVED_EVENT)


def _strip_origin(doc: dict) -> list[dict]:
    return [{k: v for k, v in t.items()
             if k not in ("origin", "criteriaFingerprint", "criteriaOfRecord")}
            for t in doc["tasks"]]


def _audit(sup) -> list[tuple]:
    return [(e["taskId"], e["previous"], e["status"], e["justification"])
            for e in _events(sup, "amendment_status_applied")]


@pytest.mark.parametrize("held", ["failed", "validation-failed"])
def test_the_edit_audits_exactly_what_the_steer_path_audits(tmp_path, held):
    """The same operations served by the steer hat's own broker (source
    steer) and by a resolver plan_edit produce the same plan and the same
    status audit -- `previous` is the status the skipped task really held."""
    from ralphd.engine.hat_tools import SteerToolBroker

    plan = _plan()
    plan[0]["status"] = held
    if held != "failed":
        plan[0].pop("failureKind")
    steer_sup = _supervisor(tmp_path / "steer", json.loads(json.dumps(plan)))
    broker = SteerToolBroker(run=steer_sup.run, vigilant=False)
    insert = _insert()["task"]
    for tool, args in [
            ("task-insert", {"task": dict(insert)}),
            ("task-update", {"taskId": "002",
                             "changes": {"dependsOn": ["003"]}}),
            ("task-update", {"taskId": "001",
                             "changes": {"status": "skipped",
                                         **({} if held == "failed" else
                                            {"notes": _skip()["justification"]})},
                             "justification": _skip()["justification"]})]:
        assert broker.execute(tool, args)["ok"], (tool, args)

    sup = _supervisor(tmp_path / "resolver", json.loads(json.dumps(plan)))
    attach_runner(sup, ScriptedRunner({"resolver": [_reply(_good_edit())]}))
    assert _dispatch(sup) == "edited"

    assert _audit(sup) == _audit(steer_sup) == [
        ("001", held, "skipped", _skip()["justification"])]
    assert _strip_origin(sup.run.read_tasks()) == _strip_origin(
        steer_sup.run.read_tasks())
    assert [(e["tool"], e["ok"]) for e in _events(sup, "steer.tool_call")] == [
        (e["tool"], e["ok"]) for e in _events(steer_sup, "steer.tool_call")]


def test_inserted_ids_continue_the_plans_numbering(tmp_path):
    plan = _plan() + [_task("007", "validated")]
    sup = _supervisor(tmp_path, plan)
    attach_runner(sup, ScriptedRunner({"resolver": [_reply(_edit(
        _insert("008"), _insert("009", supersedes=()), _repoint("002", ["008"]),
        _skip()))]}))

    assert _dispatch(sup) == "edited"

    assert {"008", "009"} <= set(_tasks(sup))
    [resolved] = _events(sup, resolver_mod.RESOLVED_EVENT)
    assert resolved["inserted"] == ["008", "009"]


def test_numbering_compares_ids_as_numbers_across_a_digit_boundary(tmp_path):
    """After task 998 the next two ids are 999 and 1000, though `"1000"`
    sorts before `"999"` as a string."""
    plan = _plan() + [_task("998", "validated")]
    sup = _supervisor(tmp_path, plan)
    attach_runner(sup, ScriptedRunner({"resolver": [_reply(_edit(
        _insert("999"), _insert("1000", supersedes=()),
        _repoint("002", ["999"]), _skip()))]}))

    assert _dispatch(sup) == "edited"

    assert _events(sup, "contract.violation") == []
    assert {"999", "1000"} <= set(_tasks(sup))
    assert resolver_mod.lint_plan_edit(
        {"operations": [_insert("1000"), _insert("999", supersedes=()),
                        _repoint("002", ["1000"]), _skip()]},
        {"tasks": plan}, vigilant=False) == []
    assert any("numbering" in e for e in resolver_mod.lint_plan_edit(
        {"operations": [_insert("999"), _insert("1001", supersedes=()),
                        _repoint("002", ["999"]), _skip()]},
        {"tasks": plan}, vigilant=False))


def _chain_plan() -> list[dict]:
    """001 failed; 003 (failed too) depends on it; the sweep 002 waits on
    both."""
    return [_task("001", "failed", validationAttempts=3),
            _task("002", "pending", title="sweep", dependsOn=["001", "003"]),
            _task("003", "failed", validationAttempts=3, dependsOn=["001"])]


def _chain_edit(repoint_003: bool) -> dict:
    ops = [_insert("004", supersedes=("001",)),
           _insert("005", supersedes=("003",), deps=("004",)),
           _repoint("002", ["004", "005"])]
    if repoint_003:
        ops.append(_repoint("003", ["004"]))
    return _edit(*ops, _skip("001"), _skip("003"))


def test_skipping_a_task_and_its_dependent_still_re_points_the_dependent(
        tmp_path):
    """Decision 7 (d) holds for a dependent the same edit also skips: 003
    still naming skipped 001 is refused whole, and the ladder asks again."""
    sup = _supervisor(tmp_path, _chain_plan())
    before = sup.run.tasks_file.read_bytes()
    seen: dict = {}

    def good_after_a_look(s, prompt):
        seen["bytes"] = s.run.tasks_file.read_bytes()
        return _ok(_chain_edit(repoint_003=True))

    attach_runner(sup, ScriptedRunner({"resolver": [
        _reply(_chain_edit(repoint_003=False)), good_after_a_look]}))

    assert _dispatch(sup, ids=("001", "003")) == "edited"

    assert seen["bytes"] == before
    [violation] = _events(sup, "contract.violation")
    assert "task 003 still depends on skipped task 001" in "; ".join(
        violation["errors"])
    by_id = _tasks(sup)
    assert (by_id["001"]["status"], by_id["003"]["status"]) == (
        "skipped", "skipped")
    assert by_id["003"]["dependsOn"] == ["004"]
    assert by_id["005"]["dependsOn"] == ["004"]


def _forward_reference_edit() -> dict:
    """An insert listed BEFORE the insert it depends on: 003 supersedes 001
    and depends on 004, which the edit lists second."""
    return _edit(_insert("003", supersedes=("001",), deps=("004",)),
                 _insert("004", supersedes=()),
                 _repoint("002", ["003"]), _skip("001"))


def test_an_insert_depending_on_a_later_listed_insert_is_applied_in_one_write(
        tmp_path):
    """The steer path stages inserts in dependency order (004 before 003),
    so its rows differ in ORDER from the plan the lint approved; ids,
    statuses and edges are identical, so the edit is written once, in the
    order the edit listed its inserts, and nothing escalates."""
    sup = _supervisor(tmp_path)
    _park_recorder(sup)  # an escalation would park: fail fast, never hang
    attach_runner(sup, ScriptedRunner({
        "resolver": [_reply(_forward_reference_edit())]}))
    writes: list[dict] = []
    real = sup.run.write_tasks
    sup.run.write_tasks = lambda doc: (writes.append(json.loads(json.dumps(doc))),
                                       real(doc))[1]

    assert _dispatch(sup) == "edited"

    assert len(writes) == 1, "a plan_edit is one tasks.json write"
    assert [t["id"] for t in writes[0]["tasks"]] == ["001", "002", "003", "004"]
    by_id = _tasks(sup)
    assert by_id["001"]["status"] == "skipped"
    assert by_id["002"]["dependsOn"] == ["003"]
    assert by_id["003"]["dependsOn"] == ["004"]
    assert (by_id["003"]["origin"], by_id["004"]["origin"]) == (
        "resolver", "resolver")
    assert _events(sup, "dead_end.escalated") == []
    assert _events(sup, "contract.violation") == []
    [resolved] = _events(sup, resolver_mod.RESOLVED_EVENT)
    assert resolved["action"] == "plan_edit"


def test_a_forward_referencing_edit_unblocks_the_sweep_and_the_run_reaches_it(
        tmp_path):
    sup = _supervisor(tmp_path)
    _park_recorder(sup)  # an escalation would park: fail fast, never hang
    attach_runner(sup, ScriptedRunner({
        "resolver": [_reply(_forward_reference_edit())],
        "worker": [_worker_completing]}))

    outcome = _edit_then_work(sup)

    assert outcome[1] == "review", "the sweep ran, then the plan is complete"
    done = [e["taskId"] for e in _events(sup, "task")
            if e.get("newStatus") == "completed"]
    assert done.index("004") < done.index("003") < done.index("002")
    assert _tasks(sup)["002"]["status"] == "completed"


def test_ids_that_restart_the_numbering_are_refused_and_the_ladder_asks_again(
        tmp_path):
    sup = _supervisor(tmp_path)
    before = (sup.run.tasks_file).read_bytes()
    seen: dict = {}

    def good_after_a_look(s, prompt):
        seen["bytes"] = s.run.tasks_file.read_bytes()
        return _ok(_good_edit())

    attach_runner(sup, ScriptedRunner({"resolver": [
        _reply(_edit(_insert("001b"), _repoint("002", ["001b"]), _skip())),
        good_after_a_look]}))

    assert _dispatch(sup) == "edited"
    assert seen["bytes"] == before
    [violation] = _events(sup, "contract.violation")
    assert "numbering" in "; ".join(violation["errors"])


# -- B.3: the four refusals of Decision 7 and the closed operation set ------

REFUSALS = {
    "a_changed_success_criteria": (
        _edit(_insert(), _repoint(), _skip(),
              {"op": "task-update", "taskId": "002",
               "changes": {"successCriteria": "anything goes"}}),
        "successCriteria"),
    "b_validated": (
        _edit(_insert(), _repoint(), _skip(),
              {"op": "task-update", "taskId": "002",
               "changes": {"status": "validated"}}),
        "'validated'"),
    "b_completed": (
        _edit(_insert(), _repoint(), _skip(),
              {"op": "task-update", "taskId": "002",
               "changes": {"status": "completed"}}),
        "'completed'"),
    "b_done": (
        _edit(_insert(), _repoint(), _skip(),
              {"op": "task-update", "taskId": "002",
               "changes": {"status": "done"}}),
        "'done'"),
    "b_in_progress": (
        _edit(_insert(), _repoint(), _skip(),
              {"op": "task-update", "taskId": "002",
               "changes": {"status": "in-progress"}}),
        "'in-progress'"),
    "c_skip_without_a_superseding_insert": (
        _edit(_insert(supersedes=()), _repoint(), _skip()),
        "supersedes"),
    # A.6: a single successor takes over the dependents by itself (see
    # test_resolver_replacement_repoint.py), so the refusal is pinned on a
    # multi-successor edit, which is never re-pointed automatically.
    "d_dependent_not_repointed": (
        _edit(_insert(), _insert("004"), _skip()),
        "still depends on skipped task 001"),
    "d_dependent_repointed_to_nothing_that_supersedes": (
        _edit(_insert(), _repoint(deps=()), _skip()),
        "no longer names a task that supersedes"),
    "e_task_delete": (
        _edit(_insert(), _repoint(), _skip(),
              {"op": "task-delete", "taskId": "001"}),
        "task-delete"),
}


@pytest.mark.parametrize("name", sorted(REFUSALS))
def test_a_refused_edit_is_refused_whole_and_runs_the_contract_ladder(
        tmp_path, name):
    bad, needle = REFUSALS[name]
    sup = _supervisor(tmp_path)
    before = sup.run.tasks_file.read_bytes()
    seen: dict = {}

    def good_after_a_look(s, prompt):
        # the second ask: tasks.json is untouched by the refused first edit
        seen["bytes"] = s.run.tasks_file.read_bytes()
        seen["asked"] = prompt
        return _ok(_good_edit())

    runner = attach_runner(sup, ScriptedRunner({"resolver": [
        _reply(bad), good_after_a_look]}))

    assert _dispatch(sup) == "edited"

    assert seen["bytes"] == before, "the refused edit changed tasks.json"
    [violation] = _events(sup, "contract.violation")
    assert violation["hat"] == "resolver" and violation["attempt"] == 1
    assert needle in "; ".join(violation["errors"]), violation["errors"]
    assert needle in seen["asked"], "the re-ask names what was refused"
    assert runner.calls["resolver"] == 2
    assert _events(sup, "contract.agent_fault") == []


@pytest.mark.parametrize("name", ["a_changed_success_criteria", "b_validated",
                                  "c_skip_without_a_superseding_insert",
                                  "d_dependent_not_repointed",
                                  "e_task_delete"])
def test_an_exhausted_ladder_leaves_tasks_json_byte_identical_and_escalates(
        tmp_path, name):
    bad, _needle = REFUSALS[name]
    sup = _supervisor(tmp_path, contract_retry_max=2)
    before = sup.run.tasks_file.read_bytes()
    runner = attach_runner(sup, ScriptedRunner({"resolver": [_reply(bad)]}))

    assert _dispatch(sup) is None

    assert sup.run.tasks_file.read_bytes() == before
    assert runner.calls["resolver"] == 3
    assert len(_events(sup, "contract.violation")) == 3
    assert len(_events(sup, "contract.agent_fault")) == 1
    [esc] = _events(sup, resolver_mod.ESCALATED_EVENT)
    assert esc["reason"] == "contract" and esc["kind"] == "unreachable"
    assert _events(sup, resolver_mod.RESOLVED_EVENT) == []


def test_an_edit_that_stops_being_valid_before_it_is_written_escalates(tmp_path):
    """The lint runs again against the plan as it stands at apply time."""
    sup = _supervisor(tmp_path)

    def drift(s, prompt):
        doc = s.run.read_tasks()
        doc["tasks"].append(_task("003", "pending"))   # the id is now taken
        s.run.write_tasks(doc)
        return _ok(_good_edit())

    attach_runner(sup, ScriptedRunner({"resolver": [drift]}))
    # one ask only: the lint inside the ladder already refuses, every time
    assert _dispatch(sup) is None
    [esc] = _events(sup, resolver_mod.ESCALATED_EVENT)
    assert esc["reason"] == "contract"


# -- B.4: a petition is filed and adjudicated like a worker's ----------------

PETITION = {"petition": {
    "obligation": "Task 001: replacement criteria cannot be met",
    "type": "environmental",
    "evidence": "the sandbox has no route to the service the task needs"}}


def _adjudicating_review(verdict_text):
    def step(sup, prompt):
        step.prompts.append(prompt)
        return _ok(verdict_text(sup))
    step.prompts = []
    return step


def test_a_resolver_petition_reaches_adjudication_and_its_ruling_is_applied(
        tmp_path):
    sup = _supervisor(tmp_path)

    def confirmed(s):
        return {"verdict": "rejected", "reason": "adjudicating the petition",
                "petition_adjudications": [
                    {"obligation": PETITION["petition"]["obligation"],
                     "adjudication": "CONFIRMED"}]}

    review = _adjudicating_review(confirmed)
    attach_runner(sup, ScriptedRunner({"resolver": [_reply(PETITION)],
                                       "review": [review]}))

    assert _dispatch(sup) is None

    # filed through the petition mechanism, against the clause the resolver named
    filed = sup.run.petitions_file.read_text()
    assert "Task 001: replacement criteria cannot be met" in filed
    assert "environmental" in filed
    # adjudication dispatched as for a worker petition: the review hat, scoped
    # to the open petition
    assert len(review.prompts) == 1
    assert "Task 001: replacement criteria cannot be met" in review.prompts[0]
    # its ruling applied the same way: recorded at run scope, settled
    from ralphd.engine import petitions
    settled, tampered = petitions.settled_obligations(sup.run)
    assert not tampered
    assert petitions._normalize_obligation(
        PETITION["petition"]["obligation"]) in settled
    assert petitions._normalize_obligation(
        PETITION["petition"]["obligation"]) in petitions.confirmed_obligations(
            sup.run)[0]
    [resolved] = _events(sup, resolver_mod.RESOLVED_EVENT)
    assert resolved["action"] == "petition"
    assert resolved["petition"] == PETITION["petition"]["obligation"]
    assert resolved["petitionType"] == "environmental"


def test_a_petition_against_an_obligation_already_filed_is_refused_by_the_ladder(
        tmp_path):
    sup = _supervisor(tmp_path)
    from ralphd.engine import petitions
    assert petitions.file_worker_petition(
        sup.workspace, PETITION["petition"]["obligation"], "temporal",
        "earlier filing", run=sup.run) == []
    attach_runner(sup, ScriptedRunner({"resolver": [_reply(PETITION)]}))

    assert _dispatch(sup) is None

    assert len(_events(sup, "contract.violation")) == 3
    [esc] = _events(sup, resolver_mod.ESCALATED_EVENT)
    assert esc["reason"] == "contract"


# -- B.5: an escalation parks the run with the question ----------------------

QUESTION = "Which of the two vendors should the replacement task target?"


def test_an_escalation_parks_in_awaiting_input_with_the_question(tmp_path):
    sup = _supervisor(tmp_path)
    attach_runner(sup, ScriptedRunner({"resolver": [
        _reply({"escalate": {"question": QUESTION}})],
        "worker": [_worker_completing]}))
    snapshot = _park_recorder(sup)

    async def dispatch_then_wait():
        await sup._handle_dead_end("stagnation", ["001", "002"])
        await sup._hold_dead_end_park()

    with pytest.raises(_Parked):
        asyncio.run(dispatch_then_wait())

    assert snapshot["state"] == "awaiting_input"
    assert snapshot["pauseReason"] == "operator_input_needed"
    question = snapshot["inputQuestion"]
    assert question["kind"] == "dead_end"
    assert question["text"].startswith(QUESTION)
    assert question["deadEndKind"] == "stagnation"
    assert snapshot["deadEnd"]["state"] == "escalated"
    [esc] = _events(sup, resolver_mod.ESCALATED_EVENT)
    assert esc["reason"] == "resolver" and esc["question"] == QUESTION
    assert any(QUESTION in t for t in sup.notifier.texts)


def test_an_answer_resumes_the_worker_loop(tmp_path):
    sup = _supervisor(tmp_path, [
        _task("001", "pending"),
        _task("002", "pending", title="sweep", dependsOn=["001"])])
    answered: list[bool] = []

    def worker(s, prompt):
        """No progress until the operator has answered."""
        if answered:
            return _worker_completing(s, prompt)
        return _ok({"verdict": "no_verdict"})

    runner = attach_runner(sup, ScriptedRunner({
        "resolver": [_reply({"escalate": {"question": QUESTION}})],
        "worker": [worker]}))
    parks: list[dict] = []

    async def parked():
        parks.append(sup.run.read_status())
        record = sup.answer()
        assert record["outcome"] == "dead_end_released"
        answered.append(True)
        return 0.0

    sup._park_until_resumed = parked

    async def drive():
        while True:
            outcome = await sup._step_worker()
            if outcome[:2] != ("advance", "worker"):
                return outcome

    outcome = asyncio.run(drive())

    assert len(parks) == 1
    assert outcome[1] == "review"
    assert _tasks(sup)["002"]["status"] == "completed"
    assert runner.calls["resolver"] == 1, "the answer did not ask the resolver again"
    assert "deadEnd" not in _status(sup)


# -- B.6: the budgets -------------------------------------------------------

def _counted(sup) -> dict:
    return _status(sup).get("deadEndResolutions")


def test_each_dispatch_is_counted_for_the_run_and_for_every_task_named(tmp_path):
    sup = _supervisor(tmp_path)
    attach_runner(sup, ScriptedRunner({"resolver": [
        _reply({"escalate": {"question": "q"}})]}))
    _park_recorder(sup, resume=0.0)

    _dispatch(sup, ids=("001", "002"))

    assert _counted(sup) == {"run": 1, "tasks": {"001": 1, "002": 1}}


def test_the_per_task_budget_is_spent_after_two_dispatches_for_the_task(tmp_path):
    sup = _supervisor(tmp_path)
    runner = attach_runner(sup, ScriptedRunner({"resolver": [
        _reply({"escalate": {"question": "q"}})]}))
    _park_recorder(sup, resume=0.0)

    assert _dispatch(sup, "validation_exhausted", ("001",)) == "parked"
    assert _dispatch(sup, "validation_exhausted", ("001",)) == "parked"
    assert runner.calls["resolver"] == 2
    assert _dispatch(sup, "validation_exhausted", ("001",)) is None

    assert runner.calls["resolver"] == 2, "a spent budget never dispatches"
    last = _events(sup, resolver_mod.ESCALATED_EVENT)[-1]
    assert last["reason"] == "budget" and last["taskIds"] == ["001"]
    assert _counted(sup)["tasks"] == {"001": 2}
    # another task still has its budget
    assert _dispatch(sup, "validation_exhausted", ("002",)) == "parked"
    assert runner.calls["resolver"] == 3


def test_the_per_run_budget_is_spent_after_dead_end_resolutions(tmp_path):
    sup = _supervisor(tmp_path, dead_end_resolutions=3,
                      tasks=[_task(f"{i:03d}", "failed") for i in range(1, 6)])
    runner = attach_runner(sup, ScriptedRunner({"resolver": [
        _reply({"escalate": {"question": "q"}})]}))
    _park_recorder(sup, resume=0.0)

    for n in range(1, 4):
        assert _dispatch(sup, "validation_exhausted", (f"{n:03d}",)) == "parked"
    assert _dispatch(sup, "validation_exhausted", ("004",)) is None

    assert runner.calls["resolver"] == 3
    assert _counted(sup)["run"] == 3
    assert _events(sup, resolver_mod.ESCALATED_EVENT)[-1]["reason"] == "budget"


def test_the_counters_survive_a_resume_and_show_in_status(tmp_path):
    sup = _supervisor(tmp_path, dead_end_resolutions_per_task=1)
    attach_runner(sup, ScriptedRunner({"resolver": [
        _reply({"escalate": {"question": "q"}})]}))
    _park_recorder(sup, resume=0.0)
    assert _dispatch(sup, "validation_exhausted", ("001",)) == "parked"

    # a fresh process over the same run directory
    from ralphd.engine.state import RunDir
    resumed = _supervisor(tmp_path / "again", tasks=_plan(),
                          dead_end_resolutions_per_task=1)
    resumed.run = RunDir(root=sup.run.root)
    runner = attach_runner(resumed, ScriptedRunner({"resolver": [
        _reply({"escalate": {"question": "q"}})]}))
    assert resolver_mod.budget_counters(resumed.run.read_status()) == (
        1, {"001": 1})
    assert _dispatch(resumed, "validation_exhausted", ("001",)) is None
    assert runner.calls.get("resolver", 0) == 0
    assert _status(resumed)["deadEndResolutions"] == {"run": 1,
                                                      "tasks": {"001": 1}}


# -- B.7: the events and the notifier --------------------------------------

def test_dead_end_resolved_for_a_plan_edit_has_its_specified_shape(tmp_path):
    sup = _supervisor(tmp_path)
    attach_runner(sup, ScriptedRunner({"resolver": [_reply(_good_edit())]}))

    _dispatch(sup, "unreachable", ("001", "002"))

    [ev] = _events(sup, "dead_end.resolved")
    assert ev["kind"] == "unreachable"
    assert ev["action"] == "plan_edit"
    assert ev["taskIds"] == ["001", "002"]
    assert ev["approach"] == 1
    assert (ev["inserted"], ev["updated"], ev["skipped"]) == (
        ["003"], ["002"], ["001"])
    assert ev["reason"] == "gets the sweep moving"


@pytest.mark.parametrize("reason", ["resolver", "budget", "contract"])
def test_dead_end_escalated_has_its_shape_and_the_notifier_receives_it(
        tmp_path, reason):
    cfg = {"dead_end_resolutions": 0} if reason == "budget" else {}
    sup = _supervisor(tmp_path, **cfg)
    if reason == "resolver":
        script = _reply({"escalate": {"question": QUESTION}})
    elif reason == "contract":
        script = _reply("this is not a json object")
    else:
        script = _reply(_good_edit())
    runner = attach_runner(sup, ScriptedRunner({"resolver": [script]}))
    _park_recorder(sup, resume=0.0)

    _dispatch(sup, "validation_exhausted", ("001",))

    [ev] = _events(sup, "dead_end.escalated")
    assert ev["kind"] == "validation_exhausted"
    assert ev["reason"] == reason
    assert ev["taskIds"] == ["001"] and ev["approach"] == 1
    assert (ev.get("question") == QUESTION) is (reason == "resolver")
    assert sup.notifier.texts, "the notifier stub received an escalation"
    assert any("validation_exhausted" in t or QUESTION in t
               for t in sup.notifier.texts)
    assert runner.calls.get("resolver", 0) == (0 if reason == "budget" else
                                               3 if reason == "contract" else 1)


def test_a_refuted_resolver_petition_is_applied_as_a_worker_petition_s_is(
        tmp_path):
    """A REFUTED ruling is recorded at run scope, exempts nothing (only a
    CONFIRMED one does), and with no `petitioned` task naming the obligation
    it moves no task: the dead end follows its fallback."""
    sup = _supervisor(tmp_path)

    def refuted(s):
        return {"verdict": "rejected", "reason": "adjudicating the petition",
                "petition_adjudications": [
                    {"obligation": PETITION["petition"]["obligation"],
                     "adjudication": "REFUTED",
                     "remedy": "Deliver the replacement criteria through a "
                               "mock of the service; run the mock-backed "
                               "test and read its exit status",
                     "remedy_type": "form"}]}

    attach_runner(sup, ScriptedRunner({
        "resolver": [_reply(PETITION)],
        "review": [_adjudicating_review(refuted)]}))

    outcome = _dispatch(sup)

    from ralphd.engine import petitions
    settled, _tampered = petitions.settled_obligations(sup.run)
    assert petitions._normalize_obligation(
        PETITION["petition"]["obligation"]) in settled
    assert petitions.confirmed_obligations(sup.run)[0] == set()
    # no `petitioned` task carries this obligation, so the ruling moves nothing:
    # the dead end follows its fallback
    assert outcome is None
    assert sorted(_tasks(sup)) == ["001", "002"]
    assert _events(sup, resolver_mod.RESOLVED_EVENT)[0]["action"] == "petition"


# -- v0.42 B.6: a successor for a ruled task must carry the ruling ----------

RULING = "001 delivers the hard thing under load,\nstaged in two steps"


@pytest.fixture
def config_dir(tmp_path, monkeypatch):
    from ralphd.engine import loop as loop_mod
    cfg = tmp_path / "config"
    cfg.mkdir()
    monkeypatch.setattr(loop_mod, "CONFIG_DIR", cfg)
    return cfg


def _ruled_supervisor(tmp_path: Path, text: str = RULING, **cfg):
    """The failed task 001 with a replacement ruling recorded after its failure
    (stamped by hand: no wall clock decides which side of the failure it is)."""
    import re
    from ralphd.engine import loop as loop_mod, state
    sup = _supervisor(tmp_path, **cfg)
    sup._emit_task_changes()        # the plan's baseline events, before the failure
    with open(sup.run.root / "events.jsonl", "a") as f:
        f.write(json.dumps({"id": 9000, "ts": "2026-01-01T10:00:00Z",
                            "type": "task", "taskId": "001",
                            "oldStatus": "validation-failed",
                            "newStatus": "failed"}) + "\n")
    name = state.write_amendment(loop_mod.CONFIG_DIR, "001", text, approach=1)
    path = state.amendments_dir(loop_mod.CONFIG_DIR) / name
    path.write_text(re.sub(r"^ts: .*$", "ts: 2026-01-01T10:05:00Z",
                           path.read_text(), flags=re.MULTILINE))
    return sup, name


def _carrying_edit(criteria: str) -> dict:
    return _edit(_insert(criteria=criteria), _repoint(), _skip())


def test_an_amendment_backed_successor_carries_the_identity_on_dead_end_resolved(
        tmp_path, config_dir):
    sup, name = _ruled_supervisor(tmp_path)
    # the ruling's words reflowed onto one line: carried in full all the same
    attach_runner(sup, ScriptedRunner({"resolver": [_reply(_carrying_edit(
        "Done when: " + RULING.replace("\n", " ") + "; and the log is clean"))]}))

    assert _dispatch(sup, "validation_exhausted", ("001",)) == "edited"

    [ev] = _events(sup, "dead_end.resolved")
    [identity] = ev["amendments"]
    assert identity["taskId"] == "001" and identity["file"] == name
    assert identity["mode"] == "replace" and identity["successor"] == "003"
    assert identity["ts"] == "2026-01-01T10:05:00Z"
    assert (ev["inserted"], ev["skipped"]) == (["003"], ["001"])


def test_a_successor_that_drops_the_ruling_is_not_accepted_as_amendment_backed(
        tmp_path, config_dir):
    sup, name = _ruled_supervisor(tmp_path)
    before = sup.run.tasks_file.read_bytes()
    seen: dict = {}

    def carrying_after_a_look(s, prompt):
        seen["bytes"] = s.run.tasks_file.read_bytes()
        seen["asked"] = prompt
        return _ok(_carrying_edit(f"Done when: {RULING}"))

    runner = attach_runner(sup, ScriptedRunner({"resolver": [
        _reply(_carrying_edit("Done when: 001 works, roughly")),
        carrying_after_a_look]}))

    assert _dispatch(sup, "validation_exhausted", ("001",)) == "edited"

    assert seen["bytes"] == before, "the dropping edit was written"
    [violation] = _events(sup, "contract.violation")
    assert name in "; ".join(violation["errors"])
    assert "carry that ruling's text in full" in seen["asked"]
    assert runner.calls["resolver"] == 2
    [ev] = _events(sup, "dead_end.resolved")
    assert [a["successor"] for a in ev["amendments"]] == ["003"]
    assert "roughly" not in _tasks(sup)["003"]["successCriteria"]


def test_a_ladder_that_only_ever_drops_the_ruling_records_no_amendment_identity(
        tmp_path, config_dir):
    sup, _name = _ruled_supervisor(tmp_path)
    sup.cfg.contract_retry_max = 1
    before = sup.run.tasks_file.read_bytes()
    attach_runner(sup, ScriptedRunner({"resolver": [
        _reply(_carrying_edit("Done when: something weaker"))]}))

    assert _dispatch(sup, "validation_exhausted", ("001",)) is None

    assert sup.run.tasks_file.read_bytes() == before
    assert _events(sup, "dead_end.resolved") == []
    [esc] = _events(sup, resolver_mod.ESCALATED_EVENT)
    assert esc["reason"] == "contract"


def test_a_dead_end_with_no_covering_ruling_records_no_amendment_key(tmp_path):
    sup = _supervisor(tmp_path)
    attach_runner(sup, ScriptedRunner({"resolver": [_reply(_good_edit())]}))

    _dispatch(sup, "unreachable", ("001", "002"))

    [ev] = _events(sup, "dead_end.resolved")
    assert "amendments" not in ev


def test_once_the_backed_successor_is_validated_the_dependents_are_selectable(
        tmp_path, config_dir):
    sup, name = _ruled_supervisor(tmp_path)
    attach_runner(sup, ScriptedRunner({
        "resolver": [_reply(_carrying_edit(f"Done when: {RULING}"))],
        "worker": [_worker_completing]}))

    outcome = _edit_then_work(sup)

    assert outcome[1] == "review"
    [ev] = _events(sup, "dead_end.resolved")
    assert ev["amendments"][0]["file"] == name
    by_id = _tasks(sup)
    assert by_id["001"]["status"] == "skipped"
    assert by_id["003"]["status"] == "completed"
    assert by_id["002"]["status"] == "completed", "the dependent ran"
    done = [e["taskId"] for e in _events(sup, "task")
            if e.get("newStatus") == "completed"]
    assert done.index("003") < done.index("002")


def test_a_second_successor_that_drops_the_ruling_cannot_carry_the_dependent(
        tmp_path, config_dir):
    # 003 carries the ruling, 004 drops it and is the one the dependent is
    # re-pointed onto: the ruling would bind a task nothing waits on
    sup, name = _ruled_supervisor(tmp_path)
    before = sup.run.tasks_file.read_bytes()
    split = _edit(_insert(criteria=f"Done when: {RULING}"),
                  _insert(tid="004", criteria="Done when: 001 works, roughly"),
                  _repoint(deps=("004",)), _skip())
    sup.cfg.contract_retry_max = 1
    attach_runner(sup, ScriptedRunner({"resolver": [_reply(split)]}))

    assert _dispatch(sup, "validation_exhausted", ("001",)) is None

    assert sup.run.tasks_file.read_bytes() == before, "the split was written"
    assert _events(sup, "dead_end.resolved") == []
    errors = "; ".join(e for v in _events(sup, "contract.violation")
                       for e in v["errors"])
    assert name in errors and "004 does not" in errors
    assert "task 002 is re-pointed off task 001" in errors


def test_a_dependent_re_pointed_off_a_ruled_task_must_wait_on_a_carrier(
        tmp_path, config_dir):
    # the carrier exists, but the dependent is moved onto a task that does not
    # supersede the ruled one, and 001 is left in place rather than skipped
    sup, name = _ruled_supervisor(tmp_path)
    before = sup.run.tasks_file.read_bytes()
    bypass = _edit(_insert(criteria=f"Done when: {RULING}"),
                   _insert(tid="004", supersedes=(), criteria="004 is easy"),
                   _repoint(deps=("004",)))
    sup.cfg.contract_retry_max = 1
    attach_runner(sup, ScriptedRunner({"resolver": [_reply(bypass)]}))

    assert _dispatch(sup, "validation_exhausted", ("001",)) is None

    assert sup.run.tasks_file.read_bytes() == before
    errors = "; ".join(e for v in _events(sup, "contract.violation")
                       for e in v["errors"])
    assert "task 002 is re-pointed off task 001" in errors and name in errors


def test_every_carrying_successor_is_recorded_on_the_identity(
        tmp_path, config_dir):
    sup, name = _ruled_supervisor(tmp_path)
    both = _edit(_insert(criteria=f"Step one. {RULING}"),
                 _insert(tid="004", criteria=f"Step two. {RULING}"),
                 _repoint(deps=("003", "004")), _skip())
    attach_runner(sup, ScriptedRunner({"resolver": [_reply(both)]}))

    assert _dispatch(sup, "validation_exhausted", ("001",)) == "edited"

    [identity] = _events(sup, "dead_end.resolved")[0]["amendments"]
    assert identity["file"] == name
    assert (identity["successor"], identity["successors"]) == (
        "003", ["003", "004"])


def test_vigilant_once_the_backed_successor_is_validated_the_dependent_runs(
        tmp_path, config_dir):
    sup, name = _ruled_supervisor(tmp_path, vigilant=True)
    seen: list[tuple[str, dict]] = []

    def worker(s, prompt):
        doc = {t["id"]: t for t in s.run.read_tasks()["tasks"]}
        [tid] = [t for t, v in doc.items() if v.get("status") == "in-progress"]
        seen.append((tid, {t: v.get("status") for t, v in doc.items()}))
        return _ok({"verdict": "complete", "task_id": tid})

    def verify(s, prompt):
        [t] = [t for t in s.run.read_tasks()["tasks"]
               if t.get("status") == "awaiting-validation"]
        return _ok({"task_id": t["id"], "verdict": "verified"})

    attach_runner(sup, ScriptedRunner({
        "resolver": [_reply(_carrying_edit(f"Done when: {RULING}"))],
        "worker": [worker], "verify": [verify]}))

    outcome = _edit_then_work(sup)

    assert outcome[1] == "review"
    [ev] = _events(sup, "dead_end.resolved")
    assert ev["amendments"][0]["file"] == name
    assert [tid for tid, _ in seen] == ["003", "002"]
    assert seen[1][1]["003"] == "validated", "002 ran before 003 was validated"
    by_id = _tasks(sup)
    assert by_id["001"]["status"] == "skipped"
    assert (by_id["003"]["status"], by_id["002"]["status"]) == (
        "validated", "validated")


# -- v0.43 A.4: a substitute for a review cure carries its `cured_when` -----

CURED = "every numeric literal token rejects a leading zero, in any base"
AMENDED = "numeric literals reject a leading zero in decimal and hex only"
CARRIED = "cure.criteria_carried"


def _cure_plan(*, two_hops: bool = False) -> list[dict]:
    """The review cure `cure-01-01` (failed) and the sweep waiting on it; with
    `two_hops`, a resolver replacement `003` of the cure that failed in turn,
    and the sweep `004` waiting on that."""
    root = _task("cure-01-01", "failed", origin="review-cure",
                 successCriteria=CURED, failureKind="validation_exhausted")
    if not two_hops:
        return [root, _task("002", title="sweep", dependsOn=["cure-01-01"])]
    return [dict(root, status="skipped"),
            _task("003", "failed", origin="resolver",
                  supersedes=["cure-01-01"], successCriteria="lex it",
                  failureKind="validation_exhausted"),
            _task("004", title="sweep", dependsOn=["003"])]


def _cure_supervisor(tmp_path: Path, *, two_hops: bool = False,
                     ruling: str | None = None, waive: bool = False,
                     ruling_on: str = "cure-01-01", **cfg):
    """A run whose approach 1 granted the cure pass for `cure-01-01`, with
    `ruling` (or a waiver) the operator recorded on `ruling_on` after the
    failure of `failed_id` (the task the resolver is asked about)."""
    import re
    from ralphd.engine import loop as loop_mod, state
    sup = _supervisor(tmp_path, tasks=_cure_plan(two_hops=two_hops), **cfg)
    state.record_cure_pass_lineage(
        sup.run.root, approach=1, pre_cure_head="abc",
        findings_by_cure_task_id={"cure-01-01": {
            "clause": "leading zero", "curedWhen": CURED}})
    sup._emit_task_changes()
    failed_id = "003" if two_hops else "cure-01-01"
    with open(sup.run.root / "events.jsonl", "a") as f:
        f.write(json.dumps({"id": 9000, "ts": "2026-01-01T10:00:00Z",
                            "type": "task", "taskId": failed_id,
                            "oldStatus": "validation-failed",
                            "newStatus": "failed"}) + "\n")
    if ruling is not None or waive:
        name = state.write_amendment(
            loop_mod.CONFIG_DIR, ruling_on, ruling or "waived by the operator",
            waive=waive, approach=1)
        path = state.amendments_dir(loop_mod.CONFIG_DIR) / name
        path.write_text(re.sub(r"^ts: .*$", "ts: 2026-01-01T10:05:00Z",
                               path.read_text(), flags=re.MULTILINE))
    return sup


def _cure_edit(sup, *, sup_id: str, new_id: str, criteria: str,
               dependent: str, skip: str | None = None) -> dict:
    ops = [_insert(tid=new_id, supersedes=(sup_id,), criteria=criteria),
           _repoint(tid=dependent, deps=(new_id,))]
    if skip:
        ops.append(_skip(skip))
    return _edit(*ops)


def _resolve_cure(sup, edit: dict, *, ids=("cure-01-01",)):
    attach_runner(sup, ScriptedRunner({"resolver": [_reply(edit)]}))
    return _dispatch(sup, "validation_exhausted", ids)


def test_a_resolver_insert_over_a_review_cure_carries_its_cured_when(tmp_path, config_dir):
    sup = _cure_supervisor(tmp_path)

    outcome = _resolve_cure(sup, _cure_edit(
        sup, sup_id="cure-01-01", new_id="003", dependent="002",
        skip="cure-01-01", criteria="the lexer rejects 0o17 and 0x01"))

    assert outcome == "edited"
    carried = _tasks(sup)["003"]["successCriteria"]
    assert carried == f"the lexer rejects 0o17 and 0x01; {CURED}"
    # the baseline the criteria-edit guard reads moved with it
    assert _tasks(sup)["003"]["criteriaOfRecord"] == carried
    import hashlib
    assert _tasks(sup)["003"]["criteriaFingerprint"] == hashlib.sha256(
        carried.encode()).hexdigest()
    [ev] = _events(sup, CARRIED)
    assert (ev["taskId"], ev["supersedes"], ev["rootId"]) == (
        "003", "cure-01-01", "cure-01-01")
    assert ev["clause"] == CURED and ev["source"] == "resolver"


def test_a_resolver_insert_that_already_has_the_clause_is_unchanged(tmp_path, config_dir):
    sup = _cure_supervisor(tmp_path)
    criteria = f"Done when: {CURED}; and the log is clean"

    _resolve_cure(sup, _cure_edit(
        sup, sup_id="cure-01-01", new_id="003", dependent="002",
        skip="cure-01-01", criteria=criteria))

    assert _tasks(sup)["003"]["successCriteria"] == criteria
    assert _events(sup, CARRIED) == []


def test_an_insert_over_an_amend_replaced_cure_carries_the_replacement(
        tmp_path, config_dir):
    sup = _cure_supervisor(tmp_path, ruling=AMENDED)

    assert _resolve_cure(sup, _cure_edit(
        sup, sup_id="cure-01-01", new_id="003", dependent="002",
        skip="cure-01-01", criteria="the lexer rejects 0o17")) == "edited"

    carried = _tasks(sup)["003"]["successCriteria"]
    assert carried == f"the lexer rejects 0o17; {AMENDED}"
    assert CURED not in carried
    [ev] = _events(sup, CARRIED)
    assert ev["clause"] == AMENDED and ev["ruling"].endswith("-cure-01-01.md")
    # the amendment-backing check saw the same edit: it recorded the identity
    [identity] = _events(sup, "dead_end.resolved")[0]["amendments"]
    assert identity["taskId"] == "cure-01-01" and identity["successor"] == "003"


def test_an_insert_two_hops_from_an_amend_replaced_cure_carries_the_replacement(
        tmp_path, config_dir):
    sup = _cure_supervisor(tmp_path, two_hops=True, ruling=AMENDED)

    assert _resolve_cure(sup, _cure_edit(
        sup, sup_id="003", new_id="005", dependent="004", skip="003",
        criteria="the lexer rejects 0o17"), ids=("003",)) == "edited"

    assert _tasks(sup)["005"]["successCriteria"] == (
        f"the lexer rejects 0o17; {AMENDED}")
    [ev] = _events(sup, CARRIED)
    assert (ev["taskId"], ev["supersedes"], ev["rootId"]) == (
        "005", "003", "cure-01-01")


def test_the_nearest_ruling_on_the_chain_wins_over_the_roots(
        tmp_path, config_dir):
    sup = _cure_supervisor(tmp_path, two_hops=True, ruling=AMENDED)
    from ralphd.engine import loop as loop_mod, state
    state.write_amendment(loop_mod.CONFIG_DIR, "003", "the hop's own ruling",
                          approach=1)

    _resolve_cure(sup, _cure_edit(
        sup, sup_id="003", new_id="005", dependent="004", skip="003",
        criteria="the lexer rejects 0o17"), ids=("003",))

    assert _tasks(sup)["005"]["successCriteria"].endswith(
        "; the hop's own ruling")


def test_an_insert_over_an_amend_waived_cure_carries_nothing(
        tmp_path, config_dir):
    sup = _cure_supervisor(tmp_path, waive=True)

    assert _resolve_cure(sup, _cure_edit(
        sup, sup_id="cure-01-01", new_id="003", dependent="002",
        skip="cure-01-01", criteria="the lexer rejects 0o17")) == "edited"

    assert _tasks(sup)["003"]["successCriteria"] == "the lexer rejects 0o17"
    assert _events(sup, CARRIED) == []


def test_a_refused_resolver_edit_emits_no_event_and_changes_no_fingerprint(
        tmp_path, config_dir):
    sup = _cure_supervisor(tmp_path)
    sup.cfg.contract_retry_max = 1
    before = sup.run.tasks_file.read_bytes()
    # ids that restart the numbering: the lint refuses the whole edit
    edit = _cure_edit(sup, sup_id="cure-01-01", new_id="001", dependent="002",
                      skip="cure-01-01", criteria="the lexer rejects 0o17")

    assert _resolve_cure(sup, edit) is None

    assert sup.run.tasks_file.read_bytes() == before
    assert {t["id"]: t["criteriaFingerprint"] for t in
            sup.run.read_tasks()["tasks"] if "criteriaFingerprint" in t} == {}
    assert _events(sup, CARRIED) == []
    assert _events(sup, "contract.violation")


def test_a_refused_attempt_then_an_accepted_one_emits_exactly_one_event(
        tmp_path, config_dir):
    sup = _cure_supervisor(tmp_path)
    refused = _cure_edit(sup, sup_id="cure-01-01", new_id="001",
                         dependent="002", skip="cure-01-01",
                         criteria="the lexer rejects 0o17")
    accepted = _cure_edit(sup, sup_id="cure-01-01", new_id="003",
                          dependent="002", skip="cure-01-01",
                          criteria="the lexer rejects 0o17")
    attach_runner(sup, ScriptedRunner({"resolver": [
        _reply(refused), _reply(accepted)]}))

    assert _dispatch(sup, "validation_exhausted", ("cure-01-01",)) == "edited"

    assert [e["taskId"] for e in _events(sup, CARRIED)] == ["003"]
    assert "001" not in _tasks(sup)


def test_a_steer_task_insert_over_a_review_cure_carries_its_cured_when(
        tmp_path, config_dir):
    from ralphd.engine import hat_tools
    sup = _cure_supervisor(tmp_path)
    broker = hat_tools.SteerToolBroker(
        sup.run, carry_cure_criteria=sup._carry_cure_criteria)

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
    from ralphd.engine import hat_tools
    sup = _cure_supervisor(tmp_path)
    broker = hat_tools.SteerToolBroker(
        sup.run, carry_cure_criteria=sup._carry_cure_criteria)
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
    from ralphd.engine import hat_tools
    sup = _cure_supervisor(tmp_path)
    broker = hat_tools.SteerToolBroker(
        sup.run, carry_cure_criteria=sup._carry_cure_criteria)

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


def test_an_unamended_carry_event_has_no_ruling_field(tmp_path, config_dir):
    """SPEC.md's event table: `ruling` is ABSENT (not null) when the clause
    is the root's own `cured_when` -- on the resolver's event and the
    steer's alike; with a ruling it names the ruling file."""
    from ralphd.engine import hat_tools
    sup = _cure_supervisor(tmp_path)
    _resolve_cure(sup, _cure_edit(
        sup, sup_id="cure-01-01", new_id="003", dependent="002",
        skip="cure-01-01", criteria="the lexer rejects 0o17"))
    broker = hat_tools.SteerToolBroker(
        sup.run, carry_cure_criteria=sup._carry_cure_criteria)
    assert broker.execute("task-insert", {"task": {
        "id": "004", "title": "t", "supersedes": ["cure-01-01"],
        "successCriteria": "the lexer rejects 0x01"}})["ok"] is True

    events = _events(sup, CARRIED)
    assert [e["source"] for e in events] == ["resolver", "steer"]
    for ev in events:
        assert "ruling" not in ev, ev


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


# -- A.4: the clause carried is the SUPERSEDED cure's own, never a reopened
# earlier pass's root --------------------------------------------------------

REOPENED = ("every numeric literal token rejects a leading zero, inside a "
            "macro body too")


def _reopened_cure_supervisor(tmp_path: Path, *, hop: bool = False,
                              ruling_on: str | None = None):
    """Pass 1 granted `cure-01-01` (CURED, now skipped); pass 2's
    confirmation review reopened it as `cure-01-02`, with a `cured_when` of
    its own (REOPENED) and `reopensCureTaskId: cure-01-01`. `cure-01-02`
    failed and the sweep `002` waits on it; with `hop`, a resolver
    replacement `003` of `cure-01-02` failed in turn and the sweep `004`
    waits on that. `ruling_on` records an operator amend ruling (AMENDED)
    on that task."""
    import re
    from ralphd.engine import loop as loop_mod, state
    root = _task("cure-01-01", "skipped", origin="review-cure",
                 successCriteria=CURED)
    reopened = _task("cure-01-02", "skipped" if hop else "failed",
                     origin="review-cure", successCriteria=REOPENED,
                     reopensCureTaskId="cure-01-01",
                     failureKind="validation_exhausted")
    if hop:
        tasks = [root, reopened,
                 _task("003", "failed", origin="resolver",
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
    sup._emit_task_changes()
    failed_id = "003" if hop else "cure-01-02"
    with open(sup.run.root / "events.jsonl", "a") as f:
        f.write(json.dumps({"id": 9000, "ts": "2026-01-01T10:00:00Z",
                            "type": "task", "taskId": failed_id,
                            "oldStatus": "validation-failed",
                            "newStatus": "failed"}) + "\n")
    if ruling_on is not None:
        name = state.write_amendment(loop_mod.CONFIG_DIR, ruling_on, AMENDED,
                                     approach=1)
        path = state.amendments_dir(loop_mod.CONFIG_DIR) / name
        path.write_text(re.sub(r"^ts: .*$", "ts: 2026-01-01T10:05:00Z",
                               path.read_text(), flags=re.MULTILINE))
    return sup


def test_a_resolver_insert_over_a_reopened_cure_carries_that_cures_own_clause(
        tmp_path, config_dir):
    sup = _reopened_cure_supervisor(tmp_path)

    assert _resolve_cure(sup, _cure_edit(
        sup, sup_id="cure-01-02", new_id="003", dependent="002",
        skip="cure-01-02", criteria="the lexer rejects 0o17"),
        ids=("cure-01-02",)) == "edited"

    carried = _tasks(sup)["003"]["successCriteria"]
    assert carried == f"the lexer rejects 0o17; {REOPENED}"
    assert CURED not in carried
    [ev] = _events(sup, CARRIED)
    assert (ev["taskId"], ev["supersedes"], ev["rootId"], ev["clause"]) == (
        "003", "cure-01-02", "cure-01-02", REOPENED)


def test_a_steer_insert_over_a_reopened_cure_carries_that_cures_own_clause(
        tmp_path, config_dir):
    from ralphd.engine import hat_tools
    sup = _reopened_cure_supervisor(tmp_path)
    broker = hat_tools.SteerToolBroker(
        sup.run, carry_cure_criteria=sup._carry_cure_criteria)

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

    assert _resolve_cure(sup, _cure_edit(
        sup, sup_id="003", new_id="005", dependent="004", skip="003",
        criteria="the lexer rejects 0o17"), ids=("003",)) == "edited"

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

    assert _resolve_cure(sup, _cure_edit(
        sup, sup_id="cure-01-02", new_id="003", dependent="002",
        skip="cure-01-02", criteria="the lexer rejects 0o17"),
        ids=("cure-01-02",)) == "edited"

    assert _tasks(sup)["003"]["successCriteria"] == (
        f"the lexer rejects 0o17; {expected}")
