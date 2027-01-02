"""Answering an `awaiting_input` park: findings (v0.36 requirement C) and the
replan (`--replan`) that a findings or a dead-end park takes (v0.46).

`ralphctl answer`, `POST /answer` and the hub panel are one path with one
writer: `LoopSupervisor.answer`. This module is its pure half -- it takes the
parked `inputQuestion` and the operator's choices and names the outcome, or
refuses with a message naming what does apply. Nothing here touches disk.

The outcomes, in order (C.3):

1. every blocking finding waived          -> `verified` on that judge's
   verdict, and on to the peer gate or finish;
2. `K >= 1` cure rounds                    -> `cure`: K rounds are added to
   the current approach's allowance and the run cures the accepted findings
   now (the answer is the round's authorisation, so it does not re-park);
3. `--replan`, or its other spelling `K = 0`  -> `next_approach`: archive and
   replan on approach + 1, keeping the workspace tree. With no approach left
   it grants one; `--approaches +N` grants N;
4. `K >= 1` with an accepted finding that is `curable: false` -> refused:
   cure rounds cannot fix it. Waive it, or replan.

`--replan` says what happens to every finding, so it is refused beside
`--waive`, `--accept` or `K >= 1`.

On a `last_cure_pass` question (v0.43 A.8) an answer that gives no number of
rounds and no `--approaches` is a `cure` of the one round the allowance has
left: `cure_rounds` is 0, so it grants none. An answer that gives a number
keeps the meanings above.
"""

from __future__ import annotations

import hashlib
import json
import shlex
from dataclasses import dataclass, field

from . import ladder

DEFAULT_CURE_ROUNDS = 1

OUTCOME_VERIFIED = "verified"
OUTCOME_CURE = "cure"
OUTCOME_NEXT_APPROACH = "next_approach"
OUTCOMES = (OUTCOME_VERIFIED, OUTCOME_CURE, OUTCOME_NEXT_APPROACH)


def _seal(entry: dict) -> str:
    body = {k: v for k, v in entry.items() if k != "seal"}
    return hashlib.sha256(
        json.dumps(body, sort_keys=True).encode()).hexdigest()


def sealed(entry: dict) -> dict:
    """The record entry of an accepted answer with the digest of all its
    parts. It shows damage; what keeps the job from forging an entry is where
    the record lies (`RunDir.answers_file`)."""
    return {**entry, "seal": _seal(entry)}


def whole(entry: object) -> bool:
    """Whether `entry` is an accepted answer exactly as it was recorded. One
    with any part missing or changed is no answer, nor is a findings answer
    (no `kind`) whose outcome this engine does not know: the park stands."""
    if not isinstance(entry, dict) or entry.get("seal") != _seal(entry):
        return False
    answer = entry.get("answer")
    return isinstance(answer, dict) and (
        "kind" in answer or answer.get("outcome") in OUTCOMES)


def finished_later(answer: dict) -> bool:
    """Whether what `answer` chose is still to be done once the park is
    released. Any other answer to a park of a special kind decides everything
    as it is accepted."""
    return answer.get("outcome") in OUTCOMES


