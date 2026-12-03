"""The PRD brief (v0.40.2): a machine-written orientation summary of the run's
PRD, put into the worker, task-verify and steer prompts.

A worker sees one task's title and success criteria; the PRD is named only by
its path. The brief gives those hats the big picture (goal, scope, a map of
the requirements by their own ids, the cross-cutting rules) so a task is done
the way its requirement means it, and points them at the full PRD whenever
the slice is not enough.

The brief is written once per PRD *content*: the cache key is the SHA-256 of
the file `state.prd_path` names (the composite PRD after a replan, so a new
approach gets a fresh brief). It is written by one side call on the `brief`
hat (`LoopSupervisor._ask_brief`, through `_run_side_call`: spend caps
enforced, usage accounted, no iteration slot). Generation is fail-open: an
exception, an empty answer or an implausibly short one records a failure for
that hash and the prompts simply go without the section. A spend-cap refusal
is not a generation failure and propagates (the caller names the exception
types to let through).

This module holds no engine state: `ensure_brief` takes the ask callable and
the event sink, and `render_section` is a pure function of the hat and the
brief text.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Awaitable, Callable
from pathlib import Path

from .state import atomic_write, atomic_write_json, utcnow

log = logging.getLogger("ralphd.prd_brief")

BRIEF_FILE = "prd-brief.md"
META_FILE = "prd-brief.json"
# The builtin prompt template's name (`src/ralphd/prompts/prd_brief.md`),
# resolved through `LoopSupervisor.prompt_text` so a mount replaces it.
PROMPT_NAME = "prd_brief"
# An answer shorter than this is not a brief (a refusal, a stray sentence, a
# reply cut off): the run goes without one rather than with a stub of one.
MIN_WORDS = 100
# The phases whose prompt carries the section. Planning, review, plan_review,
# verdict_gate and reflect read the full PRD themselves; the router's
# questions are not built through `build_prompt`.
BRIEF_PHASES = frozenset({"worker", "verify", "steer"})

STATUS_OK = "ok"
STATUS_FAILED = "failed"

SECTION_HEADING = "## The big picture: PRD brief"
BRIEF_SUBHEADING = "### PRD brief"

WORKER_INSTRUCTIONS = """\
Your assigned task is one slice of a larger PRD. The brief below is a machine-written
summary of that PRD, here so you can see where your task sits. It is for orientation;
it is not the contract.

- Before you touch anything, find your task's requirement(s) in the requirement map
  below and read the cross-cutting rules.
- **Open the full PRD file** (path under `## Job context`) and read the relevant
  section whenever: your `successCriteria` is ambiguous or looks narrower than the
  requirement it serves; you are changing a surface that other requirements also touch;
  this is a retry (`validationAttempts > 0`); or a fix for this task could break
  something elsewhere. Grep it by the requirement ids the map shows. The file may also
  carry a "Previous attempt history" section. On a retry, read what earlier approaches
  got wrong there.
- Do the task the way its requirement means it, not just its literal criterion. A
  change that passes the criterion but breaks a cross-cutting rule or another
  requirement gets rejected later and costs far more than reading the PRD now.
- Where this brief and the full PRD disagree, the full PRD wins. Operator steering
  still outranks both. The one-task rule is unchanged: the big picture tells you HOW to
  do this task; it does not license doing other tasks.
"""

VERIFY_INSTRUCTIONS = """\
The task you are checking is one slice of a larger PRD. The brief below is a
machine-written summary of that PRD, so you can judge the task's criteria in the
light of the requirement they serve. It is for orientation; it is not the contract.

- Find the task's requirement(s) in the requirement map and read the cross-cutting rules.
- **Open the full PRD file** (path under `## Job context`) and read the relevant
  section when a criterion is ambiguous, or when the change touches a surface that
  other requirements also depend on. Grep it by the requirement ids the map shows.
- Read each criterion as its requirement means it. A change that meets the literal
  wording while plainly defeating the requirement it serves, or that breaks a
  cross-cutting rule or already-working behaviour of another requirement, is not a
  pass. Say so concretely in your notes: name the PRD clause, so the next attempt can
  fix the cause instead of the symptom.
- Stay in scope. Do not fail this task for work that belongs to other tasks and is
  simply not done yet.
- Where this brief and the full PRD disagree, the full PRD wins.
"""

STEER_INSTRUCTIONS = """\
The operator's steering applies to a plan derived from a larger PRD. The brief below is
a machine-written summary of that PRD, so you can see where the steering lands in the
whole. It is for orientation; it is not the contract.

- Use the requirement map to place each steering message: which requirement(s) and
  which tasks it touches, and which cross-cutting rules constrain the change.
- **Open the full PRD file** (path under `## Job context`) and read the relevant
  section before you turn steering into task inserts, updates or deletions, so the
  tasks you write serve the requirement as the PRD states it. Grep it by the
  requirement ids the map shows.
- Operator steering outranks the PRD and this brief. Where this brief and the full
  PRD disagree, the full PRD wins.
