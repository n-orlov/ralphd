#!/usr/bin/env python3
"""Stub `pi` for black-box engine tests.

Reads the phase prompt on stdin, emits pi-shaped NDJSON on stdout, and mutates
run-dir state files the way a real agent iteration would. Scenario knobs come
from env vars set by the test:

  STUB_RUN_DIR        run dir (required)
  STUB_TASKS          number of tasks the planner creates (default 2)
  STUB_UNSATISFIABLE_TASK_IDS  comma-separated task ids (task 120, #60): the
                      first worker iteration assigned one of these ids
                      reports `verdict: "unsatisfiable"` (task_id + a stub
                      reason) through the worker contract instead of the
                      ordinary completion payload -- the harness applies
                      this by moving that task to `skipped`
                      (`state.TASK_DEPENDENCY_DEAD_STATUSES`), a real,
                      already-implemented way for a black-box test to make
                      a task genuinely dead without smuggling a `status`
                      through the planner's contract (which task 120's
                      lint now refuses outright).
  STUB_HOLD_FILE      task 007 (B.1): a bounded, env-driven hold primitive
                      every phase's invocation applies. Every phase except
                      Worker applies it BEFORE its own role logic runs, at
                      the very top of the script; Worker applies it at the
                      same point it already applied its STUB_SLEEP padding
                      (task 008/B.2) -- after its own role logic (task
                      pick, any STUB_REWRITE_CRITERIA mutation, and any
                      STUB_RICH_EVENTS preamble it already flushed) has
                      run, so a hold-based test can still observe a
                      partially-written transcript the way a STUB_SLEEP-
                      based one used to. When set, this invocation blocks
                      until the named path exists on disk (the test's own
                      release signal, e.g. `path.touch()` once the test has
                      observed whatever it needed mid-iteration) OR
                      STUB_HOLD_TIMEOUT_S seconds elapse (default 5.0 -- a
                      SMALL bounded fallback, never anything close to the
                      real iteration timeout), whichever comes first.
                      Released -> the invocation proceeds to its ordinary
                      role logic. NOT released by the bound -> this is a
                      test bug, and the stub treats it as one: it writes
                      `stub: hold ... never released` to stderr naming the
                      bound and EXITS NONZERO (exit code 3) without
                      emitting any role payload, so the invoking test
                      FAILS on the bound instead of hanging or quietly
                      passing on a window that never opened. The actual
                      wait duration (seconds) is always recorded to
                      `STUB_HOLD_FILE + ".stub-hold-duration"`, released or
                      timed out either way, so a test can assert its own
                      recorded duration stayed within the bound plus a
                      stated margin.
                      Task 019 follow-on (steer 003/004's "CAUSE and
                      OBSERVE" rule): the moment an invocation ENTERS the
                      hold -- before its first poll -- it writes
                      `STUB_HOLD_FILE + ".stub-hold-entered"` containing
                      the phase name (or `"*"` when STUB_HOLD_PHASE is
                      unset). A test that must act only once the held
                      child is genuinely in flight (POST /abort against a
                      mid-worker iteration; measuring real elapsed time
                      from a point the run has provably reached) waits for
                      that marker instead of waiting on `state: running`
                      and hoping the child has been spawned by then --
                      status.json's `currentIteration` is written around
                      the spawn, so it is not proof the child process is
                      running. `tests/conftest.py::wait_hold_entered` is
                      the shared reader.
  STUB_HOLD_TIMEOUT_S the fallback bound (seconds) for STUB_HOLD_FILE above
                      (default 5.0). Ignored when STUB_HOLD_FILE is unset.
                      Exceeding it is a failure (exit code 3), never a
                      silent continue.
  STUB_HOLD_POLL_S    poll interval (seconds) while waiting on STUB_HOLD_FILE
                      (default 0.02). Ignored when STUB_HOLD_FILE is unset.
  STUB_HOLD_PHASE     task 008 (B.2): restricts the hold above to exactly
                      the invocation(s) whose own phase name (`"planning"`,
                      `"plan_review"`, `"worker"`, `"review"`,
                      `"verdict_gate"`, `"verify"`, `"reflect"` -- the same
                      strings `engine/loop.py`'s own `run_iteration(phase,
                      ...)` calls use) equals this value; every other
                      phase's invocation skips the hold entirely, unheld,
                      no matter how STUB_HOLD_FILE/STUB_HOLD_TIMEOUT_S are
                      set. Unset (the default) -- unchanged from task
                      007/B.1 -- applies the hold to EVERY invocation
                      unconditionally, which is exactly what a test that
                      opens a hold on the very FIRST invocation of a run
                      (e.g. a crash mid-planning) still wants, but is
                      never sufficient on its own for a LATER phase: a
                      single shared hold file cannot tell "block worker,
                      not the planning iteration that necessarily runs
                      before it" apart, since existence is a one-way,
                      whole-run-wide latch (once released every
                      invocation from then on -- past AND future -- passes
                      through instantly; while unreleased every invocation
                      that checks it blocks, planning included). Naming
                      the target phase is what makes "let planning (and
                      any other earlier phase) run normally, then hold
                      worker/review/verify/reflect" possible at all.
  STUB_HOLD_REARM_MAX task 010 (B.4): lets a single STUB_HOLD_FILE gate MORE
                      than the first matching-phase invocation -- once an
                      occurrence's hold is released, if fewer than this
                      many re-arms have been used so far, the hold file is
                      immediately deleted again (inside this same
                      invocation, before it does anything else), so the
                      NEXT matching-phase invocation blocks exactly the
                      same way, waiting for the test to `touch()` it again.
                      Default 0 (unset): the original one-shot latch --
                      once released, every invocation from then on passes
                      through instantly. A test that needs N sequential
                      checkpoints (e.g. two successive config PUTs, each
                      observed by a separate later iteration) sets this to
                      N-1 and calls `touch()` once per checkpoint; the
                      (N+1)th and every later invocation then runs
                      unheld, exactly like the plain one-shot case.
  STUB_REVIEW_FAILS   how many reviews reject before verifying (default 0)
  STUB_WORKER_PETITION  task 005 (G.5): a JSON object with the three
                      strings a worker's structured impossibility petition
                      declares (`obligation`, `type`, `evidence`,
                      `docs/petition-format.md`). The FIRST worker
                      invocation that reports an ordinary
                      `verdict: "complete"` carries it on that same
                      payload's `petition` field (its own marker file, so
                      exactly one declaration is made however many worker
                      iterations the flow takes -- a second filing of the
                      same obligation is a duplicate the engine refuses).
                      Because `petitions.file_worker_petition` only ever
                      files into a `<wave>-petitions.md` that already
                      exists under the workspace's `artifacts/reports/`,
                      the same invocation first creates that file if the
                      workspace carries none (cwd IS the workspace for a
                      real `pi` iteration) -- the pre-created petitions
                      file a real wave's planning phase places. The wave
                      token is STUB_PETITIONS_WAVE (default `v0.0`).
  STUB_REVIEW_ADJUDICATIONS  task 005 (G.5): a JSON array of
                      `petition_adjudications` entries (`obligation` plus
                      `adjudication`: `CONFIRMED`/`REFUTED`, a REFUTED one
                      also carrying `remedy`) -- `HAT_SCHEMAS["review"]`'s
                      own optional field. Every VERIFYING review reply
                      carries them, which includes the bounded mid-run
                      adjudication episode the engine runs on the review
                      hat's own model while a petition is open
                      (`_maybe_run_midrun_adjudication_episode`); the
                      engine's own write paths are idempotent, so a later
                      ordinary review pass repeating the same entries
                      neither double-appends the adjudication line in the
                      tracked file nor rewrites the run-scope record.
  STUB_REVIEW_CURABLE_REJECT_COUNT  task 023 (C.3, #141): how many `review`
                      invocations reject with an all-curable BLOCKING
                      findings channel before the next one verifies
                      (mirrors STUB_VERDICT_GATE_REJECT_COUNT's own "N
                      times, then approve" shape, with its own marker
                      file and its own counter, so it composes with
                      STUB_REVIEW_FAILS/STUB_REVIEW_MALFORMED_COUNT
                      without disturbing either). Checked BEFORE
                      STUB_REVIEW_FAILS (but AFTER STUB_REVIEW_MALFORMED_
                      COUNT, same precedence order as the malformed knob's
                      own comment describes), so a test that only sets
                      this one gets exactly "reject once with curable
                      findings, then verify" -- the cure-pass scenario
                      `_review_cure_pass_available` exists for. Every
                      rejecting invocation writes BOTH the free-markdown
                      `review-findings.md` (`findings_path` in the
                      payload) and the structured sidecar `review-
                      findings.json` -- one BLOCKING, `curable: true`
                      finding, matching `engine.findings.FINDING_SCHEMA`;
                      from the second rejection on it also carries
                      `regression: true`, so a confirmation review (B.3)
                      keeps it blocking. Once the count is spent, the next (verifying)
                      invocation removes any `review-findings.json` this
                      knob wrote, so the engine's own "a verified claim
                      may never contradict a still-present blocking
                      finding" check (`_review_verdict`) never refuses it
                      for a channel that is no longer true.
  STUB_REVIEW_CURABLE_INVALIDATES  task 034 (#167, #171): a JSON array of
                      in-checkout paths, folded into the curable finding's
                      own `invalidates` field ONLY while a rejection from
                      STUB_REVIEW_CURABLE_REJECT_COUNT is being written --
                      no marker of its own, no effect once that knob is
                      unset or spent. Lets a flow replay the v0.19.1
                      approach-2 incident where a cure pass's own test-fix
                      commit landed after a recorded sweep: `insert_cure_
                      tasks` reads this exactly like a real review hat's
                      `invalidates` list would, re-opening the plan's own
                      final lane-evidence record chain instead of
                      appending a brand-new re-take task for it. Unset
                      (the default) writes no `invalidates` key at all,
                      byte-for-byte the finding every test predating this
                      task already relies on.
  STUB_REVIEW_MALFORMED_COUNT  task 033 (G.5, #130): like
                      STUB_REVIEW_FAILS's own "N times, then verify" shape
                      but with NO parseable `review` contract payload at
                      all (prose, no JSON), so it trips the engine's own
                      uncharged re-ask ladder instead of the well-formed
                      `rejected` verdict STUB_REVIEW_FAILS emits -- checked
                      first, against the SAME `review-count` marker index,
                      so combining the two knobs is well-defined but no
                      test in this tree needs to. The ladder's re-asks fall
                      to this stub's `else` branch (no `Role: Reviewer`
                      marker in the re-ask prompt) and are also
                      unparseable, so it exhausts naturally.
  STUB_PLAN_REVIEW_OVERSIZED_OBJECTION  task 029 (#157, requirement D.4): if
                      set, every `plan_review` invocation applies
                      `prompts/plan_review.md`'s own checklist ITEM 8 to the
                      plan already on disk (`tasks.json`, written by
                      `enforce_plan_ingestion` strictly before this gate
                      runs) and objects -- naming the offending task id and
                      its estimate in the `reason` -- when a task carries
                      `estimatedIterations` above 3 while the proposal's own
                      bound `Stage N` tasks do not actually decompose THAT
                      work. Deliberately STRICTER than
                      `plan_ingestion._staged_decomposition_gap`, which is
                      the point of item 8: the ingestion regex counts two
                      bound, labelled, measurable stage tasks and stops, so a
                      plan whose "stages" are unrelated work slips past it
                      and reaches the peer with the oversized task still one
                      flat, unstaged demand. The stub's near-miss read is a
                      subject-word overlap: a stage task counts as covering
                      the oversized task only if its own title/criteria share
                      a substantive word (>= 5 letters, generic scaffolding
                      words excluded) with the oversized task's title, and
                      fewer than two covering stages is the objection. Limit
                      of this double, stated rather than implied: it reads
                      only DIRECT bindings (the stage's `dependsOn` naming
                      the oversized task, the oversized task's `dependsOn`
                      naming the stage, or the stage naming its id in text),
                      never the chained form the ingestion lint also accepts.
                      Checked BEFORE STUB_PLAN_REVIEW_OBJECTIONS' counter, so
                      the two knobs never have to be combined.
  STUB_PLANNING_AFTER_OBJECTION_TASKS_JSON  task 029 (#157): a tasks list the
                      planner submits only once its own prompt already
                      carries the engine's `plan_review` objection block
                      ("## Peer plan review objected to your previous
                      plan"), i.e. only on the revision the peer gate asked
                      for. The STUB_PLANNING_RETRY_TASKS_JSON knob below is
                      the same idea for INGESTION's re-prompt; this one is
                      the peer gate's, and it takes precedence when both
                      markers somehow appear.
  STUB_PLAN_REVIEW_OBJECTIONS  how many `plan_review` invocations object
                      (verdict "objected", a stub reason) before the next one
                      approves (default 0) -- task 029 (#130): 0 is the
                      plain-approval scenario, >=1 is the objection-then-
                      revision scenario (the engine routes an `objected`
                      reply with revision budget left back to `planning`,
                      which re-invokes this same stub's `Role: Planner`
                      branch, so the next `plan_review` invocation is the
                      one that approves). Counted with its own marker file,
                      independent of every other counter in this stub.
  STUB_VERDICT_GATE_REJECT  if set, every `verdict_gate` invocation rejects
                      (verdict "rejected", a stub reason) instead of
                      approving (task 029, #130) -- unset is the plain-
                      approval scenario.
  STUB_VERDICT_GATE_REJECT_COUNT  task 031 (G.3, #130): how many
                      `verdict_gate` invocations reject before the next one
                      approves (mirrors STUB_PLAN_REVIEW_OBJECTIONS's own
                      "N times, then approve" shape one level up, with its
                      own marker file). Takes precedence over the plain
                      boolean STUB_VERDICT_GATE_REJECT when both are set, so
                      a second, later approach's gate invocation can
                      genuinely approve rather than rejecting forever. Every
                      rejecting invocation writes BOTH the free-markdown
                      `verdict-gate-findings.md` (`findings_path` in the
                      payload) and the structured sidecar `verdict-gate-
                      findings.json` -- one finding, matching `engine.
                      findings.FINDING_SCHEMA`, deliberately with no
                      `author` field set, so a test reading the archived
                      copy back can prove the engine's own attribution
                      (`findings.attribute_authorship`), not the hat's
                      say-so, is what put `author: "verdict_gate"` there.
  STUB_VERDICT_GATE_MALFORMED_COUNT  task 033 (G.5, #130): how many of the
                      FIRST `Role: Peer verdict gate (BLIND)` invocations
                      reply with NO parseable `verdict_gate` contract
                      payload at all (prose, no JSON) -- its own marker
                      file, checked BEFORE STUB_VERDICT_GATE_REJECT_COUNT/
                      STUB_VERDICT_GATE_REJECT, so a later invocation (e.g.
                      a second approach's own gate call) can still approve
                      normally. The ladder's re-asks fall to this stub's
                      `else` branch (no `Role: Peer verdict gate` marker in
                      the re-ask prompt) and are also unparseable, so it
                      exhausts naturally.
  STUB_STEER_TOOL_CALLS  task 030 (G.2, #130): a JSON array of
                      `{"tool": ..., "args": {...}}` objects. A `Role: Steer`
                      invocation issues each one through the REAL hat-side
                      client (`python -m ralphd.engine.hat_tools <tool>`,
                      spawned as its OWN subprocess exactly as the generated
                      `pi` extension's `callEngine()` does, with
                      `RALPHD_HAT_TOOLS_RUN` pointed at the run dir) rather
                      than importing `hat_tools` in-process -- the call
                      crosses the same process boundary the engine's broker
                      is serving on the OTHER side of the spool. Every
                      response is collected and written to
                      `.stub-steer-tool-responses.json` (a JSON array, same
                      order) for the test to read.
                      Every `Role: Steer` invocation ALSO writes
                      `.stub-steer-uid.json` unconditionally: the uid/euid/gid
                      the hat's own process actually runs as, plus the errno of
                      a NON-destructive `open(<run>/tasks.json, "r+")` probe
                      (`tasksOpenRwErrno`, null when the open succeeded -- the
                      file is never written or truncated by the probe). Under
                      the real container boundary that errno is EACCES: the hat
                      uid cannot write the task record at all, which is the
                      whole reason the spool exists (see
                      `tests/test_steer_tool_spool_two_uid_docker_task030.py`).
  STUB_STEER_MALFORMED_REQUEST  if set, a `Role: Steer` invocation ALSO
                      drops one hand-written, deliberately-unparseable file
                      straight into `<run>/hat-tools/requests/` (never
                      through `hat_tools.call()`, which always writes valid
                      JSON) -- the malformed-client shape
                      `SteerToolBroker.serve_once()`'s `except (OSError,
                      json.JSONDecodeError)` branch exists for. The request
                      id is fixed (`stub-malformed`), so the test can read
                      its answer straight out of
                      `hat-tools/responses/stub-malformed.json` afterwards.
  STUB_REVIEW_TOOL_CALLS  task 025 (H.1/H.4, #264): the SAME shape and
                      mechanism as STUB_STEER_TOOL_CALLS above (a JSON
                      array of `{"tool": ..., "args": {...}}`, each issued
                      through the real hat-side client as its own
                      subprocess), but for a `Role: Reviewer` invocation,
                      and applied BEFORE that invocation's own hold point
                      (`STUB_HOLD_PHASE=review`) rather than after it --
                      Reviewer is excluded from the shared top-of-file
                      `_apply_hold` call for exactly this reason, the same
                      way Worker already is. This lets a test call the
                      review hat's `record-verdict` tool, wait for that
                      write to land, and only THEN release a SIGKILL onto
                      the held child -- proving the checkpoint survives a
                      kill without racing the write against it. Responses
                      collected to `.stub-review-tool-responses.json`.
  STUB_WORKER_STALLS  if set, worker never changes tasks.json (stagnation test)
  STUB_WORKER_STALLS_BY_APPROACH  comma-separated stall texts, one per
                      approach (task 026, #61 -- structural-wall signature)
  STUB_WORKER_WORK_FAULT  if set, every Worker invocation emits real
                      assistant text/tokens (produced traffic) then exits
                      1 with no verdict reported at all -- a deterministic
                      "work" fault classification (task 123, #60): unlike
                      STUB_INSTANT_FAIL_COUNT/STUB_WORKER_STALLS this never
                      trips the infra-retry wrapper or the stagnation
                      guard's infra/signal carve-out, so the assigned
                      task's pre-spawn in-progress claim is expected to
                      stay in-progress, never rolled back to pending.
  STUB_TOOL_SLEEP     seconds to sleep AFTER emitting `tool_execution_start`
                      but BEFORE emitting the matching `tool_execution_end`
                      inside `emit_rich_preamble` (default 0; only takes
                      effect when STUB_RICH_EVENTS is also set). Opens a
                      real, observable window in which a follow subprocess
                      can read the live invocation line off
                      `ralphctl logs -f` strictly before the tool call's
                      completion event exists at all -- but the window is a
                      fixed wall-clock guess measured from the stub's OWN
                      emission, so a reader whose delivery lag eats the
                      margin sees the completion inside its own check
                      window (this is what made task 004's liveness node
                      red on a loaded hosted runner). Prefer
                      STUB_TOOL_HOLD_FILE below for a proof that needs the
                      tool call to still be in flight.
  STUB_TOOL_HOLD_FILE  approach-4 task 010: the DETERMINISTIC replacement
                      for the STUB_TOOL_SLEEP window above -- the same
                      bounded hold primitive STUB_HOLD_FILE gives a whole
                      phase, applied to the gap between
                      `tool_execution_start` and `tool_execution_end`
                      inside `emit_rich_preamble`. When set, the stub emits
                      and flushes `tool_execution_start`, then BLOCKS until
                      this path exists (the reader's own release signal,
                      once it has observed everything it needs to observe
                      about a still-in-flight tool call) or
                      STUB_TOOL_HOLD_TIMEOUT_S elapses. The tool call is
                      therefore provably still open for as long as the
                      reader needs, with no margin to lose, and the reader
                      needs no wall-clock guess at all. Two markers are
                      written beside the path, exactly like the phase hold:
                      `+ ".stub-tool-hold-entered"` (the stub is inside the
                      hold) and `+ ".stub-tool-hold-duration"` (the hold has
                      ENDED -- its absence is a positive proof that
                      `tool_execution_end` has not been emitted yet).
                      Only takes effect when STUB_RICH_EVENTS is also set.
  STUB_TOOL_HOLD_TIMEOUT_S  the bounded fallback (seconds) for
                      STUB_TOOL_HOLD_FILE (default 5.0). Reaching it is a
                      FAILURE, not a continue: the invocation exits
                      HOLD_TIMEOUT_EXIT_CODE (3) after a stderr line naming
                      the file and the bound, so a reader that never
                      observed its window goes red fast instead of passing
                      on a race it never won. Nothing ever WAITS this long
                      in the healthy path -- the hold ends the moment the
                      reader releases it. Poll interval is STUB_HOLD_POLL_S
                      (shared with the phase hold). Ignored when
                      STUB_TOOL_HOLD_FILE is unset.
  STUB_HUGE_LINE      if set, the first worker iteration emits one NDJSON line of
                      ~1 MiB (pi emits full message snapshots per event; the
                      engine must not choke on long lines)
  STUB_VERIFY_FAILS   number of verify invocations to fail before passing
                      (default 0; each failed invocation writes validation-failed
                      to tasks.json and does NOT emit the sentinel)
  STUB_VERIFY_MALFORMED_COUNT  task 033 (G.5, #130): how many of the FIRST
                      `Role: Verifier` invocations reply with NO parseable
                      `verify` contract payload at all (prose, no JSON) --
                      checked BEFORE STUB_VERIFY_ERRORS/STUB_VERIFY_FAILS,
                      its own `verify-call-count` marker index. Unlike
                      STUB_VERIFY_FAILS (a well-formed `rejected` verdict,
                      never touching the ladder), this trips the engine's
                      own uncharged re-ask ladder
                      (`contract_enforcement.enforce_contract` /
                      `_ask_contract_fix`) -- and since the re-ask prompt
                      carries no `Role: Verifier` marker, it falls to this
                      stub's own `else` branch below and is ALSO
                      unparseable, so the ladder exhausts naturally after
                      `1 + contract_retry_max` total stub invocations with
                      no extra stub logic needed to answer a re-ask.
  STUB_VERIFY_MALFORMED_FENCED  if set (together with
                      STUB_VERIFY_MALFORMED_COUNT), the malformed reply
                      above is prose followed by a fenced ```json block
                      that already carries a VALID `verify` payload --
                      task 032's fenced-payload rescue
                      (`_extract_validated_fenced_payload`) settles this on
                      the very first attempt with ZERO re-ask model calls,
                      never reaching the ladder's exhaustion path at all.
  STUB_REWRITE_CRITERIA  if set, a worker iteration that picks up a
                      validation-failed task rewrites its successCriteria
                      (appending " (rewritten by worker)") before marking it
                      completed again, instead of leaving the criteria text
                      untouched -- used by task 008's test to prove the
                      engine flags criteria edited after a validation
                      failure.
  STUB_VERIFY_ERRORS  number of verify invocations (from the start, before any
                      STUB_VERIFY_FAILS counting) that simulate a transient
                      agent/provider error instead of a real verdict: emits a
                      message_end with stopReason "error" and an errorMessage,
                      no sentinel, and does NOT touch tasks.json at all (task
                      050: infrastructure faults, e.g. a Bedrock 502, must
                      never be scored as a validation failure)
  STUB_RICH_EVENTS    if set, worker/reviewer/verifier iterations emit a
                      realistic pi NDJSON preamble before their final
                      message_end: a thinking content block (thinking_start/
                      thinking_delta/thinking_end), a tool call (toolcall_
                      start/delta/end plus top-level tool_execution_start/
                      tool_execution_end events), and the final assistant
                      text streamed as multiple text_start/text_delta/
                      text_end chunks. Shapes match real `pi --mode json`
                      output (see pi's docs/json.md and
                      docs/custom-provider.md "Event Types"/"Content Blocks").
  STUB_BAD_LINE       if set, emit exactly one malformed (non-JSON) line
                      during the first iteration that emits rich events, to
                      exercise malformed-line tolerance in log consumers.
  STUB_INSTANT_FAIL_COUNT  after the first STUB_INSTANT_FAIL_SKIP
                      invocations (default 0), the next N invocations of
                      the stub (any phase) exit nonzero immediately with
                      no NDJSON output at all, simulating a
                      provider/auth/infra startup fault such as missing
                      LLM credentials (task 059: proves the no-progress
                      escalation guard does not burn through approaches on
                      these before failing fast with a clear diagnostic
                      instead)
  STUB_INFRA_HANG_COUNT  after the first STUB_INFRA_HANG_SKIP invocations
                      (default 0), the next N invocations of the stub (any
                      phase) HANG -- sleep for a very long time producing
                      ZERO stdout/NDJSON output at all -- before eventually
                      exiting, simulating a transient LLM-endpoint/gateway
                      fault (e.g. a DNS glitch the process blocks on
                      internally) that never resolves on its own within any
                      reasonable time. Unlike STUB_INSTANT_FAIL_COUNT, this
                      does NOT exit quickly: the engine's own startup-window
                      watchdog (task 001a, RALPHD_INFRA_STARTUP_TIMEOUT)
                      must SIGINT the stub well before it would ever reach
                      the sleep's end, proving the engine fails fast on a
                      hang instead of waiting out the full iteration
                      timeout.
  STUB_INBAND_ERROR_COUNT  after the first STUB_INBAND_ERROR_SKIP
                      invocations (default 0), the next N invocations of
                      the stub (any phase) simulate the shape behind task
                      005 (#11): a provider/gateway outage pi surfaces
                      *in band* -- a single `message_end` with stopReason
                      "error", an infra-shaped `errorMessage`, ZERO token
                      usage and NO sentinel -- after which the process
                      shuts down cleanly and exits 0. Nothing else is
                      emitted and tasks.json is never touched. This is the
                      exit-0 failure the engine used to score as a success
                      (no retry, no refund, budget burned); the message
                      text defaults to pi's verbatim "Connection error."
                      and can be overridden with
                      STUB_INBAND_ERROR_MESSAGE.
  STUB_INBAND_ERROR_DELAY_S  seconds to sleep before emitting that in-band
                      error (default 0). A real gateway outage takes time
                      to surface; a test that wants the *retry* path rather
                      than the broken-environment instant-failure carve-out
                      (LoopSupervisor.INSTANT_FAILURE_MAX_DURATION_S = 5s)
                      must push the attempt's duration past that window.
  STUB_TIMEOUT_HANG_COUNT  after the first STUB_TIMEOUT_HANG_SKIP
                      invocations (default 0), the next N invocations of the
                      stub (any phase) emit ONE normal assistant message_end
                      -- real text and real token usage, so the engine has
                      observed genuine LLM traffic and its startup-window
                      watchdog is satisfied -- and then hang forever without
                      writing anything else. The only thing that can end such
                      an invocation is the engine's own FULL iteration timeout
                      (`iteration_timeout_s`), which is exactly the shape task
                      010 (#28) is about: the timeout must cost one failed
                      iteration, never the whole engine. Set
                      `iteration_timeout_s` in job.yaml to a couple of
                      seconds so the timeout fires quickly.
  STUB_TIMEOUT_HANG_SKIP  how many invocations behave normally before
                      STUB_TIMEOUT_HANG_COUNT starts (default 0).
  STUB_REFLECT_FAIL   make the `reflect` invocation (only) fail, whatever
                      invocation number it happens to be -- unlike the
                      globally-counted fault knobs above, so a test does not
                      have to know how many phases ran before reflect (task
                      019, #5). Two shapes:
                        `error`  an in-band provider/gateway error: a
                                 message_end with stopReason "error", an
                                 infra-shaped errorMessage (override with
                                 STUB_INBAND_ERROR_MESSAGE), zero token
                                 usage, exit 0, nothing written;
                        `silent` a clean exit 0 with an ordinary final
                                 message that writes NO
                                 artifacts/reflection/report.md -- the
                                 "phase ran, operator got no post-mortem"
                                 shape.
  STUB_ECHO_SECRET    comma-separated literal secret value(s) for the stub
                      worker to deliberately echo into its final assistant
                      text AND into a tool call's arguments/result (task
                      060: proves the engine's mechanical redaction catches
                      secrets an agent leaks this way, e.g. `cat`-ing a
                      cred file or `docker inspect`-ing a container's env).
                      A distinctive non-secret marker is always appended
                      alongside it so tests can prove ordinary text passes
                      through untouched.
  STUB_UNPRICED_COUNT  after the first STUB_UNPRICED_SKIP invocations
                      (default 0), the next N invocations (any phase) emit
                      their normal `message_end` with normal token counts but
                      NO `usage.cost` block at all -- the live shape behind
                      task 049 (#10), where a gateway bills tokens and
                      reports no pricing. Everything else about the
                      invocation is unchanged, so a run can mix priced and
                      unpriced iterations (use a large count for a fully
                      unpriced run).
  STUB_ZERO_COST_COUNT  like STUB_UNPRICED_COUNT (with its own
                      STUB_ZERO_COST_SKIP), but the selected invocations emit
                      normal token counts WITH `usage.cost = {"total": 0}` --
                      the live AIGW/Bedrock shape behind task 049 (v0.6,
                      steering 001): half a million billed tokens quoted at
                      exactly $0. Takes precedence over the unpriced knob for
                      an invocation selected by both.
  STUB_MODEL          the provider-side model id this stub claims to have
                      resolved, reported on every assistant `message_end` as
                      real pi does (`provider` + `model`, e.g. `amazon-bedrock`
                      + `eu.anthropic.claude-opus-5`). Defaults to whatever
                      `--model provider/id` the engine passed (split on the
                      first slash, mirroring pi's own ref form) and, when the
                      engine pinned nothing, to a stub default -- which is the
                      shape behind task 012 (#14): pi picks its own model and
                      only its message stream knows which.
  STUB_SIGNAL_ENGINE  if set, every worker iteration attacks its own supervisor
                      before doing any work: `pkill -f ralphd-engine`, then a
                      direct SIGTERM and SIGKILL to every pid whose
                      /proc/<pid>/cmdline mentions `ralphd-engine`. What each
                      attempt got (and the uid it was made from) is recorded in
                      `<run>/.stub-signal-engine.json` for the docker-tier test
                      of requirement I (#48) to read back: under the uid
                      boundary every attempt must be EPERM and the run must
                      finish normally.
  STUB_MODEL_PROVIDER the provider half of that pair, independently of
                      STUB_MODEL (which only sets the model half, so a ref
                      like `stubby/stub-model-1` stays one string). Together
                      they let an UNPINNED run report a real gateway-shaped
                      pair -- `amazon-bedrock` + `eu.anthropic.claude-opus-5`
                      with no `--model` on the command line -- the route task
                      050 (#14) prices from the observed id.

Every invocation unconditionally records the exact prompt it received to
`<run>/.stub-last-prompt` (overwritten) and appends it to
`<run>/.stub-all-prompts` (delimited by `===PROMPT===`), for tests that need
to inspect job-context content across phases/iterations.

Every invocation also unconditionally dumps `~/.pi/agent/models.json`'s
per-provider `headers` maps, if any, to `<run>/.stub-llm-headers.json`
(task 048, #177, requirement J.5) -- black-box proof that a `--llm-header`
merged into the config dir's own `pi/models.json` at `start` reaches the
very process that would use it to build an outgoing request, not merely
the config file `start` staged. `{}` when the ambient home carries no
models.json, or no provider declares a `headers` map.

STUB_LLM_REQUEST (task 048's re-take, #177, requirement J.5's last clause)
goes the one step further that marker cannot: with it set, this invocation
actually ISSUES an outgoing HTTP request per provider, to that provider's
own configured `baseUrl`, with the provider's configured `headers` map
applied to the request -- exactly what a real LLM client does with that
config -- so a CAPTURE ENDPOINT (the test's own loopback server, named as
the profile's `baseUrl`) is what observes the header on a request, rather
than the stub echoing a config file back at the test. Each attempt's
provider, URL, response status/error and the header NAMES it sent (never
the values: a header value can be a resolved secret, and this marker lives
in the run dir) are recorded to `<run>/.stub-llm-request.json`.
STUB_LLM_REQUEST_TIMEOUT_S bounds each attempt (default 5s); a failed
attempt is recorded and never fatal, so this knob can never hang or fail an
invocation whose baseUrl is unreachable. Unset (every other test in this
suite) means no request is issued at all -- the profiles most modules
configure point at `example.com`, which must never be contacted.
"""
import json
import os
import re
import sys
import time

