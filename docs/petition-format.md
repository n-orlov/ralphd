# Impossibility petition format

An **impossibility petition** is how a run tells review that one of its own
contract obligations cannot be satisfied — instead of grinding attempts
against something arithmetically certain to stay red. This is requirement C
(#112) of `docs/prds/v0.15-impossible-is-an-answer.md`; the reusable rubric
this format is part of lands as `docs/review-economics.md` (requirement D of
the same PRD).

## What filing one does

A worker files a petition in its report on the task it was assigned, in one of
two ways: the `petition` field (`obligation`, `type`, `evidence`) beside any
verdict, or the verdict `unsatisfiable`, which petitions about the whole task.
Nothing else files one: text in a file is no petition. In one write the engine

- gives the petition an id: `P1`, `P2` and so on, in the order of filing in the
  run, the same after a restart and a resume, and never used again;
- adds its record to `petitions` in the run's `tasks.json`: `id`, `approach`,
  `task`, `obligation`, `type`, `evidence`, `state` (`open`, or what settled it),
  `filedAt` and, once a ruling settled it, `ruling` (that ruling's file);
- moves the task to `petitioned`. The petition wins over a `complete`, a split or
  a deferral in the same report, the task's commits stay, and no task is skipped:
  neither this one nor another that the report names in `task_status`.

It then wakes the run's supervisor once (`petition.filed`, a callback
`input_needed` with the reason `petition` and the task), and the run goes on
with every other task. Nothing works on the petitioned task until the petition
is settled. When the petition leaves the run nothing else to do, the run parks at
that boundary instead, and the park's wake, which lists the petition, is the only
one.

The supervisor settles it with `ralphctl amend <run> <task> --petition <id>`. The
engine applies that ruling in the write that gives the petition its `state`:
`replaced` (new criteria), `clause-replaced`, `clause-waived`, `waived`,
`as-written` (`--reopen "<reason>"`), or `validated` or `skipped` (`--status`).

The worker, the verifier, review and the verdict gate are each shown the ruling,
its text and the petition it answers, in the same words.

After a ruling the task can petition about the new text, which gets a new id: a
petition about the same obligation is filed when a ruling changed the task's
criteria with that answer or after it. One about what was answered without such
a change (`as-written`, or a clause answered so that the criteria still hold) is
not filed. The task goes back to the worker with the ruling quoted, the round
counts as a validation attempt, and the last one fails the task, which parks the
run.

Two petitions of a task are about the same obligation when they name the same
clause of its criteria, or the whole task, however each is written: capitals,
white space, quote marks, end marks, a missing `task <id>:` and words around the
clause make no other obligation. Another clause does, and so does another part
of one clause.

## Where the file lives

The petitions file is written from those records, for the judges to read.


**Task 065 (requirement N.6, #150): the run dir, not the workspace tree.**
The engine's own writer (`engine.petitions.file_worker_petition`) and its
own reader/write-back path
(`open_petitions_in_workspace`/`write_back_petition_adjudication`) take an
optional `run` handle; every production call site in `LoopSupervisor`
passes its own run, so a filing and its later adjudication both land in
`run.petitions_file` (`<run dir>/petitions.md`) — never a tracked
`artifacts/reports/<wave>-petitions.md` file in the workspace. #150's own
glob-discovery bug read whichever `*-petitions.md` file it found last
under the workspace tree; N.6 removes that tree-side file for a run built
on this code rather than fixing the glob again, and #150 stays CLOSED.

A workspace file at `artifacts/reports/<wave>-petitions.md` is still read
if one exists on disk (an operator can write one by hand), but the engine
never creates one, and nothing requires it to be tracked. Review never
reads petitions from a clone: the engine reads the workspace file and the
run-dir file from disk and hands the open petitions to review in its
prompt context (`_petitions_review_context`). This repository ignores
`/artifacts/` entirely, so run evidence, petitions included, stays out of
its history.

**Task 008 (requirement H): no workspace-tree fallback at all.** Calling
any of the functions above with a run handle writes only inside that
run's own directory, exactly as N.6 already described. Calling one
**without** a run handle used to fall back to reading or writing whichever
`<wave>-petitions.md` file happened to exist under the workspace tree —
the shape a call with no run handle at all (every pre-existing test
fixture that exercised these functions directly, never a production call
site) took before this task. That fallback is retired outright: without a
run handle, `file_worker_petition` refuses (an
error string, nothing written) and `write_back_petition_adjudication`
performs a documented no-op (`None`, nothing written) — `artifacts/
reports/` is left byte-identical either way. `open_petitions_in_workspace`
(a pure reader) is unaffected: it still reads a workspace file when one
exists.

Only a worker files a petition. A task that used up its validation attempts is
`failed` and parks the run for its supervisor (`docs/cli.md`, the `dead_end`
question); the engine files nothing in the worker's name.

## One petition per obligation

Each petition is its own section in that file, headed by the obligation it
names — a PRD requirement letter or a Definition-of-done item, quoted or
referenced precisely enough that a reader can find the exact clause without
guessing. A task petitions **once per obligation**: a second one is put back to
the worker, not filed (after a ruling, see above). Two tasks can each petition about the same requirement.
In a file without the engine's ids (an older run's, or one in the workspace) a second
petition against an obligation that already has one — regardless of whether
the first was adjudicated yet — is a duplicate, and a duplicate is a
**blocking finding** in review's verdict, not a residual one. The same rule
covers re-filing an obligation whose petition was already **REFUTED**: the
run does not get a second attempt at the same claim without new obligation
text to attach it to.

## Required fields per petition

Every petition section states, at minimum:

1. **Obligation** — the requirement letter or DoD item it claims is
   unachievable, quoted or cited precisely. A petition about a task's own
   criteria opens it with `task <id>:`, then the clause.
2. **Type** — exactly one of the five values below.
   The engine writes `unsatisfiable` for a petition about a whole task.
3. **Evidence** — concrete, checkable support for the claim (a command's
   output, a missing capability in this sandbox, a contradiction between two
   named clauses, an external fact outside the run's control). A petition
   with no evidence is not adjudicated as confirmed; review may reject it on
   that basis alone.

A petition missing the obligation, the type, or evidence is not a valid
filing — review treats an invalid filing as a finding against whichever
requirement demanded the petition in the first place, not as a free pass.

## The five types

| Type | Meaning |
|---|---|
| `environmental` | The sandbox/container this run executes in lacks a capability the obligation needs (no network route, no device, no credential, a service that is not reachable from here). |
| `temporal` | The obligation is anchored to a moment that has already passed, or depends on a clock the run cannot rewind (a "the moment it happens" duty for an event that already happened without it). |
| `contradictory-clauses` | Two clauses in the same contract cannot both be satisfied at once; satisfying one obligation necessarily violates another. |
| `external` | The fact blocking the obligation lives outside the run's control entirely (a third-party service's behaviour, a state on a system the run cannot write to). |
| `self-referential` | The obligation's own text refers to itself in a way that makes it unmeetable as written — a criterion that can only be verified using a state the criterion's own satisfaction would have to create, or that names its own not-yet-existing commit/sha. |

## Adjudication

A plan whose only open tasks are petitioned ones without a ruling, and what waits behind
them, parks the run (`petition_hold`): the supervisor rules with `ralphctl amend`, and no
final review begins meanwhile. Review adjudicates every petition it is put (one that was
open when an older engine began the review): its `verified` is refused on its contract
ladder, whatever else it waives, until
`petition_adjudications` carries a CONFIRMED or REFUTED entry for every one of them. A
ruling that fails the response contract (a `substance` remedy with no `Done when:`/`Cured when:`
marker, for one) settles nothing: the petition stays outstanding:

- **CONFIRMED** converts that obligation into a disclosed residual for the
  remainder of the run — every later approach inherits the adjudication and
  must not re-litigate it (requirement C, item 3 of the same PRD). A
  run-scope CONFIRMED obligation (`engine.petitions.confirmed_obligations`,
  persisted by `record_confirmed_adjudications`) is not re-surfaced to
  review as an OPEN petition on any later review pass, even while its own
  `<wave>-petitions.md` filing's `Adjudication` field still reads blank —
  `petitions_review_context` consults the run-scope record before
  rendering, and drops exactly that obligation while leaving every other
  open petition in the same file rendered; a tampered record is treated as
  an empty confirmed set, so tampering surfaces the obligation for
  adjudication again rather than manufacturing an exemption.
- **REFUTED** must state concretely what would satisfy the obligation, so
  the run knows exactly what to do differently — written as WORK whose
  completion is checkable (the end state that will be true once it is
  done), because a `substance` remedy (`remedy_type`, the default when the
  field is omitted) is inserted as one cure task (a chain of them for a long
  marked list, below) on `state.insert_cure_
  tasks`' own path, `origin: "review-cure"`, stamped `remedyFor` with the
  obligation. Write it in this exact shape (PRD v0.28 requirement
  C.1/C.2, #276): evidence first, then a literal, case-insensitive `Done
  when:`/`Cured when:` marker, then the completion criteria — at most
  `_REMEDY_MAX_CLAUSES` (5) checkable clauses, the same bound a planner's
  own criteria are held to. `petitions.remedy_marker_fold` splits the
  remedy at that marker: only the text AFTER it folds into the cure
  task's `successCriteria`; the text BEFORE it (the evidence) reaches
  only the task's `description`, never a criterion. A remedy with no
  marker at all, or whose PROSE criteria after the marker overrun the
  bound, is refused on review's own contract ladder — `transitions.review_remedy_
  errors`, naming the rule — and re-asked rather than silently
  truncated. The exception is a MARKED list (PRD v0.43 A.6, #351): when
  every line after the marker opens with `1.`, `1)`, `-` or `*` plus its
  text, each line is one criterion and the list may run past the bound.
  It is inserted, in one atomic write, as consecutive cure tasks of at
  most `_REMEDY_MAX_CLAUSES` items each, chained by `dependsOn` in the
  list's order (the title of each reads `(part i of n)`), every one
  keeping `remedyFor`, the petitioned task's phase and its own lineage
  entry; a marked line with no text is refused. Every dependent of the
  `petitioned` task the refutation
  just failed is re-pointed onto that task (onto the LAST part of a chain), so the refutation leaves no
  doomed remainder, and the failed task is not itself a dead end while a
  live remedy cure covers it. A remedy cure that is petitioned in its turn
  is adjudicated like any petition: REFUTED with another `substance`
  remedy, it gets the next remedy cure through the same path (an
  obligation that opens on a different task id is a different obligation,
  however much text it shares), and only an adjudication that leaves the
  hold unchanged parks the run. A `form` remedy — one that changes no deliverable, only
  how one is produced — is advice and needs no marker, and it does not fail
  the task: the task stays `petitioned` and the engine records a pending form
  re-verification on it (`formReverify` in `tasks.json`, so it survives a
  restart). Before the petition hold check, any phase dispatch or any success,
  the engine runs ONE independent verify of the task against its own
  `successCriteria` at the current head, in either mode and whatever the
  task's earlier validation attempts; the verify's prompt carries the remedy
  under `## Form remedy recorded by review` and says it is advice and not a
  criterion, and what is settled about the task counts there as in any other
  verification (below). A
  pass moves the task `petitioned -> validated` and records the remedy as one
  residual debt row; a rejection moves it to `failed` with that verify's notes
  and no retry; a verifier that reaches no verdict leaves the record pending
  and it is run again. Until the verdict the task satisfies no dependency and
  allows no phase or final success. A settlement (waiver, CONFIRMED
  adjudication), a `validated` task that `supersedes` it or an operator status
  ruling in between cancels the record, and the newer decision stands. No cure
  task is built, and no adjudication validates a task by itself: only that
  verify (or an operator ruling) does. The path is the same whether review
  refuted in a final review, a phase review, the mid-run adjudication episode
  or the hold prompt. The insertion happens only for a petition
  still OPEN on disk, only
  once per obligation, and on both the mid-run adjudication episode and an
  ordinary run-ending review pass (task 019, requirement D.2, #220 —
  before that task the insertion was restricted to the mid-run episode
  alone, the one dispatch site whose inserted task the worker loop was
  guaranteed to act on; task 018's own new terminal-success blocker for a
  non-terminal `review-cure`-origin task made an approach-end insertion
  safe too, so the restriction was lifted). Re-filing a REFUTED
  petition against the same obligation is the duplicate case above: a
  blocking finding, not a second hearing. A run-scope REFUTED obligation is
  likewise not re-surfaced to review as an OPEN petition on any later
  review pass, even while its own `<wave>-petitions.md` filing's
  `Adjudication` field still reads blank — for a workspace filing that
  field can never close at all, because the engine annotates only its own
  run-dir petitions file and never a tracked workspace file, so the
  run-scope record is the only channel a settlement has.
  `petitions_review_context`/`open_unconfirmed_petitions` consult that
  record through `engine.petitions.settled_obligations` (CONFIRMED **and**
  REFUTED) before rendering, and a tampered record is treated as an empty
  settled set, so tampering surfaces the obligation for a fresh hearing
  rather than silently hiding it. This changes nothing about exemptions:
  REFUTED still exempts nothing and is still not something a later approach
  inherits as an exemption — only the rehearing is retired, never the
  entry, which stays in the run-scope record, in the `petition_refuted`
  event and in the run record with its remedy.

The run never grants itself a severity, a curability, or a petition outcome
— only review adjudicates.

## Replacement criteria for a task

When review CONFIRMS a petition of type `contradictory-clauses` or
`self-referential` that is about a task's own criteria, one clause of them
included, it writes `task_id` (that task's id) and `replacement_criteria` (the
full new text of the task's `successCriteria`) on that entry. The engine
rewrites the task's criteria, resets its validation attempts and records
`task.criteria_amended`.

A clause is enough: an obligation that opens by naming the task in `task_id`
(`task <id>:` and the clause) is about that task. One that names another task
is refused, whatever its text contains and whether or not the plan still holds
that task. The id counts as it is written, capitals included: `Publish` and
`publish` are two tasks. Any single word between `task` and a colon is read as
an id: a clause that itself opens that way goes after the `task <id>:` of its
own task. Several words before a colon that are together no id of the plan are
not that form: the first of them is read as one without a colon, so "Task list
is printed in this order: ..." names no task. One that names none is matched by
its text: it applies exactly when its normalised obligation contains the task's
whole criteria or is contained in them. A reference to the PRD in either text
changes nothing. The type comes from the filed petition, which counts whether
or not review was shown it. A CONFIRMED entry with replacement text that is not
applied records `task.criteria_amendment_refused` with its reason:

| reason | the entry |
|---|---|
| ``no `task_id` `` | names no task in `task_id` |
| `no such task` | has a `task_id` that the plan does not hold |
| `no such petition` | has an obligation that no open filed petition has |
| `another petition type` | is about a petition of another type than the two |
| `another task than the petition's` | names one task, its petition another |
| `a petition that names no task and does not match` | has a petition whose text is not about that task's criteria |

If such an entry comes without the replacement and the task can still be worked
on (its status is not terminal), the engine asks the judge **once** more before
the verdict settles, in the final review and in one in the middle of a run. For
the question, a petition is about a task's criteria when its obligation opens by
naming the task (`task <id>:`), or names no task and holds the task's whole
criteria or quotes at least 24 characters of them. The question reads a name
more narrowly than the rule above: the text starts with the word `task`, and the
id is one the plan holds, in whatever capitals, or has a digit in it. Any other
opening counts as naming no task there, so the judge may be asked about a task whose criteria the
text matches. The answer is held to the rule above: a replacement for another
task than the one the petition names is refused, with the same event as one
written in the ruling. So is one for a task that its petition was not asked
about, and one for a second task of the same petition: each such task records
one event with the reason `another task than the petition's`. A petition that
names no task is about the PRD when it opens with a reference to a part of the
PRD (`requirement A.1`, for example), or when the words it shares with the
criteria are the PRD's own, such as the title of a requirement that the criteria
quote. This reading is for the question alone; a replacement that the judge
writes is applied by the rule above. A petition about a task's own criteria that
quote the PRD opens with `task <id>:`, so that the judge is asked. No question
is asked for an `environmental`, `temporal` or `external` petition, for one
about a PRD requirement, or for a task with a terminal status. The question is
advice: the judge may answer that no replacement is needed, and a missing or
unusable answer leaves the first verdict as it was. It is never a failed
contract, a retry or a hold.

## Verify's own awareness of an open filing (task 014, requirement E.7, #212)

**Decision: decline.** E.7 asks whether `verify` should itself be made aware
that the task it is about to reject carries an open, unadjudicated filing,
rather than re-rejecting it on the same ground -- citing #212's own measured
cost: a filing that was silently dropped, four re-rejections on the ground it
named, and a 48-hour run that ended `unverified` because the adjudication it
needed could never arrive. This wave's E.1-E.5 fixed the actual defect (the
silent drop on the anchor test and on the parser), and having fixed that, this
second, optional question resolves to telling neither
`LoopSupervisor._verify_task` nor `task-verify.md` anything about an open
filing.

(Since v0.46 a task with an open petition is `petitioned` and is not verified at
all before its supervisor rules, and the worker loop starts no adjudication. What
follows is why verify needed no change before that.)

The reason is that the harm E.7 names is already structurally foreclosed by a
different, pre-existing seam (v0.24 requirement A.2, #114, before this wave):
`LoopSupervisor._verify_task` has exactly one call site, the `pending_verify`
loop inside `_step_worker` (`src/ralphd/engine/loop.py:9447`), and
`LoopSupervisor._maybe_run_midrun_adjudication_episode` -- scoped to EVERY
petition `petitions.open_unconfirmed_petitions` finds still open anywhere in
the run, not just the one task in front of it -- runs unconditionally, strictly
BEFORE that loop starts, on every single pass (`loop.py:9433`, and the
symmetric "held" branch at `loop.py:8386`). So a task can never reach a
SECOND `_verify_task` call while an open, unadjudicated filing on the same
obligation survives, without a bounded adjudication attempt having already run
in between -- `tests/component/judges/test_midrun_adjudication_episode.py`'s own point 1 pins
exactly this ordering ("the adjudication episode's own 'review' phase call
happens strictly BEFORE the 'verify' phase call for the task that was
`awaiting-validation`"). The #212 shape this wave fixed (E.1-E.5) was the
filing being silently dropped so this episode's own `open_unconfirmed_
petitions` call never saw it and never fired at all -- the ordering guarantee
itself was already in place and did not need building.

Teaching `_verify_task` to look at open petitions directly, on top of that
seam, would either duplicate a decision it already makes correctly --
REFUTED with a `substance` remedy already routes the task straight to
`failed`, bypassing verify entirely, and REFUTED with a `form` remedy (PRD
v0.43 A.7) already hands the task to exactly one engine-run verify against its
own `successCriteria`, with the remedy shown as context and not as a criterion
(see the refuted-petition paragraph above); a settled petition reaches the
verifier's prompt from the run's own record (below) -- or it would let an open,
still-unsettled filing change verify's OWN judgment of whether the criteria are
met. The second of those is exactly what `task-verify.md`'s "trusting nothing
the worker wrote about its own work" doctrine and the PRD's standing
prohibition against a weakened guard both forbid: an open petition is itself
a claim the worker made about its own obligation, and softening or holding a
rejection on the strength of that unsettled claim -- before an adjudicator has
ever ruled on it -- is the guard-weakening both documents already rule out.

## What the verifier is told of a settled petition

The settled record keeps, beside the obligation, the decision and a REFUTED
entry's remedy, the task that filed the petition and what the judge wrote on a
CONFIRMED entry (its `reason`, else its `remedy`), when there is either. The
judge is asked for that `reason` on every CONFIRMED entry: one or two sentences
that say why the obligation cannot be met as written and what the ruling
settles. An entry without one settles all the same. The
engine states the filing task on its own filing, as a `**Filed by task**:`
line above the fields, so the ruling stays with its task after the criteria
have changed. The verify prompt of a task lists, under `## Settled for this
task`, the CONFIRMED and REFUTED petitions that task filed or that open with
`task <id>:` naming it, and the operator amendments that bind it. A record
without a filing task belongs to the task its obligation names; one that names
none is not listed. An open petition is never listed.

`task-verify.md` says what they mean. A CONFIRMED petition and a binding
amendment settle the clause they name, and only that: the verifier does not
reject the task for it, and verifies every other clause as usual. A REFUTED
petition means that the clause stands, and its remedy is advice. The same holds
in the one re-check of a `form` remedy. After a cure, an amendment or a
CONFIRMED petition on a clause comes before the demand for a fresh case of the
finding's rule.

## Where duplicate detection lives, and what pins it

Both duplicate cases above are detected **engine-side**, never in the run's
own prose: `engine.petitions.duplicate_petition_obligations` groups every
filing in every `<wave>-petitions.md` by normalised obligation and reports
any obligation with more than one filing, and
`engine.petitions.duplicate_petition_findings` turns each into a
`severity: "blocking"`, `curable: true` finding. `LoopSupervisor` appends
those findings unconditionally in `_review_findings_channel` (whatever
review's own `findings.json` says) and names the same fact in review's own
prompt via `_duplicate_petitions_review_context`, joined at
`_review_extra_context`.

That pair is the POST-HOC pass, over whatever already landed in a
`<wave>-petitions.md` file however it got there. A worker's own structured
impossibility declaration (task 004, requirement A.1, #114 --
`HAT_SCHEMAS["worker"]["properties"]["petition"]` in
`engine/transitions.py`) never reaches that state in the first place: the
ENGINE — never the worker — is the one thing that writes a filing to disk
at all (`engine.petitions.file_worker_petition`), and it checks the same
normalised-obligation match against every already-filed petition *before*
writing, refusing a second declaration against an obligation already
filed instead of filing it. A malformed declaration (a blank obligation or
evidence field the schema's own `type: "string"` check cannot catch) is
refused the same way, through the ordinary contract re-ask ladder, and
never reaches the file either.

`tests/component/judges/test_duplicate_petition_findings.py` (9 tests) pins each case by
name:

- a second petition for the same obligation, detected and reported as one blocking finding that
  names the filing count —
  `test_a_duplicate_filing_is_detected_and_reported_as_one_blocking_finding`;
- a petition already adjudicated REFUTED and re-filed, detected and reported the same way —
  `test_a_refiled_refuted_petition_is_detected_and_reported_as_one_blocking_finding`;
- the engine/prompt surfaces themselves —
  `test_review_findings_channel_appends_duplicate_finding_engine_side`,
  `test_review_findings_channel_no_extra_finding_without_a_duplicate`,
  `test_duplicate_petitions_review_context_names_the_obligation` and
  `test_duplicate_petitions_context_joins_review_extra_context`, with
  `test_no_duplicate_when_every_obligation_has_one_filing` and
  `test_no_duplicates_across_disjoint_files_with_distinct_obligations` as
  the negative controls.

See also: `docs/review-economics.md` for the materiality rubric and the
late-cure rule this petition protocol is packaged alongside, and
`docs/prds/v0.15-impossible-is-an-answer.md` (`### Petition protocol`,
`## C — impossibility petitions (#112)`) for the original contract text this
document canonicalizes.