class AnswerRefused(Exception):
    """The answer cannot be applied; `status` is the HTTP status the API
    answers with (409: wrong state or an option that cannot apply; 422: a
    malformed answer), `message` names what does apply."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.message = message
        self.status = status


@dataclass(frozen=True)
class AnswerPlan:
    outcome: str
    waived: list[dict] = field(default_factory=list)
    accepted: list[dict] = field(default_factory=list)
    cure_rounds: int = 0
    approaches_granted: int = 0
    max_approaches: int | None = None


def _id_list(value: object, what: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        raise AnswerRefused(f"`{what}` must be a list of finding ids", 422)
    out: list[str] = []
    for item in value:
        text = str(item).strip()
        if text and text not in out:
            out.append(text)
    return out


def _count(value: object, what: str, default: int | None) -> int | None:
    if value is None:
        return default
    if isinstance(value, bool):
        raise AnswerRefused(f"`{what}` must be a whole number", 422)
    try:
        number = int(str(value).strip().lstrip("+"))
    except (TypeError, ValueError):
        raise AnswerRefused(f"`{what}` must be a whole number", 422) from None
    if number < 0:
        raise AnswerRefused(f"`{what}` must not be negative", 422)
    return number


def asks_replan(replan: object, *, waive: object = None,
                accept: object = None, cure_rounds: object = None) -> bool:
    """Whether the answer is a replan: `--replan`, or `--cure-rounds 0` with
    no finding waived. `--replan` beside an option that says otherwise is
    refused."""
    if replan is not None and not isinstance(replan, bool):
        raise AnswerRefused("`replan` must be true or false", 422)
    waived = _id_list(waive, "waive")
    rounds = _count(cure_rounds, "cure rounds", None)
    if replan and (waived or _id_list(accept, "accept") or rounds):
        raise AnswerRefused(
            "--replan archives this approach and closes every open finding, "
            "so it takes no --waive, no --accept and no --cure-rounds K>=1", 422)
    return bool(replan) or (rounds == 0 and not waived)


def replan_plan(approaches: object, *, approach: int, max_approaches: int,
                waived: list[dict] | None = None,
                accepted: list[dict] | None = None) -> AnswerPlan:
    """The plan of a replan. `--approaches +N` grants N approaches; without it
    one is granted when none is left."""
    granted = _count(approaches, "approaches", 0) or int(
        approach >= max_approaches)
    return AnswerPlan(OUTCOME_NEXT_APPROACH, waived=waived or [],
                      accepted=accepted or [], approaches_granted=granted,
                      max_approaches=max(max_approaches, approach) + granted
                      if granted else None)


# how much of a clause a command's effect or a reply quotes
_CLAUSE_CHARS = 120


def named_findings(findings: list[dict]) -> str:
    """`F1 (its clause), cure-01-02 (its clause)`."""
    def clause(finding: dict) -> str:
        text = " ".join(str(finding.get("clause") or "").split())
        if len(text) > _CLAUSE_CHARS:
            text = text[:_CLAUSE_CHARS] + "..."
        return f" ({text})" if text else ""

    return ", ".join(f"{f.get('id')}{clause(f)}" for f in findings)


def closes(findings: list[dict], petitions: list[dict] | None = None) -> str:
    """What a replan closes, as the question and the reply say it."""
    by_finding = ("the open findings " + named_findings(findings)
                  if findings else "no finding, for none is open")
    if not petitions:
        return f"closes {by_finding}"

    def clause(petition: dict) -> str:
        said, task = str(petition.get("obligation") or ""), petition.get("task")
        # most obligations name their task themselves
        return said if not task or said.lower().startswith(
            f"task {task}".lower()) else f"task {task}: {said}"

    named = named_findings([{"id": p.get("id"), "clause": clause(p)}
                            for p in petitions])
    return f"closes the open petitions {named} and {by_finding}"


def replan_command(run_id: str, approach: int, findings: list[dict],
                   petitions: list[dict] | None = None) -> dict:
    """The command of a question that replans, and what it does."""
    return {
        "command": f"ralphctl answer {shlex.quote(run_id)} --replan",
        "effect": (f"archive approach {approach} and plan approach "
                   f"{approach + 1} on the same workspace tree (one more is "
                   f"granted when none is left); this "
                   f"{closes(findings, petitions)}")}


def findings_question(question: dict, run_id: str,
                      open_findings: list[dict],
                      open_petitions: list[dict] | None = None) -> dict:
    """What a findings question says beside its findings: what the engine saw
    (`saw`) and the commands that answer it (`commands`)."""
    approach = question["approach"]
    asked = question.get("findings") or []
    answer = f"ralphctl answer {shlex.quote(run_id)}"
    commands = []
    if question.get("trigger") == ladder.TRIGGER_LAST_CURE_PASS:
        commands.append({
            "command": answer,
            "effect": "cure these findings with the last cure round of this "
                      "approach"})
    elif asked and all(f.get("curable") is True for f in asked):
        commands.append({
            "command": f"{answer} --cure-rounds 1",
            "effect": "add one cure round to this approach and cure these "
                      "findings now"})
    if asked and not question.get("unruledPetitions"):
        commands.append({
            "command": f"{answer} --waive " + " ".join(
                str(f.get("id")) for f in asked),
            "effect": "waive these findings; the verdict then stands as "
                      "verified"})
    commands.append(replan_command(run_id, approach, open_findings,
                                   open_petitions))
    judge = str(question.get("judge") or "review").replace("_", " ")
    return {"saw": f"the {judge} rejected approach {approach} "
                   f"({question.get('trigger')}): "
                   + (named_findings(asked) or "it named no finding"),
            "commands": commands}


def plan_answer(
    question: dict | None, *, waive: object = None, accept: object = None,
    cure_rounds: object = None, approaches: object = None,
    replan: object = None,
    stored_waivers: list[dict] | None = None, approach: int,
    max_approaches: int,
) -> AnswerPlan:
    """Validate one answer against the parked `question` and name its
    outcome. A finding not named is accepted. `approaches` is the number of
    approaches a replan grants."""
    if not isinstance(question, dict) or question.get("kind") != "findings":
        raise AnswerRefused(
            "this run has no findings question to answer (it is not "
            "`awaiting_input` on findings)")
    findings = [f for f in question.get("findings") or []
                if isinstance(f, dict)]
    by_id = {str(f.get("id")): f for f in findings}
    waive_ids = _id_list(waive, "waive")
    accept_ids = _id_list(accept, "accept")
    for fid in waive_ids + accept_ids:
        if fid not in by_id:
            raise AnswerRefused(
                f"unknown finding id {fid!r}; the question carries "
                f"{', '.join(by_id) or 'no findings'}", 422)
    both = [fid for fid in waive_ids if fid in accept_ids]
    if both:
        raise AnswerRefused(
            f"finding {', '.join(both)} is named in both --waive and "
            "--accept", 422)
    granted = _count(approaches, "approaches", 0) or 0
    # `--approaches +N` alone means "no more cure rounds, grant N approaches
    # and replan"; K defaults to 1 only when nothing grants an approach.
    replanned = asks_replan(
        replan, waive=waive_ids, accept=accept_ids, cure_rounds=cure_rounds
    ) or bool(granted and cure_rounds is None and not waive_ids)
    # v0.43 A.8: on the last-round confirmation an answer with no number of
    # rounds starts that one round and grants none.
    no_number = (cure_rounds is None and not granted
                 and question.get("trigger") == ladder.TRIGGER_LAST_CURE_PASS)
    rounds = _count(cure_rounds, "cure rounds",
                    0 if granted or no_number else DEFAULT_CURE_ROUNDS)

    already = ladder.waived_clause_keys(stored_waivers or [])
    waived = [f for f in findings
              if str(f.get("id")) in waive_ids
              or ladder.clause_key(f.get("clause")) in already]
    waived_ids = {str(f.get("id")) for f in waived}
    accepted = [f for f in findings if str(f.get("id")) not in waived_ids]
    explicit_waived = [by_id[fid] for fid in waive_ids]

    if replanned:
        return replan_plan(
            approaches, approach=approach, max_approaches=max_approaches,
            accepted=accepted)
    if not accepted:
        return AnswerPlan(OUTCOME_VERIFIED, waived=explicit_waived)

    if granted and rounds:
        raise AnswerRefused(
            "--approaches grants approaches for `--cure-rounds 0` (the next "
            "approach); with --cure-rounds K>=1 the run cures this approach "
            "and no approach is added", 422)
    if rounds >= 1 or no_number:
        stuck = [str(f.get("id")) for f in accepted
                 if f.get("curable") is not True]
        if stuck:
            raise AnswerRefused(
                f"finding {', '.join(stuck)} is accepted but not curable "
                "(`curable: false`), so cure rounds cannot fix it: waive it "
                "(--waive), or answer --replan for the next approach")
        return AnswerPlan(OUTCOME_CURE, waived=explicit_waived,
                          accepted=accepted, cure_rounds=rounds)
    return replan_plan(
        approaches, approach=approach, max_approaches=max_approaches,
        waived=explicit_waived, accepted=accepted)
