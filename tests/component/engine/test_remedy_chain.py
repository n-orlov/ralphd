"""PRD v0.43 requirement A.6 (#351), split insertion: a REFUTED `substance`
remedy whose criteria are a MARKED list longer than `_REMEDY_MAX_CLAUSES` is
accepted and inserted, in one atomic write, as consecutive cure tasks of at
most five items each, chained by `dependsOn` in the list's order. Every node
drives the real review verdict (`LoopSupervisor._review_verdict`), and each
asserts what the requirement says, not what the code happens to do.
"""

from __future__ import annotations

import json

from ralphd.engine import petitions, state, transitions
from ralphd.engine.runner import IterationResult
from ralphd.engine.state import RunDir
from tests.conftest import supervisor_factory

_supervisor = supervisor_factory(run_id="remedy-chain", run_root="run",
                                 workspace="workspace")

OBLIGATION = "Task 201: thing 201"
PREAMBLE = "The measured diagnosis, written before the done-list."


def _items(n: int) -> list[str]:
    return [f"item {i} holds, as the {i}th check shows." for i in range(1, n + 1)]


def _marked(items: list[str], marker: str = "{n}.") -> str:
    return "\n".join(f"{marker.format(n=i)} {item}"
                     for i, item in enumerate(items, 1))


def _remedy(items: list[str], marker: str = "{n}.") -> str:
    return f"{PREAMBLE} Done when:\n{_marked(items, marker)}"


def _task(tid: str, phase: str | None = None, status: str = "pending",
          **extra) -> dict:
    task = {"id": tid, "title": f"thing {tid}",
            "successCriteria": f"thing {tid} is done", "status": status,
            "origin": "planner", "dependsOn": [], "tier": "normal"}
    if phase is not None:
        task["phase"] = phase
    task.update(extra)
    return task


def _verdict(sup, adjudications: list[dict]):
    result = IterationResult(exit_code=0)
    result.final_text = "ruling\n" + json.dumps({
        "verdict": "rejected", "reason": "petition ruling",
        "petition_adjudications": adjudications})
    return sup._review_verdict(result, mid_run=False)


def _refute(obligation: str, remedy: str) -> dict:
    return {"obligation": obligation, "adjudication": "REFUTED",
            "remedy": remedy}


def _setup(tmp_path, tasks: list[dict], phases: list[dict] | None = None):
    sup = _supervisor(tmp_path / "run", approach=1)
    doc: dict = {"version": 1, "tasks": tasks}
    if phases is not None:
        doc["phases"] = phases
    sup.run.root.mkdir(parents=True, exist_ok=True)
    sup.run.write_tasks(doc)
    return sup


def _file(sup, obligation: str) -> None:
    assert petitions.file_worker_petition(
        sup.workspace, obligation, "environmental", "measured in the sandbox",
        run=sup.run) == []


def _by_id(run: RunDir) -> dict:
    return {t["id"]: t for t in run.read_tasks()["tasks"]}


def _cures(run: RunDir) -> list[dict]:
    return [t for t in run.read_tasks()["tasks"]
            if t.get("origin") == "review-cure"]


def _plan(n_dependents: int = 1) -> list[dict]:
    return [_task("201", status="petitioned"),
            *[_task(f"30{i}", dependsOn=["201"]) for i in range(n_dependents)]]


def _chain_setup(tmp_path, n_items: int, **kw):
    sup = _setup(tmp_path, _plan(), **kw)
    _file(sup, OBLIGATION)
    _verdict(sup, [_refute(OBLIGATION, _remedy(_items(n_items)))])
    return sup


def _clauses(task: dict) -> list[str]:
    return petitions.parse_remedy_clauses(task["successCriteria"]).clauses


def test_five_six_and_eleven_items_become_one_two_and_three_chained_cures(
        tmp_path):
    for n_items, n_cures in ((5, 1), (6, 2), (11, 3)):
        sup = _chain_setup(tmp_path / str(n_items), n_items)
        cures = _cures(sup.run)
        assert len(cures) == n_cures, n_items
        by_id = _by_id(sup.run)
        assert by_id["201"]["status"] == "failed"
        # the list's order is kept across the chain, each part at most 5
        flat = [c for cure in cures for c in _clauses(cure)]
        assert flat == _items(n_items)
        assert all(len(_clauses(cure)) <= 5 for cure in cures)
        # chained in list order: the first has nothing before it, each next
        # one depends on the one before it
        assert cures[0]["dependsOn"] == []
        for previous, cure in zip(cures, cures[1:]):
            assert cure["dependsOn"] == [previous["id"]]
        # every part keeps the remedy's provenance
        assert all(c["remedyFor"] == OBLIGATION for c in cures)
        # the dependent was redirected ONCE, onto the last cure: never onto
        # the first (which would run it after part 1 alone), never both
        assert by_id["300"]["dependsOn"] == [cures[-1]["id"]]
        repoints = [e for e in _events(sup.run)
                    if e.get("type") == "task.dependency_repointed"
                    and e.get("taskId") == "300"]
        assert len(repoints) == 1
        assert repoints[0]["added"] == [cures[-1]["id"]]


