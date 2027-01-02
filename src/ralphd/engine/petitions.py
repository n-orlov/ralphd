"""ralphd.engine.petitions -- surface OPEN impossibility petitions to
review (task 010, requirement C, #112).

`docs/petition-format.md` (task 009) defines the file: one markdown file
per wave, `artifacts/reports/<wave>-petitions.md`, tracked in the
WORKSPACE (the code tree a job operates on, `LoopSupervisor.workspace` --
never the run state directory, which the worker phase can write to
freely, in a way that would let a run manufacture its own adjudication).
Each petition is its own markdown section carrying at minimum an
`Obligation`, a `Type` and an `Evidence` field, and -- once review has
looked at it -- an `Adjudication` field of `CONFIRMED` or `REFUTED`
(`REFUTED` carries the remedy after the word). A petition with no
`Adjudication` field yet is OPEN: nobody has ruled on it, and this
module's whole job is finding those and handing them to review the same
way `LoopSupervisor._operator_amendment_review_context` hands review an
operator ruling -- a named context block, joined at the SAME seam
(`_review_extra_context`), so a review call site never has to know this
channel exists separately from that one.

This module only PARSES the file(s) and RENDERS the context block. It
does not decide whether a petition is CONFIRMED or REFUTED -- only review
does that, per its own prompt instructions -- and it does not turn a
duplicate/re-filed-REFUTED petition into a finding itself; that
enforcement is a later task's scope (012).

Task 011 (requirement C.3, #112) adds a second job to this module: once
review HAS adjudicated an open petition CONFIRMED (in its own verdict
payload's `petition_adjudications` field), persist that fact at RUN scope
(`RunDir.petition_adjudications_file`, `self.run.root/petition-
adjudications.json` -- deliberately not a workspace path like the
petitions file itself, and deliberately not one of the three files
`LoopSupervisor._archive_approach` copies into `approaches/NN/` on a
rejection) so approach N+1 inherits it automatically, with no explicit
carry-forward step, and so that the obligation's matching findings
become disclosed residuals rather than blocking ones for the rest of the
run (PRD requirement C.4: "a CONFIRMED petition removes its obligation
from the blocking set"). `record_confirmed_adjudications` is the ONLY
writer of that file -- called from `LoopSupervisor` itself once a review
iteration settles, never from inside a worker or review hat's own spawned
process, which is what "review writes them" (the PRD's own words) means
in a world where review's hat process runs at the exact same
dropped-to-agent uid a worker iteration does (`privsep.py`).
Tamper-evidence against the worker rests on three independent things,
because no ONE of them is enough:

1. the record is written through `privsep.write_root_owned_json` -- the
   root-owned write task 105 gave `tasks.json` -- so wherever the uid
   boundary exists (`privsep.separated()`) a hat process cannot write the
   file at all;
2. its authentication tag is a KEYED HMAC-SHA256 over a per-run secret
   that NOTHING under the run directory ever contains -- the key lives in
   the engine PROCESS's own memory for the life of an episode, and (only
   where the uid boundary exists) in a root-owned 0600 file inside a
   root-owned 0700 store OUTSIDE the run dir (`key_store_dir`), because
   the run directory itself is agent-OWNED: a hat process can replace any
   file in it, root-owned or not, so a key kept there is not a secret at
   all. An unkeyed digest stored beside the data it covers (what this
   module shipped first) is recomputable by anyone who can write the
   file, and a keyed MAC whose key sits in the same agent-owned tree is
   recomputable the same way -- both were defeated by exactly that probe;
3. every write announces its tag twice: in the engine's own in-memory
   record of the last MAC it wrote, and in an `events.jsonl` witness line
   (`ADJUDICATIONS_RECORDED_EVENT`). `read_confirmed_adjudications`
   cross-checks both, so rewriting the (agent-writable) event log to
   announce a forged MAC does not help either -- and any detection is
   itself recorded (`ADJUDICATIONS_TAMPERED_EVENT`), sticky in memory AND
   in the log for the rest of the run.

The threat model is narrow and worth stating: the property claimed is
that nothing outside `record_confirmed_adjudications` can ADD or KEEP an
exemption -- against a hat process, which is a separate PROCESS from the
engine (`runner.py` spawns the agent CLI), so it can write every file in
the run dir but cannot read the engine's address space. Where
`$RALPHD_RUN_SECRETS_DIR` points the key store somewhere the agent uid
can read (an operator's choice, and never the default), the property
holds for the episode that wrote the record -- the engine's in-memory
`last_mac` still catches a re-MAC -- but not for a LATER episode reading
that store's key; put the store where only root can read it, which is
what the `privsep.separated()` default does. Destroying the record (deleting it, replacing the key store,
truncating the event log) is always possible for whoever owns the run
directory, and it only ever REMOVES exemptions -- the safe direction.
Any mismatch, and any record that cannot be authenticated at all, means
the record is treated as EMPTY (no obligation is exempted) and -- for a
mismatch -- review is told, in its own prompt, to raise a BLOCKING
finding: fail closed, never towards trusting a record that may have been
edited to manufacture an exemption.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
from dataclasses import dataclass
from typing import NamedTuple
from pathlib import Path

# Task 013 (requirement E.3/E.4, #212): the one logger this module ever
# gets. Every pre-existing function in this file emits its evidence
# either through `run.emit` (an opt-in `run` handle) or not at all; the
# two new refusal/warning paths below are LOUD unconditionally (they run
# whether or not a caller ever threads a `run` handle through), so they
# also need a channel that exists with no `run` in hand at all -- the
# standard library logger, at `WARNING`, is that channel.
logger = logging.getLogger(__name__)

# The five petition types `docs/petition-format.md` enumerates (task 004,
# requirement A.1, #114 added `self-referential` to the original four). A
# section whose `Type` field is not one of these is not treated as a
# petition at all -- this is what lets the file's own title/intro heading
# (which names none of them) pass through unnoticed.
PETITION_TYPES = ("environmental", "temporal", "contradictory-clauses",
                  "external", "self-referential")
# The type of a petition about a whole task, which a worker files with the
# verdict `unsatisfiable` and never names in its `petition` field.
WHOLE_TASK_PETITION_TYPE = "unsatisfiable"
_FILED_TYPES = (*PETITION_TYPES, WHOLE_TASK_PETITION_TYPE)

_HEADING_RE = re.compile(r"^#{1,6}[ \t]+\S.*$", re.MULTILINE)
_FIELD_RE = re.compile(
    r"^[ \t]*(?:[-*][ \t]+)?\*\*(Obligation|Type|Evidence|Adjudication)\*\*"
    r"[ \t]*:?[ \t]*(.*)$",
    re.IGNORECASE | re.MULTILINE)
# PRD v0.45 E.3: the task that filed a petition, as the engine's own writer
# states it. It counts only above the section's first field, where no field's
# own text stands.
_FILED_BY_RE = re.compile(r"^\*\*Filed by task\*\*:[ \t]*(\S+)[ \t]*$",
                          re.MULTILINE)
_PETITION_ID_RE = re.compile(r"^\*\*Petition\*\*:[ \t]*(P[0-9]+)[ \t]*$",
                             re.MULTILINE)


def _sections(text: str) -> list[str]:
    """Split `text` into per-heading chunks: a heading line through (but
    not including) the next heading, or end of text. The preamble before
    the first heading (the file's own title, explanatory prose) has no
    heading of its own and is dropped here -- a petition is always its
    own section, never front matter."""
    matches = list(_HEADING_RE.finditer(text))
    sections = []
    for i, m in enumerate(matches):
        start = m.start()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        sections.append(text[start:end])
    return sections


# Task 013 (requirement E.3, #212): emitted (when a `run` handle is given)
# for every section whose `**Type**` field IS present but names a value
# outside `PETITION_TYPES` -- the loud counterpart to the silent
# `continue` this module used to take on that exact input
# (`**Type**: impossibility` used to parse to zero entries with no trace
# at all). Never emitted for a section with NO `Type` field whatsoever
# (the file's own title/intro heading, which is not a refused petition,
# it is not a petition section to begin with).
PETITION_TYPE_REFUSED_EVENT = "petition_type_refused"

# Task 013 (requirement E.4, #212): emitted (when a `run` handle is given)
# once per `parse_petitions` call whose result is EMPTY while the text it
# was given plainly looks like it contains a petition -- a heading plus at
# least one recognised `**Field**` label -- so a file that fails to parse
# for some reason OTHER than an out-of-vocabulary `Type` (a typo'd field
# name, a missing bold marker, ...) is never silently zero either. Not
# emitted when `PETITION_TYPE_REFUSED_EVENT` already fired for the same
# call -- that case already has its own, more specific, loud refusal.
PETITION_FILE_UNPARSEABLE_EVENT = "petition_file_unparseable"


def _looks_like_a_petition(text: str) -> bool:
    """True when `text` contains at least one markdown heading AND at
    least one recognised `**Field**` label somewhere in it -- E.4's own
    test for "plainly containing a petition" even though it parsed to
    zero entries. A file with no heading at all, or no recognised field
    label anywhere, is not this case -- it is simply not shaped like a
    petitions file, and warning about it would be noise."""
    return bool(_HEADING_RE.search(text)) and bool(_FIELD_RE.search(text))


def _first_unparsed_section_heading(text: str) -> str:
    """The heading text of the FIRST section in `text` that carries a
    recognised field label -- E.4's "the first section it could not
    parse", named in the warning so a reader knows where to look instead
    of re-deriving it from the whole file."""
    for section in _sections(text):
        if not _FIELD_RE.search(section):
            continue
        heading_match = _HEADING_RE.match(section)
        if heading_match:
            return heading_match.group(0).lstrip("#").strip()
        return section.strip().splitlines()[0] if section.strip() else ""
    return ""


def parse_petitions(text: str, *, run=None, source: str | None = None) -> list[dict]:
    """Every petition section in `text` (one `<wave>-petitions.md` file's
    content), each rendered as a dict with `obligation`, `type`,
    `evidence`, `adjudication` (`None`, `"CONFIRMED"` or `"REFUTED"`) and
    `remedy` (the text stated after a `REFUTED` adjudication's marker, ''
    otherwise, and always '' for `CONFIRMED`/open). A section counts as a
    petition only if it declares a recognised `Type` -- this is what
    tells a petition section apart from the file's own title/intro
    heading, which names none of `PETITION_TYPES`.

    Task 013 (requirement E.3/E.4, #212): a section that DOES carry a
    `**Type**` field, naming a value outside `PETITION_TYPES`, used to
    take the exact same silent `continue` a title/intro heading takes --
    indistinguishable from "there was never a petition here" on the
    outside. That value is refused LOUDLY instead: a `logger.warning` (so
    this fires with no `run` in hand at all) naming the value it carried
    and the five accepted values verbatim, plus -- when `run` is given --
    a `PETITION_TYPE_REFUSED_EVENT`. Separately, when the WHOLE call
    returns empty while `text` plainly looks like it holds a petition (a
    heading plus a recognised field label) for some OTHER reason, a
    second warning/event (`PETITION_FILE_UNPARSEABLE_EVENT`) names
    `source` (when given) and the first section that would not parse.
    `source`, optional, is a human-readable label (typically the file
    path) for both of these messages -- omitted, both still fire, just
    without naming a file.

    Explicitly OUT OF SCOPE (PRD E.6, #212's own second defect, corrected
    by the operator's own comment on the issue): making the labelled
    `**Field**` format itself more parseable. It already is -- `_FIELD_RE`
    has matched `Obligation`/`Type`/`Evidence`/`Adjudication` since before
    this wave started, and a hand-written file in that shape parses to 1
    entry today, unchanged by this task. Nothing below touches `_FIELD_RE`
    or `_sections`.
    """
    petitions = []
    type_refused = False
    for section in _sections(text):
        fields: dict[str, str] = {}
        for m in _FIELD_RE.finditer(section):
            name = m.group(1).lower()
            fields.setdefault(name, m.group(2).strip())
        heading_match = _HEADING_RE.match(section)
        heading_text = (heading_match.group(0).lstrip("#").strip()
                         if heading_match else "")
        raw_type = fields.get("type")
        ptype = (raw_type or "").strip().lower()
        if raw_type is not None and ptype not in _FILED_TYPES:
            obligation = fields.get("obligation", "").strip() or heading_text
            where = f" in {source}" if source else ""
            logger.warning(
                "petition Type %r%s is not one of the accepted petition "
                "types %s -- refusing this section rather than silently "
                "parsing it to zero entries (obligation: %s)",
                raw_type, where, PETITION_TYPES, obligation or "<untitled>")
            if run is not None:
                run.emit(PETITION_TYPE_REFUSED_EVENT,
                         value=raw_type, accepted=list(PETITION_TYPES),
                         obligation=obligation, source=source)
            type_refused = True
            continue
        if ptype not in _FILED_TYPES:
            continue
        obligation = fields.get("obligation", "").strip() or heading_text
        adjudication_raw = fields.get("adjudication", "").strip()
        adjudication = None
        remedy = ""
        if adjudication_raw:
            upper = adjudication_raw.upper()
            if upper.startswith("CONFIRMED"):
                adjudication = "CONFIRMED"
            elif upper.startswith("REFUTED"):
                adjudication = "REFUTED"
                remedy = adjudication_raw[len("REFUTED"):].lstrip(" :-\u2014").strip()
        petitions.append({
            "obligation": obligation,
            "type": ptype,
            "evidence": fields.get("evidence", "").strip(),
            "adjudication": adjudication,
            "remedy": remedy,
        })
        first_field = _FIELD_RE.search(section)
        filed_by = _FILED_BY_RE.search(
            section, 0, first_field.start() if first_field else len(section))
        if filed_by:
            petitions[-1]["task"] = filed_by.group(1)
        petition_id = _PETITION_ID_RE.search(
            section, 0, first_field.start() if first_field else len(section))
        if petition_id:
            petitions[-1]["id"] = petition_id.group(1)
    if not petitions and not type_refused and _looks_like_a_petition(text):
        first_section = _first_unparsed_section_heading(text)
        where = f"{source}" if source else "<text given with no source>"
        logger.warning(
            "petitions file %s parsed to zero entries but contains a "
            "heading and a recognised field label -- first section it "
            "could not parse: %r", where, first_section)
        if run is not None:
            run.emit(PETITION_FILE_UNPARSEABLE_EVENT,
                     source=source, section=first_section)
    return petitions


def open_petitions(text: str, *, run=None, source: str | None = None) -> list[dict]:
    """The subset of `parse_petitions(text)` nobody has adjudicated yet --
    the ones review must actually rule on this pass. `run`/`source`
    (task 013, requirement E.3/E.4, #212) pass straight through to
    `parse_petitions` unchanged; both default to backward-compatible
    values so every pre-existing caller is unaffected."""
    return [p for p in parse_petitions(text, run=run, source=source)
            if p["adjudication"] is None]


def discover_petition_files(workspace: Path) -> list[Path]:
    """Every `<wave>-petitions.md` file tracked under the workspace's
    `artifacts/reports/` -- `docs/petition-format.md`'s own naming
    convention, deliberately not tied to one hardcoded wave name so a run
    spanning more than one wave still surfaces every file. Sorted for a
    deterministic render order."""
    reports_dir = workspace / "artifacts" / "reports"
    if not reports_dir.is_dir():
        return []
    return sorted(reports_dir.glob("*-petitions.md"))


# ---------------------------------------------------------------------------
# Task 065 (requirement N.6, #150): a run-scope home for OPEN petition
# filings, so the ENGINE never has to write one into the workspace tree at
# all. `#150` stays CLOSED -- this is not its glob-discovery bug fixed a
# second time, it is the tree-side file that bug's glob needs, removed for
# a run built on this code (the running engine's own petition file, from
# an OLDER build, is untouched -- see `docs/petition-format.md` and the
# module docstring above). Every reader/writer below that grows a `run`
# parameter defaults it to `None`, so every pre-existing call site (which
# knows nothing of a run handle) is byte-for-byte unaffected.
# ---------------------------------------------------------------------------

def _run_petitions_file(run) -> Path | None:
    """`run.petitions_file` when `run` is not None and exposes one, else
    None -- the one guard every run-dir-aware function below shares."""
    if run is None:
        return None
    return getattr(run, "petitions_file", None)


def _read_run_petitions_text(run) -> str:
    """The run-dir petitions file's own text, or `''` when there is none
    or it cannot be read yet -- the same fail-soft posture `filed_
    petition_for_obligation` already takes for a workspace file race."""
    path = _run_petitions_file(run)
    if path is None:
        return ""
    try:
        return path.read_text()
    except OSError:
        return ""


# The wave token `_current_wave_name` derives from the contract's own text
# when it names one (`v0.16` -> `v0.16-petitions.md`), else this neutral
# fallback. No production writer ever creates a workspace file from this
# token any more (requirement H, task 008 and this cure, #200) -- it only
# still shapes which EXISTING file a reader treats as "the current wave's"
# (`_current_wave_petitions_path`, `open_petitions_in_workspace`).
_WAVE_RE = re.compile(r"\bv(\d+\.\d+)(?:\.\d+)?\b")
DEFAULT_PETITIONS_WAVE = "run"


def _current_wave_name(contract_text: str = "") -> str:
    """The wave token this run's CONTRACT names (`v0.16` -> `"v0.16"`),
    else `DEFAULT_PETITIONS_WAVE` -- the one derivation of which workspace
    file is "the current wave's" (`open_petitions_in_workspace`).
    """
    match = _WAVE_RE.search(contract_text or "")
    return f"v{match.group(1)}" if match else DEFAULT_PETITIONS_WAVE


def _current_wave_petitions_path(
        workspace: Path, contract_text: str = "") -> tuple[Path, Path | None]:
    """The path THIS wave's petitions file would live at, and the existing
    on-disk file (if any) that counts as that wave's file today.

    A repo commonly carries more than one `<wave>-petitions.md` under
    `artifacts/reports/` -- an earlier wave's filing, tracked history, sits
    right beside the current one (#150: this run's own two mid-run
    adjudications re-adjudicated 14 foreign petitions filed under v0.16-
    v0.18 for exactly this reason). The match is:

    1. an EXACT filename match (`<current-wave>-petitions.md`) if one is
       discovered -- the unambiguous case;
    2. else, when the contract names NO wave at all (`_current_wave_name`
       fell back to `DEFAULT_PETITIONS_WAVE`) and exactly ONE
       `<wave>-petitions.md` file exists, THAT file -- the
       wave-less-caller case (the shape almost every pre-existing fixture
       in this test suite takes: a lone file whose name never matches the
       token an absent/minimal contract computes), where there is no wave
       to disagree with and so nothing to misfile ACROSS;
    3. else -- no existing file counts as the current wave's; a repo
       carrying only OLDER waves' files must never resurrect an OLD one as
       if it were this run's own (the `files[-1]` bug this task fixes).
       This holds for ONE older file exactly as it holds for several: a
       v0.19 contract beside a lone `v0.18-petitions.md` returns `None`
       for the existing file and reads nothing out of v0.18, because a
       contract that names its own wave has already said which file is
       current -- and (requirement H.2, this cure) no caller creates a
       fresh `v0.19-petitions.md` on this branch any more either.
    """
    wave = _current_wave_name(contract_text)
    default_path = workspace / "artifacts" / "reports" / f"{wave}-petitions.md"
    files = discover_petition_files(workspace)
    for f in files:
        if f.name == default_path.name:
            return default_path, f
    if wave == DEFAULT_PETITIONS_WAVE and len(files) == 1:
        return default_path, files[0]
    return default_path, None


_TASK_OBLIGATION_REF_RE = re.compile(
    r"\btask\s+(\S+?)(?:['\u2019]s)?\b[:\s]", re.IGNORECASE)
_REQUIREMENT_OBLIGATION_REF_RE = re.compile(
    r"\brequirement\s+([A-Za-z](?:\.\d+)*)\b", re.IGNORECASE)

# Task 012 (requirement E.1, #212): a BARE task id anchors an obligation
# exactly as a `task <id>`-prefixed one does -- ids are already unique and
# already checked against the current plan, so the literal word `task`
# was never load-bearing. A token stops naturally before a leading
# apostrophe, so a possessive (`007's`) still yields the bare token `007`
# without any extra stripping.
_BARE_ID_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def _bare_id_refs(obligation: str) -> set[str]:
    """Every whitespace/punctuation-delimited token in `obligation` that
    could name a bare task id -- no literal `task` keyword required."""
    return set(_BARE_ID_TOKEN_RE.findall(obligation))


# Task 012 (requirement E.2, #212): emitted by `open_petitions_in_workspace`
# for every filing it classifies as history, so a dropped filing is never
# silent -- naming the filing's own obligation text and stating plainly
# that it matched none of the anchors this module checks.
PETITION_CLASSIFIED_AS_HISTORY_EVENT = "petition_classified_as_history"


# The shortest normalised obligation text that may anchor itself to a task
# by QUOTING that task's own criterion clause (anchor 3 in
# `_obligation_is_history`): short enough that a real clause qualifies, long
# enough that an incidental word or two shared with some task's criteria
# never does.
_MIN_CRITERION_CLAUSE_ANCHOR = 24


def _obligation_is_history(obligation: str, task_ids: set[str],
                            contract_text: str,
                            task_criteria: tuple[str, ...] = ()) -> bool:
    """Task 018 (requirement E.1, #150): true when `obligation` names
    neither a task that exists in the CURRENT `tasks.json` (`task_ids`) nor
    a requirement the CURRENT contract (`contract_text`) actually declares
    -- the shape a foreign wave's filing takes once its own task ids and
    requirement letters no longer resolve against this run's own plan or
    PRD (the two mid-run adjudications this task's PRD requirement cites,
    #150). A petition this function calls history is excluded from
    `open_petitions_in_workspace`'s result -- it is not re-typed or
    deleted, only left out of what review is asked to adjudicate.

    The rule is an ANCHOR test, not a token test: an obligation is current
    only while it still names something this run actually carries. It is
    history unless AT LEAST ONE of the following resolves --

    1. a task reference -- either `Task <id>` (`task_petition_obligation`'s
       own format) or a BARE id with no literal `task` keyword at all (task 012,
       requirement E.1, #212: ids are already unique and already checked
       against the current plan, so the word `task` was never load-bearing)
       -- either way, whose id is in `task_ids`; or
    2. a `requirement <letter>` reference the contract actually declares --
       a literal `"requirement <letter>"` phrase, or the letter's own PRD
       heading (`## <letter> --`, this PRD's own section shape); or
    3. a verbatim criterion CLAUSE of a task that is in the current plan
       (`task_criteria`, each task's `successCriteria`/`criteriaOfRecord`
       normalised) -- the third obligation form the worker contract itself
       names ("the requirement letter, DoD item, or your own task's
       criterion clause this obligation names"). Quoting a live task's own
       clause names that task as surely as writing its id does, so this is
       still the same anchor test rather than an exception to it. Bounded on
       purpose: at least `_MIN_CRITERION_CLAUSE_ANCHOR` normalised
       characters must match, so a couple of words a foreign wave's
       obligation happens to share with some current criterion is never an
       anchor.

    Everything else is history, INCLUDING an obligation that names neither
    kind of anchor at all (free text such as `the criterion can only be
    verified after it is met`): the criterion of record for this task says
    "a petition whose obligation names no task in the current tasks.json
    and no requirement of the contract" is history, and free text names
    neither. An obligation with NO anchor cannot be shown to belong to this
    run's own plan or PRD, which is exactly the property that separates a
    foreign wave's leftover filing from this wave's own (#150: the two
    mid-run adjudications that re-adjudicated 14 foreign petitions filed
    under v0.16-v0.18).

    One narrow benefit of the doubt, and only one: when `contract_text` is
    EMPTY there is no contract in hand to resolve a `requirement <letter>`
    reference against, so such a reference is left OPEN -- unresolvABLE, not
    unresolved. An obligation that names no anchor at all is history whether
    a contract was supplied or not; an anchor nobody can check is not the
    same fact as a missing anchor.

    Note the asymmetry that remains: this filter is applied ONLY when a
    caller hands `open_petitions_in_workspace` the current `tasks` list
    (`tasks=None`, every pre-existing caller, never filters at all), so the
    strict direction here can never hide a petition from a caller that did
    not ask to have the current plan taken into account. A petition called
    history is neither re-typed nor deleted -- only left out of what review
    is asked to adjudicate.
    """
    task_refs = {m.rstrip(":") for m in _TASK_OBLIGATION_REF_RE.findall(obligation)}
    if any(ref in task_ids for ref in task_refs):
        return False
    if any(tok in task_ids for tok in _bare_id_refs(obligation)):
        return False
    clause = _normalize_obligation(obligation)
    if len(clause) >= _MIN_CRITERION_CLAUSE_ANCHOR and any(
            clause in criteria for criteria in task_criteria):
        return False
    requirement_refs = _REQUIREMENT_OBLIGATION_REF_RE.findall(obligation)
    if requirement_refs and not contract_text:
        return False
    contract_lower = (contract_text or "").lower()
    for ref in requirement_refs:
        if re.search(rf"\brequirement\s+{re.escape(ref)}\b", contract_lower,
                     re.IGNORECASE):
            return False
        letter = ref[0]
        if re.search(rf"^#{{1,6}}[ \t]*{re.escape(letter)}\b", contract_text,
                     re.MULTILINE):
            return False
    return True


# Task 013 (requirement E.5, #212): emitted (when a `run` handle is given)
# once per `open_petitions_in_workspace` call, naming BOTH paths this
# function ever reads from -- the workspace's current-wave candidate and
# the run-dir file -- and, for each, whether it was actually OPENED and,
# if opened, whether its content was EMPTY. `*Opened=False` means "this
# path was never opened at all" (no file exists there, or the current-
# wave lookup never resolved a current file); `*Opened=True, *Empty=True`
# means "opened, and had nothing to read" -- the exact two facts E.5
# wants distinguished, as two different fields on one event rather than
# one collapsed boolean. `open_unconfirmed_petitions`/`petitions_review_
# context` -- the two real adjudication points this module has, review's
# own verdict call and the bounded mid-run adjudication episode -- both
# route through this function, so both get this record for free.
PETITIONS_PATHS_READ_EVENT = "petitions_paths_read"


def open_petitions_in_workspace(
        workspace: Path, contract_text: str = "",
        tasks: list[dict] | None = None, run=None) -> list[dict]:
    """Every OPEN petition filed under `workspace`'s CURRENT wave's
    petitions file, PLUS (task 065, requirement N.6, #150) every OPEN
    petition filed into `run`'s own `petitions_file` -- the input
    `petitions_review_context` renders.

    Task 018 (requirement E.1, #150): this used to read EVERY
    `<wave>-petitions.md` file discovered under the workspace, which
    surfaced an earlier wave's still-unadjudicated petitions to every later
    wave's review too (the mid-run adjudication episode re-adjudicated 14
    foreign petitions from v0.16-v0.18 alongside this run's own, #150).
    Scoped to `_current_wave_petitions_path`'s single current-wave file.
    `contract_text`
    defaults to `""` (no wave named -> `DEFAULT_PETITIONS_WAVE`), which is
    also the only case a lone existing file is still accepted as current,
    so every pre-existing wave-less caller behaves exactly as before while
    a contract that DOES name a wave never reads an older wave's file --
    not even when that older file is the only one on disk.

    `run` (optional, default `None`, backward compatible with every
    pre-existing caller): when given, `run.petitions_file`'s own text (if
    any) is parsed the identical way and its open petitions are folded
    into the result -- this is the counterpart read to `file_worker_
    petition`'s run-dir write path, so a
    petition this run's OWN engine filed (never into the workspace tree
    at all, per N.6) is still surfaced to review. `run=None` keeps this
    function reading the workspace's tracked file only, exactly as before
    this task.

    `tasks` (optional, default `None`, backward compatible with every
    pre-existing caller) is the CURRENT run's `tasks.json` tasks list; when
    given, a petition whose obligation names no task in it and no
    requirement of `contract_text` is also excluded as history
    (`_obligation_is_history`) -- even from within the current wave's own
    file, e.g. a leftover filing for a task the plan no longer carries at
    all, or one whose obligation anchors to nothing in this run at all.
    `tasks=None` (every pre-existing caller) applies no history filter
    whatsoever.

    Task 012 (requirement E.2, #212): every filing this history filter
    drops is no longer silent. When `run` is given (the same optional
    argument N.6 already threads through), each dropped filing emits one
    `PETITION_CLASSIFIED_AS_HISTORY_EVENT` naming the filing's own
    obligation text and stating plainly that it matched none of the
    anchors this module checks -- `run=None` (any caller that never wants
    the run-scope event stream touched) keeps the drop exactly as silent
    as it always was, matching every other optional-`run` caller in this
    module.

    Task 013 (requirement E.3/E.4/E.5, #212): every read this function
    ever attempts now runs through `open_petitions`/`parse_petitions` with
    `run`/`source` threaded through -- an out-of-vocabulary `Type`, or a
    file that plainly looks like a petition but parses to zero entries
    for some other reason, is never silent any more -- and, when `run` is
    given, emits ONE `PETITIONS_PATHS_READ_EVENT` naming both paths this
    function reads from and, for each, whether it was opened and whether
    it was empty.

    A file that cannot be read (permissions, a race with a concurrent
    write) costs nothing more than itself, the same posture
    `_apply_operator_status_rulings` takes for a broken amendments mount:
    skipped, not raised."""
    _default_path, current_file = _current_wave_petitions_path(
        workspace, contract_text)
    found: list[dict] = []
    ws_text = ""
    ws_opened = False
    if current_file is not None:
        try:
            ws_text = current_file.read_text()
            ws_opened = True
        except OSError:
            pass
    if ws_opened:
        found.extend(open_petitions(ws_text, run=run, source=str(current_file)))
    run_path = _run_petitions_file(run)
    run_text = ""
    run_opened = False
    if run_path is not None:
        try:
            run_text = run_path.read_text()
            run_opened = True
        except OSError:
            pass
    if run_opened and run_text:
        found.extend(open_petitions(run_text, run=run, source=str(run_path)))
    if run is not None:
        run.emit(PETITIONS_PATHS_READ_EVENT,
                 workspacePath=str(current_file or _default_path),
                 workspaceOpened=ws_opened,
                 workspaceEmpty=ws_opened and not ws_text.strip(),
                 runPath=str(run_path) if run_path is not None else None,
                 runOpened=run_opened,
                 runEmpty=run_opened and not run_text.strip())
    if tasks and found:
        task_ids = {str(t.get("id")) for t in tasks
                    if isinstance(t, dict) and t.get("id") is not None}
        task_criteria = tuple(
            _normalize_obligation(str(t.get(field) or ""))
            for t in tasks if isinstance(t, dict)
            for field in ("successCriteria", "criteriaOfRecord")
            if t.get(field))
        kept = []
        for p in found:
            if _obligation_is_history(
                    p["obligation"], task_ids, contract_text, task_criteria):
                if run is not None:
                    run.emit(PETITION_CLASSIFIED_AS_HISTORY_EVENT,
                             obligation=p["obligation"],
                             reason=("matched none of the anchors -- no "
                                     "task id, no requirement, no criterion "
                                     "clause of the current plan"))
                continue
            kept.append(p)
        found = kept
    return found


def format_petition_section(obligation: str, ptype: str, evidence: str,
                            task_id: str | None = None,
                            petition_id: str | None = None) -> str:
    """Render one petition section in `docs/petition-format.md`'s exact
    field shape -- a heading naming the obligation, then bolded
    `**Obligation**`/`**Type**`/`**Evidence**` fields, one per line, the
    same syntax `_FIELD_RE`/`parse_petitions` above already read back.
    This is the engine's own WRITER for a format this module has, until
    task 004 (requirement A.1, #114), only ever parsed.

    `task_id`, when given, is the task that filed it (PRD v0.45 E.3), and
    `petition_id` the id of its record (`file_petition`).
    """
    heading = " ".join(obligation.split()).strip() or "Untitled obligation"
    filed_by = (f"**Petition**: {petition_id}\n" if petition_id else "") + (
        f"**Filed by task**: {task_id}\n" if task_id else "")
    return (
        f"\n## Petition: {heading}\n\n"
        f"{filed_by}"
        f"**Obligation**: {obligation.strip()}\n"
        f"**Type**: {ptype.strip()}\n"
        f"**Evidence**: {evidence.strip()}\n"
    )


def filed_petition_for_obligation(workspace: Path, obligation: str,
                                   run=None) -> dict | None:
    """The petition already on file (in ANY wave's file under the
    workspace, PLUS `run`'s own run-dir petitions file when `run` is
    given -- task 065, requirement N.6, #150) whose obligation normalises
    to the same key as `obligation`, or None.

    Workspace-wide on purpose, and separate from "which file does a NEW
    filing land in": a re-filed obligation is a violation no matter which
    wave first filed it (`docs/petition-format.md`'s one-petition-per-
    obligation rule), while the write target is the CURRENT wave's file
    alone (`_current_wave_petitions_path`) -- or, once a caller passes
    `run`, the run dir's own file exclusively, never the workspace at
    all. `run=None` (every pre-existing caller)
    scans the workspace only, exactly as before this task.
    """
    key = _normalize_obligation(obligation)
    for path in discover_petition_files(workspace):
        try:
            text = path.read_text()
        except OSError:
            continue
        for p in parse_petitions(text):
            if _normalize_obligation(p["obligation"]) == key:
                return p
    run_text = _read_run_petitions_text(run)
    if run_text:
        for p in parse_petitions(run_text):
            if _normalize_obligation(p["obligation"]) == key:
                return p
    return None


def duplicate_petition_error(existing: dict) -> str:
    """The refusal string for an obligation that already carries a filed
    petition."""
    return (
        "petition: an obligation already has a filed "
        f"petition ({existing['obligation']!r}) -- a duplicate "
        "declaration for the same obligation is refused, not "
        "filed (docs/petition-format.md's one-petition-per-"
        "obligation rule)"
    )


def file_worker_petition(workspace: Path, obligation: str, ptype: str,
                          evidence: str, *, run=None,
                          task_id: str | None = None,
                          petition_id: str | None = None) -> list[str]:
    """The ENGINE's own write path for a worker's structured impossibility
    declaration (task 004, requirement A.1, #114) -- never the worker
    itself: a worker's final-line payload only ever carries the three
    plain strings a caller already ran through
    `transitions.worker_petition_report_errors` (the schema/semantic
    checks); this is the one place that turns them into a tracked filing,
    in exactly `docs/petition-format.md`'s field shape, or refuses instead
    of filing when the named obligation already has one -- the same
    one-petition-per-obligation rule `duplicate_petition_obligations`
    enforces POST-HOC for a filing that reached the file some other way;
    this is the point where an ordinary declaration never reaches that
    state at all.

    `run` (task 065, requirement N.6, #150) is where the filing is
    written -- `run.petitions_file`, RUN-scope, never the workspace tree.
    The duplicate scan above is always workspace-AND-run-dir-wide (every
    discovered workspace file, every wave, plus `run`'s own file when
    given): a re-filed obligation is a violation no matter which of the
    two storage locations first filed it, and that is a separate concern
    from which file a NEW filing lands in.

    Task 008 (requirement H, this wave): `run=None` used to fall back to
    writing straight into the workspace tree -- either a caller-resolved
    `target` file, or (with neither `target` nor `run`) a guess among
    whatever `discover_petition_files` happened to find, the `files[-1]`
    shape task 018 already had to correct once. That whole fallback is
    retired outright, not merely narrowed: called without a run handle,
    this function now REFUSES -- no `artifacts/reports/` file is created
    or modified, ever, no matter what a caller passes for `workspace`.
    Every production call site already passes its own run handle (task
    065), so this only changes the return value for a caller that has none.

    `task_id` is the task that files it, when a task does. `petition_id` is
    the id of a petition that the task record already holds: its section is
    written once, and another petition about the same obligation is no reason
    to leave it out.

    Returns a list of error strings; empty means the petition was written.
    A non-empty return means nothing was written to disk -- the caller (an
    `extra_validate` hook, the same shape every other worker semantic
    check in this tree already uses) folds these into the ordinary
    contract re-ask ladder, so a refused declaration reaches the SAME
    worker again rather than disappearing silently.
    """
    if petition_id is None:
        already = filed_petition_for_obligation(workspace, obligation, run=run)
        if already is not None:
            return [duplicate_petition_error(already)]
    elif any(p.get("id") == petition_id
             for p in parse_petitions(_read_run_petitions_text(run))):
        return []
    if run is None:
        return [
            "petition: no run handle available to file this declaration "
            "into -- filing writers no longer fall back to a workspace "
            "tree write (requirement H, docs/petition-format.md)"
        ]
    write_target = _run_petitions_file(run)
    if write_target is None:
        return [
            "petition: this run exposes no run-dir petitions file to "
            "file this declaration into"
        ]
    write_target.parent.mkdir(parents=True, exist_ok=True)
    try:
        existing = write_target.read_text()
    except OSError:
        existing = ""
    section = format_petition_section(obligation, ptype, evidence, task_id,
                                      petition_id)
    if existing and not existing.endswith("\n"):
        section = "\n" + section
    with write_target.open("a", encoding="utf-8") as f:
        f.write(section)
    return []


def task_petition_obligation(task: dict) -> str:
    """The obligation string that names `task` as a whole -- stable across
    every attempt on the same task, and the text
    `apply_refuted_petition_adjudications`/`_outstanding_for_completion`
    (task 010, requirement C.2, #114) match a review adjudication against.
    """
    tid = task.get("id", "?")
    title = (task.get("title") or "").strip()
    return f"Task {tid}: {title}" if title else f"Task {tid}"


# -- the record of petitions --------------------------------------------------
#
# The key of the run's petitions in the task record (`tasks.json`), in the
# order of filing. They stand there, and not in a file of their own, so that
# one write files a petition and parks its task; `RunDir.write_tasks` carries
# them into every later plan. The petitions file above is written from them.
PETITIONS_KEY = "petitions"
PETITION_OPEN = "open"
PETITION_REPLANNED = "replanned"    # closed by the supervisor's `--replan`
PETITION_FILED_EVENT = "petition.filed"
# what a task can hold when an older engine's open petition about it is found
_STILL_TO_DO = ("pending", "in-progress", "awaiting-validation",
                "validation-failed")


def file_petition(tasks_doc: dict, *, approach: int | None,
                  task_id: str | None, obligation: str, ptype: str,
                  evidence: str, state: str = PETITION_OPEN,
                  filed_at: str | None = None) -> dict:
    """Add one petition to `tasks_doc`, which the caller writes, and return
    it. Ids count up over the whole run, and no record is ever removed, so
    none is used twice."""
    records = tasks_doc.setdefault(PETITIONS_KEY, [])
    last = max((int(r["id"][1:]) for r in records), default=0)
    record = {"id": f"P{last + 1}", "approach": approach, "task": task_id,
              "obligation": obligation, "type": ptype, "evidence": evidence,
              "state": state, "filedAt": filed_at}
    records.append(record)
    return record


def _words(text: str) -> str:
    """`text` without what two spellings of one clause differ in: capitals,
    white space, quote marks, backticks and asterisks, and the marks around it."""
    text = re.sub("[`*\"'\u2018\u2019\u201c\u201d]", "", text.casefold())
    return " ".join(text.split()).strip(
        _ID_MARKS + " .,;:!?-\u2013\u2014\u2026")


def _without_task_name(obligation: str, task: dict) -> str:
    """The words of an obligation after `task <id>:`, its own task's."""
    text = _as_written(obligation.strip().lstrip(_ID_MARKS + " "))
    if _task_named_by(text) == str(task.get("id")):
        text = _TASK_NAMED_RE.sub("", text)
    return _words(text)


def _is_whole_task(obligation: str, task: dict) -> bool:
    """Whether an obligation is the whole task, and no clause of it."""
    if obligation == task_petition_obligation(task):
        return True
    words = _without_task_name(obligation, task)
    return not words or (words == _words(str(task.get("title") or ""))
                         and not _clauses_named(words, _clause_words(task)))


def _clause_words(task: dict) -> list[str]:
    from . import plan_ingestion
    return [_words(c) for c in plan_ingestion.clauses_of(
        str(task.get("successCriteria") or ""))]


def _clauses_named(words: str, clauses: list[str]) -> frozenset[str]:
    """Those of `clauses` that an obligation is about: each that stands in its
    `words`, or the only one that it is a part of."""
    def holds(text: str, part: str) -> bool:
        return bool(part) and re.search(
            rf"(?<!\w){re.escape(part)}(?!\w)", text) is not None

    named, left = set(), words
    for clause in sorted(set(clauses), key=len, reverse=True):
        if holds(left, clause):
            named.add(clause)
            # a shorter clause is not found inside this one again
            left = left.replace(clause, "\n")
    around = {c for c in clauses if holds(c, words)}
    return frozenset(named or (around if len(around) == 1 else ()))


def _same_obligation(one: str, other: str, task: dict) -> bool:
    """Whether two petitions of `task` are about one obligation, however each
    is spelt: the same words, the whole task, or the same clauses of its
    criteria. Two different parts of one clause are two obligations."""
    a, b = (_without_task_name(o, task) for o in (one, other))
    if a == b:
        return True
    clauses = _clause_words(task)
    about_a, about_b = (
        frozenset(clauses) if _is_whole_task(o, task)
        else _clauses_named(words, clauses)
        for o, words in ((one, a), (other, b)))
    if not about_a or about_a != about_b:
        return False
    parts = [w for w in (a, b) if len(about_a) == 1 and w in next(iter(about_a))]
    return len(parts) < 2 or a in b or b in a


def petition_of(tasks_doc: dict, approach: int, task: dict,
                obligation: str) -> dict | None:
    """The latest petition that `task` of this approach filed about this
    obligation, or None."""
    return next((r for r in reversed(tasks_doc.get(PETITIONS_KEY) or [])
                 if r["approach"] == approach and r["task"] == str(task["id"])
                 and _same_obligation(r["obligation"], obligation, task)), None)


def standing_answer(tasks_doc: dict, record: dict,
                    task: dict) -> tuple[dict | None, bool]:
    """`(the applied ruling that closed the petition `record`, whether a
    petition about the same obligation is now one about new text)` (PRD v0.46
    R2.7).

    It is about new text when a ruling changed the criteria of `task` with
    that answer or after it. An answer "as written" about clauses that the
    criteria still hold stays one, whatever else changed."""
    from . import plan_ingestion
    from .state import RULINGS_KEY
    rulings = [r for r in tasks_doc.get(RULINGS_KEY) or []
               if r.get("task") == record["task"]]
    at = next((i for i, r in enumerate(rulings)
               if r.get("file") == record.get("ruling")), None)
    if at is None:
        return None, False
    change = next((r for r in rulings[at:] if "newCriteria" in r), None)
    changed = change is not None
    if changed and record["state"] == "as-written" and not _is_whole_task(
            record["obligation"], task):
        now = str(task.get("successCriteria") or "")
        answered = {**task, "successCriteria": change.get("oldCriteria")}
        words = _without_task_name(record["obligation"], task)
        named = _clauses_named(words, _clause_words(answered))
        # a clause that a ruling only spelt otherwise is a new text too
        changed = (any(_words(c) in named
                       and not plan_ingestion.clause_positions(now, c)
                       for c in plan_ingestion.clauses_of(
                           answered["successCriteria"] or ""))
                   if named else words not in _words(now))
    return rulings[at], changed


def answered_by(tasks_doc: dict, ruling: dict,
                approach: int | None) -> tuple[list[str], str | None]:
    """`(ids of the petitions that the amendment entry `ruling` answers, why it
    is refused)`. A ruling on a task with an open petition names it: one that
    does not was made by somebody who did not see it. An engine before 0.46
    gave petitions no ids, so a ruling answers those without naming them."""
    records = [r for r in tasks_doc.get(PETITIONS_KEY) or []
               if isinstance(r, dict)]
    task_id, named = str(ruling.get("taskId")), ruling.get("petition")
    if named:
        found = next((r for r in records if r["id"] == named), None)
        if found is None:
            return [], f"there is no petition {named}"
        if found["task"] != task_id or found["approach"] not in (
                None, approach or found["approach"]):
            return [], (f"petition {named} is about task {found['task']} of "
                        f"approach {found['approach']}")
        if found["state"] != PETITION_OPEN:
            by = found.get("ruling")
            return [], (f"petition {named} is closed already: {found['state']}"
                        + (f", by {by}" if by else ""))
        return [named], None
    still = [r for r in records if r["task"] == task_id
             and r["state"] == PETITION_OPEN
             and r["approach"] in (None, approach or r["approach"])]
    unseen = [r["id"] for r in still if r.get("filedAt") is not None]
    if unseen:
        return [], (f"the task has the open petition {unseen[0]}, which the "
                    f"ruling does not name (--petition {unseen[0]})")
    return [r["id"] for r in still], None


def adopt_older_petitions(run, tasks_doc: dict, *, approach: int,
                          settled: frozenset[str]) -> list[dict]:
    """Give the petitions that an engine before 0.46 left their records, in
    the order of filing, and park the tasks of those that are open. Returns
    the records; the caller writes `tasks_doc`.

    Whether one was judged, the authenticated record says, never the petitions
    file, which the job can write. A filing names its task, but an id can be
    used again in a later approach: it is believed in the first one, and for a
    task that the older engine left `petitioned` under that very obligation.
    """
    tasks = {str(t["id"]): t for t in tasks_doc.get("tasks") or []
             if isinstance(t, dict) and t.get("id") not in (None, "")}
    entries, tampered = read_adjudications(run)
    entries = [] if tampered else entries
    waiting = {tid: _normalize_obligation(task_petition_obligation(t))
               for tid, t in tasks.items() if t.get("status") == "petitioned"}

    def adopt(obligation: str, ptype: str, evidence: str,
              tid: str | None) -> None:
        ruled = next(
            (str(e["adjudication"]).lower() for e in entries
             if isinstance(e.get("obligation"), str) and _obligation_confirmed(
                 obligation, {_normalize_obligation(e["obligation"])})), None)
        if ruled is None and tid in settled:
            ruled = "waived"
        record = file_petition(
            tasks_doc, approach=approach if tid else None, task_id=tid,
            obligation=obligation, ptype=ptype, evidence=evidence,
            state=ruled or PETITION_OPEN)
        if (record["state"] == PETITION_OPEN and tid
                and tasks[tid].get("status", "pending") in _STILL_TO_DO):
            tasks[tid]["status"] = "petitioned"

    for filed in parse_petitions(_read_run_petitions_text(run)):
        key = _normalize_obligation(filed["obligation"])
        tid = next((t for t, own in waiting.items() if own == key), None)
        if tid is not None:
            del waiting[tid]
        elif approach == 1 and filed.get("task") in tasks:
            tid = filed["task"]
        adopt(filed["obligation"], filed["type"], filed["evidence"], tid)
    for tid in waiting:
        if not any(r["task"] == tid and r["state"] == PETITION_OPEN
                   for r in tasks_doc.get(PETITIONS_KEY) or []):
            adopt(task_petition_obligation(tasks[tid]),
                  WHOLE_TASK_PETITION_TYPE,
                  str(tasks[tid].get("validationNotes") or "").strip(), tid)
    return list(tasks_doc.get(PETITIONS_KEY) or [])


def _adjudication_line(adjudication: str, remedy: str = "") -> str:
    """The exact `**Adjudication**: ...` line `write_back_petition_
    adjudication` appends -- the SAME field shape `parse_petitions`'s
    `_FIELD_RE` already reads back (task 019, requirement E.2, #150).
    `CONFIRMED` carries no remedy (`docs/petition-format.md`: a CONFIRMED
    adjudication needs no remedy text, the obligation is simply void);
    `REFUTED` always states one, even when review left it blank -- an
    empty remedy is rendered as the same "no remedy stated" text
    `apply_refuted_petition_adjudications` already writes into a task's own
    `notes` for the identical case, not a line the file silently omits.
    """
    if adjudication == "REFUTED":
        text = remedy.strip() or "Petition REFUTED with no remedy stated."
        return f"**Adjudication**: REFUTED \u2014 {text}"
    return f"**Adjudication**: {adjudication}"


def _append_adjudication_to_section(text: str, obligation_key: str,
                                     line: str) -> str | None:
    """Task 019 (requirement E.2, #150): insert `line` into the ONE
    section of `text` whose own `Obligation` field (or heading, the same
    fallback `parse_petitions` uses) normalises to `obligation_key` --
    never at the end of the whole file, since a file commonly carries more
    than one petition and the obligation being adjudicated need not be the
    last one filed. Mirrors `_sections`/`parse_petitions`'s own field
    parsing exactly, rather than re-deriving it, so a section this module
    parses as a valid petition is always the same section this function
    can find and edit.

    Returns the whole file's NEW text with the line appended just inside
    the matching section (after its own last field, before the next
    heading), or `None` when no section matches OR the matching section
    already carries an `Adjudication` field -- an adjudication already
    written to the tracked file is never overwritten or duplicated by a
    second call (idempotent by construction, not by a caller's own
    bookkeeping).
    """
    matches = list(_HEADING_RE.finditer(text))
    for i, m in enumerate(matches):
        start = m.start()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        section = text[start:end]
        fields: dict[str, str] = {}
        for fm in _FIELD_RE.finditer(section):
            fields.setdefault(fm.group(1).lower(), fm.group(2).strip())
        ptype = fields.get("type", "").strip().lower()
        if ptype not in PETITION_TYPES:
            continue
        heading_text = m.group(0).lstrip("#").strip()
        section_obligation = fields.get("obligation", "").strip() or heading_text
        if _normalize_obligation(section_obligation) != obligation_key:
            continue
        if fields.get("adjudication"):
            return None
        stripped = section.rstrip("\n")
        trailing = section[len(stripped):]
        new_section = stripped + "\n" + line + "\n" + trailing
        return text[:start] + new_section + text[end:]
    return None


def write_back_petition_adjudication(workspace: Path, obligation: str,
                                      adjudication: str,
                                      remedy: str = "", *,
                                      run=None) -> Path | None:
    """PRD requirement E.2 (task 019, #150): when review's own
    verdict (or the mid-run adjudication episode's) CONFIRMS or REFUTES a
    petition, write that call back into the section it was filed in --
    "the engine appends `**Adjudication**: CONFIRMED|REFUTED --
    <remedy>` to the petition's own section" -- so a reader of that
    petition's own filing sees the outcome without having to
    cross-reference `events.jsonl` or the run-scope adjudications store.

    `run` (task 065, requirement N.6, #150): ONLY `run.petitions_file` is
    searched/edited -- the workspace tree is never touched, matching
    `file_worker_petition`'s own run-dir write path -- because an
    obligation this engine build ever files now lands there, never in a
    tracked `<wave>-petitions.md` file (N.6: "the engine stops writing
    petitions into the tree"). An obligation whose only filing is a
    WORKSPACE file (a pre-committed `v0.21-petitions.md`, or one an OLDER
    engine build wrote during this same run) is a deliberate no-op here:
    the run-scope JSON store (`record_confirmed_adjudications`/`record_
    refuted_adjudications`) already carries that adjudication
    authoritatively, and this function's whole job is a human-readable
    MIRROR, never the record of truth -- so `None` names nothing broken.

    Task 008 (requirement H, this wave): `run=None` used to search every
    `<wave>-petitions.md` file `discover_petition_files` finds under
    `workspace` and edit whichever one matched -- the exact defect PRD
    finding B8 observed ("calling the shipped `write_back_petition_
    adjudication` without `run` appends ... into a workspace `artifacts/
    reports` petition"). That workspace search-and-edit fallback is
    retired outright: called without a run handle, this function now
    performs a documented no-op -- it returns `None` immediately, before
    touching a single file under `workspace` at all, and
    `artifacts/reports/` is left byte-identical no matter what obligation
    or adjudication is named.

    Searches for the ONE section whose obligation normalises the same
    way, and appends the adjudication line inside that section
    (`_append_adjudication_to_section`). Returns the `Path` written on
    success, `None` when nothing matched, the section already carried an
    `Adjudication` field (this call is then a deliberate no-op, never a
    silent overwrite), the file could not be re-written (a read-only
    mount), or -- since this task -- `run` is `None`.

    `adjudication` values other than `"CONFIRMED"`/`"REFUTED"` are also a
    no-op -- this function is a filter over an already-validated payload
    field exactly the way `record_confirmed_adjudications`'s own docstring
    describes itself, never a second schema validator.
    """
    if adjudication not in ("CONFIRMED", "REFUTED"):
        return None
    if not isinstance(obligation, str) or not obligation.strip():
        return None
    if run is None:
        # Requirement H: no workspace-tree fallback at all -- a documented
        # no-op, `artifacts/reports/` left byte-identical.
        return None
    key = _normalize_obligation(obligation)
    line = _adjudication_line(adjudication, remedy)
    run_path = _run_petitions_file(run)
    if run_path is None:
        return None
    try:
        run_text = run_path.read_text()
    except OSError:
        return None
    updated = _append_adjudication_to_section(run_text, key, line)
    if updated is None:
        return None
    try:
        run_path.write_text(updated)
    except OSError:
        return None
    return run_path


def duplicate_petition_obligations(workspace: Path, run=None) -> list[dict]:
    """Every normalised obligation with MORE THAN ONE filed petition section
    across every `<wave>-petitions.md` file under `workspace` --
    `docs/petition-format.md`'s own rule, stated once and covering both
    named cases at once: "Filing a second petition against an obligation
    that already has one -- regardless of whether the first was
    adjudicated yet -- is a duplicate" AND "[t]he same rule covers
    re-filing an obligation whose petition was already REFUTED". Both are
    the identical structural fact -- more than one petition section for
    the same obligation -- so ONE scan finds both; a caller only needs to
    look at whether any filing in the group is `REFUTED` to tell which
    sentence of the docs it is (see `duplicate_petition_findings` below).

    This is purely structural (counting sections, comparing normalised
    obligation text) -- no review judgement call is needed to know it is
    true, which is exactly why the engine can detect and enforce it
    directly (task 012, requirement C.1, #112) rather than leaving it to
    a run's own prose describing what it filed.

    `run` (optional, default `None`, task 065, requirement N.6, #150):
    when given, `run.petitions_file`'s own filed petitions are folded
    into the same scan -- a duplicate spanning the workspace's tracked
    file and the run dir's own file (e.g. an OLDER engine build's
    workspace filing re-filed by THIS build into the run dir) is caught
    exactly like one confined to either source alone. `run=None` (every
    pre-existing caller) scans the workspace only.

    Returns one dict per violated obligation: `{"obligation": <the first
    filing's own obligation text>, "filings": [every petition dict for it,
    filing order]}`. Empty when every obligation across every file has at
    most one filing -- the overwhelming common case.
    """
    grouped: dict[str, list[dict]] = {}
    first_text: dict[str, str] = {}
    for path in discover_petition_files(workspace):
        try:
            text = path.read_text()
        except OSError:
            continue
        for p in parse_petitions(text):
            key = _normalize_obligation(p["obligation"])
            grouped.setdefault(key, []).append(p)
            first_text.setdefault(key, p["obligation"])
    run_text = _read_run_petitions_text(run)
    if run_text:
        for p in parse_petitions(run_text):
            if "id" in p:
                continue   # a record's own section: two tasks may share one
            key = _normalize_obligation(p["obligation"])
            grouped.setdefault(key, []).append(p)
            first_text.setdefault(key, p["obligation"])
    return [
        {"obligation": first_text[key], "filings": filings}
        for key, filings in grouped.items()
        if len(filings) > 1
    ]


def duplicate_petition_findings(workspace: Path, run=None) -> list[dict]:
    """One `severity: "blocking"` finding, shaped exactly like
    `engine.findings.FINDING_SCHEMA` (`severity`/`curable`/`clause`/
    `evidence`), per obligation `duplicate_petition_obligations` flags.
    This is the engine's own deterministic report of the violation --
    `LoopSupervisor._review_findings_channel` appends this list to
    whatever findings review's own sidecar carries, so a duplicate or a
    re-filed-REFUTED petition is a blocking finding on the engine/prompt
    surface unconditionally, never dependent on review's own prose having
    mentioned it (task 012, requirement C.1, #112 -- the docs/petition-
    format.md rule enforced, not merely restated).

    `curable` is always `True`: a fresh worker attempt that simply removes
    the extra filing (or never files a second one) changes this finding's
    truth value on the next pass -- unlike the incurable facts requirement
    B is about, this is a self-inflicted, fully fixable procedural error.

    Task 031 (PRD requirement E.2, #171) adds `cured_when`: every curable
    blocking finding needs one now, engine-authored findings included --
    this one names the fix in the same terms `evidence` already does
    (leave exactly one filing for the obligation on disk).

    `run` (optional, default `None`, task 065, requirement N.6, #150):
    passed straight through to `duplicate_petition_obligations` so a
    duplicate spanning the run dir's own petitions file is caught too.
    """
    out = []
    for dup in duplicate_petition_obligations(workspace, run=run):
        n = len(dup["filings"])
        refuted = any(f["adjudication"] == "REFUTED" for f in dup["filings"])
        if refuted:
            evidence = (
                f"{n} petitions filed for the same obligation, and an "
                "earlier filing was already adjudicated REFUTED -- "
                "docs/petition-format.md: re-filing a REFUTED petition "
                "against the same obligation is a duplicate, a blocking "
                "finding, not a second hearing.")
        else:
            evidence = (
                f"{n} petitions filed for the same obligation -- "
                "docs/petition-format.md: a petition may be filed once "
                "per obligation; filing a second one is a duplicate, a "
                "blocking finding.")
        out.append({
            "severity": "blocking",
            "curable": True,
            "clause": dup["obligation"],
            "evidence": evidence,
            "cured_when": (
                "exactly one petition filing remains on disk for this "
                "obligation, with no re-filed REFUTED duplicate beside it"),
        })
    return out


def duplicate_petitions_review_context(workspace: Path, run=None) -> str:
    """The review-prompt context block naming every duplicate/re-filed
    petition the engine has already detected and turned into a blocking
    finding (`duplicate_petition_findings`) -- the prompt half of the
    engine/prompt surface task 012 puts this detection on. Tells review
    the finding is already recorded engine-side (so review does not need
    to -- and must not -- treat any of these obligations as newly
    eligible for a fresh CONFIRMED/REFUTED call) rather than leaving
    review to notice the duplicate on its own. Returns '' when none exist
    (the common case).

    `run` (optional, default `None`, task 065, requirement N.6, #150):
    passed straight through to `duplicate_petition_obligations`.
    """
    dupes = duplicate_petition_obligations(workspace, run=run)
    if not dupes:
        return ""
    lines = [
        "\n## Duplicate or re-filed petitions detected (task 012, "
        "requirement C.1, #112)\n",
        ("The engine has already detected the following obligation(s) with "
         "more than one filed petition under this workspace's "
         "`artifacts/reports/*-petitions.md` files, and has already "
         "recorded each as a BLOCKING finding in this run's findings "
         "channel per `docs/petition-format.md` (a petition may be filed "
         "once per obligation; re-filing one already adjudicated REFUTED "
         "is the same violation). Do not adjudicate any of these "
         "obligations as newly CONFIRMED/REFUTED -- the duplicate filing "
         "itself is the finding.\n"),
    ]
    for dup in dupes:
        lines.append(
            f"\n- **Obligation**: {dup['obligation']} "
            f"({len(dup['filings'])} filings)\n")
    return "".join(lines)


_TASK_NAMED_RE = re.compile(r"^task\s+([^\s:]+)(?::|\s|$)")


def _task_named_by(norm: str) -> "str | None":
    """The task id a normalised obligation opens with -- `task <id>: <title>`,
    the shape `task_petition_obligation` files under -- or `None` for one that
    names no task (a requirement or a clause). Punctuation around the id
    (`task 1, ...`, `task 1's ...`) is no part of it. Given the text as
    `_as_written` returns it, the id keeps its own capitals."""
    match = _TASK_NAMED_RE.match(norm)
    if match is None:
        return None
    name = re.sub(r"['\u2019]s$", "", match.group(1).rstrip(".,;)]"),
                  flags=re.IGNORECASE)
    return name.strip("`*\"'()[]") or None


def task_named_by(obligation: str, task_ids) -> "str | None":
    """The task of `task_ids` that an obligation opens with, or None."""
    name = _task_named_by(_as_written(obligation))
    return name if name in task_ids else None


def _as_written(text: str) -> str:
    """`text` with the word `task` at its opening in lower case and the rest
    as it stands, for reading a task id: two ids of one plan may differ in
    nothing but their capitals, which `_normalize_obligation` drops."""
    text = text.strip()
    return re.sub(r"^task(?=\s)", "task", text, flags=re.IGNORECASE)


def _name_different_tasks(a: "str | None", b: "str | None") -> bool:
    """Two obligations that each open on a task id, and not the same one, are
    different obligations whatever their text shares. A remedy cure's own
    petition is filed as `Task cure-01-01: Task 001: <title>` (the cure is
    titled with the obligation it remedies), so the ORIGINAL `Task 001: ...`
    obligation is a substring of it: without this rule that one ruling
    retired the cure's petition from the open list, and the cure's `remedyFor`
    read as the next cure already being in the plan (PRD v0.42 B.2)."""
    return a is not None and b is not None and a != b


def _obligation_confirmed(obligation: str, confirmed: set[str]) -> bool:
    """Whether `obligation` (a petition's own free-text `Obligation`
    field) matches an already-run-scope-CONFIRMED obligation, using the
    same normalised substring-either-direction rule
    `downgrade_confirmed_findings` applies to a finding's `clause` -- the
    two channels (a petition's `Obligation`, a finding's `clause`) rarely
    agree on exact wording, so an exact-string comparison would silently
    fail to exclude the very obligation `record_confirmed_adjudications`
    just recorded.

    #209 §5: `confirmed` is whichever set the CALLER holds -- the CONFIRMED
    set (`confirmed_obligations`, an exemption) or the SETTLED one
    (`settled_obligations`, CONFIRMED+REFUTED, suppression only). The rule
    itself is unchanged and deliberately so; substring-either-direction with
    no minimum length is exactly what makes a settled obligation retire
    together with a truncated wording of itself, which is the shape #209 §5
    measured (one ledger entry carried a hard-wrapped `**Obligation**:`
    field cut at its first line, the workspace filing carried the full
    text)."""
    clause = _normalize_obligation(obligation)
    named = _task_named_by(clause)
    return bool(clause) and any(
        (clause in c or c in clause)
        and not _name_different_tasks(named, _task_named_by(c))
        for c in confirmed)


def open_unconfirmed_petitions(workspace: Path, run=None, *,
                                contract_text: str = "",
                                tasks: list[dict] | None = None) -> list[dict]:
    """Every OPEN petition under `workspace` (`open_petitions_in_workspace`)
    MINUS whatever a run-scope adjudication (`settled_obligations`) already
    settled -- the exact filter `petitions_review_context` below applies
    before rendering its prompt block, extracted here so a SECOND caller
    can reuse it without re-deriving the rule
    (fact 16/#65): `LoopSupervisor._maybe_run_midrun_adjudication_episode`
    (task 005, requirement A.2, #114) scopes its bounded episode to
    exactly this list -- the same 'genuinely still open' set review's own
    prompt already restricts itself to, so the episode never re-asks
    review to adjudicate an obligation already adjudicated at run scope.

    #209 §5: that filter reads `settled_obligations` (CONFIRMED **and**
    REFUTED), not `confirmed_obligations` (CONFIRMED only, the exemption
    reader). It used to read the latter, which is why a REFUTED obligation
    was re-presented as OPEN to every later review pass and re-argued from
    scratch -- 13 `petition_refuted` events for 3 ledger entries over 6
    review passes in the `deck-phase4` run. This is the ONE read site that
    changed; nothing downstream of it treats a REFUTED entry as an
    exemption, and the entry itself is not deleted -- retirement means "not
    re-presented in the OPEN block", so the ledger row, its remedy, its
    `petition_refuted` event and the run record's rendering of all three are
    byte-identical to before.

    `run=None` (every caller that existed before this task) returns
    exactly `open_petitions_in_workspace(workspace)`, unfiltered and
    byte-for-byte unchanged.

    `contract_text`/`tasks` (task 018, requirement E.1, #150) are passed
    straight through to `open_petitions_in_workspace` -- see its own
    docstring for what each scopes. Both default to the same
    backward-compatible values (`""`/`None`) that function itself
    defaults to.

    Task 065 (requirement N.6, #150): `run` is now ALSO passed through to
    `open_petitions_in_workspace`, so a petition this run's own engine
    filed into `run.petitions_file` (never the workspace tree) is
    surfaced here too, before the settled filter below runs. `run=None`
    still means "no run-dir file to read", so the byte-for-byte claim
    above holds.
    """
    petitions_list = open_petitions_in_workspace(
        workspace, contract_text=contract_text, tasks=tasks, run=run)
    read_tasks = getattr(run, "read_tasks", None)
    if petitions_list and callable(read_tasks):
        # v0.46: a ruling or `answer --replan` closed it on its record
        closed = {r["id"] for r in read_tasks().get(PETITIONS_KEY) or []
                  if r["state"] != PETITION_OPEN}
        petitions_list = [p for p in petitions_list
                          if p.get("id") not in closed]
    if run is not None and petitions_list:
        # #209 §5: `settled_obligations`, not `confirmed_obligations` -- an
        # obligation review already RULED ON is no longer genuinely open
        # whichever way it ruled, and a REFUTED one has no other way to stop
        # being re-presented (its workspace filing's own `Adjudication`
        # field is unwritable by the engine -- task 008, requirement H). The
        # membership test stays `_obligation_confirmed` verbatim: it is a
        # pure fuzzy match over a caller-supplied set, and this is
        # deliberately the SAME rule the CONFIRMED half has always used
        # (fact 16/#65 -- one rule, one place), which is also what makes the
        # truncated wording of an obligation retire together with its full
        # one. Suppression is not exemption: the entry still exempts nothing
        # (see `settled_obligations`), and it stays fully recoverable from
        # the ledger, `run-record.json` and `run-record.md`.
        settled, tampered = settled_obligations(run)
        if not tampered and settled:
            petitions_list = [
                p for p in petitions_list
                if not _obligation_confirmed(p["obligation"], settled)
            ]
    return petitions_list


# PRD v0.28 requirement C.1/C.2 (#276): the remedy-shape rule every prompt
# built for a petition adjudication states -- `petitions_review_context`'s
# 'Open impossibility petitions' block (ordinary run-ending review) and
# `LoopSupervisor._midrun_adjudication_extra` (the bounded mid-run episode)
# both render it verbatim. Its presence in a prompt's extra block is also
# what keeps review.md's own adjudication-only block (`ADJUDICATION_ONLY_
# BEGIN`/`_END` below) in the rendered prompt: a review prompt with no open
# petition carries neither.
REMEDY_SHAPE_RULE = (
    "On a `substance` remedy (PRD v0.28 requirement C.1/C.2, #276), write "
    "it in this exact shape: your evidence first, then a literal, "
    "case-insensitive `Done when:` or `Cured when:` marker, then at most 5 "
    "checkable completion criteria. Only the text after the marker folds "
    "into the cure task's bounded success criteria; text before it never "
    "does. Prose criteria after the marker are counted by their sentences "
    "and exceeding that 5-clause bound is refused on this contract ladder "
    "and must be rewritten, never silently truncated; a remedy with no "
    "marker at all is refused the same way. A MARKED list is the one "
    "exception (PRD v0.43 A.6): when every line after the marker opens "
    "with `1.`, `1)`, `-` or `*` followed by its text, each line is one "
    "criterion, and a list longer than 5 is accepted -- the engine cuts it "
    "into consecutive cure tasks of at most 5 items each, chained so each "
    "starts after the one before, and hands the failed task's dependents "
    "to the last of them. A marker with nothing after it is refused.")

# PRD v0.45 E.3: what a judge is asked to say on a CONFIRMED entry, in the
# words of `prompts/review.md`; every prompt built for a petition adjudication
# states it. It is advice: an entry without the text settles all the same.
CONFIRMED_REASON_RULE = (
    "On every `CONFIRMED` entry, write `reason`: one or two sentences that "
    "say why the obligation cannot be met as written and exactly what your "
    "ruling settles. The verifier of the petition's task is shown that text.")

# The delimiters of a shipped template's adjudication-only block. Text
# between them reaches a rendered prompt only when that prompt is built for
# a petition adjudication (its extra block carries `REMEDY_SHAPE_RULE`);
# otherwise `render_adjudication_only_blocks` drops it, delimiters and all.
ADJUDICATION_ONLY_BEGIN = "<!-- petition-adjudication-only -->"
ADJUDICATION_ONLY_END = "<!-- /petition-adjudication-only -->"
_ADJUDICATION_ONLY_RE = re.compile(
    re.escape(ADJUDICATION_ONLY_BEGIN) + r"\n?(.*?)"
    + re.escape(ADJUDICATION_ONLY_END) + r"\n?", re.S)


def render_adjudication_only_blocks(template: str, extra: str) -> str:
    """Resolve every adjudication-only block in `template`: keep its body
    (delimiters stripped) when `extra` -- the prompt's own appended context
    -- carries `REMEDY_SHAPE_RULE`, i.e. the prompt is built for a petition
    adjudication; drop the block whole otherwise. A template with no block
    is returned unchanged."""
    adjudicating = REMEDY_SHAPE_RULE in (extra or "")
    return _ADJUDICATION_ONLY_RE.sub(
        (lambda m: m.group(1)) if adjudicating else "", template)


def petitions_review_context(workspace: Path, run=None, *,
                              contract_text: str = "",
                              tasks: list[dict] | None = None) -> str:
    """Render the review-prompt context block for every OPEN petition
    found under `workspace` -- the same treatment
    `LoopSupervisor._operator_amendment_review_context` gives operator
    rulings: a named heading, instructions on what review must do with
    each item, then one entry per petition. Returns '' when nothing is
    open (the common case -- most waves file no petitions at all), so
    review prompts are unaffected until a petition actually exists.

    `run` (optional, default `None`) is the run-scope handle whose
    adjudication record this call consults before rendering: an obligation
    already ADJUDICATED at run scope -- CONFIRMED or REFUTED (PRD
    requirement C.4 -- 'a CONFIRMED petition removes its obligation from
    the blocking set' for the REST OF THE RUN, not just the review pass
    that confirmed it; #209 §5 for the REFUTED half) -- is no longer
    genuinely OPEN, so re-issuing a 'MUST
    adjudicate' instruction naming it on every later review pass would
    either waste a rehearing on an already-settled fact or invite review
    to flip an earlier call back open -- neither of which requirement
    C.4 permits. Passing `run=None` (every pre-existing caller) keeps
    this function's behaviour byte-for-byte unchanged. A tampered record
    (`settled_obligations` returning `tampered=True`) is treated as an
    EMPTY settled set: fail towards surfacing the obligation again for
    a fresh adjudication, never towards trusting a record that might
    have been edited to manufacture a false exemption -- or, for the
    REFUTED half, edited to keep a still-open obligation out of review's
    prompt.

    Suppressing a REFUTED obligation here grants it nothing: the settled
    set is a rendering filter, not an exemption (see `settled_obligations`),
    and `adjudicated_petitions_review_context` below still renders the
    CONFIRMED entries as settled history in the same prompt.

    `contract_text`/`tasks` (task 018, requirement E.1, #150), passed
    through to `open_unconfirmed_petitions`/`open_petitions_in_workspace`,
    default the same backward-compatible way.
    """
    petitions = open_unconfirmed_petitions(
        workspace, run, contract_text=contract_text, tasks=tasks)
    if not petitions:
        return ""
    lines = [
        "\n## Open impossibility petitions (task 010, requirement C, #112)\n",
        ("The following impossibility petition(s) (see "
         "`docs/petition-format.md`) are OPEN -- nobody has adjudicated "
         "them yet. For EACH one listed below, your verdict MUST "
         "adjudicate it either `CONFIRMED` (the obligation genuinely "
         "cannot be satisfied as written; it becomes a disclosed residual "
         "for the rest of the run, and every later approach inherits the "
         "adjudication) or `REFUTED` (state CONCRETELY what would satisfy "
         "the obligation -- a vague or missing remedy is not a valid "
         "REFUTED adjudication). " + CONFIRMED_REASON_RULE + " "
         + REMEDY_SHAPE_RULE + " Carry "
         "your adjudications in your verdict "
         "payload's `petition_adjudications` field, one entry per "
         "petition, each naming the obligation and your CONFIRMED/REFUTED "
         "call (and, for CONFIRMED, the reason; for REFUTED, the remedy). "
         "A duplicate filing against "
         "an obligation that already has one, or a re-filed petition whose "
         "earlier filing was REFUTED, is itself a BLOCKING finding, not a "
         "second hearing.\n"),
    ]
    for p in petitions:
        lines.append(
            f"\n- **Obligation**: {p['obligation']}\n"
            f"  **Type**: {p['type']}\n"
            f"  **Evidence**: {p['evidence']}\n")
    return "".join(lines)


# ---------------------------------------------------------------------------
# Task 011 (requirement C.3, #112): run-scope persistence of CONFIRMED
# adjudications, tamper-evident against the worker.
# ---------------------------------------------------------------------------

# The `events.jsonl` event types this layer writes. Together with the
# root-owned record write (`privsep.write_root_owned_json`) and the
# engine-memory-only MAC key below, these are the independent artifacts a
# forged adjudication would have to line up.
ADJUDICATIONS_RECORDED_EVENT = "petition_adjudications_recorded"
ADJUDICATIONS_TAMPERED_EVENT = "petition_adjudications_tampered"
ADJUDICATIONS_UNAUTHENTICATED_EVENT = "petition_adjudications_unauthenticated"

# Task 007 (requirement B, #114): the REFUTED counterpart's event type.
# Unlike CONFIRMED, a REFUTED adjudication is never persisted at run scope
# as an exemption (`docs/petition-format.md`: "is not something a later
# approach inherits") -- there is nothing here for a later approach to
# read back and no MAC to authenticate, because nothing downstream ever
# TRUSTS this event the way `confirmed_obligations` is trusted to grant an
# exemption. It exists purely so "what would satisfy the obligation" is
# not lost the moment the adjudicating iteration ends, for the common case
# (task 007) where the REFUTED entry names an obligation with no matching
# `petitioned` task at all -- a worker's own mid-run declaration
# (`file_worker_petition`, task 005 PART 1) never moves the task off its
# ordinary status, so `apply_refuted_petition_adjudications`'s tasks.json
# mutation (scoped to `petitioned` tasks only, task 010/C.2) has nothing to
# touch and the remedy would otherwise vanish unrecorded.
PETITION_REFUTED_EVENT = "petition_refuted"

# #209 defect 4: the witness line for the OTHER thing a REFUTED entry's
# remedy now produces -- one cure task, inserted through the same
# `state.insert_cure_tasks` call review's own cure pass makes
# (`refuted_remedy_cure_findings` below decides, `LoopSupervisor._insert_
# refuted_remedy_tasks` writes and emits). Until this change the remedy
# reached the plan nowhere at all: the `substance` branch of `apply_refuted_
# petition_adjudications` moved the petitioned task to `failed`, whose only
# legal successor is `skipped` (`transitions.TASK_STATUS_TABLE`), so the
# remedy sat in `validationNotes` on a task nothing could ever retry while
# every dependent of it was doomed. Dotted and past-tense because that is
# the shape of every event added since `task.dependency_edge_rejected`;
# `PETITION_REFUTED_EVENT` above is the family's last flat-snake name and
# is not extended. Payload `approach`, `obligation`, `taskId`, `finding` --
# and it is deliberately NOT a cure-pass counter increment, so it can never
# spend `JobConfig.cure_pass_ceiling` out from under review's or the gate's
# own cure pass.
PETITION_REMEDY_TASK_EVENT = "petition.remedy_task_inserted"

# Where a per-run MAC key MAY be persisted so that a record written by an
# earlier engine episode still authenticates after a restart: a directory
# OUTSIDE the (agent-owned) run dir, root-owned mode 0700, holding
# root-owned mode 0600 key files. `$RALPHD_RUN_SECRETS_DIR` overrides the
# default for an operator who wants the store on a root-only tmpfs.
RUN_SECRETS_DIR_ENV = "RALPHD_RUN_SECRETS_DIR"
DEFAULT_RUN_SECRETS_DIR = Path("/var/lib/ralphd/run-secrets")

def _normalize_obligation(obligation: str) -> str:
    """Case/whitespace-insensitive key for matching an obligation string
    against itself across the two independent free-text channels
    (a petition's own `Obligation` field, a finding's `clause`) that both
    name the same PRD requirement/DoD item in slightly different words."""
    return " ".join(obligation.split()).strip().lower()


def _canonical(entries: list[dict]) -> str:
    """Canonical JSON over `entries` (sorted keys, no incidental
    whitespace) so two semantically identical entries lists always hash
    the same regardless of dict ordering."""
    return json.dumps(entries, sort_keys=True, separators=(",", ":"))


def _adjudications_digest(entries: list[dict]) -> str:
    """An UNKEYED digest over `entries`, kept as a human/debug-readable
    field of the record. It is deliberately NOT the tamper check on its
    own: an unkeyed digest stored in the same file as the data it covers
    is recomputable by anyone who can write the file, so a worker-phase
    edit that also recomputes it would go unnoticed. The two checks that
    actually carry the property are `_adjudications_mac` (keyed, over a
    per-run secret the record does not contain) and the `events.jsonl`
    witness (`ADJUDICATIONS_RECORDED_EVENT`) -- see
    `read_confirmed_adjudications`."""
    return hashlib.sha256(_canonical(entries).encode("utf-8")).hexdigest()


@dataclass
class _Authority:
    """The engine process's own authority over one run's adjudication
    record: the MAC key, the MAC of the last write the engine itself made
    (an in-memory witness no other process can reach, let alone rewrite),
    and whether tampering has been detected in this episode (sticky)."""

    key: bytes
    last_mac: str | None = None
    tampered: bool = False


# Per-run authorities, held ONLY in this process's memory, keyed by run
# root. This is the primary home of the MAC key: a worker iteration is a
# separate process, so even at the identical uid (the documented
# single-uid degrade, which is also every test in this repo) it cannot
# read the key out of the engine's address space -- and there is no file
# under the agent-OWNED run dir for it to read the key out of either,
# which is precisely what attempt 2 got wrong.
_AUTHORITIES: dict[str, _Authority] = {}


def _authority_id(run) -> str:
    return str(Path(run.root))


def key_store_dir() -> Path | None:
    """The directory a per-run MAC key MAY additionally be persisted in so
    that a record written by an earlier engine EPISODE still authenticates
    after a restart -- or None when there is none and the key is
    memory-only for the episode.

    Never inside the run dir: the run directory is agent-owned, which is
    what makes every file in it replaceable at the agent uid whether the
    file itself is root-owned or not (the reason attempt 2's
    `run.root/petition-adjudications.key` was not a secret).
    `$RALPHD_RUN_SECRETS_DIR` names the store explicitly (an operator
    putting it on a root-only tmpfs -- a store the agent uid can read is
    the operator's own trade-off, see the module docstring); otherwise it
    exists exactly when the uid boundary does (`privsep.separated()`),
    where `/var/lib/ralphd/run-secrets` is chowned/chmod'd root-owned
    0700 -- neither readable nor replaceable at the agent uid -- by
    `privsep.protect_run_secrets_dir()` at container startup and again,
    self-healingly, by every `_persist_key` write.

    That chown is load-bearing and not merely defensive: on the layout
    `cli.main._bind_run_secrets_mount` actually builds, this path is a
    BIND MOUNT of a host directory that `mkdir`'d agent-owned (whatever
    uid that ran `ralphctl start`/`resume` -- the agent's own uid on the
    standard configuration), so "its PARENT is root-owned" (true of
    `/var/lib/ralphd`, created root-owned at runtime -- by the docker
    daemon materialising this very mount point, or by
    `provision_control_credentials()`'s own `mkdir`; it is in no image,
    see that function's docstring) says nothing about the MOUNT POINT
    itself, which
    chmod alone cannot fix (chmod never changes an owner). Measured live
    (PRD requirement C, #202's third instance) against a run this build
    predates: the store directory was owned by the agent's own uid inside
    the container -- traversable, listable and writable -- exactly the
    ancestor-replaceable hole B.1 closed for the task record, one level
    up from where this docstring used to claim protection already held.
    Every ancestor above the mount point in turn -- `/var/lib/ralphd`,
    `/var/lib`, `/var`, `/` -- measures root:root mode 0755 and
    unmodifiable at the agent uid (`tests/test_run_secrets_key_store_
    docker.py`, walked all the way to the container root per STEER 002's
    generalised rule that a protected path is only as protected as its
    least-protected ancestor). Only the upper three are base-image
    directories; `/var/lib/ralphd` is runtime-created root-owned, with the
    umask caveat `privsep.provision_control_credentials()`'s docstring
    records (task 019). With no boundary and no override there is NO on-disk key
    at all: a later episode then cannot authenticate an earlier episode's
    record and treats it as empty (fail closed), which is the documented
    degrade.
    """
    override = os.environ.get(RUN_SECRETS_DIR_ENV)
    if override:
        return Path(override)
    from ralphd.engine import privsep
    if privsep.separated():
        return DEFAULT_RUN_SECRETS_DIR
    return None


def _stored_key_path(run) -> Path | None:
    """This run's key file inside `key_store_dir()`, named by a digest of
    the run root (the store names no run paths), or None when there is no
    store."""
    store = key_store_dir()
    if store is None:
        return None
    return store / stored_key_filename(_authority_id(run))


def stored_key_filename(run_root: str) -> str:
    """The file name `_stored_key_path` gives the key of a run whose root
    is `run_root` -- a digest of the root path, so the store itself names
    no run paths.

    Public because a HOST-side surface has to look for exactly this file
    without importing the private path builder: `ralphctl status` reports
    whether the run's key is actually THERE (task 020's rejection: the
    directory merely existing is not the same condition), and the host
    knows the run root only as the container path the run dir is bound at.
    """
    ident = hashlib.sha256(str(Path(run_root)).encode("utf-8")).hexdigest()
    return f"{ident[:32]}.key"


def _decode_key_material(material: bytes) -> bytes:
    """Decode what `_persist_key` wrote. The store holds the key HEX
    encoded (64 ASCII hex digits for the 32 raw bytes) precisely so that
    reading it can be whitespace-tolerant without ever being
    whitespace-DESTRUCTIVE: a raw random 32-byte key whose first or last
    byte happens to be an ASCII whitespace byte (`\\n`, `\\t`, ` `, `\\r`,
    `\\x0b`, `\\x0c` -- about a 1-in-22 chance per minted key) came back
    from `.strip()` short, so the later episode rebuilt a DIFFERENT key,
    the keyed MAC mismatched and the run's own CONFIRMED record was read
    as tampered/empty (#112, requirement C.4: the exclusion must hold for
    the rest of the run, not for 95% of runs). Bytes that are not a pure
    even-length ASCII hex string are returned unchanged, so a key file
    written by an earlier (raw-bytes) engine build still authenticates."""
    try:
        text = material.decode("ascii")
    except UnicodeDecodeError:
        return material
    if len(text) < 2 or len(text) % 2 or any(
            c not in "0123456789abcdefABCDEF" for c in text):
        return material
    try:
        return bytes.fromhex(text)
    except ValueError:  # pragma: no cover - guarded by the check above
        return material


def _read_key_material(path: Path) -> bytes | None:
    """The stripped bytes of `path`, or None when it cannot be read or is
    empty. Never raises: an unreadable key file is the fail-closed
    degrade, not an error."""
    try:
        material = path.read_bytes().strip()
    except OSError:
        return None
    return material or None


def _read_stored_key(run) -> bytes | None:
    """This run's persisted key, or None when there is no store, no key in
    it, or nothing readable there.

    Read at the engine's own effective uid FIRST -- that is the whole read
    for an operator's `$RALPHD_RUN_SECRETS_DIR` store (which the operator
    chose to make agent-readable) and for a key file an older,
    pre-boundary engine build wrote agent-owned. Under the uid boundary,
    though, the default store's key files are the ones `_persist_key`
    wrote inside `privsep.root_for_write()`: root-owned mode 0600, which
    the engine CANNOT open at its effective uid, because that uid is the
    agent's (`privsep.separate_engine_identity`: real+saved 0, effective
    agent) and that is exactly the property making the store a secret from
    every hat process. So the read is retried inside the same momentary
    raise back to root the WRITE already used -- symmetric with
    `_persist_key`, and needing no privilege the engine does not already
    hold (real and saved uid are 0 whenever `privsep.separated()` is
    True). Without that retry the key persisted by episode N was
    unreadable by episode N+1 in the ONLY configuration that persists one
    by default, so the store bought nothing: the later episode read its
    own run's CONFIRMED record as unauthenticated and fell back to empty
    (task 020's second rejection reproduced exactly this).
    """
    path = _stored_key_path(run)
    if path is None:
        return None
    material = _read_key_material(path)
    if material is None:
        from ralphd.engine import privsep
        if privsep.separated():
            with privsep.root_for_write():
                material = _read_key_material(path)
    if material is None:
        return None
    return _decode_key_material(material)


def _persist_key(run, material: bytes) -> None:
    """Best-effort copy of a freshly minted key into `key_store_dir()`:
    root-owned 0700 directory, root-owned 0600 file, written inside
    `privsep.root_for_write()`, HEX encoded (see `_decode_key_material`).
    A failure here is never fatal -- the key stays in memory, this episode
    authenticates its own writes as usual, and only cross-episode
    verification degrades (to fail-closed).

    The `os.chown(path.parent, 0, 0)` below is not redundant with
    `os.chmod` beside it (task 005, requirement C, #202's third
    instance): when `path.parent` is the default store, it is a bind
    mount whose HOST source `cli.main._bind_run_secrets_mount` created at
    whatever uid ran `ralphctl start`/`resume` -- the agent's own uid on
    the standard configuration, since there is no user-namespace remap
    here. `chmod` alone never changes an owner, so a mode-only fix left
    the agent as the mount point's OWNER, for whom owner permission bits
    are irrelevant. `privsep.protect_run_secrets_dir()` already does this
    chown once at container startup; repeating it here, on every write,
    is the identical self-healing discipline `_ensure_protected_tasks_dir`
    already applies to the task record's own directory, for the same
    reason: a resumed container's freshly re-created mount is agent-owned
    again until something re-asserts it."""
    path = _stored_key_path(run)
    if path is None:
        return
    from ralphd.engine import privsep
    override = os.environ.get(RUN_SECRETS_DIR_ENV)
    try:
        with privsep.root_for_write() as elevated:
            path.parent.mkdir(parents=True, exist_ok=True)
            if elevated and not override:
                os.chown(path.parent, 0, 0)
            os.chmod(path.parent, 0o700)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, material.hex().encode("ascii"))
            finally:
                os.close(fd)
            os.chmod(path, 0o600)
    except OSError:
        return


def _authority(run, create: bool = False) -> _Authority | None:
    """This run's authority: the one already held in this process's
    memory, else one rebuilt from the key store (a later episode of the
    same run), else -- only when `create` -- a freshly minted one. None
    means this process holds no key for the run, so nothing about the
    record can be authenticated at all; see
    `read_confirmed_adjudications`, which then reads it as empty."""
    ident = _authority_id(run)
    auth = _AUTHORITIES.get(ident)
    if auth is not None:
        return auth
    material = _read_stored_key(run)
    if material is None:
        if not create:
            return None
        material = secrets.token_bytes(32)
        _persist_key(run, material)
    auth = _Authority(key=material)
    _AUTHORITIES[ident] = auth
    return auth


def forget_run_authority(run) -> None:
    """Drop this run's in-memory authority -- exactly what an engine
    RESTART does to it for free. Exposed so a test can model a later
    episode honestly (the key store, if any, is all that survives)
    instead of pretending a process boundary it never crossed."""
    _AUTHORITIES.pop(_authority_id(run), None)


def _adjudications_mac(entries: list[dict], key: bytes) -> str:
    """A KEYED authentication tag over `entries` -- HMAC-SHA256 under the
    per-run key the engine's `_Authority` holds. This is what a
    worker-phase edit cannot reproduce: the key is in NO file under the
    run dir (it lives in the engine process's memory, plus -- where the
    uid boundary exists -- a root-owned store outside the run dir), so
    there is nothing in the tree a hat process can write for it to read
    the key out of."""
    return hmac.new(key, _canonical(entries).encode("utf-8"),
                     hashlib.sha256).hexdigest()


def _emit(run, type_: str, **data) -> None:
    """Best-effort `RunDir.emit` -- the witness/tamper events below are
    evidence, never load-bearing control flow, so a run object without an
    event log (a bare stub in someone else's test) costs nothing."""
    emit = getattr(run, "emit", None)
    if emit is None:
        return
    try:
        emit(type_, **data)
    except OSError:
        pass


def _witness_macs(run) -> list[str]:
    """Every MAC the engine has ANNOUNCED writing, oldest first, read off
    `events.jsonl` -- the independent witness that makes a coherent forgery
    require updating two artifacts the engine alone appends to, not one.
    The last entry is the MAC the record must currently carry."""
    from ralphd.engine.state import read_events
    macs = []
    for ev in read_events(Path(run.root), (ADJUDICATIONS_RECORDED_EVENT,)):
        mac = ev.get("mac")
        if isinstance(mac, str):
            macs.append(mac)
    return macs


def _tamper_already_witnessed(run) -> bool:
    """Whether tampering has ALREADY been detected in this run -- in this
    engine process's own memory (which nothing outside the process can
    reach) or, across episodes, in the run's event log. Detection is
    sticky by design: once the record has been edited by something other
    than its only writer, nothing later in the run can restore trust in it
    (a forger could otherwise tamper and then wait for the next legitimate
    review write to erase the evidence), and review keeps being told."""
    from ralphd.engine.state import read_events
    auth = _authority(run)
    if auth is not None and auth.tampered:
        return True
    return bool(read_events(Path(run.root), (ADJUDICATIONS_TAMPERED_EVENT,)))


def _flag_tampered(run, reason: str) -> bool:
    """Record the detection in this process's own authority (the sticky
    flag a forger cannot clear by rewriting a file) AND in `events.jsonl`
    (once -- `_tamper_already_witnessed` short-circuits every later read),
    then return True, the `tampered` half of
    `read_confirmed_adjudications`'s return."""
    auth = _authority(run)
    if auth is not None:
        auth.tampered = True
    _emit(run, ADJUDICATIONS_TAMPERED_EVENT, reason=reason)
    return True


def _judge_text(item: dict) -> str:
    """What the judge wrote on a CONFIRMED entry about its ruling, `''` when
    nothing: the entry's `reason` (`CONFIRMED_REASON_RULE`), else its
    `remedy`."""
    for name in ("reason", "remedy"):
        text = item.get(name)
        if isinstance(text, str) and text.strip():
            return text.strip()
    return ""


def settled_petitions_for_task(run, task_id) -> list[dict]:
    """PRD v0.45 E.3: the adjudicated entries that belong to the task
    `task_id`: the ones it filed, and the ones whose obligation names it
    (`_task_named_by`), which is all a record without a filing task can say.
    The id counts as it is written, capitals included. A tampered record has
    none."""
    entries, tampered = read_adjudications(run)
    wanted = str(task_id or "")
    if tampered or not wanted:
        return []
    return [
        e for e in entries
        if isinstance(e, dict) and isinstance(e.get("obligation"), str)
        and e.get("adjudication") in ("CONFIRMED", "REFUTED")
        and wanted in (
            str(e.get("task") or ""),
            _task_named_by(_as_written(e["obligation"])))]


def record_confirmed_adjudications(run, adjudications) -> None:
    """Persist every ADJUDICATED entry in `adjudications` (review's own
    `petition_adjudications` verdict field -- a list of
    `{"obligation": str, "adjudication": "CONFIRMED"|"REFUTED", ...}`
    dicts, already schema-checked by `contracts.validate_payload`) into
    `run.petition_adjudications_file` -- CONFIRMED and REFUTED alike, the
    REFUTED ones carrying review's `remedy` text, all under the ONE keyed
    MAC this module has always written. Under the same MAC, an entry says
    which task filed the petition (`task`) and, when CONFIRMED, what the
    judge wrote about it (`judgeText`); both are optional (PRD v0.45 E.3).
    Anything not shaped like a valid
    entry (no `obligation` string, an `adjudication` that is neither
    value) is silently skipped: this function is not a second schema
    validator -- fact 16/#65 -- it is a filter over an already-validated
    payload field.

    Why REFUTED entries live here too (approach 02 task 016, cure for
    task 002, review finding 2): this store is the run's ONE record of
    what review actually decided, and `run_record.build_petitions_section`
    renders it. When only CONFIRMED entries were persisted, a REFUTED
    adjudication -- and the remedy review stated for it -- never reached
    `run-record.json`/`run-record.md` at all. Persisting it changes
    nothing about EXEMPTIONS: `read_confirmed_adjudications` (and hence
    `confirmed_obligations`, `petitioned_task_accepted`,
    `downgrade_confirmed_findings`, `adjudicated_petitions_review_
    context`) filters this record down to `adjudication == "CONFIRMED"`
    entries after authenticating it, so a REFUTED entry in the store can
    never exempt an obligation, and a REFUTED adjudication is still "not
    something a later approach inherits" as an exemption
    (`docs/petition-format.md`).

    #209 §5 is the one further thing a REFUTED entry here does, and it is
    why `open_unconfirmed_petitions` is deliberately NOT in the list
    above: that reader goes through `settled_obligations` (CONFIRMED
    **and** REFUTED), so the entry also RETIRES its obligation's
    rehearing -- the filing stops being re-presented as OPEN to a later
    review pass. Suppression of a rehearing is not an exemption, so every
    exemption reader named above stays CONFIRMED-only; and it is not a
    deletion either -- this row, its `remedy` and its `petition_refuted`
    event all stay exactly as written, which is what `run_record.
    build_petitions_section` renders.

    Merges into whatever is already on disk keyed by normalised
    obligation text, rather than overwriting -- a later approach's review
    adjudicating a DIFFERENT petition must not erase an earlier approach's
    entries; this is the actual inheritance mechanism together
    with `petition_adjudications_file` never being one of the paths
    `LoopSupervisor._archive_approach` copies away. A no-op (no write at
    all) when nothing changes, so a review pass that adjudicates nothing
    never touches the file's mtime. An obligation already CONFIRMED in
    the store is never downgraded by a later REFUTED entry for the same
    obligation (a duplicate/stale re-adjudication): the CONFIRMED entry
    wins, which is also how `build_petitions_section` renders it.

    Callers: `LoopSupervisor` only, immediately after a review iteration's
    contract payload is parsed -- never a worker or review hat's own
    process. That is the tamper-evidence property PRD requirement C.3
    asks for: "review writes them" means the ENGINE writes them on
    review's behalf, because review's OWN spawned process runs at the
    identical dropped-to-agent uid a worker iteration does (`privsep.py`)
    and could not literally hold a privilege the worker lacks. The write
    itself goes through `privsep.write_root_owned_json` -- the same
    root-owned write task 105 gave `tasks.json`, so under the uid boundary
    the record is not writable by a hat at all -- and leaves THREE
    coherent artifacts behind: the record, its keyed MAC (over a key no
    file under the run dir contains -- `_authority`), and an
    `ADJUDICATIONS_RECORDED_EVENT` witness line in `events.jsonl`, whose
    MAC the engine also remembers in memory for the episode.

    A record found tampered is NOT merged forward: it is dropped in favour
    of the entries being written now (fail closed, never carry an
    untrusted exemption), while the sticky tamper event keeps the finding
    alive for the rest of the run.
    """
    if not adjudications:
        return
    from ralphd.engine import privsep
    existing, tampered = read_adjudications(run)
    if tampered:
        existing = []
    by_key = {_normalize_obligation(e["obligation"]): e for e in existing
              if isinstance(e, dict) and isinstance(e.get("obligation"), str)}
    filed_by = {_normalize_obligation(p["obligation"]): p["task"]
                for p in parse_petitions(_read_run_petitions_text(run))
                if p.get("task")}
    changed = False
    for item in adjudications:
        if not isinstance(item, dict):
            continue
        adjudication = item.get("adjudication")
        if adjudication not in ("CONFIRMED", "REFUTED"):
            continue
        obligation = item.get("obligation")
        if not isinstance(obligation, str) or not obligation.strip():
            continue
        key = _normalize_obligation(obligation)
        entry = {"obligation": obligation.strip(),
                 "adjudication": adjudication}
        prior = by_key.get(key) or {}
        task = filed_by.get(key) or prior.get("task")
        if task:
            entry["task"] = task
        if adjudication == "REFUTED":
            remedy = item.get("remedy")
            entry["remedy"] = remedy.strip() if isinstance(remedy, str) else ""
            if prior.get("adjudication") == "CONFIRMED":
                # A CONFIRMED exemption is never downgraded by a later or
                # duplicate REFUTED entry for the same obligation.
                continue
        else:
            text = _judge_text(item) or (
                prior.get("judgeText")
                if prior.get("adjudication") == "CONFIRMED" else None)
            if text:
                entry["judgeText"] = text
        if by_key.get(key) != entry:
            by_key[key] = entry
            changed = True
    if not changed:
        return
    entries = sorted(by_key.values(), key=lambda e: e["obligation"])
    auth = _authority(run, create=True)
    assert auth is not None  # create=True always yields one
    mac = _adjudications_mac(entries, auth.key)
    doc = {"entries": entries,
           "digest": _adjudications_digest(entries),
           "mac": mac}
    Path(run.root).mkdir(parents=True, exist_ok=True)
    privsep.write_root_owned_json(run.petition_adjudications_file, doc)
    auth.last_mac = mac
    _emit(run, ADJUDICATIONS_RECORDED_EVENT, mac=mac, entries=len(entries))


def read_adjudications(run) -> tuple[list[dict], bool]:
    """`(entries, tampered)` -- EVERY adjudicated entry the store holds,
    CONFIRMED and REFUTED alike (the REFUTED ones with their `remedy`),
    authenticated by exactly the same checks
    `read_confirmed_adjudications` documents below; this is that
    function's own body, and `read_confirmed_adjudications` is the
    CONFIRMED-only filter over it.

    Read this when RENDERING the run's record of what review decided
    (`run_record.build_petitions_section`). NEVER read it to decide
    whether an obligation is exempt: `confirmed_obligations` /
    `read_confirmed_adjudications` are the exemption readers, and they
    are CONFIRMED-only by construction.

    #209 §5 adds the second legitimate reader beside that render:
    `settled_obligations`, which needs both verdicts because it answers
    "has review already ruled on this at all" -- suppressing a rehearing,
    never granting an exemption. The rule above is unchanged for everyone
    else.
    """
    return _read_adjudications_record(run)


def read_confirmed_adjudications(run) -> tuple[list[dict], bool]:
    """`(entries, tampered)` -- the CONFIRMED entries only, read back from
    `run.petition_adjudications_file`. Every entry returned here has
    `adjudication == "CONFIRMED"`; a REFUTED entry the same store carries
    for the run record's sake (see `record_confirmed_adjudications` and
    `read_adjudications`) is filtered out here, so an exemption is only
    ever granted for a CONFIRMED adjudication -- this is the single place
    that property is enforced for every exemption caller.

    `tampered` is True exactly when the record does not match, in
    every respect, what `record_confirmed_adjudications` -- its only
    writer -- leaves behind:

    1. a tamper detection already sticky for this run (in this process's
       own authority, or witnessed in `events.jsonl`): trust is never
       restored later in the run;
    2. the record missing/unreadable although the engine announced writing
       one (a deleted or truncated record);
    3. a malformed record (non-dict top level, non-list `entries`);
    4. a keyed MAC (`_adjudications_mac`) that does not match `entries`;
       this is the check an unkeyed digest cannot make, and the one that
       catches a worker-phase edit that recomputes the documented plain
       digest -- the key is in no file under the run dir, so a hat process
       has nothing to recompute it with;
    5. the unkeyed `digest` field disagreeing with `entries`;
    6. a MAC disagreeing with the last MAC THIS process wrote, when it has
       written one -- an in-memory witness no forger can rewrite, so
       replacing the record with an older (or fabricated) one is caught
       even if the event log is rewritten to match;
    7. otherwise (a record from an earlier episode, nothing written yet in
       this one) the `events.jsonl` witness's latest announced MAC
       disagreeing with the record's, or there being no witness at all --
       a record the engine never announced writing.

    Two cases are deliberately NOT tampering, because both fail in the
    safe direction (no obligation is exempted) and both have an innocent
    cause that is indistinguishable from the guilty one:

    * no record at all and no witness -- nothing has been CONFIRMED yet;
    * a record this process cannot authenticate because it holds no key
      for the run (an engine restart with no `key_store_dir()`, i.e. the
      no-uid-boundary degrade). The entries are read as EMPTY and an
      `ADJUDICATIONS_UNAUTHENTICATED_EVENT` records why; whoever owns the
      run dir can always destroy the record's trustworthiness, and doing
      so only ever REMOVES exemptions.
    """
    entries, tampered = _read_adjudications_record(run)
    return ([e for e in entries
             if isinstance(e, dict)
             and e.get("adjudication") == "CONFIRMED"], tampered)


def _read_adjudications_record(run) -> tuple[list[dict], bool]:
    """The authenticated read itself: `(entries, tampered)` with every
    entry the record holds, unfiltered. `read_adjudications` (render) and
    `read_confirmed_adjudications` (exemptions, CONFIRMED-only) are the
    two public views over this one body; the tamper/MAC semantics live
    here and are shared verbatim by both."""
    from ralphd.engine.state import read_json
    if _tamper_already_witnessed(run):
        return [], True
    witnesses = _witness_macs(run)
    auth = _authority(run)
    expected = auth.last_mac if auth is not None else None
    doc = read_json(run.petition_adjudications_file, default=None)
    if not doc:
        if witnesses or expected:
            return [], _flag_tampered(
                run, "record missing or unreadable although the engine "
                     "announced writing one")
        return [], False
    if not isinstance(doc, dict):
        return [], _flag_tampered(run, "record is not a JSON object")
    entries = doc.get("entries")
    if not isinstance(entries, list):
        return [], _flag_tampered(run, "record's entries field is not a list")
    stored_mac = doc.get("mac")
    if auth is None:
        _emit(run, ADJUDICATIONS_UNAUTHENTICATED_EVENT,
              reason="this engine episode holds no MAC key for the run, so "
                     "the record cannot be authenticated -- it is read as "
                     "empty (no obligation is exempted)")
        return [], False
    if not isinstance(stored_mac, str) or not hmac.compare_digest(
            stored_mac, _adjudications_mac(entries, auth.key)):
        return [], _flag_tampered(
            run, "keyed MAC does not authenticate the record's entries")
    if doc.get("digest") != _adjudications_digest(entries):
        return [], _flag_tampered(
            run, "unkeyed digest field does not match the record's entries")
    if expected is not None:
        if not hmac.compare_digest(expected, stored_mac):
            return [], _flag_tampered(
                run, "the record's MAC is not the one this engine process "
                     "last wrote")
    elif not witnesses or not hmac.compare_digest(witnesses[-1], stored_mac):
        return [], _flag_tampered(
            run, "events.jsonl holds no engine witness for this record's MAC")
    return entries, False


def confirmed_obligations(run) -> tuple[set[str], bool]:
    """`(obligations, tampered)` -- the normalised set of obligations
    CONFIRMED at run scope so far, plus whether the record is tampered.
    A caller MUST treat a tampered record as an EMPTY set of confirmed
    obligations (fail towards the all-blocking default non-negotiable #2
    protects, never towards trusting a record that might have been edited
    to manufacture a false exemption) -- the flag is returned precisely so
    a caller can act on it rather than silently swallow it; see
    `tamper_review_context` below for surfacing it to review itself.
    """
    entries, tampered = read_confirmed_adjudications(run)
    if tampered:
        return set(), True
    return ({_normalize_obligation(e["obligation"]) for e in entries
              if isinstance(e, dict) and isinstance(e.get("obligation"), str)},
            False)


def confirmed_obligations_on_disk(run_root) -> set[str]:
    """v0.38 (#306): the CONFIRMED obligations a READ-ONLY viewer of a run
    dir may show as settled -- the host CLI's and the hub's on-disk
    fallback, which hold no MAC key and must write nothing (no event, no
    sticky flag, no key file). Every check `_read_adjudications_record`
    can make without the key is made, and any failure reads as the EMPTY
    set (towards blocking): a tamper event already in `events.jsonl`, a
    malformed record, an unkeyed `digest` that disagrees with the
    entries, or a record MAC that is not the last one the engine
    announced writing (`ADJUDICATIONS_RECORDED_EVENT`). This feeds the
    blocked-by DISPLAY only; the engine's own decisions (scheduler,
    holds, plan completion) go through `confirmed_obligations`, keyed."""
    from ralphd.engine.state import read_events, read_run_json
    root = Path(run_root)
    if read_events(root, (ADJUDICATIONS_TAMPERED_EVENT,)):
        return set()
    doc = read_run_json(root, "petition-adjudications.json")
    if not isinstance(doc, dict):
        return set()
    entries = doc.get("entries")
    if not isinstance(entries, list) or \
            doc.get("digest") != _adjudications_digest(entries):
        return set()
    witnesses = [ev.get("mac") for ev in read_events(
        root, (ADJUDICATIONS_RECORDED_EVENT,)) if isinstance(ev.get("mac"), str)]
    stored = doc.get("mac")
    if not witnesses or not isinstance(stored, str) \
            or not hmac.compare_digest(witnesses[-1], stored):
        return set()
    return {_normalize_obligation(e["obligation"]) for e in entries
            if isinstance(e, dict) and e.get("adjudication") == "CONFIRMED"
            and isinstance(e.get("obligation"), str)}


def settled_obligations(run) -> tuple[set[str], bool]:
    """`(obligations, tampered)` -- the normalised set of obligations
    ADJUDICATED at run scope so far, CONFIRMED **and** REFUTED alike. This
    is `confirmed_obligations`'s body with `read_adjudications` (every
    entry) in place of `read_confirmed_adjudications`, and the two sit side
    by side on purpose: they answer two different questions, and neither may
    ever be substituted for the other.

    #209 §5: SETTLED IS NOT EXEMPT. This set has exactly one legitimate use
    -- stopping an already-adjudicated obligation from being RE-PRESENTED to
    a later review pass as though nobody had ruled on it
    (`open_unconfirmed_petitions` above). `confirmed_obligations` /
    `read_confirmed_adjudications` remain the ONLY exemption readers and
    stay CONFIRMED-only by construction, so a REFUTED entry still exempts
    nothing: `downgrade_confirmed_findings` (blocking -> residual),
    `petitioned_task_accepted` (plan-complete acceptance) and
    `apply_confirmed_petition_adjudications` are untouched by this
    function's existence and must never be pointed at it.

    That is also why this is a legitimate SECOND reader of
    `read_adjudications` even though that function's own docstring says
    never to read it to decide whether an obligation is exempt: suppressing
    a rehearing removes no blocking finding, downgrades no severity and
    accepts no task. The worst a false match here can do is withhold a
    second hearing for an obligation review has already ruled on once.

    A tampered record is an EMPTY settled set -- identical posture to
    `confirmed_obligations`: fail towards re-presenting the obligation for
    a fresh adjudication, never towards trusting a record that might have
    been edited (here, edited to make a still-open obligation look already
    settled and so keep it out of review's prompt entirely).

    Why this exists at all (#209 §5, the `deck-phase4` evidence): a REFUTED
    obligation was re-argued from scratch on every review pass -- 13
    `petition_refuted` events for 3 ledger entries across 6 review passes.
    Nothing replays a ledger entry as open; the re-presentation channel is
    `petitions_review_context` -> `open_unconfirmed_petitions`, which
    re-parses the WORKSPACE petitions file every pass and, before this
    change, filtered on `confirmed_obligations` alone. A workspace filing
    can never self-close either -- `write_back_petition_adjudication`
    annotates `run.petitions_file` only and is a documented no-op for a
    workspace filing (task 008, requirement H) -- so the REFUTED entry's
    settlement had no channel to reach the read site through. This function
    is that channel.
    """
    entries, tampered = read_adjudications(run)
    if tampered:
        return set(), True
    return ({_normalize_obligation(e["obligation"]) for e in entries
              if isinstance(e, dict) and isinstance(e.get("obligation"), str)},
            False)


def petitioned_task_accepted(task: dict, confirmed: set[str]) -> bool:
    """Task 010 (requirement C.2, #114): True iff `task` (a `petitioned`
    task record) has a run-scope CONFIRMED adjudication for its OWN
    engine-filed obligation (`task_petition_obligation`) -- "the task
    counts as accepted-with-residual" (PRD C.2). Uses the identical
    fuzzy substring-either-direction match `_obligation_confirmed`
    already applies to a finding's `clause` against the same `confirmed`
    set, because the two free-text channels (a filed petition's own
    `Obligation` field, this function's own constructed obligation
    string) are not guaranteed to agree on exact wording either.

    A task whose status is not `petitioned` at all is never "accepted"
    by this function -- callers gate on status themselves; this is a
    pure obligation-membership check, not a status check.
    """
    if not isinstance(task, dict):
        return False
    return _obligation_confirmed(task_petition_obligation(task), confirmed)


def _refuted_remedy_type(item: dict) -> str:
    """Task 008 (requirement A.4, #155): the REFUTED entry's own
    classification of its remedy -- `"form"` (the remedy changes no
    deliverable, only how it is produced) or the default `"substance"`
    for anything else (missing, blank, or any other value). Case-
    insensitive on the `"form"` literal, whitespace-tolerant; every
    other value -- including every REFUTED entry filed before this task
    existed, none of which ever supplied `remedy_type` at all -- is
    `"substance"`, which is exactly the point: PRD A.4's "substance
    behaves exactly as today" is this function defaulting closed, not a
    separate code path.
    """
    raw = item.get("remedy_type")
    if isinstance(raw, str) and raw.strip().lower() == "form":
        return "form"
    return "substance"


# PRD v0.43 A.7: the optional key on a `petitioned` task record that holds a
# pending form re-verification -- `{"obligation", "remedy"}`, written by
# `apply_refuted_petition_adjudications` when review REFUTES the task's petition
# with a `form` remedy, read by `LoopSupervisor._reverify_pending_form_remedies`, which
# runs the one verify it stands for and removes the key when the verdict (or a
# cancellation) lands. Persisted in `tasks.json` itself, so it survives a
# restart; a 0.42 record simply never carries it.
FORM_REVERIFY_KEY = "formReverify"

FORM_REMEDY_NO_TEXT = "Petition REFUTED with no remedy stated."

# Events (all additive): the record was written, was cancelled before a
# verdict (the `reason` says why: settled, superseded, status ruling), and the
# verdict that decided the task (`outcome`: validated | failed).
FORM_REVERIFY_RECORDED_EVENT = "petition.form_reverify_recorded"
FORM_REVERIFY_CANCELLED_EVENT = "petition.form_reverify_cancelled"
FORM_REVERIFY_DECIDED_EVENT = "petition.form_reverify_decided"


def pending_form_reverify(task) -> dict | None:
    """The pending form re-verification recorded on `task`
    (`FORM_REVERIFY_KEY`), or `None` when it carries none or the value is not
    a record (a hand-edited or foreign shape is no pending verify)."""
    if not isinstance(task, dict):
        return None
    record = task.get(FORM_REVERIFY_KEY)
    return record if isinstance(record, dict) else None


def form_reverify_debt_note(record: dict) -> dict:
    """The one residual debt row (`{clause, observed, suggested}`, task 006's
    `verifyNotes` shape) the engine records when a form re-verification
    passes: the petition's obligation, what review found, and its remedy."""
    remedy = record.get("remedy")
    return {
        "clause": str(record.get("obligation") or ""),
        "observed": (
            "Adjudication REFUTED the petition; the remedy is classified "
            "'form' -- it changes no deliverable, only how it is produced. "
            "The task's own criteria were re-verified and hold."),
        "suggested": (remedy.strip() if isinstance(remedy, str)
                      and remedy.strip() else FORM_REMEDY_NO_TEXT),
    }


def apply_refuted_petition_adjudications(
        tasks_doc: dict, adjudications,
        form_pending: list | None = None,
        settled=()) -> list[str]:
    """Task 010 (requirement C.2, #114): the REFUTED counterpart to
    `record_confirmed_adjudications` -- but, unlike that function, this
    one is never persisted at run scope (`docs/petition-format.md`:
    REFUTED "is not something a later approach inherits"). Instead it
    acts immediately and directly on `tasks_doc`'s own `petitioned` task
    records, mutating them IN PLACE: any `petitioned` task whose own
    engine-filed obligation (`task_petition_obligation`) fuzzy-matches a
    REFUTED entry in `adjudications` (review's `petition_adjudications`
    verdict field) is routed by that entry's OWN classification of its
    remedy (`_refuted_remedy_type`, task 008/A.4, #155):

    - `"substance"` (the default -- see `_refuted_remedy_type`) moves the
      task to `failed`, carrying the refutation's own "what
      would satisfy it" text (its `remedy` field) into `validationNotes`
      on the task record. `failureKind` is set to
      `state.TASK_FAILURE_VALIDATION_EXHAUSTED` (task 024/#33) -- a REFUTED
      petition does not invent a new failure vocabulary. Behaves BYTE-FOR-BYTE as this
      function did before task 008 (every pre-existing caller, none of
      which ever supplied `remedy_type`, is unaffected).
    - `"form"` (the remedy changes no deliverable, only how it is
      produced -- PRD A.4; PRD v0.43 A.7 changes what happens next) does NOT
      fail the task: its deliverable may already meet its criteria. The
      task stays `petitioned` and gains a pending form re-verification
      (`FORM_REVERIFY_KEY`: the obligation and the remedy text), which
      `LoopSupervisor._reverify_pending_form_remedies` runs as one independent verify
      against the task's own `successCriteria` before the petition hold
      check, any phase dispatch or any terminal success. Its pass moves the
      task `petitioned -> validated` and records the remedy as one residual
      debt row (`form_reverify_debt_note`, handed to `RunDir.record_debt`,
      the one ledger writer); its rejection moves it to `failed` with that
      verify's notes and no retry; a verifier fault leaves the record
      pending. A `form` remedy is advice, so no remedy task is built from
      it (`refuted_remedy_cure_findings` gates on `substance`), and form
      debt is still never validation by itself: only a passing verify
      validates. A `petitioned` task in `settled` (a waiver or a CONFIRMED
      adjudication already settled it) is left alone: the newer decision
      stands and no record is written. `form_pending`, when supplied, is
      appended with the id of every task this call put a record on, for the
      caller to persist and announce.

    Returns the ids of every task this call moved to `failed` (the
    `substance` branch only now), in plan order; a no-op call (nothing
    REFUTED, or nothing `petitioned` to match against) returns `[]` and
    leaves `tasks_doc` (and `form_pending`) untouched.

    A CONFIRMED entry in `adjudications` is silently ignored here --
    that side is `record_confirmed_adjudications`'s job, at run scope,
    read back by `petitioned_task_accepted` above; this function only
    ever moves a task OFF `petitioned` on REFUTED, never accepts one.
    """
    if not adjudications:
        return []
    from ralphd.engine.state import TASK_FAILURE_VALIDATION_EXHAUSTED
    tasks = tasks_doc.get("tasks") or []
    changed: list[str] = []
    handled: set = set()
    for item in adjudications:
        if not isinstance(item, dict) or item.get("adjudication") != "REFUTED":
            continue
        obligation = item.get("obligation")
        if not isinstance(obligation, str) or not obligation.strip():
            continue
        norm = _normalize_obligation(obligation)
        remedy = item.get("remedy")
        remedy_text = remedy.strip() if isinstance(remedy, str) else ""
        remedy_type = _refuted_remedy_type(item)
        for t in tasks:
            if (not isinstance(t, dict) or t.get("status") != "petitioned"
                    or t.get("id") in handled):
                continue
            own = _normalize_obligation(task_petition_obligation(t))
            if own and _obligation_confirmed(own, {norm}):
                handled.add(t.get("id"))
                if remedy_type == "form":
                    if str(t.get("id")) in {str(x) for x in settled}:
                        continue
                    t[FORM_REVERIFY_KEY] = {
                        "obligation": obligation,
                        "remedy": remedy_text or FORM_REMEDY_NO_TEXT,
                    }
                    if form_pending is not None:
                        form_pending.append(t.get("id"))
                    continue
                t.pop(FORM_REVERIFY_KEY, None)
                t["status"] = "failed"
                t["failureKind"] = TASK_FAILURE_VALIDATION_EXHAUSTED
                t["validationNotes"] = remedy_text or FORM_REMEDY_NO_TEXT
                changed.append(t.get("id"))
    return changed


def apply_confirmed_petition_adjudications(tasks_doc: dict, adjudications,
                                           run=None) -> list[str]:
    """v0.38 (#306, #320, PRD A.1 b and decision 1 "no status lies"): the
    CONFIRMED counterpart to `apply_refuted_petition_adjudications` above,
    for the SAME `petitioned` task records. A CONFIRMED adjudication
    SETTLES the task; it does not move it. The task keeps the status
    `petitioned`, and every `dependsOn` edge naming it stays in place and
    reads as satisfied through `state.task_dependency_satisfied` (the
    settled set comes from the run-scope record `record_confirmed_
    adjudications` writes in the same pass, matched by `petitioned_task_
    accepted`). Only an operator `--status` ruling moves a petitioned task
    to another status (`transitions.OPERATOR_TASK_STATUS_EXITS`).

    Matches a CONFIRMED entry to a `petitioned` task the identical way the
    REFUTED branch does -- `task_petition_obligation(t)` fuzzy-matched
    (substring either direction, `_normalize_obligation`) against the
    entry's own `obligation` text. This is deliberately a DIFFERENT match
    than `criteria_amendment_candidates` above, which matches a CONFIRMED
    entry against a task's own `successCriteria`.

    For each match:

    - the task's `status` is left `petitioned`;
    - a note naming the obligation and the CONFIRMED call is appended to
      the task's own `notes` field (kept, never overwritten:
      `f"{existing}\n{note}"` when `notes` is already non-empty);
    - every dependent keeps its edge to this task. When the SAME entry
      carries a non-empty `replacement_task_id` naming a task present in
      `tasks_doc` (the judge's claim that another task carries work the
      dependents still need), that id is ADDED to each dependent's
      `dependsOn` beside the settled edge (skipped if already present). A
      replacement naming no task in the plan adds nothing.

    Returns the ids of every task this call settled, in plan order; a no-op
    call (nothing CONFIRMED, or nothing `petitioned` to match against)
    returns `[]` and leaves `tasks_doc` untouched. A REFUTED entry is
    ignored here (`apply_refuted_petition_adjudications`' job).

    When `run` is given (a `state.RunDir`), each dependent whose
    `dependsOn` actually gains a replacement also gets one `state.
    DEPENDENCY_REPOINTED_EVENT` (`source="cure-insertion"`, `removed` empty)
    -- judged against the WRITTEN list, so a dependent that already named
    the replacement emits nothing.
    """
    if not adjudications:
        return []
    if run is not None:
        from ralphd.engine.state import DEPENDENCY_REPOINTED_EVENT
    tasks = tasks_doc.get("tasks") or []
    changed: list[str] = []
    handled: set = set()
    for item in adjudications:
        if not isinstance(item, dict) or item.get("adjudication") != "CONFIRMED":
            continue
        obligation = item.get("obligation")
        if not isinstance(obligation, str) or not obligation.strip():
            continue
        norm = _normalize_obligation(obligation)
        raw_replacement = item.get("replacement_task_id")
        replacement_task_id = (raw_replacement.strip()
                               if isinstance(raw_replacement, str) else "")
        for t in tasks:
            if (not isinstance(t, dict) or t.get("status") != "petitioned"
                    or t.get("id") in handled):
                continue
            own = _normalize_obligation(task_petition_obligation(t))
            if not (own and _obligation_confirmed(own, {norm})):
                continue
            tid = t.get("id")
            handled.add(tid)
            note = (f"Petition CONFIRMED: {obligation.strip()} -- this task "
                    "stays petitioned and is settled: every dependsOn naming "
                    "it is satisfied.")
            existing = t.get("notes")
            t["notes"] = f"{existing}\n{note}" if existing else note
            changed.append(tid)
            valid_replacement = (
                replacement_task_id
                if replacement_task_id and replacement_task_id != tid and any(
                    isinstance(o, dict) and o.get("id") == replacement_task_id
                    for o in tasks)
                else None)
            if valid_replacement is None:
                continue
            for other in tasks:
                if (not isinstance(other, dict) or other is t
                        or other.get("id") == valid_replacement):
                    continue
                deps = other.get("dependsOn")
                if (not isinstance(deps, list) or tid not in deps
                        or valid_replacement in deps):
                    continue
                new_deps = [*deps, valid_replacement]
                if run is not None:
                    run.emit(DEPENDENCY_REPOINTED_EVENT, taskId=other.get("id"),
                             removed=[], added=[valid_replacement],
                             dependsOn=new_deps,
                             reason=(f"petitioned task {tid} was settled by a "
                                     "CONFIRMED adjudication naming "
                                     f"{valid_replacement} as its replacement"),
                             source="cure-insertion")
                other["dependsOn"] = new_deps
    return changed


def record_refuted_adjudications(run, adjudications) -> list[str]:
    """Task 007 (requirement B, #114): emit one `PETITION_REFUTED_EVENT`
    line per REFUTED entry in `adjudications` (review's/the mid-run
    episode's own `petition_adjudications` verdict field), carrying the
    obligation and the refutation's "what would satisfy it" text (its
    `remedy` field) -- so that text is recorded on the run's own record
    (`events.jsonl`, under `run.root`) EVEN WHEN no `petitioned` task
    exists to carry it in `validationNotes`
    (`apply_refuted_petition_adjudications` above only ever mutates a
    `petitioned` task; the common mid-run-episode case is a task that
    never reached that status at all -- task 005 PART 1's worker
    declaration leaves the task's status untouched).

    Deliberately the opposite of `record_confirmed_adjudications`: no
    root-owned file, no MAC, no run-scope set anything reads back to grant
    an exemption -- `docs/petition-format.md` is explicit that REFUTED
    "is not something a later approach inherits", so this is a plain,
    unauthenticated witness line, never a trust boundary. A no-op call
    (nothing REFUTED, or an entry with a blank/non-string obligation)
    emits nothing.

    Returns the obligation text of every entry this call emitted for, in
    payload order -- used by callers/tests to confirm something was
    actually recorded rather than silently dropped.

    #209 defect 4: witnessing the remedy is no longer all that happens to
    it -- `refuted_remedy_cure_findings` immediately below decides which
    REFUTED remedies are WORK, and its caller turns each one into a cure
    task. This function is unchanged and still emits for every REFUTED
    entry, including the ones that decision function declines.
    """
    if not adjudications:
        return []
    recorded: list[str] = []
    for item in adjudications:
        if not isinstance(item, dict) or item.get("adjudication") != "REFUTED":
            continue
        obligation = item.get("obligation")
        if not isinstance(obligation, str) or not obligation.strip():
            continue
        remedy = item.get("remedy")
        remedy_text = remedy.strip() if isinstance(remedy, str) else ""
        _emit(run, PETITION_REFUTED_EVENT, obligation=obligation,
              remedy=remedy_text)
        recorded.append(obligation)
    return recorded


# #209 defect 4: the clause boundary and the clause bound a REFUTED remedy's
# own `cured_when` is folded to below. The split is at least as fine as the
# plan lint's sentence count (it also splits at `;`), so a folded `cured_when`
# within this bound is within `plan_ingestion.MAX_CHECKABLE_CLAUSES` too.
# Duplicated rather than imported, for a hard reason: `plan_ingestion` reaches
# `contract_enforcement` -> `contracts` -> `transitions`, and `transitions`
# imports THIS module at module level, so an import here would close a
# genuine cycle. `tests/test_petitions.py` pins a produced `cured_when`
# against `plan_ingestion._clause_count_overrun` itself.
_REMEDY_CLAUSE_SPLIT_RE = re.compile(r"[.!?;]+(?=\s|$)")
_REMEDY_MAX_CLAUSES = 5

# PRD v0.28 requirement C (#276): a REFUTED `substance` remedy is written
# as evidence FIRST, then a literal case-insensitive done-list marker --
# `Done when:` or `Cured when:` -- then the completion criteria. Everything
# BEFORE the marker is the preamble (destined for the cure task's own
# `description`, never a criterion); everything after it is the criteria
# text `refuted_remedy_cure_findings` folds into `cured_when`. `\b` on both
# sides keeps this from matching inside a longer word; `\s+` tolerates any
# whitespace between the two words, and `\s*:` tolerates space before the
# colon.
_REMEDY_MARKER_RE = re.compile(r"(?i)\b(?:done|cured)\s+when\s*:")


# PRD v0.43 A.6 (#351): ONE parser decides what a clause is in the text after
# a remedy's done-list marker. A line is a MARKED item when it opens with a
# decimal number plus `.` or `)`, or a `-`/`*` bullet, followed by whitespace
# (or by nothing at all, which is an EMPTY marked item). The `(?:\s|$)` after
# the marker keeps `1.5x`, `-5 degrees` and `*args` out of it.
_MARKED_ITEM_RE = re.compile(r"^(?:\d+[.)]|[-*])(?:\s+(?P<content>.*))?$")


class ParsedClauses(NamedTuple):
    """`parse_remedy_clauses`' answer: the `clauses`, whether they came from a
    `marked` list, and whether the text carried an `empty_item` (a line that
    is a marker with no content, in a list or among prose lines alike --
    refused by `transitions._remedy_item_errors`; `clauses` is `[]` then, so
    no caller can fold half a list). `criteria` is the text a remedy cure
    stores as its `successCriteria` (`remedy_cured_when`): one that
    `parse_remedy_clauses` reads back as exactly these `clauses`, the same
    way."""
    clauses: list
    marked: bool
    empty_item: bool
    criteria: str = ""


def _remedy_lines(text: str) -> "tuple[list[str], list]":
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return lines, [_MARKED_ITEM_RE.match(ln) for ln in lines]


def _prose_reading(text: str) -> "list[str] | None":
    """The prose clauses of `text` when `parse_remedy_clauses` reads it as
    prose (some non-blank line is not a marked item, and no line is an
    empty one), else `None`."""
    lines, matches = _remedy_lines(text)
    if not lines or all(matches) or any(
            m and not (m.group("content") or "").strip() for m in matches):
        return None
    return [c.strip() for c in _REMEDY_CLAUSE_SPLIT_RE.split(text)
            if c.strip()]


def parse_remedy_clauses(text: str) -> ParsedClauses:
    """PRD v0.43 A.6 requirement 2: the clauses of `text`, the criteria after
    a remedy's `Done when:`/`Cured when:` marker.

    Any non-blank line that is a marker with no content (`2.`, `-`) is an
    `empty_item` and yields no clauses, whatever the other lines are. The
    text is a marked list when EVERY non-blank line opens with a marker
    (`_MARKED_ITEM_RE`) followed by content; it then has one clause per
    line, markers stripped, each item's content (internal punctuation
    included) and the list's order kept. Anything else -- including a mix
    of prose and list lines -- is split by the prose parser
    (`_REMEDY_CLAUSE_SPLIT_RE`), blanks dropped. Blank or non-`str` text has
    no clauses. Never bounded here: `_REMEDY_MAX_CLAUSES` is a caller's
    question.

    `criteria` is what a cure built from this text stores, chosen so that
    this parser reads it back the same way: a marked list keeps its own lines, markers as written, blank
    lines dropped; prose clauses are joined with `; ` as before, unless
    that join would itself read as a marked item (a first clause opening
    on `- `, `1. `...), in which case the prose text is kept as written.

    Only remedy text is read this way: an ordinary review finding's
    `cured_when` and a task's own `successCriteria` keep the prose count
    `plan_ingestion.lint_proposal` holds them to."""
    if not isinstance(text, str) or not text.strip():
        return ParsedClauses([], False, False, "")
    lines, matches = _remedy_lines(text)
    contents = [(m.group("content") or "").strip() if m else None
                for m in matches]
    marked = all(matches)
    if any(c == "" for c in contents):
        return ParsedClauses([], marked, True, "")
    if marked:
        return ParsedClauses(contents, True, False, "\n".join(lines))
    clauses = _prose_reading(text) or []
    joined = "; ".join(clauses)
    criteria = joined if _prose_reading(joined) == clauses else text.strip()
    return ParsedClauses(clauses, False, False, criteria)


def remedy_cured_when(parsed: ParsedClauses) -> str:
    """The `cured_when` a parsed remedy folds to: `parsed.criteria`, which
    `parse_remedy_clauses` reads back as the same clauses, marked or prose
    alike, so the contract check, the insertion gate and the cure criteria
    repair never disagree on what the criterion is."""
    return parsed.criteria


def remedy_marker_parse(remedy: str) -> "tuple[str, ParsedClauses] | None":
    """PRD v0.28 requirement C.1 (#276) and v0.43 A.6: split a REFUTED
    remedy's text at its first case-insensitive `Done when:`/`Cured when:`
    marker (`_REMEDY_MARKER_RE`). `None` when `remedy` carries no marker --
    the shape `transitions.review_remedy_errors` refuses on the contract
    ladder rather than this function folding the whole remedy (#276).

    Otherwise `(preamble, parsed)`: `preamble` is the text BEFORE the marker,
    stripped -- the only text that may reach the cure task's `description`;
    `parsed` is `parse_remedy_clauses` of the text AFTER it. Deliberately
    UNBOUNDED: `_REMEDY_MAX_CLAUSES` is a caller's question."""
    if not isinstance(remedy, str):
        return None
    match = _REMEDY_MARKER_RE.search(remedy)
    if match is None:
        return None
    return (remedy[:match.start()].strip(),
            parse_remedy_clauses(remedy[match.end():]))


def remedy_marker_fold(remedy: str) -> "tuple[str, list[str]] | None":
    """`remedy_marker_parse` reduced to `(preamble, clauses)`; a marked list
    with an empty item folds to no clauses at all."""
    parsed = remedy_marker_parse(remedy)
    if parsed is None:
        return None
    return parsed[0], parsed[1].clauses


def failed_task_covered_by_remedy(task: dict, tasks: list[dict]) -> bool:
    """PRD v0.42 B.2: whether `task` -- a `failed` task whose petition was
    REFUTED -- already has its remedy cure in the plan and that cure is still
    live, so the failure is being worked rather than being a dead end.

    A task is covered by a task whose `remedyFor` matches the obligation the
    engine files for it (`task_petition_obligation`, by this module's one
    obligation rule) when that cure has not itself `failed`/`skipped`; a cure
    that did fail still covers it through the NEXT cure of the chain (the
    remedy of the cure's own refuted petition), so the original donor stays
    covered for as long as any link is live."""
    dead = ("failed", "skipped")
    by_id = {str(t.get("id")): t for t in tasks
             if isinstance(t, dict) and t.get("id") not in (None, "")}

    def covered(t: dict, seen: set) -> bool:
        own = _normalize_obligation(task_petition_obligation(t))
        for c in by_id.values():
            remedy_for = c.get("remedyFor")
            if (not isinstance(remedy_for, str) or str(c.get("id")) in seen
                    or not _obligation_confirmed(remedy_for, {own})):
                continue
            if c.get("status") not in dead or covered(
                    c, seen | {str(c.get("id"))}):
                return True
        return False

    return covered(task, {str(task.get("id"))})


def refuted_remedy_cure_findings(adjudications, open_petitions,
                                  tasks: list[dict]) -> list[dict]:
    """#209 defect 4: one blocking-finding-shaped record per REFUTED entry
    in `adjudications` whose remedy is WORK the run can still do -- a pure
    DECISION function, exactly the split `criteria_amendment_candidates`
    below and `apply_refuted_petition_adjudications` above already keep
    between deciding and writing. The write (one cure task through
    `state.insert_cure_tasks`, plus the `PETITION_REMEDY_TASK_EVENT` line)
    is `LoopSupervisor._insert_refuted_remedy_tasks`' job.

    The defect this closes: a REFUTED adjudication asserts the obligation
    IS satisfiable and its `remedy` states concretely what would satisfy it
    (`docs/petition-format.md`, `prompts/review.md`), yet nothing turned
    that text into work. For a `substance` remedy the existing landing was
    WORSE than nothing -- `apply_refuted_petition_adjudications` moves the
    matching `petitioned` task to `failed`, whose only legal successor is
    `skipped` (`transitions.TASK_STATUS_TABLE`), so `validationNotes` drove
    no retry and every dependent of it was doomed. (A `form` remedy is not
    that case: PRD v0.43 A.7 leaves its task `petitioned` with a pending
    form re-verification and builds no task here.)

    An entry earns a record only when ALL SEVEN of these hold:

    1. `item['adjudication'] == 'REFUTED'`. A CONFIRMED entry says the
       obligation is VOID -- there is nothing to do about it, which is
       `apply_confirmed_petition_adjudications`' business.
    2. `item['obligation']` is a non-blank string.
    3. `item['remedy']` is a non-blank string. `review.md` already says a
       vague or missing remedy is not a valid REFUTED adjudication, and
       there is nothing here to build a criterion out of.
    4. `_refuted_remedy_type(item) == "substance"` -- the ADVICE/WORK
       discriminator, and it needs no new contract field, because
       requirement A.4 (#155) already defines `"form"` as a remedy that
       changes NO deliverable, only how one is produced, and calls it
       explicitly never a retry driver. That IS advice: since PRD v0.43 A.7
       the task it names is not failed but re-verified once against its own
       criteria (`apply_refuted_petition_adjudications`,
       `FORM_REVERIFY_KEY`), and the remedy becomes one residual debt row
       when that verify passes -- never a task built from it. `"substance"` -- "actually
       requires a different deliverable", and the default for every entry
       omitting the field -- is work.
    5. The obligation matches an entry in `open_petitions` by this module's
       one obligation rule, `_obligation_confirmed` (normalised, substring
       either direction). That rule and not key equality (#209, unit 8):
       `apply_refuted_petition_adjudications` runs on the SAME payload in
       the SAME `_review_verdict` pass, two lines earlier, and matches the
       petitioned task fuzzily -- so under key equality a wording good
       enough to FAIL the task was not good enough to earn its remedy, and
       §5's retirement (which also uses the fuzzy rule) then removed every
       later chance. That left exactly the "no path out" state this defect
       exists to remove: a `failed` task whose only legal successor is
       `skipped`, its remedy stranded in `validationNotes`, its dependents
       doomed. The wording gap is not hypothetical: a hard-wrapped
       `**Obligation**:` field is read one line at a time (`_FIELD_RE`), and
       that truncation is the measured shape `tests/test_confirmed_petition_
       not_resurfaced.py` already pins on §5's retirement side.
       Deciding from the FILED fact
       rather than from the claim about it is the same discipline
       `criteria_amendment_candidates`' own point 4 applies, and here it
       does three jobs at once: an obligation a rogue payload invented
       creates no work; the count of remedy tasks is structurally bounded
       by the number of filed petitions, which `file_worker_petition`
       already caps at one per obligation; and
       because `open_petitions_in_workspace` returns only filings with no
       `Adjudication` field yet, a re-adjudication arriving after
       `LoopSupervisor._write_back_petition_adjudications` stamped the
       filing yields nothing -- but only for a filing in `run.petitions_
       file`, which is where every filing this engine build writes lands.
       A filing whose only copy is a WORKSPACE `artifacts/reports/<wave>-
       petitions.md` section (a pre-committed one, or one an older build
       wrote) is never stamped at all -- `write_back_petition_adjudication`
       is a deliberate documented no-op for it -- so for THAT shape this
       gate never closes and gate 6 below is the only idempotence guard,
       which is one more reason gate 6 is not belt-and-braces.
    6. No task in `tasks` already carries a `remedyFor` matching this
       obligation. This is the load-bearing idempotence guard: the same
       obligation demonstrably IS re-adjudicated in practice (#209 measured
       13 `petition_refuted` events for 3 entries in one run), and
       `LoopSupervisor._petition_adjudication_seen` is in-memory, so it
       resets on resume while `tasks.json` does not. Two entries naming the
       same obligation WITHIN one payload collapse the same way. Matched by
       the SAME `_obligation_confirmed` rule gate 5 uses, necessarily so
       (#209, unit 8): with gate 5 fuzzy and this gate exact, a
       re-adjudication that reworded the obligation would clear gate 5
       against the filing and then miss the remedy task its own earlier
       wording already minted, so the one guard that bounds remedy tasks
       across a resume would be the one the rewording walks past.
    7. `remedy_marker_fold(remedy)` finds a case-insensitive `Done when:`/
       `Cured when:` marker (PRD v0.28 requirement C.1/C.2, #276), and the
       text after it folds to at least one clause, and to at most
       `_REMEDY_MAX_CLAUSES` unless it is a MARKED list (PRD v0.43 A.6
       requirement 3), which may run longer: it yields one finding per
       part of at most that many items, in list order, each carrying
       `chain_part`/`chain_parts` so `state.insert_cure_tasks` chains
       them. Both failure shapes -- no marker at all, or more prose
       clauses than the bound -- are `transitions.review_remedy_errors`'
       own contract-ladder refusal (the same ladder a missing `cured_
       when` is refused on today, #171): review.md tells a judge to write
       a `substance` remedy as evidence, then the marker, then the
       bounded criteria, so a reply missing either half is a malformed
       REFUTED adjudication the ladder re-asks over before this function
       ever sees it in the common case. This gate exists for the
       degenerate path where the ladder could not hold (an exhausted,
       operator-held pass; a mid-run episode this module has no channel
       to pause) -- declining the work there, rather than falling back to
       the OLD unconditional whole-remedy clause split, is what keeps
       "never silently truncated" true everywhere, not just on the
       common path.

    Each returned dict is shaped like the blocking findings
    `insert_cure_tasks` ordinarily consumes -- `severity`/`curable` carried
    only so the event payload reads as a finding the way `approach.cure_
    pass`'s own `findings` field does; `insert_cure_tasks` reads neither.
    `clause` is the obligation (the cure task's `title`), `evidence` is the
    remedy text, `remedy_for` is the obligation again (stamped onto the task
    as `remedyFor` by `state.cure_task_from_finding`).

    `evidence` -- and therefore the cure task's `description` -- is the
    PREAMBLE alone, the remedy text BEFORE the marker (PRD v0.28
    requirement C.1, #276: "the text before it goes to the task's
    `description` only"). When a `failed` task in `tasks` has its own
    engine-filed obligation (`task_petition_obligation`) fuzzy-matching
    this one -- i.e. the task this very refutation just failed -- its id
    is appended to `evidence` as `"(petition REFUTED for task <id>)"`.
    The same id is carried as `petitioned_task_id`, and that key -- not
    the suffix -- is what `insert_cure_tasks` redirects on (PRD v0.43
    A.6): on the engine's own remedy pass it hands the dependents of that
    donor, and of no other task the preamble happens to name, to the
    remedy task (to the LAST part of a chain). The suffix stays as context
    in the cure task's `description`.

    `cured_when` is the marker's own clause split of the text AFTER it,
    joined verbatim -- never truncated here, because gate 7 above already
    refused (by declining the entry) any remedy whose post-marker text
    overran `_REMEDY_MAX_CLAUSES`. That is not decoration either: leaving
    `cured_when` absent routed the criterion through `state._cure_task_
    success_criteria`, which folds `clause` BEFORE `evidence` and
    truncates the pair -- so an obligation that is itself five clauses
    long (and it can be: a `contradictory-clauses`/`self-referential`
    petition's obligation IS the affected task's own `successCriteria`,
    which a planner may write up to `plan_ingestion.MAX_CHECKABLE_CLAUSES`
    clauses of) consumed the whole budget and the remedy vanished from the
    criterion entirely, leaving the remedy task scored against the exact
    text the worker petitioned as unmeetable -- the "no path out" shape
    this defect exists to remove. Folding only the marked-off criteria
    keeps the promise the absent field was chosen for -- the remedy's own
    done-list, and only that, is the thing the task is measured by; the
    preamble before the marker reaches `description` through `evidence`,
    never `successCriteria`.

    One omission stays deliberate. No `invalidates`: a remedy names no
    invalidated evidence path, so the re-record cascade #209 defect 3
    narrows is never triggered from here at all.

    Returns `[]` in the overwhelming common case (nothing REFUTED, or no
    remedy that is work), leaving every caller a no-op.
    """
    if not adjudications:
        return []
    filed = {_normalize_obligation(p["obligation"])
             for p in open_petitions or []
             if isinstance(p, dict) and isinstance(p.get("obligation"), str)}
    if not filed:
        return []
    tasks = tasks or []
    seen = [_normalize_obligation(t["remedyFor"]) for t in tasks
            if isinstance(t, dict) and isinstance(t.get("remedyFor"), str)]
    out: list[dict] = []
    for item in adjudications:
        if not isinstance(item, dict) or item.get("adjudication") != "REFUTED":
            continue
        obligation = item.get("obligation")
        if not isinstance(obligation, str) or not obligation.strip():
            continue
        remedy = item.get("remedy")
        if not isinstance(remedy, str) or not remedy.strip():
            continue
        if _refuted_remedy_type(item) != "substance":
            continue
        norm = _normalize_obligation(obligation)
        # Gates 5 and 6, both through `_obligation_confirmed` -- this
        # module's ONE obligation rule (#209, unit 8). Key equality here
        # disagreed with `apply_refuted_petition_adjudications`, which
        # matched the petitioned task fuzzily on this same payload one
        # step earlier: see gates 5 and 6 in the docstring for why the
        # two halves have to agree, and why gate 6 has to move with 5.
        if not _obligation_confirmed(obligation, filed):
            continue
        if _obligation_confirmed(obligation, seen):
            continue
        # Gate 7 (PRD v0.28 requirement C.1/C.2, #276): the remedy must
        # carry a done-list marker, and the criteria after it must fold to
        # no more than `_REMEDY_MAX_CLAUSES` clauses. Both failures are
        # `transitions.review_remedy_errors`' own contract-ladder refusal
        # -- a payload that reaches this far with either defect has
        # already exhausted that ladder (an operator-held run, or a
        # mid-run episode this module cannot itself hold), so there is
        # nothing safe left to do but decline the work rather than fold a
        # malformed `cured_when` -- a markerless remedy's whole text, or
        # more than the bound's worth of criteria, were the two shapes the
        # OLD unconditional clause-split used to truncate silently; this
        # gate is what makes "never silently truncated" (#276) hold even
        # on the degenerate path where the ladder never got the chance.
        fold = remedy_marker_parse(remedy)
        if fold is None:
            continue
        preamble, parsed = fold
        clauses = parsed.clauses
        if not clauses or (len(clauses) > _REMEDY_MAX_CLAUSES
                           and not parsed.marked):
            continue
        # PRD v0.43 A.6 requirement 3: a marked list past the bound is
        # accepted and cut into consecutive parts of at most
        # `_REMEDY_MAX_CLAUSES` items, one finding each, in list order.
        # `parsed.criteria` of a marked list is its own lines, so a part's
        # `cured_when` is its lines joined -- which `parse_remedy_clauses`
        # reads back as exactly that part's items.
        lines = parsed.criteria.split("\n")
        parts = [lines[i:i + _REMEDY_MAX_CLAUSES]
                 for i in range(0, len(lines), _REMEDY_MAX_CLAUSES)]
        if len(clauses) <= _REMEDY_MAX_CLAUSES:
            parts = [None]
        seen.append(norm)
        # The preamble -- the text BEFORE the marker -- is the only remedy
        # text that ever reaches `evidence`, and therefore the cure task's
        # `description` (PRD C.1: "the text before it goes to the task's
        # `description` only"). The suffix below is engine-added context,
        # not remedy prose, so it is appended regardless of whether the
        # preamble itself is blank (a remedy that opens directly on the
        # marker, with nothing before it).
        evidence = preamble
        petitioned_task_id = None
        for t in tasks:
            if not isinstance(t, dict) or t.get("status") != "failed":
                continue
            own = _normalize_obligation(task_petition_obligation(t))
            if own and _obligation_confirmed(own, {norm}):
                suffix = f"(petition REFUTED for task {t.get('id')})"
                evidence = f"{evidence} {suffix}" if evidence else suffix
                petitioned_task_id = t.get("id")
                break
        for part_index, part in enumerate(parts, start=1):
            finding = {
                "severity": "blocking",
                "curable": True,
                "clause": obligation.strip(),
                "evidence": evidence,
                "cured_when": (remedy_cured_when(parsed) if part is None
                               else "\n".join(part)),
                "remedy_for": obligation.strip(),
            }
            if petitioned_task_id is not None:
                # PRD v0.37 requirement A.4: on a phased plan the remedy task
                # lands in the petitioned task's phase (`state.insert_cure_
                # tasks` reads this key; it is not part of the task).
                finding["petitioned_task_id"] = petitioned_task_id
            if part is not None and len(parts) > 1:
                # PRD v0.43 A.6: `state.insert_cure_tasks` chains the parts
                # of one remedy by `dependsOn` in this order and redirects
                # the petitioned task's dependents onto the LAST part only.
                finding["chain_part"] = part_index
                finding["chain_parts"] = len(parts)
            out.append(finding)
    return out


# ---------------------------------------------------------------------------
# Task 006 (requirement B.1, #114): a judge-authored criteria amendment on a
# CONFIRMED petition whose SUBJECT is the affected task's own
# `successCriteria`.
# ---------------------------------------------------------------------------

# The only two petition types requirement B.1 permits a criteria amendment
# for -- `docs/petition-format.md`'s own definitions: a `contradictory-
# clauses` petition says two clauses of the SAME contract cannot both be
# satisfied, and `self-referential` says the obligation's own text makes it
# unmeetable as written. Both are, structurally, claims ABOUT THE TEXT of an
# obligation, which is exactly what makes re-scoping that text (rather than
# merely excusing the run from meeting it, `downgrade_confirmed_findings`'s
# job) a coherent remedy. The other three types (`environmental`,
# `temporal`, `external`) are claims about the WORLD, not the text -- no
# rewrite of a task's criteria changes a missing network route -- so a
# CONFIRMED entry against one of those is never eligible here, regardless of
# what a judge's `replacement_criteria` field says.
CRITERIA_AMENDMENT_TYPES = ("contradictory-clauses", "self-referential")

# PRD v0.45 E.1: the rule the judge is held to. `prompts/review.md` carries
# the same words in "Criteria amendment authority" and in its verdict
# description; the mid-run episode and the one further question say it from
# here.
REPLACEMENT_CRITERIA_RULE = (
    "When you CONFIRM a petition of type `contradictory-clauses` or "
    "`self-referential` that is about a task's own criteria, one clause of "
    "them included, write `task_id` (that task's id) and "
    "`replacement_criteria` (the full new text of its `successCriteria`) on "
    "that entry.")


# Quotes, brackets and Markdown around a task id, or before the word `task`.
_ID_MARKS = "`*_#\"'()[]<>\u201c\u201d\u2018\u2019"


def _plan_task_named_by(obligation: str,
                        task_ids: set[str]) -> "set[str] | None":
    """The task of the plan (`task_ids`) that an obligation names at its
    opening: its id alone, the empty set for a name that the plan does not
    hold, or `None` when it names no task. An id is compared as it is written:
    `Publish` and `publish` are two tasks, and the name of one is never read
    as the other. The form `task <id>:` names a task whatever the id looks
    like. Without the colon (`_task_named_by`: `task 1, ...`) only an id of
    the plan or a name with a digit in it does: a clause that opens with the
    word ("Task runner output ...") names none."""
    marks = f"[{re.escape(_ID_MARKS)}]*"

    def opens_on(task_id: str, text: str) -> bool:
        return re.match(rf"task\s+{marks}{re.escape(task_id)}{marks}\s*:",
                        text) is not None

    opening = _as_written(obligation.strip().lstrip(_ID_MARKS + " "))
    # An id may itself hold a space or a colon: the longest that the text
    # opens on is the name, and of the ids that differ from it in capitals or
    # spaces alone, the one the text spells out (a line break is a space).
    folded = _normalize_obligation(opening)
    found = [i for i in task_ids if opens_on(_normalize_obligation(i), folded)]
    if found:
        length = max(len(_normalize_obligation(i)) for i in found)
        alike = [i for i in found if len(_normalize_obligation(i)) == length]
        return set([i for text in (opening, " ".join(opening.split()))
                    for i in alike if opens_on(i, text)][:1])
    named = _task_named_by(opening)
    if named is None:
        return None
    if named in task_ids:
        return {named}
    if (named.lower() in {i.lower() for i in task_ids}
            or any(c.isdigit() for c in named)
            or re.match(r"task\s+[^\s:]+\s*:", opening)):
        return set()
    return None


def _tasks_the_question_reads(obligation: str,
                              task_ids: set[str]) -> "set[str] | None":
    """What an obligation names for the further question of E.1
    (`replacement_criteria_questions`), as `_plan_task_named_by` says it: the
    text starts with `task` and an id of the plan, in whatever capitals, or a
    name with a digit in it (`_task_named_by`). Any other opening names none
    there, so the judge is asked about the task whose criteria the text
    matches. The answer is held to `_plan_task_named_by`, as every replacement
    is."""
    named = _task_named_by(_normalize_obligation(obligation))
    if named is None:
        return None
    ids = {i for i in task_ids if i.lower() == named}
    return ids if ids or any(c.isdigit() for c in named) else None


def _petition_on_file(open_petitions, obligation) -> "dict | None":
    """The filed petition that an entry's `obligation` rules on: the first
    with the same text under `_normalize_obligation`, or, of several such, the
    first that also has its capitals."""
    if not isinstance(obligation, str) or not obligation.strip():
        return None
    norm = _normalize_obligation(obligation)
    same = [p for p in open_petitions or []
            if isinstance(p, dict) and isinstance(p.get("obligation"), str)
            and _normalize_obligation(p["obligation"]) == norm]
    return next((p for p in same
                 if p["obligation"].split() == obligation.split()),
                same[0] if same else None)


def _obligation_is_about(obligation: str, task: dict,
                         named: "set[str] | None") -> bool:
    """Whether `obligation` is about `task`'s own `successCriteria`. One
    that names a task (`named`, as the caller reads its opening) is about
    that task and no other, whatever its text contains. One that names none
    is matched by its text: the criteria or a part of them, or more than
    them, under `_normalize_obligation`."""
    current = task.get("successCriteria")
    if not isinstance(current, str) or not current.strip():
        return False
    norm_obligation = _normalize_obligation(obligation)
    if named is not None:
        return str(task.get("id")) in named
    norm_current = _normalize_obligation(current)
    return (norm_current in norm_obligation
            or norm_obligation in norm_current)


# How a text refers to a part of the PRD: `requirement A.1`, `PRD A.1`,
# `Definition of Done item 3`, `non-negotiable 2`, or the id alone (`A.1`,
# `R-7`, `B:`). An id alone counts only when a line of the PRD opens with it
# (`_opens_on_the_prd`), and never when it reads as a version (`v0.45`).
_PRD_ID = r"[a-z]{0,5}[-_.]?\d+(?:[._-]\w+)*"
_PRD_REFERENCE_RE = re.compile(
    r"\W*(?:the\s+)?(?:"
    r"(?:(?:prd(?:['\u2019]s)?\s+)?requirements?|prd(?:['\u2019]s)?(?:\s+section)?)"
    # "requirement a report must meet" names no requirement A.
    rf"\s+(?:{_PRD_ID}|[b-z]|a(?=\s*(?:[^\w\s]|$)))"
    r"|(?:prd(?:['\u2019]s)?\s+)?(?:(?:definition\s+of\s+done|dod)"
    r"(?:\s+(?:item\s+)?\d+)?|non-negotiable\s+\d+)"
    rf"|(?:section\s+)?(?!v\d)(?P<id>(?=[a-z]|\d+\.\d){_PRD_ID}"
    r"|[a-z](?=\s*[:.)\u2013\u2014]))"
    r")(?!\w)")
_TRAILING_PARENTHESIS_RE = re.compile(r"\s*[(\[](?:see\s+)?([^()\[\]]*)[)\]]\W*$")


def _opens_on_the_prd(norm: str, contract_text: str) -> "re.Match | None":
    """The reference to a part of the PRD that a normalised text opens with,
    or `None`."""
    match = _PRD_REFERENCE_RE.match(norm)
    if match is None or match.group("id") is None:
        return match
    # A line of prose may open with a one-letter word: a letter is an id only
    # in a heading.
    opening = r"\W*" if len(match.group("id")) > 1 else r"#+\W*"
    return (match if re.search(
        rf"^{opening}{re.escape(match.group('id'))}(?!\w|[.-]\w)",
        contract_text, re.MULTILINE | re.IGNORECASE) else None)


def _is_about_the_prd(norm: str, norm_criteria: str,
                      contract_text: str) -> bool:
    """Whether a normalised obligation that names no task is about a part of
    the PRD (`contract_text`), though its text and some task's criteria
    (`norm_criteria`) hold the same words: criteria often quote the
    requirement they serve. It is when it opens with a reference to that part
    (unless the reference is only how the task's whole criteria open, which
    the obligation then opens with), or when the words the two share are the
    PRD's own, with or without such a reference around them."""
    if (_opens_on_the_prd(norm, contract_text)
            and not norm.startswith(norm_criteria)):
        return True
    shared = norm_criteria if norm_criteria in norm else norm
    tail = _TRAILING_PARENTHESIS_RE.search(shared)
    if tail and _opens_on_the_prd(tail.group(1), contract_text):
        shared = shared[:tail.start()]
    head = _opens_on_the_prd(shared, contract_text)
    if head:
        shared = shared[head.end():]

    def words(text: str) -> str:
        return " ".join(["", *re.findall(r"\w+", text.lower()), ""])

    return words(shared) in words(contract_text)


def replacement_criteria_questions(adjudications, open_petitions,
                                   tasks: list[dict],
                                   contract_text: str = "") -> list[dict]:
    """PRD v0.45 E.1: the CONFIRMED entries of `adjudications` the judge is
    asked about once more -- those without `replacement_criteria` whose FILED
    petition (`open_petitions`, matched as `criteria_amendment_candidates`
    matches it) is of a `CRITERIA_AMENDMENT_TYPES` type and is about the own
    criteria of a task that can still be worked on (its status is not in
    `state.TASK_TERMINAL_STATUSES`). An obligation that names no task
    (`_tasks_the_question_reads`) is about one only when it holds that task's
    whole criteria, or quotes at least `_MIN_CRITERION_CLAUSE_ANCHOR`
    characters of them: a bare requirement reference that some criteria
    mention is not a clause of theirs, and neither is a part of the PRD
    (`contract_text`) that they quote (`_is_about_the_prd`).

    One dict per such entry: `{"index": <position in `adjudications`>,
    "entry": <that entry>, "petition": <the filed petition>,
    "tasks": <the tasks it is about>}`."""
    from ralphd.engine.state import task_is_terminal

    if not isinstance(adjudications, list):
        return []
    tasks = [t for t in tasks or [] if isinstance(t, dict)]
    task_ids = {str(t.get("id")) for t in tasks}
    out: list[dict] = []
    for index, item in enumerate(adjudications):
        if not isinstance(item, dict) or item.get("adjudication") != "CONFIRMED":
            continue
        replacement = item.get("replacement_criteria")
        if isinstance(replacement, str) and replacement.strip():
            continue
        obligation = item.get("obligation")
        if not isinstance(obligation, str) or not obligation.strip():
            continue
        norm = _normalize_obligation(obligation)
        petition = _petition_on_file(open_petitions, obligation)
        if petition is None or petition.get("type") not in CRITERIA_AMENDMENT_TYPES:
            continue
        named = _tasks_the_question_reads(obligation, task_ids)
        about = [
            t for t in tasks
            if _obligation_is_about(obligation, t, named)
            and (named
                 or ((len(norm) >= _MIN_CRITERION_CLAUSE_ANCHOR
                      or _normalize_obligation(t["successCriteria"]) in norm)
                     and not _is_about_the_prd(
                         norm, _normalize_obligation(t["successCriteria"]),
                         contract_text)))]
        named_by_entry = [t for t in about
                          if t.get("id") == item.get("task_id")]
        about = [t for t in named_by_entry or about if not task_is_terminal(t)]
        if about:
            out.append({"index": index, "entry": item, "petition": petition,
                        "tasks": about})
    return out


def replacement_question_prompt(questions: list[dict], ruling: str,
                                contract_text: str) -> str:
    """PRD v0.45 E.1: the one further question, for every entry of
    `replacement_criteria_questions` at once. The call has no tools, so the
    prompt carries what the answer needs: the petitions, the tasks' criteria,
    the judge's own reply (`ruling`) and the contract."""
    parts = [
        "You are the judge of this run and you have just ruled on its "
        "impossibility petitions. One question before your ruling settles.\n\n"
        + REPLACEMENT_CRITERIA_RULE + "\n\n"
        "You CONFIRMED each petition below and wrote no "
        "`replacement_criteria`, so its task keeps the criteria as they are. "
        "Write the replacement now, or say that none is needed. The question "
        "is advice: your verdict and your rulings stay as they are.\n"]
    for number, question in enumerate(questions, start=1):
        petition = question["petition"]
        parts.append(
            f"\n## Petition {number}\n\n"
            f"- **Obligation**: {petition.get('obligation')}\n"
            f"- **Type**: {petition.get('type')}\n"
            f"- **Evidence**: {petition.get('evidence')}\n")
        for task in question["tasks"]:
            parts.append(
                f"\n### Task `{task.get('id')}`: {task.get('title', '')}\n\n"
                "Current `successCriteria`:\n\n"
                f"{task.get('successCriteria')}\n")
    parts.append(f"\n## Your reply with the ruling\n\n{ruling}\n")
    if contract_text:
        parts.append(f"\n## The contract (PRD)\n\n{contract_text}\n")
    parts.append(
        "\n## Your answer\n\n"
        "Reply with ONLY one JSON object, one item per task you re-scope:\n\n"
        '{"replacements": [{"task_id": "<the task\'s id>", '
        '"replacement_criteria": "<the full new text of its '
        'successCriteria>"}]}\n\n'
        'If no replacement is needed, reply {"replacements": []}.\n')
    return "".join(parts)


def replacement_answers(text: str, questions: list[dict],
                        tasks: list[dict]) -> "tuple[dict[int, dict], list[dict]]":
    """The judge's answer to `replacement_question_prompt`, as `(answers,
    refused)`. `answers` is `{<entry's position>: {"task_id": str,
    "replacement_criteria": str}}`: an item counts when it names a task its
    question was about, carries a non-empty text and E.2 applies it
    (`criteria_amendment_refusals`); each question takes one, and each task
    takes the first text it is given. `refused` holds one refusal, as that
    function says it, for every other task the answer has a text for, and for
    every text without a task (`NO_TASK_ID`). It is
    `OTHER_TASK` also where E.2 would apply the text to a petition that was
    not asked about the task, or that has taken the text for another one.
    A missing or unreadable answer gives nothing."""
    body = (text or "").strip()
    fenced = re.search(r"```(?:json)?\s*\n(.*?)\n\s*```", body, re.DOTALL)
    lines = body.splitlines()
    parsed = None
    for candidate in (body, fenced.group(1) if fenced else "",
                      lines[-1] if lines else ""):
        try:
            parsed = json.loads(candidate)
            break
        except (ValueError, RecursionError):
            continue
    items = parsed.get("replacements") if isinstance(parsed, dict) else None
    if not isinstance(items, list):
        return {}, []
    out: dict[int, dict] = {}
    refused: list[dict] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        task_id = item.get("task_id")
        replacement = item.get("replacement_criteria")
        if not isinstance(replacement, str) or not replacement.strip():
            continue
        if isinstance(task_id, str) and task_id.strip():
            if task_id in seen:
                continue
            seen.add(task_id)
        answer = {"task_id": task_id,
                  "replacement_criteria": replacement.strip()}
        best = None
        for question in questions:
            entry = {**question["entry"], **answer}
            shown = any(t.get("id") == task_id for t in question["tasks"])
            said = criteria_amendment_refusals(
                [entry], [question["petition"]], tasks)
            if shown and not said and question["index"] not in out:
                out[question["index"]] = answer
                break
            if said:
                refusal = said[0]
                rank = 0 if refusal["reason"] == OTHER_TASK else 2
            else:
                # Its petition was not asked about this task, or it has
                # re-scoped another one already.
                refusal = {"target": task_id, "reason": OTHER_TASK,
                           "obligation": entry.get("obligation"),
                           "adjudication": entry}
                rank = 1
            # One refusal per item: the word of a petition that was asked
            # about the task goes first, then of one that names another.
            if best is None or (not shown, rank) < best[0]:
                best = ((not shown, rank), refusal)
        else:
            if best is not None:
                refused.append(best[1])
    return out, refused


# PRD v0.45 E.2: why a replacement was not applied, as
# `task.criteria_amendment_refused` says it. The first that holds, in this order.
NO_TASK_ID = "no `task_id`"
NO_SUCH_TASK = "no such task"
NO_SUCH_PETITION = "no such petition"
OTHER_PETITION_TYPE = "another petition type"
OTHER_TASK = "another task than the petition's"
NO_TEXT_MATCH = "a petition that names no task and does not match"


def _amendment_decisions(adjudications, open_petitions, tasks: list[dict]):
    """`(item, task, reason)` for every CONFIRMED entry of `adjudications`
    that carries replacement text, in order: `reason` is `None` when the
    replacement applies to `task`, and otherwise says why it does not. The one
    decision behind `criteria_amendment_candidates` and
    `criteria_amendment_refusals`."""
    if not adjudications:
        return
    tasks_by_id = {t.get("id"): t for t in tasks or [] if isinstance(t, dict)}
    task_ids = {str(i) for i in tasks_by_id}
    for item in adjudications:
        if not isinstance(item, dict) or item.get("adjudication") != "CONFIRMED":
            continue
        replacement = item.get("replacement_criteria")
        if not isinstance(replacement, str) or not replacement.strip():
            continue
        task_id = item.get("task_id")
        obligation = item.get("obligation")
        petition = _petition_on_file(open_petitions, obligation)
        task = None
        if not isinstance(task_id, str) or not task_id.strip():
            reason = NO_TASK_ID
        elif (task := tasks_by_id.get(task_id)) is None:
            reason = NO_SUCH_TASK
        elif petition is None:
            reason = NO_SUCH_PETITION
        elif petition.get("type") not in CRITERIA_AMENDMENT_TYPES:
            reason = OTHER_PETITION_TYPE
        elif _obligation_is_about(
                obligation, task,
                # The petition's own word, not the entry's copy of it.
                named := _plan_task_named_by(petition["obligation"],
                                             task_ids)):
            reason = None
        else:
            reason = (NO_TEXT_MATCH if named is None or task_id in named
                      else OTHER_TASK)
        yield item, task, reason


def criteria_amendment_candidates(adjudications, open_petitions,
                                   tasks: list[dict]) -> list[dict]:
    """Every entry in `adjudications` (a review/mid-run-adjudication
    verdict payload's own `petition_adjudications` field) that is a VALID
    judge-authored criteria amendment on a CONFIRMED petition (PRD
    requirement B.1, #114) -- a pure DECISION function, exactly the split
    `apply_refuted_petition_adjudications` already keeps between deciding
    and writing; the write (the `successCriteria` replacement, the
    `criteriaFingerprint` recompute via `_criteria_fingerprint`, the
    `validationAttempts` reset, and the `task.criteria_amended` event) is
    `LoopSupervisor._apply_criteria_amendments`'s job (`engine/loop.py`),
    never this module's -- this module has no `_criteria_fingerprint` of
    its own to call and must not grow one that could drift from the one
    the fingerprint-pinning tests already check.

    An entry counts as a valid amendment only when ALL of these hold:

    1. `item['adjudication'] == 'CONFIRMED'` -- a REFUTED entry, or one
       carrying no `adjudication` field at all, is never eligible: only a
       CONFIRMED petition may re-scope a task (the PRD's own words), and
       requirement B.2's authority boundary (task 008) starts from the
       same CONFIRMED-only gate.
    2. `item['replacement_criteria']` is a non-empty string -- the judge's
       own replacement text; nothing is amended when a CONFIRMED entry
       carries none (the ordinary case: an obligation about a PRD clause,
       never about a task's own criteria, has no reason to carry one at
       all, per B.3 -- 'no text is rewritten anywhere' for that case).
    3. `item['task_id']` names a task actually present in `tasks` -- the
       judge's own claim of WHICH task; an amendment naming a task id
       that does not exist in the CURRENT plan is never applied to some
       other task by guesswork.
    4. `item['obligation']` matches (by normalised obligation text) an
       entry in `open_petitions` whose own `type` field is one of
       `CRITERIA_AMENDMENT_TYPES` -- the type comes from the FILED
       petition on disk, never merely from the judge's say-so in the
       adjudication entry itself, exactly the same 'decide from the
       filed fact, not the claim about it' discipline
       `duplicate_petition_obligations` already applies structurally.
    5. The petition's `obligation` is about the named task's OWN, CURRENT
       `successCriteria` (`_obligation_is_about`, the 'subject is the task's
       own successCriteria' gate the PRD's B.1 draws). One that opens with
       `task <id>:` is eligible for that task only, and for none when the
       plan does not hold that id, capitals included. One that names no
       task is eligible exactly when its normalised text contains the task's
       whole criteria or is contained in them; a reference to the PRD in
       either text changes nothing. The caller therefore passes every open
       filing, also one that `_obligation_is_history` keeps from the
       review's prompt. (`_is_about_the_prd` belongs to the further
       question, `replacement_criteria_questions`, alone.)

    A CONFIRMED entry with replacement text that fails one of these is
    reported by `criteria_amendment_refusals`, from the same decision.

    Returns one dict per valid amendment, in `adjudications` order:
    `{"task": <the matching dict from `tasks`, the SAME object -- a
    caller mutating it mutates `tasks` too>, "old_criteria": str,
    "new_criteria": str, "obligation": str, "adjudication": <a COPY of
    the full adjudication entry dict, for the event's own authorizing-
    adjudication field>}`. Empty when nothing is eligible -- the
    overwhelming common case (most CONFIRMED petitions are about PRD
    obligations, per B.3, never a task's own criteria).
    """
    out: list[dict] = []
    for item, task, reason in _amendment_decisions(
            adjudications, open_petitions, tasks):
        if reason is not None:
            continue
        out.append({
            "task": task,
            "old_criteria": task["successCriteria"],
            "new_criteria": item["replacement_criteria"].strip(),
            "obligation": item["obligation"],
            "adjudication": dict(item),
        })
    return out


def criteria_amendment_refusals(adjudications, open_petitions,
                                tasks: list[dict]) -> list[dict]:
    """PRD v0.45 E.2: no replacement is dropped in silence. Every CONFIRMED
    entry of `adjudications` that carries replacement text and is not a
    `criteria_amendment_candidates` amendment, with the reason why.

    Returns one dict per such entry, in `adjudications` order: `{"target":
    item.get('task_id'), "reason": str,
    "obligation": item.get('obligation'), "adjudication": dict(item)}`.
    `target` is the judge's own word verbatim, so that an attempt to rewrite
    the PRD, a Definition-of-done item or a path under `/config` (none of
    them a task of the plan) is named (requirement B.2, #114)."""
    return [
        {"target": item.get("task_id"), "reason": reason,
         "obligation": item.get("obligation"), "adjudication": dict(item)}
        for item, _task, reason in _amendment_decisions(
            adjudications, open_petitions, tasks)
        if reason is not None]


def downgrade_confirmed_findings(findings_list: list[dict],
                                  confirmed: set[str]) -> list[dict]:
    """A NEW findings list (never mutates `findings_list` or its dicts in
    place) where every `severity: "blocking"` finding whose `clause`
    matches (normalised, substring in either direction -- the two
    channels' free text rarely agree on exact wording) a CONFIRMED
    obligation is downgraded to `severity: "residual"`. This is PRD
    requirement C.4/`docs/petition-format.md`'s own words: "CONFIRMED
    converts that obligation into a disclosed residual for the remainder
    of the run" -- the finding is never DROPPED, only recategorised, so
    `findings.compute_verdict`'s existing severity-only rule handles the
    rest without any change of its own.

    An empty `confirmed` set is a no-op that still returns a fresh list
    (never the same object) -- callers may freely reassign their own
    `findings_list` name to this return value either way.
    """
    if not confirmed:
        return list(findings_list)
    out = []
    for f in findings_list:
        if isinstance(f, dict) and f.get("severity") == "blocking":
            clause = _normalize_obligation(str(f.get("clause", "")))
            if clause and any(clause in c or c in clause for c in confirmed):
                f = dict(f)
                f["severity"] = "residual"
        out.append(f)
    return out


def tamper_review_context(tampered: bool) -> str:
    """The review-prompt context block warning review that its own
    run-scope CONFIRMED-adjudications record (`read_confirmed_
    adjudications`) no longer authenticates -- i.e. something other than
    `record_confirmed_adjudications` touched it since the engine wrote it
    (keyed MAC, unkeyed digest or `events.jsonl` witness disagreeing; a
    removed key or a deleted record counts too). Returns `''` when
    nothing is wrong (the overwhelming common case). Joined into
    `LoopSupervisor._review_extra_context` beside the open-petitions block
    -- this is what makes a worker-phase edit to the record 'documented as
    a blocking finding' (PRD requirement C.3): the instruction lives in
    review's own prompt, the same channel every other engine-detected
    contract fact already reaches review through.
    """
    if not tampered:
        return ""
    return (
        "\n## Petition adjudication record tampered (task 011, requirement C, #112)\n"
        "\nThe run-scope record of CONFIRMED petition adjudications no "
        "longer authenticates against the keyed MAC and the `events.jsonl` "
        "witness line the engine wrote it with -- something other than "
        "review's own prior adjudication has modified it (a "
        "worker-phase edit is exactly the kind of tampering this checks "
        "for). You MUST include this as a BLOCKING finding (`severity: "
        "\"blocking\"`) in your verdict's findings channel. The detection is "
        "recorded in this run's own event log and is NOT cleared by a later "
        "write: no previously CONFIRMED obligation counts as confirmed for "
        "the remainder of this run, and any petition an approach still needs "
        "must be adjudicated afresh, on its own evidence.\n")


# ---------------------------------------------------------------------------
# Task 014 (requirement F.1, #144): adjudicated petitions are CLOSED by the
# engine -- rendered to review as HISTORY, never as open or re-filed.
# ---------------------------------------------------------------------------

def adjudicated_petitions_review_context(run) -> str:
    """The review-prompt context block naming every obligation already
    CONFIRMED at run scope (`read_confirmed_adjudications(run)` --
    `petitions.record_confirmed_adjudications`'s own persisted record,
    `run.petition_adjudications_file`) -- rendered as SETTLED HISTORY, a
    fact of the run's own record, never as something still open for a
    fresh hearing.

    This is deliberately a SEPARATE block from `petitions_review_context`
    above (the OPEN petitions list): an obligation appearing here has
    already been excluded from that OPEN list (`open_unconfirmed_
    petitions` filters on `settled_obligations`, a SUPERSET of this
    block's CONFIRMED-only set since #209 §5, so everything rendered here
    is excluded there) -- this function's whole job is to state the
    settled fact explicitly, in-prompt, rather than leaving review to
    infer "not listed as open" as its only evidence that the obligation
    is closed. Without this, review sees no textual anchor at all for
    `review.md`'s own re-file rule ("a duplicate filing against an
    obligation that already has one ... is itself a BLOCKING finding") to
    be scoped against -- this block is that anchor: it tells review, per
    obligation, "this is closed; a NEW filing against it is the violation
    the rule describes, not this entry's own continued appearance here."

    The two blocks are therefore NOT complements, and that asymmetry is a
    decision, not an oversight (#209 §5, rejected alternative 6): a
    CONFIRMED obligation leaves the OPEN block and reappears here as
    history, while a REFUTED one leaves the OPEN block and is
    deliberately not rendered here at all -- rendering it would be more
    prompt surface inviting the very re-adjudication the retirement
    exists to stop, and the anchor above is not load-bearing for the
    REFUTED case: a re-filing against it is refused at the write path
    (`file_worker_petition` -> `duplicate_petition_error`) and flagged
    post-hoc by `duplicate_petition_findings`, with no help from this
    prompt block.

    Returns `''` when the record is empty or tampered (`read_confirmed_
    adjudications` already returns `entries=[]` for a tampered record --
    fail towards surfacing the obligation again for a fresh adjudication,
    never towards rendering an untrusted record as settled history), the
    overwhelming common case for any run that has confirmed nothing yet.
    """
    entries, tampered = read_confirmed_adjudications(run)
    if tampered or not entries:
        return ""
    lines = [
        "\n## Adjudicated petitions -- history, not open (task 014, "
        "requirement F.1, #144)\n\n"
        "The obligation(s) below are ALREADY CONFIRMED at run scope (see "
        "`docs/petition-format.md`) and are rendered here purely as "
        "SETTLED HISTORY for context -- they are NOT open, NOT awaiting a "
        "hearing, and MUST NOT be adjudicated again: do not include any "
        "of them in your verdict's `petition_adjudications` field. "
        "`review.md`'s re-file prohibition (a duplicate/re-filed petition "
        "is itself a BLOCKING finding, not a second hearing) concerns a "
        "*NEW* filing made against one of these obligations AFTER it "
        "already carries this adjudication -- never the mere fact that "
        "the obligation continues to appear here, in this history block, "
        "on every later review pass.\n",
    ]
    for entry in entries:
        obligation = entry.get("obligation", "") if isinstance(entry, dict) else ""
        lines.append(f"\n- **Obligation**: {obligation} -- CONFIRMED\n")
    return "".join(lines)
