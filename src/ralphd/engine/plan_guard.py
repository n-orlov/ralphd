"""What a change of the plan must not lose (v0.46 R2.5).

Three things in `tasks.json` belong to the supervisor or to a judge, and no
writer of the plan may drop or change them on the way:

- the task of an open petition: it stays, with its id, criteria and status,
  until a ruling (`ralphctl amend`) or `ralphctl answer --replan` closes it;
- criteria that an applied ruling set, until another ruling replaces them, and
  a task that a ruling waived;
- the open cure of a blocking finding, until the finding is cured. A task whose
  `supersedes` names it, and a split of it, may take its place; then each
  unfinished part of the split is held in the same way.

Each of them also stays behind the gate of its plan phase, and that gate keeps
what it holds back.

`PlanGuard` reads them from the plan as it is. The steer tools and the forced
split ask it for the `losses` of the plan that they would write, a cure pass
asks it about each task that it would reopen, and planning is told what to keep
(`prompt`), is sent back for what its proposal leaves out or changes
(`proposal_findings`), and gets the kept tasks into the new plan as they were
(`carry_into`). A ruling's own write is not among these writers.
"""

from __future__ import annotations

import copy
import json
import shlex

from . import petitions, plan_ingestion, pre_review_gate, state

# A cure pass left a task as it is: `taskId`, `message`, `source`.
CHANGE_REFUSED_EVENT = "plan.change_refused"

# how much of a petition's obligation or a finding's clause a refusal quotes
_QUOTED_CHARS = 120

# What ends a cure, in both variants: a vigilant run has `completed` only from
# an older plan.
_DONE = ("completed", "validated")


def _rows(doc: dict) -> dict[str, dict]:
    return {str(t["id"]): t for t in doc.get("tasks") or []
            if isinstance(t, dict) and t.get("id") not in (None, "")}


def _words(text: object) -> str:
    return " ".join(str(text or "").split())


def _quote(text: object) -> str:
    text = _words(text)
    return text[:_QUOTED_CHARS] + "..." if len(text) > _QUOTED_CHARS else text


def _clause_keys(criteria: object) -> dict[str, str]:
    return {plan_ingestion.same_clause_key(c): c
            for c in plan_ingestion.clauses_of(str(criteria or ""))}


