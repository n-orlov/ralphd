---
name: ralphd
description: Operate ralphd autonomous coding jobs with ralphctl — launch, watch, steer, resume and tear down runs, and read a run's own record to judge whether it is healthy. Use when asked to start a ralphd job, check on one, steer one, resume one after it ends, or diagnose a run that looks stuck, degraded, expensive or finished-but-wrong. Also use when writing or reviewing a PRD for a ralphd run.
---

# Operating ralphd

A ralphd job is a container running an autonomous loop: it plans a task list from
a PRD, then works, verifies and reviews its own tasks until the PRD is satisfied
or a budget runs out. Runs last hours and spend real money, so the operator's
questions are almost always **"is it healthy?"** and **"does it need steering?"**
— not "what does the CLI do".

Two directories hold everything, and both outlive the container:

- `~/.ralphd/runs/<run-id>/` — `status.json`, `events.jsonl`, `tasks.json`,
  `notes.md` (the run's own working memory), `steering/`, `artifacts/`,
  `approaches/NN/` (archived earlier attempts), `iterations/NNNN/`
  (`meta.json`, `prompt.md`, `output.jsonl` per iteration).
- `~/.ralphd/configs/<run-id>/` — `job.yaml`, `creds/`, `skills/`, LLM wiring.
  **Contains secrets.** Never print, log or commit these files; read specific
  keys and redact.

Prefer `ralphctl` over reading these by hand; drop to the files when you need
something the CLI does not surface (an iteration's raw output, an event's exact
timestamp).

## Watching a run

```bash
ralphctl runs                        # every run, newest first
ralphctl status <run>                # state, verdict, phase, approach, iteration, usage, deadline
ralphctl tasks <run>                 # the task table (--all / --approach N for earlier attempts)
ralphctl logs <run> --tail 200       # agent transcript (--follow to tail, --iteration N for one)
ralphctl iteration <run> N           # one iteration: phase, timing, exit reason, tokens, cost
ralphctl cost <run>                  # spend per phase and per approach
ralphctl fault <run>                 # current/last fault: class, retry ladder, outage budget
ralphctl docs <run>                  # notes, review findings, composite PRD, redacted job.yaml
ralphctl artifacts <run>             # what the job left behind
ralphctl watch <run>                 # live view
ralphctl on-event <run>              # who is called back: registrations and failures
ralphctl ui --port 8420 --bind 127.0.0.1   # web hub over every run
```

### Judging health

Read these together, not one at a time:

1. **`state` + `phase` + `approach n/m`.** `phase: review` after `COMPLETE`
   means the review hat is checking the work; a rejection gets cure tasks or
   parks the run. `approach 2/m`, with the old attempt archived under
   `approaches/01`, appears only after an `answer --replan`. **A
   rejection is the harness working**, not a failure — read
   `review-findings.md` in the run dir before reporting alarm.
2. **`iteration elapsed` against the iteration cap.** `iteration_timeout_s` is
   a hard per-iteration kill. Hitting it yields `exitCode: -2`,
   `interrupted: true`, `timedOut: true` and **no task completed** — pure loss.
3. **Tasks validated vs completed**, and whether the count is moving. Minutes
   per task from recent iterations is the honest velocity number.
4. **Spend** against what the operator expected.
5. **Deadline.** Wall clock comes from `job_timeout_s`; when it fires mid-task
   the run ends wherever it is.

### Traps that produce wrong diagnoses

- **A long iteration is not a hung iteration.** Before escalating, look at what
  it is actually doing (`ralphctl logs <run> --iteration N`, and whether child
  processes/sibling containers are producing fresh output). A 49-minute
  iteration running a stability suite is healthy; a 49-minute iteration with no
  output since minute 2 is not.
- **Iteration numbers lag attempts.** Infra-outage retries are not charged as
  iterations, so `iterationsUsed` sits below the attempt number in the live
  status line. They are not missing iterations.
- **`degraded` with `ENOTFOUND` and $0 spent is DNS, not the model.** A job on
  the default bridge network gets Docker's embedded resolver, which cannot use
  the host's local stub resolver, so split-horizon names (tailnet, VPN, private
  gateways) never resolve. It will burn its entire outage budget at zero cost.
  Relaunch with `--network host`.