prompt = sys.stdin.read()
run = os.environ["STUB_RUN_DIR"]
tasks_file = os.path.join(run, "tasks.json")

# v0.40.2: the brief hat's summariser request (a side call the engine makes
# before a worker/verify/steer prompt when `prd_brief` is on) is answered
# here, before any counter, marker or sleep below is touched, so turning the
# brief on never shifts the scripted sequence of the phases this stub plays.
# The answer is a canned brief over the engine's 100-word floor; it carries
# no usage, so it adds nothing to a run's cost or token totals either.
if "You compress a software requirements document" in prompt:
    _brief = ("### Goal\nThe stub PRD is implemented task by task and verified. "
              "This brief is canned by the stub agent.\n"
              "### Scope and non-goals\n- In: the planned tasks.\n"
              "- Out: anything the PRD does not name.\n"
              "### Requirement map\n- R1: every planned task meets its criteria.\n"
              "### Cross-cutting rules and invariants\n"
              "- The full PRD wins over this brief wherever they disagree.\n"
              "- Operator steering outranks both the PRD and this brief.\n"
              "### How the pieces fit\n- Later tasks build on earlier ones. "
              + "Each task must be done the way its requirement means it. " * 12)
    print(json.dumps({"type": "message_end", "message": {
        "role": "assistant", "content": [{"type": "text", "text": _brief}]}}))
    sys.exit(0)