class PlanGuard:
    def __init__(self, run: state.RunDir, before: dict | None = None):
        self._before = copy.deepcopy(run.read_tasks() if before is None
                                     else before)
        self._tasks = _rows(self._before)
        self._approach = run.current_approach()
        self._run = shlex.quote(str(run.read_status().get("runId")
                                    or run.root.name))
        self._passes = state.read_cure_lineage(run.root)["passes"]
        self._petitions: dict[str, list[dict]] = {}
        for p in self._before.get(petitions.PETITIONS_KEY) or []:
            if (p["state"] == petitions.PETITION_OPEN
                    and p["approach"] in (None, self._approach)
                    and p["task"] in self._tasks):
                self._petitions.setdefault(p["task"], []).append(p)
        # task id -> (the newest ruling on its criteria, the text it set)
        self._ruled: dict[str, tuple[str, str]] = {}
        for r in self._before.get(state.RULINGS_KEY) or []:
            row = self._tasks.get(r["task"])
            if (row is None or r["mode"] == state.AMENDMENT_MODE_STATUS
                    or r["approach"] not in (None, self._approach)):
                continue
            earlier = self._ruled.get(r["task"], ("", None))[1]
            self._ruled[r["task"]] = (r["file"], r.get("newCriteria")
                                      or earlier or row.get("successCriteria"))
        self._ruled = {tid: ruled for tid, ruled in self._ruled.items()
                       if self._ruling_stands(self._tasks, tid)}

    # -- what stands -----------------------------------------------------------
    def status_held(self, task_id: str) -> bool:
        """Whether only a ruling moves this task."""
        return (task_id in self._petitions
                or self._waived_by(self._tasks.get(task_id)) is not None)

    def criteria_held(self, task_id: str) -> bool:
        return task_id in self._petitions or task_id in self._ruled

    @staticmethod
    def _waived_by(row: dict | None) -> str | None:
        if row is None or row.get("status") not in (
                "skipped", *state.TASK_DEPENDENCY_SATISFIED_STATUSES):
            return None
        return row.get(state.WAIVED_BY_FIELD)

    def _missing_clauses(self, rows: dict[str, dict], task_id: str
                         ) -> list[str]:
        """The clauses of the ruled criteria that no part of the split of
        `task_id` holds word for word."""
        held: set[str] = set()
        parents = [task_id]
        while parents:
            parent = parents.pop()
            for tid, row in rows.items():
                if row.get("splitFrom") != parent or tid == parent:
                    continue
                if row.get("status") == state.TASK_STATUS_SUPERSEDED:
                    parents.append(tid)
                elif row.get("status") != "skipped":
                    held |= set(_clause_keys(row.get("successCriteria")))
        return [clause for key, clause in
                _clause_keys(self._ruled[task_id][1]).items()
                if key not in held]

    def _ruling_stands(self, rows: dict[str, dict], task_id: str) -> bool:
        row, old = rows.get(task_id), self._tasks[task_id]
        if row is None:
            return False
        waived = self._waived_by(old)
        if waived is not None:
            return self._waived_by(row) == waived
        if row.get("status") == state.TASK_STATUS_SUPERSEDED:
            return not self._missing_clauses(rows, task_id)
        text = self._ruled[task_id][1]
        return (row.get("status") != "skipped"
                and row.get("successCriteria") == text
                and row.get("criteriaOfRecord", text) == text)

    def _open_cures(self) -> dict[str, str]:
        return {f["id"]: f["clause"] for f in pre_review_gate.open_findings(
            list(self._tasks.values()), self._passes, approach=self._approach,
            vigilant=False)}

    @staticmethod
    def _unfinished(rows: dict[str, dict], cure_id: str) -> list[str]:
        """The tasks of `rows` that carry what is left of a cure: itself, its
        replacement, or each part of its split that is not done."""
        return [str(t["id"]) for t in pre_review_gate.surviving_tasks(
            list(rows.values()), {"cureTaskIds": [cure_id]})
            if t.get("status") not in _DONE]

    def _lost_carriers(self, rows: dict[str, dict], cure_id: str) -> list[str]:
        """The tasks of the open cure `cure_id` whose work would be lost in
        `rows`: no unfinished task of the cure does it there. Work goes on in
        the task itself, in one that replaces it or is split from it, or in the
        tasks that it replaced, when every one of them stands again. A sibling
        part is none of these: it has work of its own. Nor may a task
        forget what it replaced or is a part of: dropping it would then look
        harmless."""
        standing = set(self._unfinished(rows, cure_id))

        def lineage(of: dict[str, dict], tid: str) -> set[str]:
            return {str(t["id"]) for t in pre_review_gate.pass_lineage(
                list(of.values()), {"cureTaskIds": [tid]})}

        def names(row: dict | None) -> set[str]:
            named = (row or {}).get("supersedes")
            return {str(r) for r in named} if isinstance(named, list) else set()

        members = lineage(self._tasks, cure_id)

        def replaced_by(tid: str) -> set[str]:
            return {r for r in names(self._tasks.get(tid))
                    if r in members or r not in self._tasks}

        def stands_again(tid: str, seen: frozenset = frozenset()) -> bool:
            # the cure itself and a part of a split have work of their own,
            # whatever else they took over
            own = tid == cure_id or self._tasks.get(tid, {}).get("splitFrom")
            if tid in standing or tid in seen or own:
                return tid in standing
            replaced = replaced_by(tid)
            return bool(replaced) and all(
                stands_again(r, seen | {tid}) for r in replaced)

        def goes_on(tid: str) -> bool:
            # not through what it came from: a parent leads to the siblings
            before = {m for m in members - {tid}
                      if tid in lineage(self._tasks, m)}
            return bool(standing & lineage(
                {i: row for i, row in rows.items() if i not in before}, tid))

        lost = [tid for tid in self._unfinished(self._tasks, cure_id)
                if not goes_on(tid) and not stands_again(tid)]
        linked = lineage(rows, cure_id)
        return lost + [
            tid for tid in self._tasks
            if tid in members and tid in rows and tid not in lost
            and (rows[tid].get("splitFrom") != self._tasks[tid].get("splitFrom")
                 or not all(map(stands_again,
                                replaced_by(tid) - names(rows[tid])))
                 or not (tid in linked or stands_again(tid)))]

    def _escapes(self, rows: dict[str, dict]) -> list[str]:
        """Why work that is held may not get past its phase gate in `rows`:
        a held task in another phase, or an open cure handed on to a task of a
        later phase while the gate of its own has not passed."""
        ids, found = state.plan_phase_ids(self._before), []
        carriers = {tid for cid in self._open_cures()
                    for tid in self._unfinished(self._tasks, cid)}
        for held in self._kept()[0]:
            tid, phase = str(held["id"]), held.get("phase")
            if phase not in ids:
                continue
            if tid in rows and rows[tid].get("phase") != phase:
                found.append(f"{self._reason(tid)}. It stays in its phase "
                             f"{phase!r} too")
            gate = (state.phase_entry(self._before, phase) or {}).get("gate")
            if tid not in carriers or gate == state.PHASE_GATE_PASSED:
                continue
            later = ids[ids.index(phase) + 1:]
            found += [
                f"{self._reason(tid)}. Task {new} cannot take its place from "
                f"the later phase {row['phase']!r}: the gate of phase "
                f"{phase!r} waits for this work"
                for new, row in rows.items()
                if new != tid and row.get("phase") in later
                and isinstance(row.get("supersedes"), list)
                and tid in map(str, row["supersedes"])]
        return found

    # -- what a refusal says ---------------------------------------------------
    def _amend(self, task_id: str, words: str) -> str:
        named = "".join(f" --petition {p['id']}"
                        for p in self._petitions.get(task_id, [])[:1])
        return (f"`ralphctl amend {self._run} {shlex.quote(task_id)} {words}"
                f"{named}`")

    def why(self, task_id: str) -> str:
        """Why a task of an open petition or of a ruling stays as it is, and
        the command that changes it."""
        new = self._amend(task_id, '"<new criteria>"')
        if task_id in self._petitions:
            p = self._petitions[task_id][0]
            return (f"task {task_id} has the open petition {p['id']} "
                    f"({_quote(p['obligation'])}): it stays in the plan, with "
                    "its id, its criteria and its status, until the supervisor "
                    f"rules on it with {new} (or with --clause, "
                    "--waive \"<reason>\" or --reopen \"<reason>\" in place of "
                    "the new criteria)")
        file = self._ruled[task_id][0]
        if self._waived_by(self._tasks[task_id]) is not None:
            return (f"task {task_id} is waived by the ruling {file}: it stays "
                    "in the plan, settled, until another ruling changes that: "
                    + (self._amend(task_id, '--reopen "<reason>"')
                       if self._tasks[task_id]["status"] == "skipped" else new))
        return (f"the criteria of task {task_id} were set by the ruling "
                f"{file}: the task stays in the plan with them until another "
                f"ruling replaces them: {new}")

    def _why_cure(self, cure_id: str, clause: object, by: str) -> str:
        """Why the task `by`, which carries the open cure, stays."""
        what = (f"task {cure_id} is the open cure" if by == cure_id else
                f"task {by} carries on the open cure {cure_id}")
        return (f"{what} of a blocking finding ({_quote(clause)}): it stays in "
                "the plan until its work is done, with the links that lead to "
                f"it from {cure_id}. A task whose `supersedes` names {by}, or "
                f"a split of it, can take its place, or the supervisor waives "
                "it with "
                + self._amend(by, '--waive "<reason>"'))

    # -- an edit, a split ------------------------------------------------------
    def losses(self, after: dict) -> list[str]:
        """Why the plan `after` may not replace this one; empty when it loses
        nothing."""
        rows, found = _rows(after), []
        for tid in self._petitions:
            old, new = self._tasks[tid], rows.get(tid)
            if new is None or any(old.get(f) != new.get(f) for f in (
                    "successCriteria", "criteriaOfRecord", "status")):
                found.append(self.why(tid))
        for tid in self._ruled:
            if tid in self._petitions or self._ruling_stands(rows, tid):
                continue
            why = self.why(tid)
            if (rows.get(tid, {}).get("status")
                    == state.TASK_STATUS_SUPERSEDED):
                why += (". A split keeps each clause of them word for word in "
                        "one of its parts; no part holds "
                        + "; ".join(repr(c) for c in
                                    self._missing_clauses(rows, tid)))
            found.append(why)
        return found + [
            self._why_cure(cid, clause, tid)
            for cid, clause in self._open_cures().items()
            for tid in self._lost_carriers(rows, cid)] + self._escapes(rows)

    # -- a new plan for the same approach --------------------------------------
    def _kept(self) -> tuple[list[dict], list[dict]]:
        """The tasks that a new plan lists again, and the finished links of
        their lineage (a split's parent, a cure that was replaced), which the
        engine keeps itself. Both in plan order."""
        rows = list(self._tasks.values())
        listed, links = set(self._petitions), set()
        for tid in self._ruled:
            family = [tid]
            for parent in family:       # grows while it is walked
                if (self._tasks[parent].get("status")
                        != state.TASK_STATUS_SUPERSEDED):
                    listed.add(parent)
                    continue
                links.add(parent)
                family += [str(t["id"]) for t in rows
                           if t.get("splitFrom") == parent
                           and str(t["id"]) not in family]
        for cid in self._open_cures():
            entry = {"cureTaskIds": [cid]}
            listed |= {str(t["id"]) for t in
                       pre_review_gate.surviving_tasks(rows, entry)}
            links |= {str(t["id"]) for t in
                      pre_review_gate.pass_lineage(rows, entry)}
        return ([t for t in rows if str(t["id"]) in listed],
                [t for t in rows if str(t["id"]) in links - listed])

    def _reason(self, task_id: str) -> str:
        if task_id in self._petitions or task_id in self._ruled:
            return self.why(task_id)
        for cid, clause in self._open_cures().items():
            if task_id in {str(t["id"]) for t in pre_review_gate.pass_lineage(
                    list(self._tasks.values()), {"cureTaskIds": [cid]})}:
                carriers = self._unfinished(self._tasks, cid)
                return self._why_cure(cid, clause, task_id if task_id in
                                      carriers else carriers[0])
        return (f"task {task_id} is a part of a split that holds criteria set "
                "by a ruling")

    def prompt(self) -> str:
        """What planning is told about the tasks that its plan must keep."""
        listed, _links = self._kept()
        if not listed:
            return ""
        shown = [{k: t[k] for k in (
            "id", "title", "successCriteria", "phase", "status") if k in t}
            for t in listed]
        phased = any("phase" in t for t in listed)
        return (
            "\n## Tasks that your plan must keep\n\n"
            "You plan this approach again, and these tasks are not yours to "
            "change. List each of them in your proposal with the same `id` "
            "and the same `successCriteria`"
            + (" in the same `phase`" if phased else "")
            + ", and without a `status`: the engine keeps that, with "
            "everything else it recorded about them. Their `dependsOn` is "
            "yours to set. A proposal that leaves one out or changes it is "
            "sent back.\n\n"
            + ("Such a phase keeps its id, its gate and its place. Every phase "
               "but the last has a gate now, so put no phase ahead of it that "
               "is not ahead of it now, and do not make it the last one. The "
               "phases now, in order: "
               + ", ".join(state.plan_phase_ids(self._before)) + ".\n\n"
               if phased else "")
            + "```json\n"
            + json.dumps(shown, indent=2, ensure_ascii=False) + "\n```\n\n"
            + "".join(f"- {self._reason(str(t['id']))}\n" for t in listed))

    def review_note(self) -> str:
        """What the peer plan review is told about them."""
        listed, _links = self._kept()
        if not listed:
            return ""
        return (
            "\n## Tasks that this plan had to keep\n\nThe supervisor's "
            "rulings, open petitions and open cures fix the id, the criteria, "
            "the phase (with its gate and its place) and the status of these "
            "tasks: " + ", ".join(str(t["id"]) for t in listed)
            + ". Planning cannot change them, so do not object to them.\n")

    def lintable(self, payload: object) -> object:
        """`payload` with the criteria of the kept tasks left out of the
        criteria lint: planning did not write them and may not mend them."""
        if not isinstance(payload, dict) or not isinstance(
                payload.get("tasks"), list):
            return payload
        kept = {str(t["id"]) for part in self._kept() for t in part}
        return {**payload, "tasks": [
            {**{k: v for k, v in t.items() if k != "estimatedIterations"},
             "successCriteria": f"Task {t['id']} holds as it was ruled."}
            if isinstance(t, dict) and isinstance(t.get("id"), str)
            and t["id"] in kept and _words(t.get("successCriteria")) else t
            for t in payload["tasks"]]}

    def proposal_findings(self, payload: object) -> list[str]:
        """Why a proposal for this approach is sent back: one finding for each
        kept task that it drops, renames or changes."""
        if not isinstance(payload, dict) or not isinstance(
                payload.get("tasks"), list):
            return []
        listed, links = self._kept()
        proposed = _rows(payload)
        found = []
        for row in [*listed, *(t for t in links if str(t["id"]) in proposed)]:
            tid = str(row["id"])
            new = proposed.get(tid)
            if new is None:
                wrong = "is not in the proposal under its id"
            elif _words(new.get("successCriteria")) != _words(
                    row.get("successCriteria")):
                wrong = "has other successCriteria in the proposal"
            elif row.get("phase") not in (None, new.get("phase")):
                wrong = f"is not in its phase {row['phase']!r} in the proposal"
            elif new.get("status", row.get("status")) != row.get("status"):
                wrong = "has another status in the proposal"
            else:
                continue
            found.append(f"task {tid!r} {wrong} -- {self._reason(tid)}")
        return found + self._gates_lost(listed, state.plan_phase_ids(payload))

    def _gates_lost(self, listed: list[dict], new: list[str]) -> list[str]:
        """The phases of kept tasks whose gate would hold back less in the
        order `new` than it does now. Each phase but the last has a gate, and
        it holds back what follows it: so no other phase moves ahead of it,
        under an id of its own either, and it does not become the last."""
        old, found = state.plan_phase_ids(self._before), []
        for at, pid in enumerate(old[:-1]):
            kept = [str(t["id"]) for t in listed if t.get("phase") == pid]
            if not kept or pid not in new:
                continue        # a phase that is gone: see its tasks
            ahead = [p for p in new[:new.index(pid)] if p not in old[:at]]
            wrong = [f"comes after {', '.join(map(repr, ahead))}"
                     ] if ahead else []
            if pid == new[-1]:
                wrong.append("is the last phase, which has no gate")
            if wrong:
                found.append(
                    f"phase {pid!r} {' and '.join(wrong)} in the proposal. Its "
                    "gate stays in front of all work but that of "
                    + (f"the earlier phases {', '.join(map(repr, old[:at]))}"
                       if at else "its own phase")
                    + f", because it holds task {kept[0]!r} -- "
                    + self._reason(kept[0]))
        return found

    def carry_into(self, doc: dict) -> bool:
        """Put the kept tasks into `doc`, the new plan of this approach, as
        they were; only what they depend on is the new plan's. Their phases
        keep their gate, rounds, records, start and review focus (the new
        plan can add to it). A passed gate is closed again when the new plan
        puts other work behind it. False when there was nothing to keep."""
        listed, links = self._kept()
        kept = {str(t["id"]): copy.deepcopy(t) for t in listed + links}
        if not kept:
            return False
        rows = doc["tasks"]
        phases = state.plan_phase_ids(doc)
        for i, new in enumerate(rows):
            old = kept.get(str(new["id"]))
            if old is None:
                continue
            for field in ("dependsOn", plan_ingestion.ORDERING_ONLY_FIELD):
                old.pop(field, None)
                if field in new:
                    old[field] = new[field]
            if "phase" in new:
                old.setdefault("phase", new["phase"])
            rows[i] = old
        present = set(_rows(doc))
        missing = [row for tid, row in kept.items() if tid not in present]
        present |= {str(row["id"]) for row in missing}
        for row in missing:
            row["dependsOn"] = [d for d in row.get("dependsOn") or []
                                if str(d) in present]
            row.pop(plan_ingestion.ORDERING_ONLY_FIELD, None)
            if phases and row.get("phase") not in phases:
                row["phase"] = phases[-1]
            rows.append(row)
        old_phases = {p["id"]: p for p in self._before.get("phases") or []
                      if isinstance(p, dict) and p.get("id")}
        held_phases = {row.get("phase") for row in kept.values()}
        for i, new in enumerate(doc.get("phases") or []):
            old = old_phases.get(new["id"])
            if old is None or new["id"] not in held_phases:
                continue
            others = any(t.get("phase") == new["id"]
                         and str(t["id"]) not in kept for t in rows)
            focus = str(old.get("reviewFocus") or "")
            if new["reviewFocus"] not in focus:
                focus = f"{focus}\n{new['reviewFocus']}".strip()
            doc["phases"][i] = {
                **copy.deepcopy(old), "title": new["title"],
                "reviewFocus": focus,
                "gate": (state.PHASE_GATE_PASSED
                         if old.get("gate") == state.PHASE_GATE_PASSED
                         and not others else state.PHASE_GATE_CLOSED)}
        return True