- **A job can lose its placed skills mid-run** (see the repo's open issues): the
  engine logs `placed skills: …` at startup and the directory can be empty
  minutes later, after which the agent cannot discover them and, e.g., sends no
  notifications. If the operator depends on a skill, verify it is still placed
  (`ralphctl skills <run> ls`) rather than assuming the startup log.
- **Absence of evidence in one channel is not evidence of absence.** Grep for a
  behaviour more than one way before reporting it missing (an HTTP call may be
  `curl` in one iteration and `python3 urllib.request` in the next).
- **A `task.repoll_backoff` deferral is the engine waiting, not a hang.** It
  marks a re-poll that backed off instead of resetting on free tool activity;
  treat it like any other healthy wait, not a stall.
- **A `cure.sweep_reopened` event is the sweep being correctly re-run**, not a
  regression: a cure pass re-opens every validated sweep task so the final
  sweep repeats on the cured sha.

## Being called back

The session which owns a run subscribes to it and does not poll.

Instead of polling, register a command that is run on your machine when a run
needs attention or ends:

```bash
ralphctl start --prd PRD.md --on-event 'my-chat send session-7 -'   # a new run
ralphctl on-event <run> --exec 'my-chat send session-7 -'           # an existing one, after any resume has returned
ralphctl on-event <run>                                             # what is registered, waiting and failing
ralphctl on-event <run> --remove                                    # stop being called
```

The command reads one line of JSON on stdin. Each of its `events` has an `id`,
`run`, `time` and `type`, some a `reason` or a `task`, and a `stateDir` when the
run is not under `~/.ralphd` (set `RALPHD_REGISTRY` to it for the commands
below); a very large backlog also has `folded` counts. It carries no text written
by the job. Keep secrets out of the command line and in a file the command reads.

- **A call is a hint; the run's own record is the truth.** Look before you act:
  the question may be answered, or the run resumed, by the time you read it.
- **An id can repeat.** A retried event keeps its id, so skip the ids you have
  already handled.
- **A receiver that is busy exits non-zero.** Only exit `0` counts as received;
  anything else is tried again later with everything that waits by then.
- Calls go out only while this machine is on, and what was not delivered before
  `ralphctl rm` is lost. The engine's `on_complete_cmd` and notifier are
  separate things.

What to do for each event type:

- `input_needed`: `ralphctl status <run>` for the question; if the run still waits, `ralphctl answer <run>`.
  With the reason `declared`, `operator_files` or `long_wait` this is not a parked run:
  a deferred task waits and `answer` has nothing to answer. `status` shows the task and
  since when. A steer, a ruling (`ralphctl rule`), an amendment (`ralphctl amend`) or
  taking the deferral back (`ralphctl undefer <run> <task>`) moves the run. `long_wait`
  only says that the run was idle for 6 hours; a long build raises it too.
  With the reason `petition` it is no parked run either: a worker found its task (`task`)
  impossible as written, the task waits for your ruling and the others go on. Read the
  petition in `petitions` of the run's `tasks.json`, then rule on the task with
  `ralphctl amend <run> <task> --petition <id>` and your decision: `"new criteria"`,
  `--clause "old" "new"`, `--waive "reason"`, `--reopen "reason"` to have it done as
  written, or `--status validated|skipped`. Without the id the command is refused and
  prints itself with it.
  With the reason `ruling_refused` the engine could not apply your `amend` to the task
  (`task`), because the run had moved on, and changed nothing. `ralphctl status` gives the
  reason; read the task and its petitions again and send a new ruling.
- `task_failed`: `ralphctl tasks <run>` (`task` names it, when given); redirect with `ralphctl steer <run>` if the run does not recover.
- `plan_rejected`: `ralphctl docs <run>`; the planner normally revises by itself, else `ralphctl steer <run>`.
- `review_rejected`: `ralphctl docs <run>` for the findings; the run cures them itself, and `ralphctl rule <run> --file F` records a ruling on a wrong one.
- `budget_near`: `ralphctl status <run>` and `ralphctl cost <run>`; raise what is running out with `ralphctl budget <run>`.
- `run_ended`: `ralphctl status <run>`, and `ralphctl fault <run>` when the `reason` is not `succeeded`; continue with `ralphctl resume <run>` (an `exhausted` run needs a top-up, such as `--iterations +N`).

## Ways of operating

The aim: a session spends tokens only when a run needs a decision or an action.
Every wake-up makes the session read its context again, so ten "all is well"
checks can cost as much as one real piece of work.

- **Development goes through a run.** A session writes the PRD, launches,
  reacts and wraps up. It does by hand only what takes very little effort, such
  as a small spike that answers one question. A spike that grows becomes a run
  with its own PRD.
- **One babysitting session per run**, subscribed with `--on-event` at launch.
  It reacts to problems, and it wraps up when the run ends.
- **Wake for a need, not by the clock.** Between calls the session is idle: no
  polling, no hourly look, no wake-up only to renew a lease or to say that
  nothing changed. If you want a safety look in case something was missed, once
  or twice a day is enough, for all runs together.
- **Report upwards only what the reader must act on or decide**, and the final
  result. Write progress to a log that they can read when they want to. Don't
  acknowledge a message that needs no answer: the reply wakes the other side.

### The babysitting session

1. **Subscribe at launch** with `start --on-event`, so nothing is missed. To
   take over a run that is already going: `on-event <run> --exec`, then remove
   the previous owner's registration by its id.
2. **Check it once:** `ralphctl on-event <run>` shows the registration `live` and
   no failure. Then end your turn; the call starts the next one. Check again
   after a `resume`, and register only after `resume` has returned.
3. **When woken**, read the record (`status`, then what the list of event types
   names), act, write down what you did, and end the turn again.
   An `input_needed` with the reason `declared`, `operator_files` or
   `long_wait` is not a parked run: a deferred task waits, and `answer` does not
   settle it. The same holds for `petition`: `ralphctl amend` settles it.
4. **Let a script, not the session, watch for what no event tells.** It looks
   every 5 minutes or so, read-only (`ralphctl --json status`), logs one line per
   look, and wakes the session only for these, once per cause:
   - no new iteration and no newly validated task for about 3 hours, unless the
     run is known to wait for something;
   - an iteration about 30 minutes past its cap, health that stays bad for 30
     minutes, or no status at all;
   - the run ended or waits for input, and no call came within about 20 minutes;
   - the registration is not `live`, or is `failing`;
   - at the present pace the iterations or the time will not last.

   The numbers are starting values. Try each alarm on made-up input first, make
   sure that the end of the script itself is noticed, start it again after a
   reboot, and stop it when the run is over.
5. **Not every event needs the session.** The planner answers the first
   `plan_rejected` or two of a plan by itself, and the run cures an ordinary
   `review_rejected` by itself. A receiver may drop such events: it exits `0` for
   them, keeps the `id`s it has seen so that a retried event is not counted
   twice, and passes on everything else.
6. **Something outside the run**, such as a CI build: one background wait for
   that one build, which wakes the session once, at its end.
7. **An engine without run callbacks** sends no `plan_rejected` and no
   `budget_near` for iterations or deadline: let the script watch those.
8. **Wrap up when the run ends:** read the verdict and check the result
   yourself, land it or resume it, report once, stop the script, remove the
   registration (`on-event <run> --remove <id>`, or later calls fail and are
   retried without end), clean up what the run left, and close the session.

## Writing a PRD

**Read [writing-a-prd.md](writing-a-prd.md) before drafting or editing any
PRD.** In short, a PRD asks for two things only: the main spec is reasonably
complete and does not contradict the live code, and the live code works,
proven by tests that run in CI. Review enforces the PRD's **letter** and
anything it can check it can reject, so:

- write each requirement as a behaviour plus the test that fails without it;
- ask for **no paperwork** — no tracked reports, records, close-outs, audits,
  sha narratives or counts in prose; run evidence stays in the run dir;
- paste a `## Materiality rubric` inline that blocks only on substance
  (behaviour absent or wrong, named test missing or red, spec contradicts
  code, secret exposed) and never on "a claim in a tracked record is false";
- end with one sweep, and commit nothing after it: no CI-run report, record,
  close-out, notes file or doc touch-up; `origin/main`'s head when the run
  ends is the swept sha; issue closure is a comment, not a tracked file. A
  review cure is the only thing that may land after the sweep — it re-runs
  the whole sweep on the cured sha.

Operator corollary: when `review-findings.md` marks a blocking finding
**`curable: false`**, the engine does not stop — it replans and burns the
remaining approaches on the same rock. Amend (`ralphctl amend`) or abort the
moment you see one. And a task-level `--waive` clears one task's criteria only;
review still enforces the PRD requirement behind it — waive the obligation,
not just the task.

## Launching

```bash
ralphctl doctor                      # preflight first
ralphctl start --prd PRD.md --workspace ~/Projects/thing \
  --run-id thing-phase1 --iterations 500 --max-approaches 8 \
  --timeout 720 --iteration-timeout 120 \
  --skills DIR --creds DIR --network host --vigilant --reflect
```

- **`--timeout` and `--iteration-timeout` are MINUTES** (integers), whatever a
  stale example may show.
- **`--network host`** whenever the LLM gateway or any dependency resolves only
  through split-horizon DNS. Harmless otherwise.
- **Optional review gates.** `--pre-review-gate CMD` runs the project's own strict
  gate (lint, complexity, coverage) after a cure pass and before the confirmation
  review; one failure inserts a repair task. The granted pass counts as its cure round
  as before; the gate and the repair task charge no extra round.
  `--confirm-last-cure-pass` parks the run in `awaiting_input` (`trigger:
  last_cure_pass`) before the last cure round of a phase or final review, so the
  operator answers with `ralphctl answer`. `--mid-plan-review` does nothing on a
  phased plan (`mid_plan_review.suppressed_phased` is logged once).
- **`--allow-docker`** gives the job the host docker socket: root-equivalent host
  access. Only for a PRD you trust, and only when the work genuinely needs
  sibling containers. An image without the label `ralphd.docker-proxy=1` cannot
  label what the job creates: `start` warns, or exits 2 under another label
  prefix, another `--docker-reap` than `caller`, or a kept container of the same
  run id.
- **`--skills` / `--creds` are copied at start and are not recorded in
  `job.yaml`.** When relaunching or reproducing a run, diff against the previous
  run's config dir instead of trusting `job.yaml` to tell you what it had.
- **Models and harnesses come from the host by default.** The registry config
  (`~/.ralphd/config.yaml`: `model`, `thinking`, `models:`, `model_tiers:`,
  `harnesses:`) is the operator's lineup, and a `start` with no model flags
  inherits it. `--template`, `--model-for`, `--model-for-tier`,
  `--harness-for` and `--thinking` each override it for the hats they name, so
  pass them only when the operator asks for that override. Do not pick a
  "better" or "newer" model yourself: keeping the lineup current is the
  operator's job, done in that file.
- When the operator does ask: hats that can take their own model are
  `planning`, `worker`, `verify`, `review`, `plan_review`, `reflect`, `router`,
  `steer` and `verdict_gate`; per tier via `--model-for-tier HAT:TIER=REF`
  (`trivial`/`normal`/`hard`).

**Confirm the parameters with the operator before starting.** A launch commits
hours of wall clock and real money; state the run id, the model per hat **as
resolved from the host lineup** (read it back from the registry config, plus
any override the operator asked for), iteration and approach budgets, timeout,
network and workspace, and let them correct you.

## Steering

```bash
ralphctl steer <run> --file steer-003.txt --name budget-cut
ralphctl steer <run> --list            # pending and applied, works after the container is gone
ralphctl budget <run> +200             # top up iterations in flight
ralphctl amend <run> <task> ...        # rule on a task; --help shows the forms
```

Steering is consumed at the next iteration boundary (`steering.received` →
`steering.consumed`); `--now` also interrupts the current iteration, which
throws away that iteration's work — justify it before using it.

A task graph that faults a second time in one approach parks the run
(`deadEndKind: no_selectable`, the question names the faulty edges); a bare
`ralphctl answer <run>` replans that approach once more.

Three worker iterations in a row without progress park it too (`deadEndKind:
stagnation`): a bare `ralphctl answer <run>` goes on in the same approach with a
fresh count. If the question names a task split off another one that used up its own
progress budget, the same answer gives it one more budget. Nothing is archived unless
you answer `--replan`.

Planning that brings no acceptable plan parks it as well (`deadEndKind:
plan_not_accepted`): the plan was rejected once more than `contract_retry_max` allows, or
three planning sessions in a row brought none. `ralphctl status <run>` prints the newest
findings. A bare `ralphctl answer <run>` plans again with a fresh bound; add
`--note-file <file>`, or `steer` first, to tell planning what to do differently.

`ralphctl answer <run> --replan` at any other dead end or a findings park archives the
approach, closes the open findings that the question names and plans the next
approach on the same workspace tree. With no approach left it grants one.
`--cure-rounds 0` means the same.

A `failed` or `petitioned` task, or a run parked on one (a `dead_end` or
`petition_hold` park), is reopened with
`ralphctl amend <run> <task> --reopen --file <ruling>`: the file is the task's
replacement criteria, the task goes back to `pending` with its attempts reset,
and a park that names the task (`inputQuestion.tasks` on a `dead_end` park,
`inputQuestion.heldTasks` on a `petition_hold` park) is released by the reopen
itself, so no bare `answer` follows; reopening a task the park does not name
leaves the run parked, so `answer` it (or `ralphctl abort` it, which needs no
answer). `--reopen "<reason>"` does the same and keeps the criteria. Both also take a
`skipped` task and are refused, naming the status, for any other. Edit the plan through `steer` or `amend --reopen`,
never by hand in `tasks.json`: the engine's own record is authoritative and
overwrites a host edit. The overwrite is not silent: the engine's next plan
write emits a `plan.external_edit_refused` event (in the run's `events.jsonl`)
naming `steer` and `amend --reopen`, then restores the file -- whatever the
edit left in it, including text that does not parse or is not shaped like a plan.

A run parked in `awaiting_input` is answered with `ralphctl answer <run>`; a
`--note-file <path>` (with `--name <slug>`) on it is recorded as a ruling under
`rulings/` at every kind of park, the output names it (`rulingFile`), and a note
that cannot be recorded is refused with the park still held, never dropped.
An answer that waives every blocking finding of a final review is refused while
a petition that review was put has no ruling: settle the petitioned task first.
`ralphctl abort <run>` ends a parked or paused run `aborted`; `resume` still
applies to it.

A steer that lands well is written like a report, not a wish:

- **Cite evidence.** Exact times, shas, event names, file paths. The run can
  check those; it cannot check "please be careful".
- **Credit what is going well**, specifically. It tells the run which of its own
  habits to keep.
- **Own your corrections.** If an earlier steer was wrong, or you are
  withdrawing an instruction you gave (a scope cut, a deferral), say so
  explicitly and say why the premise changed. A silently-reversed instruction
  leaves the run guessing which one is live.
- **Be actionable at the top.** Front-load what to do next; put the reasoning
  under it.
- Do not ask for work the run has already done — read `notes.md` and
  `ralphctl tasks` first.

## Resuming

`resume` starts a fresh container over the same run dir: tasks, notes, plan,
commits and issue state all persist. It is the same run continuing.

```bash
# a longer wall clock is NOT a resume flag — edit the run's job.yaml first:
#   job_timeout_s: 43200        (the deadline is computed at engine start)
ralphctl resume <run> --iterations +500
```

- **`resume` has no `--timeout`.** The window comes from `job_timeout_s` in
  `~/.ralphd/configs/<run>/job.yaml`, read when the engine starts — so editing
  it before resuming grants a full fresh window.
- `--iterations +N` adds to the existing budget; a bare integer sets it.
- **Docker access is replayed.** A run started with
  `--allow-docker` keeps the socket on a bare `resume` and on auto-resume;
  `resume --no-allow-docker` drops it and later bare resumes keep it dropped.
  If a recorded socket is missing, resume refuses (exit 2) instead of
  dropping it silently. `ralphctl status` shows it on the `docker:` line. A
  run with no recorded docker setting needs `--allow-docker` once; it is
  recorded from then on.
- The workspaces, `--network` and the image come from the launch record
  (`~/.ralphd/configs/<run>/launch.json`), never from `host.json`. A run
  without an intact record (one from before 0.44.0) exits 2 until you give the
  whole choice: `--workspace DIR[:NAME]` (repeatable) or `--no-workspace`, plus
  `--image REF` or `--default-image`. Those workspace options and
  `--default-image` are refused when the record is intact. Take the values from
  what you know of the launch; the run directory's `host.json` names them too,
  but the job can write it, so check them first. `doctor --fix` cannot resume
  such a run.
- If the run's image is gone from the daemon, `resume` rebuilds it only from a
  `base_image` recipe. With a `dockerfile` recipe, or none, it exits 2 naming
  the image: build it yourself, then `resume <run> --image REF`.
  `--default-image` is refused for a `dockerfile` recipe too.
- A second `resume` waits up to ten minutes for the first (`launch.lock`), then
  exits 5.
- `--network` and the image default to what the run recorded. **Do not pin
  `--image` without a reason** — the default already reproduces the recorded
  image and keeps its provenance, which pinning discards.
- **Changing a run's models or harnesses mid-run:** edit `models:`,
  `model_tiers:` and `harnesses:` in `~/.ralphd/configs/<run>/job.yaml` (and
  `llm-wiring.json` if the provider wiring changes), then abort and resume. Only
  when the operator asks for the change.
- The resumed container runs the **same image**, so fixes the run itself wrote
  to its workspace are not live in its own engine. Do not let a run record its
  own unshipped fixes as exercised.

## Ending a run

Order matters; each step refuses if the previous one has not happened:

```bash
ralphctl abort <run>            # terminate the job
ralphctl stop <run> --force     # stop refuses while the job is running
ralphctl rm <run> --force       # rm refuses while the container still exists
```

One `abort` is enough for a run parked in `awaiting_input` or paused: the run
ends `aborted` without another dispatch, and the park or pause is not re-entered.

An aborted or stopped run can still be continued with `resume`. **`rm` cannot be
undone:** it deletes the run's registry and config dirs (history, tasks, notes,
artifacts), not just the container. Never run it unless the operator wants the
run gone.

`ralphctl repair <run>` diagnoses (and, guarded, fixes) inconsistent run-dir
state, e.g. after a host crash.

## Cleaning up

Be surgical. A ralphd host usually has several live runs and their sibling
containers on it, plus content-hashed images other runs still need.

- **Never** `docker prune`, and never a label- or wildcard-filtered
  `docker rm`/`rmi`. Remove containers and images by **exact name and exact
  tag** only.
- **Never signal by pattern** (`pkill -f`, `killall`). Resolve a PID, verify
  what it is, then signal that PID.
- Other checkouts on the host may be the live workspaces of other runs. Do not
  edit, stash or clean a working tree without checking which run owns it.