# Task 020: the vigilant mini-FSM's terminal (`validated`) is as "done" as
# the non-vigilant terminal (`completed`) for every purpose the stub itself
# decides on -- picking a dependency as satisfied, and deciding whether the
# whole plan is finished and COMPLETE is honestly earned. Mirrors
# `engine.state.TASK_COMPLETION_STATUSES` without importing the engine (the
# stub is a black-box double, task 052's rule -- fact 3).
_TASK_SATISFIES_DEPENDENCY = ("completed", "validated")
_PLAN_FULLY_RESOLVED_STATUSES = _TASK_SATISFIES_DEPENDENCY + ("skipped",)

# The model this invocation reports having used, pi-style: a `provider` plus a
# provider-side `model` id on every assistant message_end (task 012, #14).
# `--model provider/id` from the engine is the default; STUB_MODEL overrides
# the provider-side half; with neither, a stub default stands in for "pi chose
# its own model" -- the case where run state can only learn the id from here.
def _resolve_model():
    ref = None
    argv = sys.argv[1:]
    for i, arg in enumerate(argv):
        if arg == "--model" and i + 1 < len(argv):
            ref = argv[i + 1]
        elif arg.startswith("--model="):
            ref = arg.split("=", 1)[1]
    provider, model = "stub-provider", "stub-model-1"
    if ref:
        provider, _, rest = ref.partition("/")
        model = rest or provider
        if not rest:
            provider = ""
    if os.environ.get("STUB_MODEL"):
        model = os.environ["STUB_MODEL"]
    if os.environ.get("STUB_MODEL_PROVIDER"):
        provider = os.environ["STUB_MODEL_PROVIDER"]
    return provider, model


MODEL_PROVIDER, MODEL_ID = _resolve_model()
# Worker iterations sleep *after* writing in-progress (see below) so tests
# can poll for the pending -> in-progress transition while the iteration is
# still "running" from the engine's point of view; every other phase keeps
# the original top-of-invocation sleep.
if "Role: Worker" not in prompt:
    time.sleep(float(os.environ.get("STUB_SLEEP", "0")))



def marker(name):
    return os.path.join(run, f".stub-{name}")


def _declare_worker_petition():
    """STUB_WORKER_PETITION's declaration, or None (task 005, G.5).

    Exactly one declaration per run (its own marker file): an obligation may
    carry at most one petition for the life of a run, so a second filing of
    the same one is a duplicate the engine refuses rather than files.
    Creates the wave's `<wave>-petitions.md` under the workspace's
    `artifacts/reports/` when the workspace carries none -- the pre-created
    file a real wave's planning phase places, and the only thing
    `petitions.file_worker_petition` will file into. cwd is the workspace
    for every real `pi` iteration (`runner.py` passes it), so this writes
    where a worker's own edits go, never into the run dir.
    """
    raw = os.environ.get("STUB_WORKER_PETITION")
    if not raw:
        return None
    declared = marker("worker-petition-declared")
    if os.path.exists(declared):
        return None
    reports = os.path.join(os.getcwd(), "artifacts", "reports")
    os.makedirs(reports, exist_ok=True)
    wave = os.environ.get("STUB_PETITIONS_WAVE", "v0.0")
    petitions_file = os.path.join(reports, f"{wave}-petitions.md")
    if not os.path.exists(petitions_file):
        with open(petitions_file, "w") as f:
            f.write(f"# {wave} impossibility petitions\n\n"
                    "Filed per docs/petition-format.md.\n\n")
    with open(declared, "w") as f:
        f.write("1")
    return json.loads(raw)


def _review_adjudications():
    """STUB_REVIEW_ADJUDICATIONS' entries for a verifying review reply's
    `petition_adjudications` field, or None when the knob is unset (task
    005, G.5)."""
    raw = os.environ.get("STUB_REVIEW_ADJUDICATIONS")
    return json.loads(raw) if raw else None


# STUB_INSTANT_FAIL_COUNT simulates a provider/auth/infra startup fault
# (e.g. no LLM credentials): after the first STUB_INSTANT_FAIL_SKIP
# invocations behave normally (default 0), the next N invocations of the
# stub, across ANY phase, exit nonzero immediately without emitting a
# single valid pi NDJSON event -- mirroring the real incident behind task
# 059 where pi errored out before doing any observable work at all.
# Counted globally (all phases share the marker) since a real credential
# failure would happen on process start regardless of which phase invoked
# it.
_instant_fail_count = int(os.environ.get("STUB_INSTANT_FAIL_COUNT", "0"))
_instant_fail_skip = int(os.environ.get("STUB_INSTANT_FAIL_SKIP", "0"))
if _instant_fail_count:
    _fail_marker = marker("instant-fail-count")
    _seen = 0
    if os.path.exists(_fail_marker):
        _seen = int(open(_fail_marker).read())
    with open(_fail_marker, "w") as _f:
        _f.write(str(_seen + 1))
    if _instant_fail_skip <= _seen < _instant_fail_skip + _instant_fail_count:
        sys.stderr.write("stub: simulated instant startup failure (no LLM credentials)\n")
        sys.exit(1)


# STUB_UNPRICED_COUNT (task 049, #10): make the selected invocations report
# token usage with no `cost` block -- the observed gateway shape where
# tokens are billed but no price is quoted. Counted globally across phases
# like the other knobs; only emit_final()'s usage block is affected.
_unpriced_count = int(os.environ.get("STUB_UNPRICED_COUNT", "0"))
_unpriced_skip = int(os.environ.get("STUB_UNPRICED_SKIP", "0"))
UNPRICED_NOW = False
if _unpriced_count:
    _unpriced_marker = marker("unpriced-count")
    _seen = 0
    if os.path.exists(_unpriced_marker):
        _seen = int(open(_unpriced_marker).read())
    with open(_unpriced_marker, "w") as _f:
        _f.write(str(_seen + 1))
    UNPRICED_NOW = _unpriced_skip <= _seen < _unpriced_skip + _unpriced_count

