# Roadmap

What is planned for ralphd, and one line per shipped version. Versions are
milestones, not promises of dates. How the product behaves today is described in
[SPEC.md](../SPEC.md) and the user docs; the request each wave was built from is
in [docs/prds/](prds/README.md).

## Planned

### Open issues

- **Composite steps (#25).** Let a step upgrade to running one or more sub-jobs.
  Parked as a design discussion.

### Deferred directions

- **PID-namespace isolation of agent iterations.** The uid boundary already stops
  an iteration from signalling its own supervisor (SPEC §13.4). A private PID
  namespace would additionally let the engine tell "stop this one iteration" from
  "the whole container is being torn down" from the process tree itself, and hide
  the engine's pid from the agent.
- **Publishing the Docker image and the wheel.** The image builds locally,
  content-hash-tagged, including from a `pipx`-style install. Nothing pushes an
  image to a registry or a wheel to PyPI, so `--image` names a locally built tag
  and ralphd installs from a checkout.
- **Remote/daemon mode.** The token and bind options make running ralphd on a
  server with the CLI over the network possible; making it pleasant (TLS,
  discovery) is not yet done.
- **Alternative agent runtimes** (opencode) behind an interface.
- **Named env-wiring profiles.** Reusable `--forward-env`/`--llm-env`/`--env`/creds
  bundles referenced by name at `start`, analogous to LLM profiles. Today a run
  records the wiring it resolved for its own resume, but an operator cannot name
  and reuse a bundle across runs.
- **Parallel job orchestration and queueing** stays out of scope: the CLI's
  `--json` interface is the integration point for an external orchestrator.

## Shipped

- v0.44.0 — a worker can run the engine unpatched: containers created through docker access carry the run's label (and a run can choose to have all of them reaped), the engine's exit codes are defined, an escalation is an event with or without a notifier, records can name who sent them, an API call can be traced to its events, two installations can share a host, and a resume takes its mounts, image and network from the host's launch record, never from a file the job can write.
- v0.43.0 — review cures converge and a run reports and cleans up accurately — a verify is told why the last one rejected, a reviewer's probes become the cure's regression tests, an optional pre-review gate runs before the confirmation review, a substitute for a cure keeps its `cured_when` and takes over its predecessor's dependents, a refuted `form` petition is re-verified instead of failed, the operator can be asked before the last cure round and a phased plan has no mid-plan review; CI jobs keep no workspace and bounded history; the hub renders Markdown and JSON safely and shows each task's tier; `ralphctl llm test` pings pi profiles, `rm` and `status` handle a run that died at startup, and providers use declared routes, per-model effort maps and an Anthropic-compatible endpoint for `claude-code`.
- v0.42.0 — cures keep their criteria and a run keeps a way forward — a peer-gate cure carries the gate finding's own `cured_when`, a task that replaces a cure keeps the root cure's lineage, a confirmation review gets one diff range per checkout on a multi-repo workspace, and a worker cannot report `complete` over a failing case it discloses; a finished plan with only leftover petitions goes to final review (VERIFIED needs every petition ruled on), a refuted remedy cure gets the next remedy cure instead of parking the run, `ralphctl amend --reopen --file` reopens a failed or petitioned task, `abort` ends a parked or paused run, `answer --note-file` is recorded as a ruling or refused and never dropped, and the dead-end resolver is given the replacement amendments that cover a dead end; `resume` keeps the job container's name, the retry-now test proves the wake and not the wall clock, mutation scores a real ENOSPC from typed exception evidence, and a git timeout in the commit scan fails open with a warning.
- v0.41.1 — the test suite guards itself by behaviour — a standing mutation pipeline (`ralphd/mutation`, run on its own node class, never in the gate) and per-area line and branch coverage floors govern which tests may be merged or deleted; CI shards carry `light`, `docker`, `heavy` and `mutation` classes, nodes are health-checked and excluded for the rest of a build, and only infrastructure failures are retried on another node; the `smoke`/`fast` selection shim is gone in favour of layer and area selection; the docs, judges, spend, hub, install, container and distributed areas are consolidated into named-checkpoint tables and one document/code conformance family.
- v0.41.0 — a run recovers from a dead end — the engine detects the four dead ends (`unreachable`, `no_selectable`, `stagnation`, `validation_exhausted`), never reviews an unreachable plan, and with `dead_end: resolve` (the default; `pause` parks for the operator) hands each to the `resolver` hat, which restructures the plan through an audited steer, files a petition or asks the operator, within `dead_end_resolutions` budgets and never relaxing a `successCriteria`; a worker defers behind other tasks with `untilTasks` (with `proposed_tasks` in the same report) or on a condition with `until: {cmd, pollEvery, max}`, and every release names its `releasedBy`; `ralphctl start --no-detach` exits 0 for any final verdict, read from the persisted status when the API stops answering; a protected task-record write that fails is repaired and retried once, then ends a resumable `record_write` fault; CI can use a site's dependency cache behind one health check with a public-index fallback; the PRD-writing guide says to run cheap checks before expensive ones (#329, #332, #335, #337).
- v0.40.3 — the test suite is a pyramid — `unit`, `component`, `e2e` and `browser` layers under `tests/` with guards that keep them honest, a scripted `mockagent` and `mockmodel`, a hermetic test environment, an L2 harness that runs the engine, the CLI and the hub in containers, and a Jenkins gate of plan-generated shard stages; the engine's cleanup never signals the caller's own process group, and the engine API binds port 0 on request and reports it in `api.port`.
- v0.40.2 — workers and verifiers get a PRD brief: a new `brief` hat summarises the run's PRD (the composite PRD after a replan) once per PRD content, and worker, task-verify and steer prompts carry the summary with an invitation to read the full PRD; fail-open, cached in `prd-brief.md`, on by default (`--no-prd-brief`, `prd_brief: false`).
- v0.40.0 — a provider spends what it is given — `spend_caps` also take a provider key (`aigw-openai`, `amazon-bedrock`), validated and resolved like a hat key (registry < template < flag), an unused provider refused from a flag and inert from the registry or a template, an unpriceable one refused; spend is counted per provider, overall and per approach, rebuilt from the records' `model` for a 0.39 run directory; a spent provider cap holds the run `exhausted` as `spend:<provider>` or `spend:<provider>:approach` or replans, a live iteration that crosses one is interrupted, `ralphctl budget --spend`/`--spend-approach` take a provider and `resume` is gated on it, and `status`, `cost`, `GET /status`, the hub and the `spend.*` events show it with `kind: provider` (#325).
- v0.39.0 — a hat spends what it is given — `spend_caps` bound dollars per hat and for the run, overall and per approach, resolved registry < template < flag; spend is counted per hat in `status.json`, enforced before every dispatch (a spent cap holds the run `exhausted` as `spend:<hat>`, `spend:total` or `spend:<hat>:approach`) and by interrupting a live iteration that crosses a cap; `ralphctl budget --spend`/`--spend-approach` and `resume` lift a hold; `status`, `cost`, `GET /status`, the hub and the `spend.*` events show it; the codex refusals are documented and both CLI minimums are re-checked (#302, #312, #321).
- v0.38.0 — a petitioned task always has a way out — a petitioned task settled by a waiver or a CONFIRMED adjudication satisfies its dependents and never blocks plan completion, a held petition is adjudicated at once (parking `awaiting_input` when the judge cannot settle it), the final review is never dispatched twice on an unchanged HEAD and task state (`verified_unchanged`), `ralphctl amend --status` refuses an illegal ruling at the door, both harnesses tell a version read, no version and an unfinished probe apart, the engine reaps its labelled siblings when a run ends, and `<name>.vars` credential files are copied, placed and editable through `PUT`/`DELETE /config/creds/{name}` (#306, #314, #318, #319, #320).
- v0.37.0 — a phase is reviewed before the next begins — a plan may declare `phases`; the last task of a phase triggers a review scoped to that phase (and, with the peer verdict gate on, a phase-scoped peer gate) before any task of a later phase is scheduled; a rejected phase is cured inside that phase and climbs the same rejection ladder, the last phase has no gate and the final review and peer gate still judge the whole PRD, and `planPhase` is shown in `status.json`, `ralphctl status`, `GET /status`, the run record and the hub. A plan without `phases` and a 0.36 run directory behave exactly as before (#313).
- v0.36.0 — a run stops only to ask — `paused` is the operator's alone; the engine parks a run only in `awaiting_input` (one question, answered by `ralphctl answer`, `POST /answer` or the hub, with an input timeout) or holds it `exhausted` naming the spent budget (`resume` with a top-up); review and the peer verdict gate share one rejection ladder with per-approach cure rounds and clause-bound waivers; stagnation and dependency-graph faults self-heal to the next approach; judge faults, the rate-limit ceiling and provider refusal route to the outage budget or end `failed` with an `ending` (#304).
- v0.35.0 — one `ci.yml` and an Allure report — a single workflow runs lint, the fast, docker and browser tiers under a trust gate (a fork pull request schedules only the hosted `required` verdict), publishes an Allure report to Pages, and the separate gate and heavy workflows are retired; nightly keeps its six dev-layout cells and uploads each cell's result files (#303).
- v0.33.0 — the codex harness — `codex` is a third agent harness beside `pi` and `claude-code`, selectable per hat or per run, with its own effort table, metered-only billing, an SDK-free wrapper and normaliser, and a fake CLI for tests (#301).
- v0.32.3 — a truncated judge no longer reads as a rejection — a gate or review reply cut off at the output-token limit is classified as an `output_truncated` fault, retried at a lower tier and thinking level up to `judge_retry_max`, and parks the run for the operator (instead of recording a rejection) when the retries are spent, and the hub's undefer button is hidden for an engine too old to serve the route (#299, #300).
- v0.32.2 — docker access survives every container restart — `start --allow-docker` records it for the run (in the read-only config dir, never the agent-writable run dir), a bare `resume` and a `doctor --fix` auto-resume re-apply it with the socket re-validated, `resume --no-allow-docker` drops it for good, a recorded socket that has gone missing refuses the resume instead of silently dropping it, and `ralphctl status` and the hub show a `docker:` line (#297).
- v0.32.1 — cost grouped by payer — a profile's `billing:` block names who pays and how (metered, subscription, chargeback, free), every iteration is stamped with it, and `ralphctl cost`/`status`, the hub and the run record show a `spend:` headline and a by-payer table with per-model rows; runs recorded before it keep their layout (#298).
- v0.32 — the hub shows what the run knows — each iteration shows its thinking/effort (#290), the header shows the original start, the latest resume and both durations (#291), `ralphctl undefer` and a hub button wake a deferred task now (#292), each iteration links to its router call (#293), artifacts open in a paged browser modal (#294), the hat model map is a table (#295), and the runs list has a sortable cost column (#296).
- v0.31.1 — the hub's iteration timeline collapses to the 3 newest behind "show all N iterations", and a Current iteration panel beside the live log shows the in-flight iteration's model, harness, tier, task, attempt, elapsed against the timeout and any deferral, built server-side (#288).
- v0.31 — Claude Code polish — the hub and `ralphctl iteration` show each iteration's harness beside its model (#285), `llm test --hats` runs start's route check, takes `--network`, reports a runner's stderr tail and classifies a claude-code `model_not_found` as refused (pi unchanged), and a Claude Code hat no longer inherits gateway or cloud routing env (#286), and the wrapper passes the SDK's `skills=[]` so the CLI's bundled skills stay off (#287).
- v0.30 — a hat can run on Claude Code — another harness runs iterations through the Python Agent SDK on a subscription token, classifies non-transient refusals, waits for rate-limit resets and validates provider access (#284).
- v0.29 — a wait, a cure and a verdict are never lost — a CI-wait re-poll costs wall clock instead of iterations, a review cure after the final sweep re-opens it instead of leaving it validated at an unmeasured tree, and a fenced or verdict-less worker reply is repaired instead of dropped (#279, #280, #281, #282, #283).
- v0.28 — the hub's apply-now checkbox actually interrupts, task selection with two or more candidates is routed instead of claimed by priority-then-list-order, and a REFUTED remedy task's criteria are folded from its own Done when:/Cured when: marker (#276, #277, #278).
- v0.27 — a review converges in one fix round — a spent validation budget asks the operator instead of looping or replanning, and a tail's index read is bounded (#274, #275).
- v0.26 — the operator can see and answer — an oversized escalation is digested and
  retried instead of vanishing, the hub shows and answers a parked run's question
  in place, and the transcript tail stays exact under the byte cap by reading an
  incrementally maintained render index (#269, #270, #271, #272).
- v0.25.2 — the built-in rate table prices Opus 5.5 and the gpt-6 family.
- v0.25.1 — a run's only deliverables are working code and a true spec — engine prompts no longer ask for or enforce paperwork, and a task re-opened by a cure pass gets fresh validation attempts instead of stalling unverified.
- v0.25 — the harness already knows — lock waits, watchdog verdicts, early review verdicts, pushed-commit redaction and control-plane wakes now reach the part of the run that needs them, so an idle loop answers a steer or abort promptly.
- v0.24 — a budget is a boundary, not a verdict — the job deadline and an exhausted iteration budget hold a run in the resumable `timed_out` state instead of interrupting work or failing it.
- v0.23 — a decision must reach the work — `ralphctl rule` and the `operator_input_needed` pause let an operator answer a run's question before it spends an approach, and cures and petitions act on the decisions they reach.
- v0.22 — the harness owns its own state — the control credential, the authoritative `tasks.json` and the petition key store live where the agent cannot replace them, and unschedulable plans are refused.
- v0.21.1 — a green suite is not a met requirement — verdict-gate rejections, planning deaths and ingestion refusals behave as their requirements say, not as their earlier tests assumed.
- v0.21 — the budget belongs to the work — curable gate rejections get cure passes, planning deaths and petitions are costed and bounded, and the hub shows task, tier, cost, version and history per iteration.
- v0.20.2 — a requirement cannot be orphaned — an operator's rulings survive as requirements, and the sweep-sha bookkeeping they retired stays retired.
- v0.20.1 — inspection is not evidence — the progress baseline survives a resume, absorption-forced verification is gone, cures are scheduled before the freeze, and profile headers appear on run surfaces.
- v0.20 — a commit is progress — progress is corroborated by a workspace-tree fingerprint, exhaustion forces a split or a pause instead of a replan, and every hat knows its approach ordinal.
- v0.19.1 — a gate is not a wall — stagnation, cure and petition handling stop failing runs that are still delivering work.
- v0.19 — a note is not a rejection — the verifier can accept delivered work with a note, the stagnation guard sees commits and tool activity, and the suite splits into smoke and fast tiers.
- v0.18 — the run can finish — a bounded cure pass replaces a whole new approach, unsatisfiable criteria are caught before a worker sees them, and the last approach has an exit other than `failed`.
- v0.17 — a slip is not a verdict — a malformed final line from a judging hat is re-asked instead of burning an attempt, and both peer gates are `start` flags.
- v0.16 — a petition is not a postmortem — a worker's impossible-obligation petition is adjudicated when it is raised, and validation exhaustion becomes `petitioned` rather than `failed`.
- v0.15 — impossible is an answer — a run can say "done", "try again" or "this obligation cannot be met" as three distinct outcomes.
- v0.14.2 — green where it runs — the fast tier passes inside a job container that has no docker socket.
- v0.14.1 — a guard that cannot see, and a rule that cannot finish — two code defects left by v0.14 are fixed.
- v0.14 — every hand on the plan is named — the operator, the harness and the worker each get a typed, auditable way to change a plan, and a failed task no longer silently dooms its dependents.
- v0.13 — a broken contract is a conversation — a hat that breaks its output contract is re-asked about the payload instead of ending the run.
- v0.12 — green on a real host — code and tests stop reading the ambient `$HOME`, so the suite passes on a real operator host.
- v0.11 — a model per hat, then a model per task — each hat and each task tier can run on its own model and thinking level.
- v0.10 — the clock is not a verdict — a deadline that interrupts review no longer scores the run as rejected.
- v0.9 — the loop's rules become data — transitions are a declared table the engine executes, and only the harness writes task state.
- v0.8 — a run a human can interrupt, audit and believe — terminal states wait for the unwind, granted budgets survive a resume, and the hub shows approach history and image previews.
- v0.7 — trustworthy unattended operation — one bad iteration can no longer end a run, the agent cannot signal its supervisor, and auto-resume is on by default.
- v0.6 — first-release polish — truthful numbers on every surface, readable steering, one-command cleanup, and a job image that builds locally.
- v0.5 — session resilience & self-recovery — LLM endpoint faults are classified and survived instead of destroying approaches, and a vanished container can be resumed automatically.
- v0.4 — quality-of-life — self-reflection, job templates, completion notifications and multi-workspace jobs.
- v0.3 — hub UI — `ralphctl ui` serves a local web hub for run lists, progress, transcripts and steering.
- v0.2 — durability & recovery — `ralphctl resume`, crash consistency, run-dir schema migration and per-phase cost accounting.
- v0.1 — the working loop — planning, worker and review phases with approaches, a container API, and the `ralphctl` CLI.