def _events(run: RunDir) -> list[dict]:
    return [json.loads(x)
            for x in (run.root / "events.jsonl").read_text().splitlines()
            if x.strip()]


def test_each_item_is_its_own_criterion_with_its_internal_punctuation(
        tmp_path):
    items = ["`a; b` is rejected: the error says so. Really!",
             "version 1.5x holds (see 2) below).", "c", "d", "e",
             "the f.g path; and h, i? yes."]
    sup = _setup(tmp_path, _plan())
    _file(sup, OBLIGATION)
    _verdict(sup, [_refute(OBLIGATION, _remedy(items, marker="{n})"))])
    cures = _cures(sup.run)
    assert len(cures) == 2
    # the stored criteria hold each item verbatim on its own line, so the
    # criteria repair has nothing to re-split
    assert _clauses(cures[0]) + _clauses(cures[1]) == items
    assert cures[0]["successCriteria"].splitlines() == [
        f"{i}) {item}" for i, item in enumerate(items[:5], 1)]
    assert cures[1]["successCriteria"] == f"6) {items[5]}"


def test_every_marker_kind_may_run_past_the_bound(tmp_path):
    for k, marker in enumerate(("{n}.", "{n})", "-", "*")):
        sup = _setup(tmp_path / str(k), _plan())
        _file(sup, OBLIGATION)
        _verdict(sup, [_refute(OBLIGATION, _remedy(_items(7), marker))])
        assert len(_cures(sup.run)) == 2, marker


def test_over_long_prose_is_still_refused(tmp_path):
    prose = " ".join(f"Item {i} holds." for i in range(1, 8))
    remedy = f"{PREAMBLE} Done when: {prose}"
    errors = transitions.review_remedy_errors({
        "petition_adjudications": [_refute(OBLIGATION, remedy)]})
    assert errors and "5" in errors[0]
    # a marked list of the same length is not an error
    assert transitions.review_remedy_errors({
        "petition_adjudications": [
            _refute(OBLIGATION, _remedy(_items(7)))]}) == []
    # and the insertion gate, asked directly, declines the prose
    sup = _setup(tmp_path, _plan())
    _file(sup, OBLIGATION)
    assert sup._insert_refuted_remedy_tasks(
        [_refute(OBLIGATION, remedy)]) == []
    assert _cures(sup.run) == []


def test_a_replay_after_resume_inserts_nothing_twice(tmp_path):
    sup = _chain_setup(tmp_path, 11)
    before = [t["id"] for t in _cures(sup.run)]
    assert len(before) == 3
    adjudication = [_refute(OBLIGATION, _remedy(_items(11)))]
    # the same verdict again on this process, and on a fresh supervisor over
    # the same run directory (the in-memory seen-set is gone after a resume)
    _verdict(sup, adjudication)
    fresh = _supervisor(tmp_path / "run", approach=1)
    assert fresh._insert_refuted_remedy_tasks(adjudication) == []
    assert [t["id"] for t in _cures(sup.run)] == before
    assert len(_events(sup.run)) == len(_events(fresh.run))


def test_a_failed_intermediate_cure_leaves_the_later_ones_blocked(tmp_path):
    sup = _chain_setup(tmp_path, 11)
    first, second, third = _cures(sup.run)
    doc = sup.run.read_tasks()
    for t in doc["tasks"]:
        if t["id"] == first["id"]:
            t["status"] = "failed"
    sup.run.write_tasks(doc)
    blocked = state.task_blocked_by(sup.run.read_tasks()["tasks"])
    assert blocked[second["id"]] == [first["id"]]
    assert third["id"] in blocked
    assert "300" in blocked  # the dependent waits on the last cure: doomed too