# STUB_ZERO_COST_COUNT (task 049, v0.6): the implausible-zero shape -- tokens
# billed AND a cost block quoting exactly 0. Same counting discipline as the
# unpriced knob, its own marker file so the two can be combined.
_zero_cost_count = int(os.environ.get("STUB_ZERO_COST_COUNT", "0"))
_zero_cost_skip = int(os.environ.get("STUB_ZERO_COST_SKIP", "0"))
ZERO_COST_NOW = False
if _zero_cost_count:
    _zero_marker = marker("zero-cost-count")
    _zseen = 0
    if os.path.exists(_zero_marker):
        _zseen = int(open(_zero_marker).read())
    with open(_zero_marker, "w") as _f:
        _f.write(str(_zseen + 1))
    ZERO_COST_NOW = _zero_cost_skip <= _zseen < _zero_cost_skip + _zero_cost_count


# STUB_INFRA_HANG_COUNT simulates a transient LLM-endpoint/gateway fault
# (task 001a's live incident: a "getaddrinfo ENOTFOUND" DNS glitch that hung
# the *entire* 45-minute iteration timeout before finally dying) -- after
# the first STUB_INFRA_HANG_SKIP invocations behave normally (default 0),
# the next N invocations of the stub, across ANY phase, sleep for a very
# long time producing ZERO stdout output before this process would ever
# print a single byte. The engine's own startup-window watchdog is what's
# supposed to SIGINT this well before the sleep ever completes; if it
# didn't, this stub would otherwise hang for the full test timeout too.
_infra_hang_count = int(os.environ.get("STUB_INFRA_HANG_COUNT", "0"))
_infra_hang_skip = int(os.environ.get("STUB_INFRA_HANG_SKIP", "0"))
if _infra_hang_count:
    _hang_marker = marker("infra-hang-count")
    _seen = 0
    if os.path.exists(_hang_marker):
        _seen = int(open(_hang_marker).read())
    with open(_hang_marker, "w") as _f:
        _f.write(str(_seen + 1))
    if _infra_hang_skip <= _seen < _infra_hang_skip + _infra_hang_count:
        sys.stderr.write("stub: simulated infra hang (zero LLM traffic)\n")
        sys.stderr.flush()
        time.sleep(9999)
        sys.exit(1)


# Always record the full prompt this invocation received (never gated by a
# knob -- tests inspect this to prove job-context content such as the creds
# inventory reaches every phase, with no dependency on stub-only behaviour).
with open(marker("last-prompt"), "w") as _f:
    _f.write(prompt)
with open(marker("all-prompts"), "a") as _f:
    _f.write("\n===PROMPT===\n")
    _f.write(prompt)

# Likewise, always record the skill *names* currently visible under
# ~/.pi/agent/skills (never contents) -- black-box proof that runtime
# skills CRUD (PUT/DELETE /config/skills/{name}) is visible to the very
# next iteration without a container restart.
_skills_dir = os.path.join(os.environ.get("HOME", os.path.expanduser("~")),
                           ".pi", "agent", "skills")
with open(marker("skills"), "w") as _f:
    if os.path.isdir(_skills_dir):
        _f.write("\n".join(sorted(os.listdir(_skills_dir))))

# Always dump this invocation's full environment (names AND values) to a
# JSON marker -- black-box proof that runtime LLM env rotation (PUT
# /config/llm) reaches the very next `pi` subprocess without a container
# restart. Overwritten every invocation, never gated by a knob.
#
# Written ATOMICALLY (task 040): a reader polls this path while iterations
# keep re-writing it, and `open(path, "w")` truncates/creates BEFORE any
# byte is written -- on a loaded machine a poller observed a zero-byte file
# and died of JSONDecodeError (task 018's fast lane, one flake in 2209
# tests). Temp file in the SAME directory (os.replace needs one filesystem)
# + os.replace, so every observable state of this path is a whole document;
# the temp is removed on any failure so a leaked env dump under a different
# name can never survive to be scanned by the redaction tests.
_env_final = marker("env.json")
_env_tmp = f"{_env_final}.tmp.{os.getpid()}"
try:
    with open(_env_tmp, "w") as _f:
        # The environment the engine handed this program, not the one mockagent's
        # observer has since extended (its PYTHONPATH exec hook): the front-end
        # snapshots it before observing and passes it in as `_STUB_ENGINE_ENV`.
        json.dump(dict(globals().get("_STUB_ENGINE_ENV", os.environ)), _f)
    os.replace(_env_tmp, _env_final)
except BaseException:
    try:
        os.unlink(_env_tmp)
    except OSError:
        pass
    raise

# Task 048 (#177, requirement J.5): likewise dump this invocation's own
# ambient `~/.pi/agent/models.json` per-provider `headers` maps -- black-
# box proof that a `--llm-header`-carrying run's merged header reaches the
# very process that would build the outgoing request from it (this stub
# stands in for that process), not merely the config dir file `start`
# staged. Same atomic-write discipline as the env dump above, for the same
# reason (a poller must never see a truncated/partial document).
_headers_final = marker("llm-headers.json")
_headers_tmp = f"{_headers_final}.tmp.{os.getpid()}"
_models_json = os.path.join(
    os.environ.get("HOME", os.path.expanduser("~")), ".pi", "agent", "models.json")
_observed_headers: dict = {}
_models_doc = None
if os.path.isfile(_models_json):
    try:
        with open(_models_json) as _f:
            _models_doc = json.load(_f)
    except (OSError, ValueError):
        _models_doc = None
    if isinstance(_models_doc, dict):
        for _pname, _pcfg in (_models_doc.get("providers") or {}).items():
            if isinstance(_pcfg, dict) and isinstance(_pcfg.get("headers"), dict):
                _observed_headers[_pname] = dict(_pcfg["headers"])
try:
    with open(_headers_tmp, "w") as _f:
        json.dump(_observed_headers, _f)
    os.replace(_headers_tmp, _headers_final)
except BaseException:
    try:
        os.unlink(_headers_tmp)
    except OSError:
        pass
    raise

# STUB_LLM_REQUEST (task 048's re-take, #177, requirement J.5's last
# clause): issue the OUTGOING REQUEST itself, per provider, to that
# provider's own configured `baseUrl`, with its configured `headers` map
# applied -- the one thing the marker above cannot show, since a dumped
# config file proves only that configuration reached this process, never
# that a request carried the header. The test that sets this knob points
# the profile's `baseUrl` at its own loopback capture endpoint and asserts
# on what THAT endpoint received.
#
# Deliberately not sent: the provider's `apiKey`. A real client would put
# it in an Authorization header, but it is frequently a resolved secret and
# this request's headers are observable by whatever the baseUrl names; the
# header maps `--llm-header` builds are the subject here.
if os.environ.get("STUB_LLM_REQUEST"):
    import urllib.error as _urllib_error
    import urllib.request as _urllib_request

    _req_timeout_s = float(os.environ.get("STUB_LLM_REQUEST_TIMEOUT_S", "5"))
    _attempts_out = []
    _providers = (_models_doc or {}).get("providers") or {} \
        if isinstance(_models_doc, dict) else {}
    for _pname, _pcfg in _providers.items():
        if not isinstance(_pcfg, dict):
            continue
        _base = _pcfg.get("baseUrl")
        if not isinstance(_base, str) or not _base.startswith("http"):
            continue
        _url = _base.rstrip("/") + "/chat/completions"
        _sent = {k: v for k, v in (_pcfg.get("headers") or {}).items()
                 if isinstance(k, str) and isinstance(v, str)}
        _body = json.dumps({
            "model": MODEL_ID,
            "messages": [{"role": "user", "content": "stub pi probe"}],
            "stream": False,
        }).encode()
        _req = _urllib_request.Request(
            _url, data=_body, method="POST",
            headers={"content-type": "application/json", **_sent})
        _attempt = {"provider": _pname, "url": _url,
                    "headerNamesSent": sorted(_sent),
                    "status": None, "error": None}
        try:
            with _urllib_request.urlopen(_req, timeout=_req_timeout_s) as _resp:
                _attempt["status"] = _resp.status
                _resp.read()
        except _urllib_error.HTTPError as _exc:
            _attempt["status"] = _exc.code
        except (OSError, ValueError) as _exc:
            # Never fatal: an unreachable baseUrl is recorded, not raised,
            # so this knob can neither hang nor fail the invocation.
            _attempt["error"] = f"{type(_exc).__name__}: {_exc}"
        _attempts_out.append(_attempt)
    _req_final = marker("llm-request.json")
    _req_tmp = f"{_req_final}.tmp.{os.getpid()}"
    try:
        with open(_req_tmp, "w") as _f:
            json.dump(_attempts_out, _f)
        os.replace(_req_tmp, _req_final)
    except BaseException:
        try:
            os.unlink(_req_tmp)
        except OSError:
            pass
        raise


# STUB_SIGNAL_ENGINE (task 020, #48): the hazard requirement I closes, driven
# from exactly where it happened for real -- inside a worker iteration. Tries
# the pattern kill the PRD cites (`pkill -f ralphd-engine`) and then, so the
# test does not depend on procps being present or on pkill's own matching,
# SIGTERM/SIGKILL by pid to everything whose cmdline mentions the engine.
# Records the uid it ran as and every attempt's outcome, then carries on with
# a completely normal iteration: the point of the test is that the run
# *finishes* while the transcript shows the attempts were refused.
if os.environ.get("STUB_SIGNAL_ENGINE") and "Role: Worker" in prompt:
    import signal as _signal
    import subprocess as _subprocess

    _attempts = []
    try:
        _pk = _subprocess.run(["pkill", "-f", "ralphd-engine"],
                              capture_output=True, text=True)
        _attempts.append({"how": "pkill -f ralphd-engine", "rc": _pk.returncode,
                          "stderr": _pk.stderr.strip()[:200]})
    except OSError as _exc:
        _attempts.append({"how": "pkill -f ralphd-engine", "error": repr(_exc)})
    for _pid in sorted(int(_e) for _e in os.listdir("/proc") if _e.isdigit()):
        try:
            _cmdline = open(f"/proc/{_pid}/cmdline", "rb").read().decode(
                errors="replace")
        except OSError:
            continue
        if "ralphd-engine" not in _cmdline or _pid == os.getpid():
            continue
        for _signame, _sig in (("SIGTERM", _signal.SIGTERM),
                               ("SIGKILL", _signal.SIGKILL)):
            _rec = {"how": f"kill {_signame} {_pid}", "pid": _pid,
                    "cmdline": _cmdline.replace("\0", " ").strip()[:120]}
            try:
                os.kill(_pid, _sig)
                _rec["errno"] = None  # the signal was DELIVERED -- no boundary
            except OSError as _exc:
                _rec["errno"] = _exc.errno
                _rec["error"] = _exc.strerror
            _attempts.append(_rec)
    with open(marker("signal-engine.json"), "w") as _f:
        json.dump({"uid": os.getuid(), "euid": os.geteuid(),
                   "gid": os.getgid(), "attempts": _attempts}, _f, indent=1)


# STUB_INBAND_ERROR_COUNT simulates a transient provider/gateway fault that
# pi reports *in band* instead of by dying: a message_end with stopReason
# "error", an infra-shaped errorMessage, zero token usage, no sentinel --
# and then a clean exit 0 (the live shape behind tasks 001/005, #11, where
# the iteration burned budget because exit 0 alone was read as success).
# Counted globally across phases like the other fault knobs, and gated by
# STUB_INBAND_ERROR_SKIP so a test can let planning through first.
_inband_count = int(os.environ.get("STUB_INBAND_ERROR_COUNT", "0"))
_inband_skip = int(os.environ.get("STUB_INBAND_ERROR_SKIP", "0"))
if _inband_count:
    _inband_marker = marker("inband-error-count")
    _seen = 0
    if os.path.exists(_inband_marker):
        _seen = int(open(_inband_marker).read())
    with open(_inband_marker, "w") as _f:
        _f.write(str(_seen + 1))
    if _inband_skip <= _seen < _inband_skip + _inband_count:
        # An outage takes time to surface; the delay keeps this out of the
        # engine's instant-failure (broken-environment) carve-out so the
        # retry path is what the test exercises.
        time.sleep(float(os.environ.get("STUB_INBAND_ERROR_DELAY_S", "0")))
        print(json.dumps({
            "type": "message_end",
            "message": {
                "role": "assistant",
                "stopReason": "error",
                "errorMessage": os.environ.get(
                    "STUB_INBAND_ERROR_MESSAGE", "Connection error."),
                "content": [],
                "usage": {"input": 0, "output": 0, "totalTokens": 0},
            },
        }))
        sys.exit(0)