"""

INSTRUCTIONS = {
    "worker": WORKER_INSTRUCTIONS,
    "verify": VERIFY_INSTRUCTIONS,
    "steer": STEER_INSTRUCTIONS,
}


def file_sha256(path: Path) -> str | None:
    """The SHA-256 of `path`'s bytes, or None when it cannot be read."""
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def read_meta(run_root: Path) -> dict:
    """`prd-brief.json`, or `{}` when absent or unreadable."""
    try:
        meta = json.loads((Path(run_root) / META_FILE).read_text())
    except (OSError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def cached_brief(run_root: Path, sha: str) -> str | None:
    """The stored brief when it was generated from the PRD whose hash is
    `sha`, else None (no brief yet, a failed one, or a stale one)."""
    meta = read_meta(run_root)
    if meta.get("sha256") != sha or meta.get("status") != STATUS_OK:
        return None
    try:
        text = (Path(run_root) / BRIEF_FILE).read_text()
    except OSError:
        return None
    return text.strip() or None


def build_request(template: str, prd_text: str) -> str:
    """The summariser prompt: the template, then the PRD."""
    return template.rstrip("\n") + "\n" + prd_text


def word_count(text: str) -> int:
    return len(text.split())


def clean_answer(text: str | None) -> str:
    """The answer with surrounding whitespace and one enclosing Markdown code
    fence removed (a model sometimes fences a Markdown reply)."""
    text = (text or "").strip()
    m = re.fullmatch(r"```(?:markdown|md)?\s*\n(.*)\n```", text, flags=re.S)
    return (m.group(1) if m else text).strip()


def demote_headings(brief: str) -> str:
    """The brief's `### ` headings become `#### `, so they sit below the
    section's own `### PRD brief` heading. Lines inside a code fence are
    left alone."""
    out = []
    fenced = False
    for line in brief.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
        elif not fenced and line.startswith("### "):
            line = "#" + line
        out.append(line)
    return "\n".join(out)


def render_section(phase: str, brief: str | None) -> str:
    """The prompt section for `phase`, or `""` when the phase carries none or
    there is no brief."""
    if not brief or phase not in INSTRUCTIONS:
        return ""
    return (f"\n\n{SECTION_HEADING}\n\n{INSTRUCTIONS[phase]}\n"
            f"{BRIEF_SUBHEADING}\n\n{demote_headings(brief.strip())}\n")


Ask = Callable[[str], Awaitable[tuple[str, dict]]]
Emit = Callable[..., None]


async def ensure_brief(run_root: Path, prd: Path | None, *, template: str,
                       ask: Ask, model: str | None, emit: Emit,
                       attempted: set, reraise: tuple = (),
                       now: Callable[[], str] = utcnow) -> str | None:
    """The brief for the PRD at `prd`, generating it when the cache is
    missing or stale. Returns None (and the prompts skip the section) when
    there is no PRD, or when generation failed.

    `attempted` is the caller's per-process set of hashes already tried: a
    hash is asked at most once per engine process, whatever the outcome, so a
    failing summariser costs one call per PRD content, not one per prompt.
    An exception whose type is in `reraise` is not a generation failure and
    is raised as is (the spend-cap refusal); every other exception, an empty
    answer or one under `MIN_WORDS` words records `status: failed` for the
    hash and emits `prd_brief.failed`. `now` stamps the meta's `ts`.
    """
    if prd is None or not Path(prd).is_file():
        return None
    sha = file_sha256(prd)
    if sha is None:
        return None
    cached = cached_brief(run_root, sha)
    if cached is not None:
        return cached
    if sha in attempted:
        return None
    attempted.add(sha)
    try:
        prd_text = Path(prd).read_text()
    except OSError as exc:
        _record_failure(run_root, sha, model, emit, now, f"PRD unreadable: {exc}")
        return None
    try:
        answer, _usage = await ask(build_request(template, prd_text))
    except reraise:
        raise
    except Exception as exc:  # noqa: BLE001 -- fail-open by design
        _record_failure(run_root, sha, model, emit, now,
                        f"{type(exc).__name__}: {exc}")
        return None
    brief = clean_answer(answer)
    words = word_count(brief)
    if not brief:
        _record_failure(run_root, sha, model, emit, now, "empty answer")
        return None
    if words < MIN_WORDS:
        _record_failure(run_root, sha, model, emit, now,
                        f"answer too short ({words} words, at least "
                        f"{MIN_WORDS} expected)")
        return None
    root = Path(run_root)
    atomic_write(root / BRIEF_FILE, brief + "\n")
    atomic_write_json(root / META_FILE, {
        "sha256": sha, "prd": Path(prd).name, "model": model,
        "ts": now(), "status": STATUS_OK, "words": words})
    emit("prd_brief.generated", model=model, words=words, sha256=sha,
         prd=Path(prd).name)
    log.info("PRD brief generated: %d words from %s (%s)",
             words, Path(prd).name, sha[:12])
    return brief


def _record_failure(run_root: Path, sha: str, model: str | None, emit: Emit,
                    now: Callable[[], str], reason: str) -> None:
    atomic_write_json(Path(run_root) / META_FILE, {
        "sha256": sha, "model": model, "ts": now(),
        "status": STATUS_FAILED, "reason": reason})
    emit("prd_brief.failed", model=model, sha256=sha, reason=reason)
    log.warning("PRD brief not generated (%s); prompts go without it", reason)