def test_two_remedies_from_different_phases_keep_their_own_lineage_phase(
        tmp_path):
    phases = [{"id": p, "title": p, "reviewFocus": "", "gate": "closed",
               "rounds": 0, "startHead": None, "records": []}
              for p in ("one", "two")]
    other = "Task 101: thing 101"
    sup = _setup(
        tmp_path,
        [_task("101", "one", "petitioned"), _task("201", "two", "petitioned"),
         _task("301", "two", dependsOn=["201"])], phases=phases)
    _file(sup, OBLIGATION)
    _file(sup, other)
    _verdict(sup, [_refute(other, _remedy(_items(6))),
                   _refute(OBLIGATION, _remedy(_items(5)))])
    passes = state.read_cure_lineage(sup.run.root)["passes"]
    # One insert_cure_tasks call, one lineage entry per donor phase (SPEC).
    assert [p["planPhase"] for p in passes] == ["one", "two"]
    by_phase = {}
    for entry in passes:
        assert entry["kind"] == "remedy"
        by_phase[entry["planPhase"]] = set(entry["findings"])
    assert set(by_phase) == {"one", "two"}
    cures = _cures(sup.run)
    one = {c["id"] for c in cures if c["phase"] == "one"}
    two = {c["id"] for c in cures if c["phase"] == "two"}
    assert len(one) == 2 and len(two) == 1
    assert by_phase == {"one": one, "two": two}


def test_an_eleven_item_chain_reopens_the_sweep_once_and_every_cure_carries_the_edge(
        tmp_path):
    tasks = _plan() + [_task("900", status="validated", sweep=True,
                             dependsOn=["300"])]
    sup = _setup(tmp_path, tasks)
    _file(sup, OBLIGATION)
    _verdict(sup, [_refute(OBLIGATION, _remedy(_items(11)))])
    cures = _cures(sup.run)
    assert len(cures) == 3
    sweep = _by_id(sup.run)["900"]
    assert sweep["status"] == "pending"
    for cure in cures:
        assert cure["id"] in sweep["dependsOn"]
    reopened = [e for e in _events(sup.run)
                if e.get("type") == "cure.sweep_reopened"]
    assert len(reopened) == 1
    assert reopened[0]["cureTaskIds"] == [c["id"] for c in cures]


def test_each_donor_s_dependents_reach_the_last_cure_of_its_own_chain(
        tmp_path):
    # Two petitions refuted in one verdict, on different phases, the first
    # remedy's preamble naming the OTHER donor: each donor's dependents must
    # still reach the last cure of that donor's own chain, never the chain
    # whose prose happened to mention it.
    phases = [{"id": p, "title": p, "reviewFocus": "", "gate": "closed",
               "rounds": 0, "startHead": None, "records": []}
              for p in ("one", "two")]
    other = "Task 101: thing 101"
    sup = _setup(
        tmp_path,
        [_task("101", "one", "petitioned"),
         _task("102", "one", dependsOn=["101"]),
         _task("201", "two", "petitioned"),
         _task("202", "two", dependsOn=["201"])], phases=phases)
    _file(sup, other)
    _file(sup, OBLIGATION)
    naming = (f"Unlike task 201, this one is reachable. Done when:\n"
              f"{_marked(_items(6))}")
    _verdict(sup, [_refute(other, naming),
                   _refute(OBLIGATION, _remedy(_items(6)))])
    cures = _cures(sup.run)
    one = [c for c in cures if c["remedyFor"] == other]
    two = [c for c in cures if c["remedyFor"] == OBLIGATION]
    assert len(one) == 2 and len(two) == 2
    assert {c["phase"] for c in one} == {"one"}
    assert {c["phase"] for c in two} == {"two"}
    by_id = _by_id(sup.run)
    assert by_id["102"]["dependsOn"] == [one[-1]["id"]]
    assert by_id["202"]["dependsOn"] == [two[-1]["id"]]
    repointed = {e["taskId"]: e["added"] for e in _events(sup.run)
                 if e.get("type") == "task.dependency_repointed"}
    assert repointed == {"102": [one[-1]["id"]], "202": [two[-1]["id"]]}


def test_chain_keys_on_a_reviewer_finding_chain_nothing(tmp_path):
    # `chain_part`/`chain_parts` are engine-owned remedy metadata. A
    # reviewer's findings sidecar carrying them is an ordinary cure pass:
    # its cures are not chained or titled as parts, and a failed task the
    # first finding names hands its dependents to that finding's cure.
    from ralphd.engine import findings

    sup = _setup(tmp_path, [_task("811", status="failed"),
                            _task("812", dependsOn=["811"])])
    items = [
        {"severity": "blocking", "curable": True, "clause": "first defect",
         "evidence": "task 811 left it broken", "cured_when": "it works",
         "chain_part": 1, "chain_parts": 2},
        {"severity": "blocking", "curable": True, "clause": "second defect",
         "evidence": "unrelated", "cured_when": "it also works",
         "chain_part": 2, "chain_parts": 2},
    ]
    findings.write_findings_json(sup.run.findings_json_file, items)
    inserted = sup._take_cure_pass(1)
    assert len(inserted) == 2
    by_id = _by_id(sup.run)
    first, second = (by_id[i] for i in inserted)
    assert "(part" not in first["title"] and "(part" not in second["title"]
    assert first["id"] not in (second.get("dependsOn") or [])
    assert by_id["812"]["dependsOn"] == [first["id"]]