def _chunks(s, n=6):
    """Split s into ~n pieces, for delta-style streaming."""
    if not s:
        return [s]
    size = max(1, len(s) // n)
    return [s[i:i + size] for i in range(0, len(s), size)]


def _write_hold_marker(path, text):
    """Publish a hold-entered marker ATOMICALLY (temp file + os.replace in
    the same directory). `wait_hold_entered` returns the marker's text the
    moment the path exists; a plain `open(path, "w")` creates the path
    before its first byte, so a poller on a loaded runner read '' instead
    of the phase name (the fast lane's
    test_open_events_reader_does_not_hold_an_exhausted_engine_up).
    Same discipline as the `.stub-env.json` marker above."""
    tmp = f"{path}.tmp.{os.getpid()}"
    try:
        with open(tmp, "w") as _f:
            _f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _apply_tool_hold():
    """Approach-4 task 010: hold the gap between `tool_execution_start` and
    `tool_execution_end` open until the reader releases it, instead of
    guessing a `STUB_TOOL_SLEEP` wall-clock window wide enough to "probably"
    outlast the reader's own delivery lag.

    Same shape and same bounded-failure contract as the phase-level
    `_apply_hold` below (STUB_HOLD_FILE, task 007/B.1): blocks until
    STUB_TOOL_HOLD_FILE exists or STUB_TOOL_HOLD_TIMEOUT_S elapses, writes
    `<file>.stub-tool-hold-entered` before its first poll and
    `<file>.stub-tool-hold-duration` when the hold ends (so the ABSENCE of
    the duration marker is a positive, race-free proof that
    `tool_execution_end` has not been emitted yet), and treats reaching the
    bound as a failure (exit HOLD_TIMEOUT_EXIT_CODE) rather than a silent
    continue.
    """
    hold_file = os.environ.get("STUB_TOOL_HOLD_FILE")
    if not hold_file:
        return
    timeout_s = float(os.environ.get("STUB_TOOL_HOLD_TIMEOUT_S", "5"))
    poll_s = float(os.environ.get("STUB_HOLD_POLL_S", "0.02"))
    start = time.monotonic()
    timed_out = False
    _write_hold_marker(f"{hold_file}.stub-tool-hold-entered",
                       "tool_execution_start")
    while not os.path.exists(hold_file):
        if time.monotonic() - start >= timeout_s:
            timed_out = True
            break
        time.sleep(poll_s)
    duration = time.monotonic() - start
    with open(f"{hold_file}.stub-tool-hold-duration", "w") as _f:
        _f.write(repr(duration))
    if timed_out:
        sys.stderr.write(
            f"stub: tool hold {hold_file!r} never released; failing on the "
            f"bounded fallback of {timeout_s}s (STUB_TOOL_HOLD_TIMEOUT_S) "
            f"after {duration:.3f}s\n")
        sys.stderr.flush()
        sys.exit(HOLD_TIMEOUT_EXIT_CODE)


def emit_rich_preamble(tool_name="bash", tool_args=None, thinking_text=None,
                        tool_result="ok"):
    """Emit a realistic pi `--mode json` event sequence: a streamed thinking
    content block, a streamed tool call (with matching top-level
    tool_execution_* events), and -- once per run, if STUB_BAD_LINE is set --
    one malformed line. Returns the (toolCall, thinking_text) content blocks
    for the caller to fold into its authoritative message_end.
    """
    thinking_text = thinking_text or "Considering the best approach to this task."
    tool_args = tool_args if tool_args is not None else {"command": "ls -la"}

    print(json.dumps({"type": "message_update", "assistantMessageEvent":
                       {"type": "thinking_start", "contentIndex": 0}}))
    for piece in _chunks(thinking_text):
        print(json.dumps({"type": "message_update", "assistantMessageEvent":
                           {"type": "thinking_delta", "contentIndex": 0, "delta": piece}}))
    print(json.dumps({"type": "message_update", "assistantMessageEvent":
                       {"type": "thinking_end", "contentIndex": 0, "content": thinking_text}}))

    if os.environ.get("STUB_BAD_LINE") and not os.path.exists(marker("bad-line-sent")):
        open(marker("bad-line-sent"), "w").write("1")
        print("not json at all -- malformed line for tolerance testing")

    tool_call_id = "call_0001"
    args_json = json.dumps(tool_args)
    print(json.dumps({"type": "message_update", "assistantMessageEvent":
                       {"type": "toolcall_start", "contentIndex": 1}}))
    for piece in _chunks(args_json):
        print(json.dumps({"type": "message_update", "assistantMessageEvent":
                           {"type": "toolcall_delta", "contentIndex": 1, "delta": piece}}))
    tool_call = {"type": "toolCall", "id": tool_call_id, "name": tool_name, "arguments": tool_args}
    print(json.dumps({"type": "message_update", "assistantMessageEvent":
                       {"type": "toolcall_end", "contentIndex": 1, "toolCall": tool_call}}))
    print(json.dumps({"type": "tool_execution_start", "toolCallId": tool_call_id,
                       "toolName": tool_name, "args": tool_args}))
    sys.stdout.flush()
    _apply_tool_hold()
    _tool_sleep = float(os.environ.get("STUB_TOOL_SLEEP", "0"))
    if _tool_sleep:
        time.sleep(_tool_sleep)
    print(json.dumps({"type": "tool_execution_end", "toolCallId": tool_call_id,
                       "toolName": tool_name, "result": tool_result, "isError": False}))
    return tool_call, thinking_text


def emit_final(text, tool_call=None, thinking_text=None):
    rich = os.environ.get("STUB_RICH_EVENTS")
    if rich:
        # Stream the final assistant text as multiple text_start/delta/end
        # chunks (matching real pi json-mode message_update events) before
        # the authoritative message_end snapshot.
        print(json.dumps({"type": "message_update", "assistantMessageEvent":
                           {"type": "text_start", "contentIndex": 2}}))
        for piece in _chunks(text):
            print(json.dumps({"type": "message_update", "assistantMessageEvent":
                               {"type": "text_delta", "contentIndex": 2, "delta": piece}}))
        print(json.dumps({"type": "message_update", "assistantMessageEvent":
                           {"type": "text_end", "contentIndex": 2, "content": text}}))
    content = []
    if thinking_text is not None:
        content.append({"type": "thinking", "thinking": thinking_text})
    if tool_call is not None:
        content.append(tool_call)
    content.append({"type": "text", "text": text})
    _usage = {"input": 100, "output": 10, "totalTokens": 110}
    if ZERO_COST_NOW:
        _usage["cost"] = {"total": 0}
    elif not UNPRICED_NOW:
        _usage["cost"] = {"total": 0.01}
    _message = {
        "role": "assistant",
        "content": content,
        "usage": _usage,
    }
    if MODEL_PROVIDER:
        _message["provider"] = MODEL_PROVIDER
    if MODEL_ID:
        _message["model"] = MODEL_ID
    print(json.dumps({
        "type": "message_end",
        "message": _message,
    }))


# STUB_TIMEOUT_HANG_COUNT (task 010, #28): traffic, then a hang that only the
# engine's FULL iteration timeout can end. Deliberately different from
# STUB_INFRA_HANG_COUNT, which produces zero output and is therefore killed
# much earlier by the startup-window watchdog: here the engine has already
# seen a complete assistant message with billed tokens, so no fail-fast
# mechanism applies and `iteration_timeout_s` is the only way out.
_timeout_hang_count = int(os.environ.get("STUB_TIMEOUT_HANG_COUNT", "0"))
_timeout_hang_skip = int(os.environ.get("STUB_TIMEOUT_HANG_SKIP", "0"))
if _timeout_hang_count:
    _th_marker = marker("timeout-hang-count")
    _thseen = 0
    if os.path.exists(_th_marker):
        _thseen = int(open(_th_marker).read())
    with open(_th_marker, "w") as _f:
        _f.write(str(_thseen + 1))
    if _timeout_hang_skip <= _thseen < _timeout_hang_skip + _timeout_hang_count:
        emit_final("working on it (about to hang past the iteration timeout)")
        sys.stdout.flush()
        sys.stderr.write("stub: simulated hang past the iteration timeout\n")
        sys.stderr.flush()
        time.sleep(9999)
        sys.exit(1)


# STUB_HOLD_FILE / STUB_HOLD_TIMEOUT_S (task 007, B.1): the bounded,
# env-driven hold primitive requirement B's race-window conversions (B.2,
# B.3) replace fixed `STUB_SLEEP` padding with -- a test that needs a real
# window to observe an in-flight state (crash mid-write, a resume racing a
# still-running iteration, ...) opens one deterministically instead of
# guessing a sleep long enough to "probably" still be running. Applies to
# EVERY phase, not just Worker, since any role can be the one a test wants
# to catch mid-iteration.
#
# When STUB_HOLD_FILE names a path, this invocation blocks until that path
# exists on disk (the test's own release signal -- typically a plain
# `open(path, "w").close()` or `path.touch()` from the test, once it has
# observed whatever it was waiting to observe) or STUB_HOLD_TIMEOUT_S
# seconds elapse, whichever comes first. The fallback is DELIBERATELY
# small (default 5.0s, never anything close to the iteration timeout): a
# test that forgets to release the hold must fail on this bound, fast,
# rather than hang the test process for the run's full iteration budget.
#
# Reaching the bound is a FAILURE, not a continue: the invocation exits
# with HOLD_TIMEOUT_EXIT_CODE (3) after writing a stderr line naming the
# hold file and the bound, and emits no role payload at all. A test whose
# window never opened therefore goes red on the bound (nonzero stub exit,
# or an engine iteration that failed) instead of passing on a race it
# never actually observed.
#
# The actual wait duration (seconds, monotonic) is always recorded to
# `STUB_HOLD_FILE + ".stub-hold-duration"` -- written whether the hold was
# released or timed out -- so a test can assert its own recorded duration
# stayed within the bound plus a stated margin instead of just trusting
# that the process "returned eventually".
HOLD_TIMEOUT_EXIT_CODE = 3


def _resolve_phase(prompt_text):
    """Task 008 (B.2): the same phase-name strings `loop.py`'s own
    `run_iteration(phase, ...)` calls use (`"planning"`, `"plan_review"`,
    `"worker"`, `"review"`, `"verdict_gate"`, `"verify"`, `"reflect"`),
    derived from whichever `Role: ...` marker the prompt carries, in the
    same precedence order the role dispatch below already checks them.
    `STUB_HOLD_PHASE` (below) compares against this, so a test can hold
    exactly one LATER phase while every phase strictly before it in the
    same run keeps running with no hold applied at all -- a single shared
    `STUB_HOLD_FILE` can otherwise never do that: once it exists every
    invocation from then on (including ones still to come) passes
    through instantly, and while it does not exist EVERY invocation that
    checks it blocks, including the planning iteration that necessarily
    runs before any worker/review/verify/reflect iteration ever could.
    """
    if "Role: Planner" in prompt_text:
        return "planning"
    if "Role: Peer plan review" in prompt_text:
        return "plan_review"
    if "Role: Worker" in prompt_text:
        return "worker"
    if "Role: Steer" in prompt_text:
        return "steer"
    if "Role: Reviewer" in prompt_text:
        return "review"
    if "Role: Peer verdict gate (BLIND)" in prompt_text:
        return "verdict_gate"
    if "Role: Verifier" in prompt_text:
        return "verify"
    if "Role: Reflector" in prompt_text:
        return "reflect"
    return None


def _apply_hold(phase=None):
    hold_file = os.environ.get("STUB_HOLD_FILE")
    if not hold_file:
        return
    target_phase = os.environ.get("STUB_HOLD_PHASE")
    if target_phase and phase != target_phase:
        return
    timeout_s = float(os.environ.get("STUB_HOLD_TIMEOUT_S", "5"))
    poll_s = float(os.environ.get("STUB_HOLD_POLL_S", "0.02"))
    start = time.monotonic()
    timed_out = False
    # Task 019 follow-on: publish "this invocation is now inside the hold"
    # BEFORE the first poll, so a test can wait for the held child to be
    # genuinely in flight rather than inferring it from status.json's
    # `currentIteration` (written around the spawn, not by the child) or
    # from `state: running` (true from the first iteration onwards). Two
    # hosted-runner failures came from exactly that inference: the gate's
    # `test_abort_via_api` posted /abort before the worker child existed,
    # so nothing was there to interrupt, and `test_durations`' 3.5s sleep
    # started before the run's own `startedAt`.
    _write_hold_marker(f"{hold_file}.stub-hold-entered", phase or "*")
    while not os.path.exists(hold_file):
        if time.monotonic() - start >= timeout_s:
            timed_out = True
            break
        time.sleep(poll_s)
    duration = time.monotonic() - start
    with open(f"{hold_file}.stub-hold-duration", "w") as _f:
        _f.write(repr(duration))
    if not timed_out:
        # Task 010 (B.4): re-arm for a bounded number of further
        # checkpoints -- delete the just-released hold file again, inside
        # THIS invocation, before it does anything else, so the deletion
        # is guaranteed to land before the engine can ever dispatch the
        # next matching-phase invocation (there is no test-side race to
        # win: the next invocation cannot start until this one's process
        # exits, and the delete already happened by then).
        rearm_max = int(os.environ.get("STUB_HOLD_REARM_MAX", "0"))
        if rearm_max > 0:
            rearm_marker = f"{hold_file}.stub-hold-rearms-used"
            used = 0
            if os.path.exists(rearm_marker):
                used = int(open(rearm_marker).read())
            if used < rearm_max:
                with open(rearm_marker, "w") as _f:
                    _f.write(str(used + 1))
                try:
                    os.remove(hold_file)
                except OSError:
                    pass
    if timed_out:
        sys.stderr.write(
            f"stub: hold {hold_file!r} never released; failing on the bounded "
            f"fallback of {timeout_s}s (STUB_HOLD_TIMEOUT_S) after "
            f"{duration:.3f}s\n")
        sys.stderr.flush()
        sys.exit(HOLD_TIMEOUT_EXIT_CODE)


# Task 029 (#157, requirement D.4): `prompts/plan_review.md` checklist item
# 8's own near-miss read, for STUB_PLAN_REVIEW_OVERSIZED_OBJECTION. The peer
# gate runs strictly AFTER `enforce_plan_ingestion` succeeded and
# `run.write_tasks()` landed, so the plan under review is readable from
# `tasks.json` -- no engine import (the stub is a black-box double).
_STUB_STAGE_MARKER_RE = re.compile(r"\bstage\s+\d+\b", re.IGNORECASE)
# Scaffolding words a stage task and its parent share whatever the subject is;
# crediting them as "this stage is about the parent's work" would make the
# check vacuous.
_STUB_GENERIC_WORDS = frozenset({
    "tests", "test", "passes", "least", "stage", "stages", "criteria",
    "module", "modules", "verifiably", "finished", "whole", "their",
    "which", "these", "those", "first", "second", "third", "other",
})


def _stub_subject_words(text):
    return {w for w in re.findall(r"[a-z]+", (text or "").lower())
            if len(w) >= 5 and w not in _STUB_GENERIC_WORDS}


def _stub_binds_to(stage, parent):
    """Whether `stage` is DIRECTLY bound to `parent` -- `dependsOn` in either
    direction, or the parent's id named in the stage's own text. The chained
    form `plan_ingestion._is_stage_task_of` also accepts (stage 2 bound only
    to stage 1) is deliberately NOT read here; the fixtures this knob serves
    bind every stage to the parent directly, and a double that claimed more
    reach than it has would be worse than one that states its limit."""
    parent_id = parent.get("id")
    if parent_id in (stage.get("dependsOn") or []):
        return True
    if stage.get("id") in (parent.get("dependsOn") or []):
        return True
    text = f"{stage.get('title') or ''} {stage.get('successCriteria') or ''}"
    return bool(parent_id) and re.search(
        rf"(?<![\w-]){re.escape(str(parent_id))}(?![\w-])", text) is not None


def _oversized_near_miss_objection():
    """The objection text for the first task in the ingested plan that carries
    `estimatedIterations` above 3 while fewer than two of its bound `Stage N`
    tasks are about that task's OWN subject -- or `None` when the plan has no
    such task. Names the offending task and its estimate, exactly as item 8
    instructs ("Object by naming the offending task and its estimate, and
    instruct either lowering the estimate to 3 or fewer, or splitting it into
    a genuine sequence of stage tasks")."""
    try:
        with open(tasks_file) as f:
            plan_tasks = (json.load(f) or {}).get("tasks") or []
    except (OSError, ValueError):
        return None
    for t in plan_tasks:
        if not isinstance(t, dict):
            continue
        est = t.get("estimatedIterations")
        if isinstance(est, bool) or not isinstance(est, int) or est <= 3:
            continue
        parent_words = _stub_subject_words(t.get("title"))
        bound, covering = [], []
        for other in plan_tasks:
            if not isinstance(other, dict) or other.get("id") == t.get("id"):
                continue
            text = (f"{other.get('title') or ''} "
                    f"{other.get('successCriteria') or ''}")
            if not _STUB_STAGE_MARKER_RE.search(text):
                continue
            if not _stub_binds_to(other, t):
                continue
            bound.append(other.get("id"))
            if _stub_subject_words(text) & parent_words:
                covering.append(other.get("id"))
        if len(covering) < 2:
            return (
                f"stub peer plan review, plan_review.md checklist item 8: "
                f"task {t.get('id')!r} ({t.get('title')!r}) carries "
                f"estimatedIterations {est}, past the 3-iteration bound, and "
                f"its criteria is still one flat, unstaged demand. The "
                f"proposal's bound Stage tasks {bound!r} are not stages of "
                f"THAT work -- {covering!r} of them name any of its own "
                f"subject words -- so the ingestion lint's regex counted a "
                f"decomposition that is not one. Either lower task "
                f"{t.get('id')!r}'s estimate to 3 or fewer, or split it into "
                f"a genuine sequence of stage tasks whose own measurable "
                f"criteria cover its work.")
    return None


# Worker applies the hold at its own STUB_SLEEP position below (task
# 008/B.2) instead of here, so a partial STUB_RICH_EVENTS transcript can
# still land before the window opens; Reviewer applies it further down too
# (task 025, H.1/H.4, #264), AFTER its own optional STUB_REVIEW_TOOL_CALLS
# early-verdict tool call, so a test can SIGKILL the held child once that
# call's write has already landed rather than racing the two; every other
# phase applies it here, before touching any file at all.
if "Role: Worker" not in prompt and "Role: Reviewer" not in prompt:
    _apply_hold(_resolve_phase(prompt))

if "Role: Planner" in prompt:
    # Task 026 (#61): a marker counting how many times the Planner has run
    # this process (== the current approach number, 1-based) -- lets the
    # Worker role below pick an approach-specific stall text with
    # STUB_WORKER_STALLS_BY_APPROACH, without either role having to read
    # status.json's own `approach` field.
    _approach_marker = marker("approach-count")
    _approach_n = 1
    if os.path.exists(_approach_marker):
        _approach_n = int(open(_approach_marker).read()) + 1
    open(_approach_marker, "w").write(str(_approach_n))
    # STUB_TASKS_JSON lets a test hand the planner an exact tasks list
    # (including optional dependsOn/priority fields) instead of the plain
    # auto-numbered STUB_TASKS sequence -- needed for deterministic
    # scheduler-ordering tests (task 048). Task 120 (#60): a task dict must
    # never carry its own `status` -- the real plan-proposal.json contract
    # rejects that outright (requirement C's smuggled-status rule) -- so
    # any `status` key an override supplies is stripped before the
    # proposal is drafted; the harness always initialises every ingested
    # task to `pending` itself regardless.
    # STUB_PLANNING_RETRY_TASKS_JSON (task 029, #157): a SECOND tasks list,
    # used only once this same planning attempt's own prompt already
    # carries `enforce_plan_ingestion`'s own re-prompt marker text ("Your
    # previous plan-proposal.json was rejected") -- i.e. only on a retry
    # AFTER the ingestion lint refused the first attempt's proposal, never
    # on the very first attempt. Lets a flow test drive the real
    # oversized-then-staged resubmission cycle through a genuine subprocess:
    # STUB_TASKS_JSON supplies the FIRST (oversized, unstaged) proposal,
    # this supplies the SECOND (staged) one the retry submits, with no
    # marker file needed -- the retry re-prompt text the engine itself
    # writes is the signal.
    # STUB_PLANNING_AFTER_OBJECTION_TASKS_JSON (task 029, #157): the same
    # idea one gate later -- the list the planner submits on the revision
    # `plan_review` itself asked for, recognised by the engine's own
    # objection block in this prompt (`_step_planning`'s `pending_objection`
    # text). Checked first so a prompt carrying both markers takes the peer
    # gate's list.
    objection_override = os.environ.get(
        "STUB_PLANNING_AFTER_OBJECTION_TASKS_JSON")
    retry_override = os.environ.get("STUB_PLANNING_RETRY_TASKS_JSON")
    if objection_override and "Peer plan review objected" in prompt:
        override = objection_override
    elif retry_override and "plan-proposal.json was rejected" in prompt:
        override = retry_override
    else:
        override = os.environ.get("STUB_TASKS_JSON")
    if override:
        tasks = [{k: v for k, v in t.items() if k != "status"}
                 for t in json.loads(override)]
    else:
        n = int(os.environ.get("STUB_TASKS", "2"))
        tasks = [{"id": f"{i:03d}", "title": f"task {i}",
                  "successCriteria": f"criteria {i}"} for i in range(1, n + 1)]
    # Task 120 (#60 pillar 1, requirement C): the planner drafts the
    # file-borne plan-proposal.json in the run's own scratch area (the
    # same `run` dir `loop.py`'s `plan_ingestion.file_reader(self.run.root)`
    # reads back from) and reports only a pointer-plus-summary as its
    # final line -- it no longer writes tasks.json itself.
    proposal_name = "plan-proposal.json"
    with open(os.path.join(run, proposal_name), "w") as f:
        json.dump({"version": 1, "goal": "stub goal", "tasks": tasks}, f)
    with open(os.path.join(run, "notes.md"), "w") as f:
        f.write("planned by stub\n")
    # Task 107 (#60 pillar 3): the standing-rules block travels through the
    # planning contract's optional `standing_rules` field now, not written
    # into notes.md directly -- the harness pins it and re-injects it after
    # every later iteration regardless of what that iteration's own
    # notes.md write did.
    emit_final("planning done\n" + json.dumps(
        {"proposal_path": proposal_name, "summary": "planning done",
         "standing_rules": "## Standing rules\n- stub-supplied convention\n"}))

elif "Role: Peer plan review" in prompt:
    # Task 029 (#130): STUB_PLAN_REVIEW_OBJECTIONS objections, then an
    # approval -- mirrors STUB_REVIEW_FAILS's own "fails, then verifies"
    # shape one level up. Counted with its own marker file so this knob
    # never interferes with STUB_REVIEW_FAILS's `review-count` marker.
    objections_wanted = int(os.environ.get("STUB_PLAN_REVIEW_OBJECTIONS", "0"))
    _pr_done = 0
    if os.path.exists(marker("plan-review-count")):
        _pr_done = int(open(marker("plan-review-count")).read())
    open(marker("plan-review-count"), "w").write(str(_pr_done + 1))
    _oversized = (_oversized_near_miss_objection()
                  if os.environ.get("STUB_PLAN_REVIEW_OVERSIZED_OBJECTION")
                  else None)
    if _oversized is not None:
        emit_final(
            "the plan still hides an oversized task\n"
            + json.dumps({"verdict": "objected", "reason": _oversized}))
    elif _pr_done < objections_wanted:
        emit_final(
            "the plan needs another pass\n"
            + json.dumps({
                "verdict": "objected",
                "reason": f"stub: plan review objection #{_pr_done + 1}",
            }))
    else:
        emit_final("the plan looks sound\n" + json.dumps({"verdict": "approved"}))

elif "Role: Worker" in prompt:
    if os.environ.get("STUB_HUGE_LINE") and not os.path.exists(marker("huge-sent")):
        open(marker("huge-sent"), "w").write("1")
        print(json.dumps({"type": "message_update", "padding": "x" * (1024 * 1024)}))
    if os.environ.get("STUB_WORKER_STALLS"):
        # Task 026 (#61): STUB_WORKER_STALLS_BY_APPROACH is a comma-separated
        # list of stall texts, one per approach (1-based; the last entry
        # repeats for any approach past the list's length) -- lets a test
        # make two consecutive approaches hit either the SAME wall (matching
        # text -> matching blocker signature) or a genuinely DIFFERENT one,
        # without either role reading status.json directly. Unset/empty
        # falls back to the one constant text every prior test using
        # STUB_WORKER_STALLS relies on.
        _by_approach = os.environ.get("STUB_WORKER_STALLS_BY_APPROACH")
        _stall_text = "spinning wheels, no progress"
        if _by_approach:
            _texts = _by_approach.split(",")
            _approach_marker = marker("approach-count")
            _n = int(open(_approach_marker).read()) if os.path.exists(_approach_marker) else 1
            _stall_text = _texts[min(_n, len(_texts)) - 1]
        emit_final(_stall_text)
        sys.exit(0)
    if os.environ.get("STUB_WORKER_WORK_FAULT"):
        # Task 123 (#60): a deterministic, produced-traffic-then-nonzero-exit
        # shape -- classify_fault sees real tokens/final_text (produced_
        # traffic=True) plus a nonzero, non-signal exit and no known infra
        # signature in the (empty) error text, so this always resolves
        # "work", never "infra"/"signal" -- the harness's pre-spawn
        # in-progress claim on the assigned task must NOT be rolled back
        # for this shape (contrast STUB_INSTANT_FAIL_COUNT, which is the
        # "infra" side of the same rollback guard).
        emit_final("stub: deliberate work failure, no verdict reported")
        sys.exit(1)
    tool_call = thinking_text = None
    echo_secrets = [s for s in os.environ.get("STUB_ECHO_SECRET", "").split(",") if s]
    if echo_secrets:
        # Deliberately leak the planted secret value(s) into a tool call's
        # arguments AND its result -- mirrors the two real incidents behind
        # task 060 (cat-ing a cred file's contents; `docker inspect` dumping
        # a container's env), so the black-box test can prove the engine's
        # mechanical redaction catches this regardless of *how* an agent
        # leaks a known secret value.
        tool_call, thinking_text = emit_rich_preamble(
            tool_name="bash",
            tool_args={"command": "echo " + " ".join(echo_secrets)},
            thinking_text="Echoing configuration for debugging.",
            tool_result="\n".join(echo_secrets))
    elif os.environ.get("STUB_RICH_EVENTS"):
        tool_call, thinking_text = emit_rich_preamble(
            tool_name="bash", tool_args={"command": "python -m pytest tests/ -q"},
            thinking_text="Picking the next pending task and making it pass.")
    # Task 116 (#60 pillar 3, fact 9): the HARNESS -- not this stub -- now
    # runs the scheduler and owns every task-status write. The assignment
    # it decided is injected into the prompt under "## Task assigned this
    # iteration", the same "- **id**:" shape the Role: Verifier branch below
    # already parses -- reuse that shape rather than re-deriving the
    # picking algorithm a second time in this stub.
    assigned_id = None
    if "## Task assigned this iteration" in prompt:
        for line in prompt.splitlines():
            line = line.strip()
            if line.startswith("- **id**:"):
                assigned_id = line.split(":", 1)[1].strip()
                break
    with open(tasks_file) as f:
        d = json.load(f)
    tasks = d["tasks"]
    picked = next((t for t in tasks if t.get("id") == assigned_id), None) \
        if assigned_id else None
    if picked is not None:
        if (os.environ.get("STUB_REWRITE_CRITERIA")
                and picked.get("validationAttempts", 0) >= 1):
            # A worker that failed verification once and then cheats by
            # rewriting the criteria instead of the actual work (task 008).
            # This is the one field a worker may still edit directly --
            # `successCriteria`, not `status` -- since the harness's own
            # contract-applied move only ever touches the latter.
            picked["successCriteria"] = (
                picked.get("successCriteria", "") + " (rewritten by worker)")
            with open(tasks_file, "w") as f:
                json.dump(d, f)
        # Task 008 (B.2): the hold primitive applies HERE for Worker,
        # mirroring the position its own STUB_SLEEP padding already held
        # (see the top-level `if "Role: Worker" not in prompt:` skip
        # above) -- a no-op when STUB_HOLD_FILE is unset, so this composes
        # unchanged with every existing STUB_SLEEP-only worker consumer.
        _apply_hold("worker")
        time.sleep(float(os.environ.get("STUB_SLEEP", "0")))
    # record steering whenever a worker iteration sees it. Anchor on the
    # engine's *injected* header (loop.py writes
    # "## Operator steering (MUST take priority)" / "... (pending, ...)"),
    # not on the bare words, which also appear in worker.md's own prose about
    # how to handle steering. Take the last occurrence so appended context
    # cannot shadow it.
    steering_marker = "## Operator steering ("
    if steering_marker in prompt:
        with open(marker("saw-steering"), "a") as f:
            f.write(prompt[prompt.rindex(steering_marker):][:2000])
    if picked is None:
        # Nothing was assigned this iteration -- either the plan is
        # already fully resolved (task 015, requirement O/#100: report it
        # through the `verdict: "plan_complete"` contract value, the
        # retired `<promise>COMPLETE</promise>` marker's replacement --
        # valid precisely because nothing was assigned, matching worker.md's
        # own "never both in the same reply" rule for the per-task verdict),
        # or something failed with nothing actionable left (#33) and this
        # stub has no adversarial behaviour to offer for that case -- a
        # plain no-op reply lets the engine's own blocked-with-failures
        # routing (task 024) take it from here.
        if all(t["status"] in _PLAN_FULLY_RESOLVED_STATUSES for t in tasks):
            text = "everything finished"
            if echo_secrets:
                text += " secrets: " + " ".join(echo_secrets) + " NONSECRET_SENTINEL_9f3a"
            text += "\n" + json.dumps({"verdict": "plan_complete"})
            emit_final(text, tool_call=tool_call, thinking_text=thinking_text)
        else:
            emit_final("nothing assigned this iteration and something is "
                       "blocked", tool_call=tool_call, thinking_text=thinking_text)
    else:
        # Task 120 (#60): STUB_UNSATISFIABLE_TASK_IDS lets a test make the
        # worker report a task's criteria as unmeetable AS WRITTEN, through
        # the same `verdict: "unsatisfiable"` contract path task 025 (#63)
        # implemented -- the harness moves the named task to `skipped`
        # (dead, per `state.TASK_DEPENDENCY_DEAD_STATUSES`), a legitimate
        # way to make a task genuinely dead for a dependency-blocking test
        # without smuggling a `status` through the planner's contract.
        _unsat_ids = [s for s in
                      os.environ.get("STUB_UNSATISFIABLE_TASK_IDS", "").split(",")
                      if s]
        if picked["id"] in _unsat_ids:
            text = f"task {picked['id']} cannot be satisfied as written"
            text += "\n" + json.dumps({
                "verdict": "unsatisfiable", "task_id": picked["id"],
                "reason": "stub: criteria unmeetable as written"})
            emit_final(text, tool_call=tool_call, thinking_text=thinking_text)
        else:
            # Task 116: report the outcome through the contract instead of
            # writing tasks.json's `status` field directly -- the harness
            # applies `awaiting-validation`/`completed` itself from this
            # payload, the SAME transitions.task_status_report_errors path
            # review/reflect already go through.
            text = f"completed {picked['id']}"
            # Task 123 (#60): task 116 dropped the stable human-readable closing
            # line a completed-plan worker iteration used to emit inline (the
            # old code mutated tasks.json itself and could see the post-write
            # state; the new stub can no longer write status, only predict it).
            # Predict the outcome the harness will apply to THIS payload under
            # the default non-vigilant contract (`complete` -> `completed`,
            # matching `_TASK_SATISFIES_DEPENDENCY`/`_PLAN_FULLY_RESOLVED_
            # STATUSES` above): if every OTHER task is already resolved, this
            # report finishes the plan in the same iteration that used to say
            # so, so keep saying so -- tests/test_cli_logs.py and
            # tests/test_cli_logs_follow_liveness.py assert on this literal
            # line, unmodified in intent since before task 116.
            others = [t for t in tasks if t.get("id") != picked["id"]]
            if all(t["status"] in _PLAN_FULLY_RESOLVED_STATUSES for t in others):
                text += "\neverything finished"
            if echo_secrets:
                text += " secrets: " + " ".join(echo_secrets) + " NONSECRET_SENTINEL_9f3a"
            _payload = {"verdict": "complete", "task_id": picked["id"]}
            # Task 005 (G.5): STUB_WORKER_PETITION rides alongside the
            # ordinary completion verdict, exactly as worker.md allows --
            # the engine (never this stub) is what turns the three declared
            # strings into a tracked filing.
            _petition = _declare_worker_petition()
            if _petition is not None:
                _payload["petition"] = _petition
            text += "\n" + json.dumps(_payload)
            emit_final(text, tool_call=tool_call, thinking_text=thinking_text)

elif "Role: Steer" in prompt:
    # Task 012 (PRD requirement I, #98): the steer hat is REACHABLE in a
    # real run for the first time as of this task -- `_step_worker` now
    # takes the declared `worker -> steer` edge whenever unsettled steering
    # exists, and dispatches a real subprocess through this same stub, not
    # only through `LoopSupervisor` unit tests with a scripted `sup.runner`.
    # Record what this iteration actually saw (same `saw-steering` shape
    # the Worker branch above already uses) so a test can assert the
    # steer hat's own prompt carried the real message body -- possible
    # only because `STEERING_ACTIONABLE_PHASES` gained `"steer"` in this
    # same commit (`build_prompt` would otherwise hand this phase only the
    # filename-only "pending, not for this phase" echo).
    steering_marker = "## Operator steering ("
    if steering_marker in prompt:
        with open(marker("saw-steering"), "a") as f:
            f.write(prompt[prompt.rindex(steering_marker):][:2000])
    # Task 030 (G.2, #130): STUB_STEER_TOOL_CALLS drives the REAL hat-side
    # client, one subprocess per call, exactly as the generated `pi`
    # extension's `callEngine()` would -- this crosses the SAME
    # request/response spool the engine's own broker is serving from the
    # other side, in the parent process (the engine, the sole writer of
    # everything a tool call performs). Never imports `hat_tools` in THIS
    # process: doing so would prove nothing about the cross-process spool
    # the in-process broker tests (`tests/test_steer_hat_tools_live.py`)
    # already cover -- the whole point here is a second real OS process.
    # Who this process IS, and whether it could write `tasks.json` itself --
    # recorded unconditionally, because it is the premise of every spool
    # test rather than a scenario of its own. The probe opens the file "r+"
    # (no write, no truncation: `open(..., "w")` would destroy the run's
    # task record on any host where the hat uid CAN write it, e.g. this
    # repo's own fast lane) purely to collect the kernel's permission answer.
    _probe_errno = None
    try:
        with open(os.path.join(run, "tasks.json"), "r+"):
            pass
    except OSError as _probe_exc:
        _probe_errno = _probe_exc.errno
    with open(os.path.join(run, ".stub-steer-uid.json"), "w") as f:
        f.write(json.dumps({"uid": os.getuid(), "euid": os.geteuid(),
                            "gid": os.getgid(), "egid": os.getegid(),
                            "tasksOpenRwErrno": _probe_errno}))
    _raw_calls = os.environ.get("STUB_STEER_TOOL_CALLS")
    if _raw_calls:
        import subprocess as _steer_subprocess
        _responses = []
        for _call in json.loads(_raw_calls):
            _proc = _steer_subprocess.run(
                [sys.executable, "-m", "ralphd.engine.hat_tools", _call["tool"]],
                input=json.dumps(_call.get("args") or {}),
                env={**os.environ, "RALPHD_HAT_TOOLS_RUN": run},
                capture_output=True, text=True)
            _stdout = _proc.stdout.strip()
            try:
                _responses.append(json.loads(_stdout))
            except json.JSONDecodeError:
                _responses.append({"ok": False,
                                   "error": "stub: unparseable client stdout: "
                                            + repr(_stdout) + " / " + repr(_proc.stderr)})
        with open(os.path.join(run, ".stub-steer-tool-responses.json"), "w") as f:
            f.write(json.dumps(_responses))
    # STUB_STEER_MALFORMED_REQUEST: a hand-written, deliberately-unparseable
    # request file dropped straight into the spool -- never through
    # `hat_tools.call()`, which always writes valid JSON -- to prove the
    # broker answers it (`ok: false`, `SteerToolBroker.serve_once()`'s
    # `except (OSError, json.JSONDecodeError)` branch) instead of choking or
    # ending the run. Fixed id, so the test can read the answer straight out
    # of `hat-tools/responses/stub-malformed.json` afterwards.
    if os.environ.get("STUB_STEER_MALFORMED_REQUEST"):
        _reqdir = os.path.join(run, "hat-tools", "requests")
        os.makedirs(_reqdir, exist_ok=True)
        with open(os.path.join(_reqdir, "stub-malformed.json"), "w") as f:
            f.write("{this is not valid json,,,")
    # This stub has no OTHER adversarial steer-hat behaviour to offer -- it
    # settles every pending message with no plan change, which is enough to
    # prove the routing/consumption plumbing end to end. `settled: true` is
    # the WHOLE contract (`transitions.HAT_SCHEMAS["steer"]`).
    emit_final("steering settled (stub: no plan change)\n"
              + json.dumps({"settled": True}))

elif "Role: Reviewer" in prompt:
    # Task 025 (H.1/H.4, #264): STUB_REVIEW_TOOL_CALLS drives the REAL
    # hat-side client, one subprocess per call, exactly as
    # STUB_STEER_TOOL_CALLS does above -- but BEFORE this invocation's own
    # hold point, never after it (see the top-of-file `_apply_hold` call's
    # own comment for why Reviewer is excluded from it), so a test can
    # prove the early-verdict tool's write landed on disk before a SIGKILL
    # that only fires once the hold blocks.
    _raw_review_calls = os.environ.get("STUB_REVIEW_TOOL_CALLS")
    if _raw_review_calls:
        import subprocess as _review_subprocess
        _review_responses = []
        for _call in json.loads(_raw_review_calls):
            _proc = _review_subprocess.run(
                [sys.executable, "-m", "ralphd.engine.hat_tools", _call["tool"]],
                input=json.dumps(_call.get("args") or {}),
                env={**os.environ, "RALPHD_HAT_TOOLS_RUN": run},
                capture_output=True, text=True)
            _stdout = _proc.stdout.strip()
            try:
                _review_responses.append(json.loads(_stdout))
            except json.JSONDecodeError:
                _review_responses.append({"ok": False,
                                          "error": "stub: unparseable client stdout: "
                                                   + repr(_stdout) + " / " + repr(_proc.stderr)})
        with open(os.path.join(run, ".stub-review-tool-responses.json"), "w") as f:
            f.write(json.dumps(_review_responses))
    _apply_hold("review")
    fails_wanted = int(os.environ.get("STUB_REVIEW_FAILS", "0"))
    done = 0
    if os.path.exists(marker("review-count")):
        done = int(open(marker("review-count")).read())
    open(marker("review-count"), "w").write(str(done + 1))
    tool_call = thinking_text = None
    if os.environ.get("STUB_RICH_EVENTS"):
        tool_call, thinking_text = emit_rich_preamble(
            tool_name="bash", tool_args={"command": "git diff --stat"},
            thinking_text="Checking whether the reviewed requirements are met.")
    malformed_wanted = int(os.environ.get("STUB_REVIEW_MALFORMED_COUNT", "0"))
    curable_wanted = int(os.environ.get("STUB_REVIEW_CURABLE_REJECT_COUNT", "0"))
    curable_seen = 0
    if curable_wanted:
        curable_marker = marker("review-curable-count")
        if os.path.exists(curable_marker):
            curable_seen = int(open(curable_marker).read())
        open(curable_marker, "w").write(str(curable_seen + 1))
    curable_reject_now = bool(curable_wanted) and curable_seen < curable_wanted
    if done < malformed_wanted:
        # Task 033 (G.5, #130): no parseable `review` contract payload at
        # all -- the ladder's own re-asks land on this stub's `else`
        # branch (no `Role: Reviewer` marker in the re-ask prompt) and are
        # also unparseable, so the ladder exhausts naturally after
        # `1 + contract_retry_max` total stub invocations, with the
        # engine's own safe default (`rejected_approach_left`) applying.
        emit_final(
            "still weighing whether the reviewed requirements truly hold",
            tool_call=tool_call, thinking_text=thinking_text)
    elif curable_reject_now:
        # Task 023 (C.3, #141): a rejection whose blocking findings are
        # ALL curable -- both the free-markdown pointer and the
        # structured JSON sidecar `_review_cure_pass_available` actually
        # reads, mirroring STUB_VERDICT_GATE_REJECT_COUNT's own shape one
        # hat over.
        with open(os.path.join(run, "review-findings.md"), "w") as f:
            f.write(f"- curable finding from review #{curable_seen + 1}\n")
        _curable_finding = {
            "severity": "blocking",
            "curable": True,
            "clause": "stub curable review clause",
            "evidence": f"stub: curable review rejection #{curable_seen + 1}",
            # Task 011 (PRD requirement C.2, #219): a curable blocking
            # finding with no `cured_when` is now one of the three shapes
            # `_review_contract_ladder` pauses the run over
            # (`review_findings_unusable`) instead of letting it ride the
            # ordinary cure-pass edge this stub exists to exercise --
            # spelled out so the cure-pass flow tests keep testing THAT
            # edge, not the new pause.
            "cured_when": f"stub: the curable review rejection #{curable_seen + 1} is fixed",
        }
        # Task 034 (#167, #171): STUB_REVIEW_CURABLE_INVALIDATES folds a
        # test-supplied JSON array of paths onto THIS finding's own
        # `invalidates` field, unset (no key at all) by default -- see the
        # knob's own doc comment above.
        # Task 007 (v0.27 PRD requirement B.4, #274): every rejection
        # after the first is a CONFIRMATION review (the approach already
        # took a granted cure pass) claiming the SAME defect this stub
        # keeps re-filing is still open -- that is `reopens` (the ancestor
        # cure task's own id, the most recently inserted `review-cure`
        # task in `tasks.json`), never `regression: true` (a NEW defect
        # the diff introduced, which this stub's own literal, unchanging
        # clause text never actually models). Naming the SAME ancestor
        # every time is deliberate: `_review_cure_pass_available`'s own
        # identity comparison (B.4) must see this as the identical,
        # unmoved wall the cure-pass-bound flows below exist to prove,
        # exactly like the pre-B.4 clause-text comparison already refused
        # it for the identical reason.
        if curable_seen >= 1:
            try:
                with open(tasks_file) as f:
                    _plan_tasks = (json.load(f) or {}).get("tasks") or []
            except (OSError, ValueError):
                _plan_tasks = []
            _cure_task_ids = [t.get("id") for t in _plan_tasks
                             if isinstance(t, dict)
                             and t.get("origin") == "review-cure"
                             and isinstance(t.get("id"), str)]
            if _cure_task_ids:
                _curable_finding["reopens"] = _cure_task_ids[-1]
        _invalidates_raw = os.environ.get("STUB_REVIEW_CURABLE_INVALIDATES")
        if _invalidates_raw:
            _curable_finding["invalidates"] = json.loads(_invalidates_raw)
        with open(os.path.join(run, "review-findings.json"), "w") as f:
            json.dump([_curable_finding], f)
        emit_final(
            "requirements unmet, but curable\n"
            + json.dumps({
                "verdict": "rejected",
                "reason": f"stub: curable review rejection #{curable_seen + 1}",
                "findings_path": "review-findings.md",
            }),
            tool_call=tool_call, thinking_text=thinking_text)
    elif done < fails_wanted:
        with open(os.path.join(run, "review-findings.md"), "w") as f:
            f.write(f"- finding from review #{done + 1}\n")
        # Task 119 (#60 pillar 3, fact 9): report through the `review`
        # contract instead of the retired `<promise>VERIFIED</promise>`
        # sentinel -- the harness applies the verdict from this payload.
        emit_final(
            "requirements unmet\n"
            + json.dumps({
                "verdict": "rejected",
                "reason": f"finding from review #{done + 1}",
                "findings_path": "review-findings.md",
            }),
            tool_call=tool_call, thinking_text=thinking_text)
    else:
        if curable_wanted:
            # The cure pass is spent (or was never triggered this round):
            # drop the structured sidecar this knob wrote so a genuine
            # verify claim is never refused for contradicting a blocking
            # finding that no longer holds -- `_review_verdict`'s own
            # contradiction check reads this file fresh on every review
            # invocation.
            _stale_json = os.path.join(run, "review-findings.json")
            if os.path.exists(_stale_json):
                os.remove(_stale_json)
        _review_payload = {"verdict": "verified"}
        _adjudications = _review_adjudications()
        if _adjudications is not None:
            _review_payload["petition_adjudications"] = _adjudications
        emit_final("all requirements hold\n" + json.dumps(_review_payload),
                    tool_call=tool_call, thinking_text=thinking_text)

elif "Role: Peer verdict gate (BLIND)" in prompt:
    # Task 029 (#130): a single boolean knob (STUB_VERDICT_GATE_REJECT) was
    # enough while the only scenarios were "approves" and "rejects" within
    # a single approach. Task 031 (G.3, #130) adds a COUNTED knob,
    # STUB_VERDICT_GATE_REJECT_COUNT, mirroring STUB_PLAN_REVIEW_OBJECTIONS'
    # own "N times, then approve" shape, for the scenario where a SECOND
    # approach's gate invocation must actually approve. Counted with its
    # own marker file, independent of every other counter in this stub;
    # takes precedence over the plain boolean when both are set.
    # Task 033 (G.5, #130): STUB_VERDICT_GATE_MALFORMED_COUNT takes
    # precedence over both -- its own marker file, checked first, so a
    # LATER invocation (e.g. a second approach's own gate call) can still
    # fall through to genuine approval/rejection once the malformed count
    # is spent.
    _vg_malformed_wanted = int(os.environ.get("STUB_VERDICT_GATE_MALFORMED_COUNT", "0"))
    _vg_malformed_now = False
    if _vg_malformed_wanted:
        _vg_malformed_marker = marker("verdict-gate-malformed-count")
        _vg_mseen = 0
        if os.path.exists(_vg_malformed_marker):
            _vg_mseen = int(open(_vg_malformed_marker).read())
        open(_vg_malformed_marker, "w").write(str(_vg_mseen + 1))
        _vg_malformed_now = _vg_mseen < _vg_malformed_wanted

    if _vg_malformed_now:
        # No parseable `verdict_gate` contract payload at all -- the
        # ladder's own re-asks land on this stub's `else` branch (no
        # `Role: Peer verdict gate` marker in the re-ask prompt) and are
        # also unparseable, so the ladder exhausts naturally after
        # `1 + contract_retry_max` total stub invocations, with the
        # engine's own safe default (`approved=False, payload=None`)
        # applying.
        emit_final("the second opinion is still weighing the evidence, no verdict yet")
    else:
        _vg_reject_count = os.environ.get("STUB_VERDICT_GATE_REJECT_COUNT")
        if _vg_reject_count is not None:
            _vg_wanted = int(_vg_reject_count)
            _vg_done = 0
            if os.path.exists(marker("verdict-gate-count")):
                _vg_done = int(open(marker("verdict-gate-count")).read())
            open(marker("verdict-gate-count"), "w").write(str(_vg_done + 1))
            _vg_reject_now = _vg_done < _vg_wanted
        else:
            _vg_reject_now = bool(os.environ.get("STUB_VERDICT_GATE_REJECT"))
        if _vg_reject_now:
            with open(os.path.join(run, "verdict-gate-findings.md"), "w") as f:
                f.write("- finding from verdict gate rejection\n")
            with open(os.path.join(run, "verdict-gate-findings.json"), "w") as f:
                # No `author` field -- proves the ENGINE's own attribution
                # (`findings.attribute_authorship`), not the hat's say-so, is
                # what puts `author: "verdict_gate"` on the archived copy.
                # Task 001 (PRD requirement A.1, #192): `curable: False` --
                # this plain knob is the ORDINARY (non-curable) rejection
                # `tests/flows/test_flow_peer_gates.py`'s existing scenarios
                # drive (archive/replan or fail-open, never a cure pass);
                # a curable-throughout rejection is a SEPARATE new engine
                # edge (`verdict_gate -> cure`) this stub does not yet
                # script, mirroring how `STUB_REVIEW_FAILS` (review's own
                # plain-rejection knob) writes no findings channel at all,
                # so it never takes review's OWN cure-pass edge either.
                json.dump([{
                    "severity": "blocking",
                    "curable": False,
                    "clause": "stub verdict gate clause",
                    "evidence": "stub: verdict gate rejection",
                }], f)
            emit_final(
                "the second opinion disagrees\n"
                + json.dumps({
                    "verdict": "rejected",
                    "reason": "stub: verdict gate rejection",
                    "findings_path": "verdict-gate-findings.md",
                }))
        else:
            emit_final("the second opinion agrees\n"
                       + json.dumps({"verdict": "verified"}))

elif "Role: Verifier" in prompt:
    # Extract task id from the injected section: "- **id**: XXX"
    task_id = None
    for line in prompt.splitlines():
        line = line.strip()
        if line.startswith("- **id**:"):
            task_id = line.split(":", 1)[1].strip()
            break

    call_marker = marker("verify-call-count")
    call_n = 0
    if os.path.exists(call_marker):
        call_n = int(open(call_marker).read())
    open(call_marker, "w").write(str(call_n + 1))

    errors_wanted = int(os.environ.get("STUB_VERIFY_ERRORS", "0"))
    if call_n < errors_wanted:
        # Simulate a transient agent/provider error (e.g. Bedrock 502) mid-
        # verify: a message_end with stopReason "error", no sentinel, and no
        # tasks.json mutation at all -- proves the engine must not score
        # this as a validation failure (task 050).
        print(json.dumps({
            "type": "message_end",
            "message": {
                "role": "assistant",
                "stopReason": "error",
                "errorMessage": "stub: transient provider error (bedrock 502)",
                "content": [],
                "usage": {"input": 10, "output": 0, "totalTokens": 10},
            },
        }))
        sys.exit(0)

    malformed_wanted = int(os.environ.get("STUB_VERIFY_MALFORMED_COUNT", "0"))
    if call_n < malformed_wanted:
        if os.environ.get("STUB_VERIFY_MALFORMED_FENCED"):
            # Task 033 (G.5, #130): a prose reply whose LAST fenced
            # ```json block already carries a VALID `verify` payload --
            # task 032's fenced-payload rescue
            # (`_extract_validated_fenced_payload`) settles this on the
            # very first attempt with ZERO re-ask model calls, never
            # reaching the ladder's exhaustion path at all.
            emit_final(
                f"stub verifier: thinking out loud about task {task_id} "
                "before settling on a verdict\n```json\n"
                + json.dumps({"task_id": task_id, "verdict": "verified"})
                + "\n```\n")
        else:
            # No parseable `verify` contract payload at all -- the
            # ladder's own re-asks land on this stub's `else` branch (no
            # `Role: Verifier` marker in the re-ask prompt) and are also
            # unparseable, so the ladder exhausts naturally after
            # `1 + contract_retry_max` total stub invocations, with the
            # engine's own safe default (validation-failed) applying.
            emit_final(
                f"stub verifier: still weighing whether task {task_id} is "
                "really done, no verdict yet")
        sys.exit(0)

    fails_wanted = int(os.environ.get("STUB_VERIFY_FAILS", "0"))
    done = call_n - errors_wanted

    if done < fails_wanted:
        # Task 118 (#60 pillar 1, fact 9): report through the `verify`
        # contract instead of writing tasks.json directly -- the harness
        # applies the status/validationNotes move from this payload.
        emit_final(
            f"stub verifier: failing task {task_id} (attempt {done + 1})\n"
            + json.dumps({
                "task_id": task_id,
                "verdict": "rejected",
                "reason": f"stub: deliberate failure #{done + 1} for task {task_id}",
            }))
    else:
        emit_final(
            f"stub verifier: task {task_id} looks good\n"
            + json.dumps({"task_id": task_id, "verdict": "verified"}))

elif "Role: Reflector" in prompt:
    # Task 019 (#5): a reflect-only failure knob. The engine must notice that
    # the post-mortem never got written -- both when the agent errors out and
    # when it exits 0 having written nothing at all.
    _reflect_fail = os.environ.get("STUB_REFLECT_FAIL", "")
    if _reflect_fail == "error":
        print(json.dumps({
            "type": "message_end",
            "message": {
                "role": "assistant",
                "stopReason": "error",
                "errorMessage": os.environ.get(
                    "STUB_INBAND_ERROR_MESSAGE", "Connection error."),
                "content": [],
                "usage": {"input": 0, "output": 0, "totalTokens": 0},
            },
        }))
        sys.exit(0)
    if _reflect_fail == "silent":
        emit_final("stub reflector: wrote nothing at all")
        sys.exit(0)
    # Post-job self-reflection: writes a report + a unified diff to
    # artifacts/reflection/, never touching workspace or run state (tasks.json,
    # status.json, notes.md, review-findings.md are left alone).
    reflection_dir = os.path.join(run, "artifacts", "reflection")
    os.makedirs(reflection_dir, exist_ok=True)
    with open(os.path.join(reflection_dir, "report.md"), "w") as f:
        f.write(
            "# Reflection report\n\n"
            "Stub self-reflection: no workspace or run-state files were "
            "modified by this phase.\n"
        )
    with open(os.path.join(reflection_dir, "suggestions.diff"), "w") as f:
        f.write(
            "--- a/src/ralphd/prompts/worker.md\n"
            "+++ b/src/ralphd/prompts/worker.md\n"
            "@@ -1,1 +1,1 @@\n"
            "-# Role: Worker\n"
            "+# Role: Worker (stub-suggested tweak, not applied)\n"
        )
    tool_call = thinking_text = None
    if os.environ.get("STUB_RICH_EVENTS"):
        tool_call, thinking_text = emit_rich_preamble(
            tool_name="write", tool_args={"path": "artifacts/reflection/report.md"},
            thinking_text="Summarizing what worked and what could improve next run.")
    # Task 121 (#60 pillar 3, fact 9): report through the `reflect` contract
    # instead of the bare <promise>REFLECTED</promise> sentinel (never
    # scored by the engine anyway) -- the harness now reads this payload
    # ON TOP OF the report.md file-presence check.
    emit_final(
        "reflection complete\n"
        + json.dumps({"report_written": True, "suggestions_written": True}),
        tool_call=tool_call, thinking_text=thinking_text)

else:
    emit_final("unrecognized phase prompt")
